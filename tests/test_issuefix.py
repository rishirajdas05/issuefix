import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from issuefix import cli, github
from issuefix.agent import Agent
from issuefix.llm import ChatModel, ModelError
from issuefix.report import render
from issuefix.runner import TestRunner, clean_env
from issuefix.tools import Toolbox, clip, parse_args
from issuefix.verify import FAILED, NO_CHANGE, UNPROVEN, VERIFIED, verify
from issuefix.workspace import Workspace, WorkspaceError

BUGGY = "def add(a, b):\n    return a - b\n\n\ndef double(x):\n    return x * 2\n"
FIXED = BUGGY.replace("a - b", "a + b")
OLD_TEST = "from calc import double\n\n\ndef test_double():\n    assert double(2) == 4\n"
NEW_TEST = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"


@pytest.fixture
def project(tmp_path):
    p = tmp_path / "proj"
    (p / "tests").mkdir(parents=True)
    (p / "calc.py").write_bytes(BUGGY.encode())
    (p / "tests" / "test_calc.py").write_bytes(OLD_TEST.encode())
    return p


@pytest.fixture
def runner():
    return TestRunner(sys.executable, timeout=60)


@pytest.fixture
def ws(project, tmp_path):
    return Workspace(project, tmp_path / "out" / "work")


def call(name, **args):
    return {"content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


class Script:
    """A pretend model that sends fixed messages and remembers what it was shown."""

    model, tokens = "script", 0

    def __init__(self, *messages):
        self.messages, self.seen = list(messages), []

    def reply(self, messages, tools):
        self.seen = messages
        if not self.messages:
            raise ModelError("script ended")
        return self.messages.pop(0)


# ---- the copy: containment ----
@pytest.mark.parametrize("bad", ["../x.py", "/etc/passwd", "a/../../x", ".git/config", "sub/.GIT/hooks/x", ".env", "k.pem", "..\\x.py", "a\0b"])
def test_paths_outside_the_copy_are_refused(ws, bad):
    with pytest.raises(WorkspaceError):
        ws.write(bad, "x")
    with pytest.raises(WorkspaceError):
        ws.read(bad)


def test_secrets_links_and_virtualenvs_are_not_copied(project, tmp_path):
    (project / ".env").write_text("KEY=1")
    (project / "myenv").mkdir()
    (project / "myenv" / "pyvenv.cfg").write_text("")
    (project / "env").mkdir()
    (project / "env" / "real_code.py").write_text("x = 1")
    try:
        (project / "link").symlink_to(tmp_path)
    except OSError:
        pass  # Windows without the permission to make links
    w = Workspace(project, tmp_path / "w")
    assert {w.rel(p) for p in w.files()} == {"calc.py", "tests/test_calc.py", "env/real_code.py"}


def test_original_is_never_changed(ws, project):
    ws.write("calc.py", FIXED)
    ws.write("new/deep/file.py", "x = 1\n")
    assert (project / "calc.py").read_text() == BUGGY
    assert not (project / "new").exists()


@pytest.mark.parametrize("name", ["tests/test_calc.py", "conftest.py", "tests/conftest.py", "pytest.ini", "pyproject.toml", "sitecustomize.py"])
def test_cannot_touch_existing_tests_or_test_config(ws, name):
    with pytest.raises(WorkspaceError):
        ws.write(name, "")


def test_output_folder_inside_project_is_refused(project):
    with pytest.raises(WorkspaceError, match="--out"):
        Workspace(project, project / "runs" / "1")


def test_patch_applies_to_the_original(ws, project, tmp_path):
    ws.write("calc.py", FIXED.rstrip("\n"))  # no newline at the end is the awkward case
    ws.write("tests/test_add é.py", NEW_TEST)
    patch = tmp_path / "fix.patch"
    patch.write_bytes(ws.diff().encode())
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "apply", str(patch)], cwd=project, check=True)
    assert (project / "calc.py").read_text() == FIXED.rstrip("\n")
    assert (project / "tests/test_add é.py").read_text() == NEW_TEST


# ---- tools ----
def test_edit_needs_one_exact_match(ws, runner):
    t = Toolbox(ws, runner)
    assert "not found" in t.call("edit_file", dict(path="calc.py", old_text="nope", new_text="x"))[1]
    assert "2 times" in t.call("edit_file", dict(path="calc.py", old_text="return", new_text="x"))[1]
    ok, _ = t.call("edit_file", dict(path="calc.py", old_text="a - b", new_text="a + b"))
    assert ok and ws.read("calc.py") == FIXED


def test_edit_keeps_windows_line_endings(ws, runner):
    ws.write("w.py", "a = 1\r\nb = 2\r\n")
    assert Toolbox(ws, runner).call("edit_file", dict(path="w.py", old_text="a = 1\nb = 2", new_text="a = 3\nb = 4"))[0]
    assert ws.read("w.py") == "a = 3\r\nb = 4\r\n"


def test_tool_mistakes_are_explained_not_raised(ws, runner):
    t = Toolbox(ws, runner)
    for name, args in [("shell", {}), ("read_file", {}), ("read_file", {"path": "gone.py"}), ("read_file", {"path": "tests"}),
                       ("search", {"text": " "}), ("run_tests", {"target": "gone.py"}), ("write_file", {"path": "tests", "content": ""})]:
        ok, text = t.call(name, args)
        assert not ok and text
    assert "syntax error" in t.call("write_file", dict(path="b.py", content="def ("))[1]
    with pytest.raises(WorkspaceError):
        parse_args("{oops")
    with pytest.raises(WorkspaceError):
        parse_args("[1]")


def test_read_search_and_clip(ws, runner):
    t = Toolbox(ws, runner)
    assert t.call("read_file", dict(path="calc.py", start=2, end=2))[1].startswith("    2      return a - b")
    assert t.call("search", dict(text="DEF ADD"))[1] == "calc.py:1: def add(a, b):"
    short = clip("a" * 50 + "END", 30)
    assert short.endswith("END") and "left out" in short


# ---- running tests ----
def test_runner_reports_each_test(ws, runner):
    ws.write("tests/test_mix.py", "import pytest\ndef test_a(): pass\ndef test_b(): assert 0\n@pytest.mark.skip\ndef test_c(): pass\n")
    r = runner.run(ws.root)
    assert r.summary == "2 passed, 1 failed, 1 skipped" and not r.ok


def test_api_keys_are_hidden_from_tests(ws, runner, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "hush")
    monkeypatch.setenv("GITHUB_TOKEN", "hush")
    assert "hush" not in clean_env(ws.root).values()
    ws.write("tests/test_env.py", "import os\ndef test_env(): assert 'hush' not in os.environ.values()\n")
    assert runner.run(ws.root).ok


def test_endless_test_is_stopped_with_its_children(ws):
    ws.write("tests/test_hang.py", "import subprocess, sys\ndef test_h(): subprocess.run([sys.executable, '-c', 'import time; time.sleep(60)'])\n")
    t0 = time.monotonic()
    r = TestRunner(sys.executable, timeout=3).run(ws.root)
    assert r.timed_out and time.monotonic() - t0 < 20


def test_copy_is_imported_even_if_original_is_on_the_path(ws, project, runner, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(project))
    ws.write("calc.py", FIXED)
    ws.write("tests/test_add.py", NEW_TEST)
    assert runner.run(ws.root).ok


def test_settings_of_a_surrounding_project_are_ignored(project, tmp_path, runner):
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '--no-such-option'\n")
    (tmp_path / "conftest.py").write_text("raise RuntimeError('wrong project')\n")
    v = judge(Workspace(project, tmp_path / "runs" / "1" / "project"), runner, calc=FIXED, new=NEW_TEST)
    assert v.status == VERIFIED and v.proof == ["tests.test_add::test_add"]


@pytest.mark.parametrize("name,text", [("pytest.ini", "[pytest]\n"), ("pyproject.toml", "[tool.pytest.ini_options]\n"),
                                       ("tox.ini", "[pytest]\n"), ("setup.cfg", "[tool:pytest]\n")])
def test_the_projects_own_settings_are_used(project, tmp_path, runner, name, text):
    value = "['check_*.py']" if name == "pyproject.toml" else "check_*.py"
    (project / name).write_text(text + f"python_files = {value}\n")
    (project / "tests" / "conftest.py").write_text("import pytest\n@pytest.fixture\ndef two(): return 2\n")
    (project / "tests" / "check_it.py").write_text("def test_c(two): assert two == 2\n")
    assert runner.run(Workspace(project, tmp_path / "w").root).cases == {"tests.check_it::test_c": "passed"}


# ---- judging the fix ----
def judge(ws, runner, **files):
    before = runner.run(ws.root)
    for name, text in files.items():
        ws.write({"calc": "calc.py", "new": "tests/test_add.py"}[name], text)
    return verify(ws, runner, before)


def test_real_fix_is_verified(ws, runner):
    v = judge(ws, runner, calc=FIXED, new=NEW_TEST)
    assert v.status == VERIFIED and v.proof == ["tests.test_add::test_add"]


def test_nothing_changed(ws, runner):
    assert judge(ws, runner).status == NO_CHANGE


def test_fix_without_a_test_is_unproven(ws, runner):
    assert judge(ws, runner, calc=FIXED).status == UNPROVEN


def test_test_that_never_caught_the_bug_is_unproven(ws, runner):
    v = judge(ws, runner, calc=FIXED, new="def test_nothing(): assert True\n")
    assert v.status == UNPROVEN and "also pass" in v.reason


def test_test_that_only_crashes_on_old_code_is_unproven(ws, runner):
    v = judge(ws, runner, calc=FIXED + "\nNEW = 1\n", new="from calc import NEW\ndef test_n(): assert NEW\n")
    assert v.status == UNPROVEN and "load" in v.reason


def test_breaking_or_hiding_an_old_test_fails(ws, runner):
    v = judge(ws, runner, calc=FIXED.replace("x * 2", "x * 3"), new=NEW_TEST)
    assert v.status == FAILED and v.regressions == ["tests.test_calc::test_double"]


def test_failing_new_test_fails(ws, runner):
    assert judge(ws, runner, new=NEW_TEST).status == FAILED


def test_already_failing_test_counts_as_proof(project, tmp_path, runner):
    (project / "tests/test_add.py").write_text(NEW_TEST)
    v = judge(Workspace(project, tmp_path / "w"), runner, calc=FIXED)
    assert v.status == VERIFIED and v.proof == ["tests.test_add::test_add"]


def test_unrelated_failures_are_tolerated(project, tmp_path, runner):
    (project / "tests/test_broken.py").write_text("import missing_package\n")
    assert judge(Workspace(project, tmp_path / "w"), runner, calc=FIXED, new=NEW_TEST).status == VERIFIED


def test_custom_command(project, tmp_path):
    (project / "check.py").write_text("import sys, calc; sys.exit(calc.add(1, 1) != 2)")
    r = TestRunner(sys.executable, [sys.executable, "check.py"], 60)
    w = Workspace(project, tmp_path / "w")
    assert judge(w, r, calc=FIXED).status == VERIFIED


# ---- the loop ----
def test_agent_recovers_from_its_own_mistake(ws, runner):
    m = Script(
        call("edit_file", path="calc.py", old_text="a - b", new_text="a * b"),
        call("write_file", path="tests/test_add.py", content=NEW_TEST),
        call("finish", summary="done?"),
        call("edit_file", path="calc.py", old_text="a * b", new_text="a + b"),
        call("finish", summary="used the wrong operator"),
    )
    o = Agent(m, ws, runner).run("add is wrong")
    assert o.verdict.status == VERIFIED and o.summary == "used the wrong operator"
    assert [s.ok for s in o.steps] == [True, True, False, True, True]
    assert "Not accepted yet" in o.steps[2].result and "test_add" in o.steps[2].result
    assert "+    return a + b" in o.diff


def test_agent_survives_bad_messages(ws, runner):
    broken = call("read_file")
    broken["tool_calls"][0]["function"]["arguments"] = "{not json"
    o = Agent(Script(broken, {"content": "Hmm."}, {"tool_calls": [{}]}), ws, runner).run("x")
    assert o.stopped == "script ended" and o.verdict.status == NO_CHANGE
    assert "valid JSON" in o.steps[0].result


def test_agent_limits(ws, runner, project, tmp_path):
    assert "limit of 4" in Agent(Script(*[call("list_files")] * 9), ws, runner, max_steps=4).run("x").stopped
    m = Script(*[call("finish", summary="")] * 9)
    assert "rejected 3" in Agent(m, Workspace(project, tmp_path / "w2"), runner).run("x").stopped
    m = Script(*[{"content": "hi"}] * 9)
    assert "stopped using tools" in Agent(m, Workspace(project, tmp_path / "w3"), runner).run("x").stopped


def test_repeating_gets_a_nudge_and_old_output_is_dropped(ws, runner):
    a = Agent(Script(*[call("read_file", path="calc.py")] * 12), ws, runner, context_chars=100)
    ws.write("calc.py", BUGGY + "# pad\n" * 100)
    o = a.run("x")
    assert "3 times" in o.steps[2].result
    assert "old output removed" in a.messages[3]["content"] and "old output" not in a.messages[-1]["content"]


# ---- talking to a model over HTTP ----
@pytest.fixture
def server():
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            s = self.server
            s.got.append((self.path, dict(self.headers), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            code, headers, body = s.answers.pop(0)
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        def log_message(self, *a):
            pass

    s = HTTPServer(("127.0.0.1", 0), H)
    s.got, s.answers, s.url = [], [], f"http://127.0.0.1:{s.server_port}/v1"
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


def answer(msg, tokens=7):
    return 200, {}, {"choices": [{"message": msg}], "usage": {"total_tokens": tokens}}


def test_whole_run_over_http_keeps_provider_fields(server, ws, runner):
    first = call("edit_file", path="calc.py", old_text="a - b", new_text="a + b")
    first["tool_calls"][0]["extra_content"] = {"google": {"thought_signature": "sig=="}}
    server.answers = [answer(first), answer(call("write_file", path="tests/test_add.py", content=NEW_TEST)), answer(call("finish", summary="ok"))]
    m = ChatModel(server.url, "some-model", "k3y")
    assert Agent(m, ws, runner).run("add is wrong").verdict.status == VERIFIED
    path, headers, body = server.got[1]
    assert path == "/v1/chat/completions" and headers["Authorization"] == "Bearer k3y" and body["model"] == "some-model"
    assert body["messages"][2]["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig=="}}
    assert body["messages"][3] == {"role": "tool", "tool_call_id": "c1", "content": "Saved calc.py"}
    assert m.tokens == 21


def test_busy_service_is_retried_and_bad_key_is_not(server):
    waits, told = [], []
    server.answers = [(429, {"Retry-After": "3"}, {}), (503, {}, {}), (200, {}, b"<html>"), answer({"content": "hi"})]
    m = ChatModel(server.url, "m", "k3y", sleep=waits.append, notify=told.append)
    assert m.reply([], []) == {"content": "hi"} and waits == [3.0, 4.0, 8.0]
    assert "429" in told[0] and "again in 3s (1 of 5)" in told[0] and len(told) == 3
    server.answers = [(401, {}, {"error": "bad key"})]
    with pytest.raises(ModelError, match="401.*bad key") as e:
        m.reply([], [])
    assert "k3y" not in str(e.value)


def test_busy_model_is_swapped_for_another(server):
    busy, waits, told = (503, {}, {"error": {"message": "high demand"}}), [], []
    m = ChatModel(server.url, "a", "k", sleep=waits.append, notify=told.append, fallbacks=["a", "b", "c"])
    server.answers = [busy, (404, {}, {}), answer({"content": "1"}), answer({"content": "2"}), busy, busy, busy, answer({"content": "3"})]
    assert [m.reply([], [])["content"] for _ in range(3)] == ["1", "2", "3"]
    assert [g[2]["model"] for g in server.got] == ["a", "b", "c", "c", "c", "a", "b", "c"]  # stays with what works
    assert waits == [2.0] and m.used == ["c"] and "Switching to c" in told and "high demand" in told[0]


def test_bad_request_is_not_hidden_by_fallbacks(server):
    server.answers = [(400, {}, {"error": "bad key"})]
    with pytest.raises(ModelError, match="bad key"):
        ChatModel(server.url, "a", "k", fallbacks=["b"]).reply([], [])
    assert len(server.got) == 1


def test_check_command(server, monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", "k3y")
    cmd = ["check", "--base-url", server.url]
    server.answers = [answer(call("finish", summary="ready")), answer({"content": "ready"}), (400, {}, {"error": "API key not valid"})]
    assert [cli.main(cmd) for _ in range(3)] == [0, 1, 2]
    out = capsys.readouterr()
    assert "WORKING" in out.out and "API key not valid" in out.err and "k3y" not in out.out + out.err


def test_key_is_not_sent_unencrypted():
    with pytest.raises(ModelError, match="unencrypted"):
        ChatModel("http://example.com/v1", "m", "k3y")


# ---- GitHub, report, command line ----
def test_issue_links():
    assert github.parse_ref("https://github.com/a/b.c/issues/12#issuecomment-1") == ("a", "b.c", 12)
    assert github.parse_ref("a/b#3") == ("a", "b", 3)
    for bad in ["a/b", "https://evil.com/a/b/issues/1", "--x/b#1", "../..#1", "a/b/pull/3"]:
        with pytest.raises(github.GitHubError):
            github.parse_ref(bad)


def test_report_escapes_everything(ws, runner):
    evil = "<script>alert(1)</script>"
    m = Script({**call("write_file", path="x.txt", content=evil), "content": evil}, call("search", text=evil), call("finish", summary=evil))
    html = render(Agent(m, ws, runner).run(evil), f"{evil}\n{evil}", evil, evil)
    assert "<script" not in html and html.count("&lt;script&gt;") > 5


def test_command_line_from_start_to_finish(project, tmp_path, capsys):
    rec = tmp_path / "rec.jsonl"
    rec.write_text("\n".join(json.dumps(m) for m in [
        call("edit_file", path="calc.py", old_text="a - b", new_text="a + b"),
        call("write_file", path="tests/test_add.py", content=NEW_TEST), call("finish", summary="ok")]))
    code = cli.main(["run", "--repo", str(project), "--issue", "add is wrong", "--replay", str(rec), "--out", str(tmp_path / "runs")])
    assert code == 0 and "FIX VERIFIED" in capsys.readouterr().out
    out = next((tmp_path / "runs").iterdir())
    assert json.loads((out / "result.json").read_text())["status"] == "verified"
    assert "Fix verified" in (out / "report.html").read_text(encoding="utf-8")
    assert (project / "calc.py").read_text() == BUGGY


def test_declining_downloaded_code_runs_nothing(monkeypatch, tmp_path, project):
    monkeypatch.setattr(cli, "fetch_issue", lambda *a: "bug")
    monkeypatch.setattr(cli, "clone", lambda *a: project)
    monkeypatch.setattr(cli, "Workspace", lambda *a: pytest.fail("ran anyway"))
    monkeypatch.setattr("builtins.input", lambda _: "")
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    assert cli.main(["run", "--github", "a/b#1", "--out", str(tmp_path / "r")]) == 1


def test_missing_key_is_explained(monkeypatch, tmp_path, project, capsys):
    monkeypatch.setattr(cli, "load_env", lambda p: None)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert cli.main(["run", "--repo", str(project), "--issue", "x", "--out", str(tmp_path / "r")]) == 2
    assert "GEMINI_API_KEY is not set" in capsys.readouterr().err
    assert not (tmp_path / "r").exists()


def test_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv("IX_B", "real")
    monkeypatch.delenv("IX_A", raising=False)
    f = tmp_path / ".env"
    f.write_text("# note\nIX_A = 'one'\nIX_B=two\nIX_C=\n", encoding="utf-8-sig")
    cli.load_env(f)
    try:
        assert os.environ["IX_A"] == "one" and os.environ["IX_B"] == "real" and "IX_C" not in os.environ
    finally:
        os.environ.pop("IX_A", None)


def test_demo_from_the_default_folder():
    """The results folder sits inside issuefix itself here, as it does for a new user."""
    home = Path(__file__).parent.parent
    with tempfile.TemporaryDirectory(dir=home, prefix="demo-", ignore_cleanup_errors=True) as out:
        assert cli.main(["demo", "--out", out]) == 0
