"""Runs a project's tests and records the result of every single test."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH", re.I)
RANK = {"skipped": 0, "passed": 1, "failed": 2, "error": 3}


@dataclass
class TestResult:
    __test__ = False  # not a test class, whatever pytest thinks of the name
    exit_code: int
    output: str
    seconds: float
    timed_out: bool = False
    cases: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.timed_out and self.exit_code == 0

    def names(self, *states: str) -> set[str]:
        return {k for k, v in self.cases.items() if v in states}

    @property
    def summary(self) -> str:
        if self.timed_out:
            return f"timed out after {self.seconds:.0f}s"
        if not self.cases:
            return "no tests found" if self.exit_code == 5 else f"exit code {self.exit_code}"
        n = {s: len(self.names(s)) for s in ("passed", "failed", "error", "skipped")}
        return ", ".join(f"{v} {k}" for k, v in n.items() if v)


class TestRunner:
    __test__ = False

    def __init__(self, python: str, command: list[str] | None = None, timeout: float = 300):
        self.python, self.command, self.timeout = python, command, timeout

    def run(self, folder: Path, targets: list[str] | None = None) -> TestResult:
        folder = Path(folder).resolve()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            xml, log = Path(tmp, "junit.xml"), Path(tmp, "log.txt")
            if self.command and not targets:
                cmd = self.command
            else:
                cmd = [self.python, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider",
                       "--continue-on-collection-errors", f"--junitxml={xml}",
                       f"--rootdir={folder}", f"--confcutdir={folder}"]
                if not has_pytest_config(folder):
                    # otherwise pytest walks up and uses the settings of whatever project the copy sits inside
                    empty = Path(tmp, "pytest.ini")
                    empty.write_text("[pytest]\n", encoding="utf-8")
                    cmd += ["-c", str(empty)]
                cmd += targets or []
            t0 = time.monotonic()
            code, timed_out = self._exec(cmd, folder, log)
            seconds = time.monotonic() - t0
            output = log.read_bytes().decode("utf-8", "replace").replace("\r\n", "\n").replace(str(folder), ".")
            return TestResult(code, output, seconds, timed_out, parse_junit(xml))

    def _exec(self, cmd: list[str], folder: Path, log: Path) -> tuple[int, bool]:
        # Output goes to a file: with a pipe, a leftover grandchild could keep us waiting after a timeout.
        extra = {} if os.name == "nt" else {"start_new_session": True}
        with log.open("wb") as out:
            try:
                p = subprocess.Popen(cmd, cwd=folder, env=clean_env(folder), stdin=subprocess.DEVNULL,
                                     stdout=out, stderr=subprocess.STDOUT, **extra)
            except OSError as e:
                raise RuntimeError(f"Couldn't start the tests ({cmd[0]}): {e}") from e
            try:
                return p.wait(self.timeout), False
            except subprocess.TimeoutExpired:
                kill_tree(p)
                return -1, True
            except BaseException:
                kill_tree(p)
                raise


def has_pytest_config(folder: Path) -> bool:
    if any((folder / n).is_file() for n in ("pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml")):
        return True
    for name, section in (("pyproject.toml", "[tool.pytest"), ("tox.ini", "[pytest]"), ("setup.cfg", "[tool:pytest]")):
        p = folder / name
        if p.is_file() and section in p.read_text(encoding="utf-8", errors="replace"):
            return True
    return False


def kill_tree(p: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
    else:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    p.wait()


def clean_env(folder: Path) -> dict[str, str]:
    """The environment for tests: no API keys, and imports come from the copy even if the original is pip-installed."""
    env = {k: v for k, v in os.environ.items() if not SECRET.search(k)}
    paths = [str(folder / "src")] if (folder / "src").is_dir() else []
    env["PYTHONPATH"] = os.pathsep.join([*paths, str(folder)])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTEST_ADDOPTS", None)
    return env


def parse_junit(path: Path) -> dict[str, str]:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return {}
    cases: dict[str, str] = {}
    for c in root.iter("testcase"):
        name = "::".join(x for x in (c.get("classname"), c.get("name")) if x)
        kinds = {child.tag for child in c}
        state = "error" if "error" in kinds else "failed" if "failure" in kinds else "skipped" if "skipped" in kinds else "passed"
        if name not in cases or RANK[state] > RANK[cases[name]]:
            cases[name] = state
    return cases
