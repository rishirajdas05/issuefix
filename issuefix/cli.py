"""The command line: python -m issuefix run | demo | check"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__
from .agent import Agent, Step
from .github import GitHubError, clone, fetch_issue, parse_ref
from .llm import PROVIDERS, ChatModel, ManualModel, ModelError, Recorder, ReplayModel
from .report import LABEL, describe, render
from .runner import TestRunner
from .tools import SCHEMAS
from .workspace import Workspace, WorkspaceError

HERE = Path(__file__).resolve().parent.parent


def load_env(path: Path) -> None:
    """Read KEY=value lines from .env. Real environment variables win."""
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            k, eq, v = line.strip().partition("=")
            if eq and not k.startswith("#") and v.strip():
                os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="issuefix", description="Fixes an issue in a Python project and proves it with tests.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="fix an issue")
    where = r.add_mutually_exclusive_group(required=True)
    where.add_argument("--repo", type=Path, help="folder of the project to fix")
    where.add_argument("--github", metavar="LINK", help="GitHub issue link, or owner/repo#12")
    what = r.add_mutually_exclusive_group()
    what.add_argument("--issue", help="describe the bug")
    what.add_argument("--issue-file", type=Path, help="text file describing the bug")
    r.add_argument("--provider", choices=[*PROVIDERS, "manual"], default="gemini")
    r.add_argument("--model", help="model name (each provider has a default where possible)")
    r.add_argument("--only-model", action="store_true", help="never switch to another model when this one is busy")
    r.add_argument("--base-url", help="address of another OpenAI-compatible service")
    r.add_argument("--replay", type=Path, help="play back a recording.jsonl instead of asking a model")
    r.add_argument("--python", default=sys.executable, help="Python that has the project's packages installed")
    r.add_argument("--test-cmd", help="use this command instead of pytest")
    r.add_argument("--timeout", type=float, default=300, help="seconds allowed per test run")
    r.add_argument("--max-steps", type=int, default=40, help="most times to ask the model")
    r.add_argument("--allow-test-edits", action="store_true", help="let the agent change existing tests")
    r.add_argument("--yes", action="store_true", help="don't ask before running downloaded code")
    sub.add_parser("demo", help="replay a recorded fix on a small example; needs no key")
    c = sub.add_parser("check", help="send one tiny message to see if your key and model work")
    c.add_argument("--provider", choices=[*PROVIDERS], default="gemini")
    c.add_argument("--model")
    c.add_argument("--base-url")
    for s in (r, sub.choices["demo"]):
        s.add_argument("--out", type=Path, default=Path("runs"), help="where results go")
    return p


def show(s: Step) -> None:
    if s.thought:
        print(f"\n{s.thought.strip()}")
    print(f"  [{s.number}] {s.tool} {describe(s.tool, s.args)}{'' if s.ok else '  (rejected)'}")
    if s.tool in {"run_tests", "finish"} or not s.ok:
        print(f"      {s.result.splitlines()[0]}")


def new_folder(base: Path) -> Path:
    stamp, n = datetime.now().strftime("%Y%m%d-%H%M%S"), 0
    while True:
        out = base.resolve() / (stamp + (f"-{n}" if n else ""))
        try:
            out.mkdir(parents=True)
            return out
        except FileExistsError:
            n += 1


def notify(text: str) -> None:
    print(f"  ... {text}", flush=True)


def check(a: argparse.Namespace) -> int:
    m = ChatModel.from_provider(a.provider, a.model, a.base_url)
    m.retries, m.timeout = 0, 60
    print(f"Asking {m.model}...", flush=True)
    t0 = time.monotonic()
    msg = m.reply([{"role": "user", "content": "Call the finish tool with the summary 'ready'."}], [SCHEMAS[-1]])
    print(f"Answered in {time.monotonic() - t0:.1f}s.")
    if not msg.get("tool_calls"):
        print("But it didn't use the tool it was given, so it may not work well here. Try another --model.")
        return 1
    print("WORKING: your key and this model are ready.")
    return 0


def run(a: argparse.Namespace) -> int:
    if not shutil.which("git"):
        raise RuntimeError("Git is not installed, or not on PATH.")
    ref = parse_ref(a.github) if a.github else None
    if a.issue_file:
        issue = a.issue_file.read_text(encoding="utf-8-sig")
    elif a.issue:
        issue = a.issue
    elif ref:
        issue = fetch_issue(*ref)
    else:
        raise RuntimeError("Describe the bug with --issue or --issue-file.")
    if not issue.strip():
        raise RuntimeError("The issue is empty.")
    model = None
    if a.replay:
        model = ReplayModel(a.replay)
    elif a.provider != "manual":
        model = ChatModel.from_provider(a.provider, a.model, a.base_url, fallback=not a.only_model)
        model.notify = notify
    out = new_folder(a.out)
    model = model or ManualModel(out / "manual")
    if ref:
        source = clone(ref[0], ref[1], out / "download")
        if not a.yes:
            print(f"\nThis will run {ref[0]}/{ref[1]}'s tests, which means running its code on this computer.")
            if input("Only continue if you trust it. Continue? [y/N] ").strip().lower() not in {"y", "yes"}:
                print("Stopped. Nothing was run.")
                return 1
    else:
        source = a.repo
    command = shlex.split(a.test_cmd, posix=os.name != "nt") if a.test_cmd else None
    runner = TestRunner(a.python, command, a.timeout)
    ws = Workspace(source, out / "project", a.allow_test_edits)
    print(f"Issue: {issue.strip().splitlines()[0]}\nModel: {model.model}\nWorking on a copy; your files won't change.", flush=True)
    agent = Agent(Recorder(model, out / "recording.jsonl"), ws, runner, a.max_steps, on_step=show)
    o = agent.run(issue)
    v = o.verdict
    name = f"{ref[0]}/{ref[1]}" if ref else ws.source.name
    used = ", ".join(getattr(model, "used", [])) or model.model
    (out / "report.html").write_text(render(o, issue, name, used), encoding="utf-8")
    with (out / "fix.patch").open("w", encoding="utf-8", newline="") as f:
        f.write(o.diff)
    (out / "result.json").write_text(json.dumps({
        "status": v.status, "reason": v.reason, "summary": o.summary, "stopped": o.stopped, "model": used,
        "steps": len(o.steps), "tokens": model.tokens, "tests_before": o.before.summary,
        "tests_after": v.after.summary if v.after else None, "proof": v.proof, "regressions": v.regressions,
    }, indent=2), encoding="utf-8")
    print(f"\n{LABEL[v.status].upper()}: {v.reason}")
    if o.stopped:
        print(o.stopped)
    print(f"Tests before: {o.before.summary}\nTests after:  {v.after.summary if v.after else 'not run'}")
    print(f"\nReport: {out / 'report.html'}")
    if o.diff:
        print(f"Patch:  {out / 'fix.patch'}")
    return 0 if v.status == "verified" else 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles may not be UTF-8
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    a = parser().parse_args(argv)
    load_env(HERE / ".env")
    if a.cmd == "demo":
        ex = HERE / "examples"
        a = parser().parse_args(["run", "--repo", str(ex / "bill_splitter"), "--issue-file", str(ex / "bill_splitter_issue.md"),
                                 "--replay", str(ex / "bill_splitter_recording.jsonl"), "--out", str(a.out)])
    try:
        return check(a) if a.cmd == "check" else run(a)
    except (WorkspaceError, ModelError, GitHubError, RuntimeError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
