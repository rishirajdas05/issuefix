"""A private copy of the project. The agent only ever edits this copy, never your files."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

SKIP_DIRS = {
    ".git", ".hg", ".venv", "venv", "node_modules", "__pycache__", ".tox", ".nox",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".idea", ".vscode",
}
# Config that decides which tests run, or code that runs before them. Changing it could fake a pass.
TEST_CONFIG = {"conftest.py", "pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml",
               "sitecustomize.py", "usercustomize.py"}


class WorkspaceError(Exception):
    """A problem the model can fix by calling the tool differently."""


def is_secret(name: str) -> bool:
    name = name.lower()
    return (name.startswith(".env") and name not in {".env.example", ".env.sample"}) or name.endswith((".pem", ".key"))


def is_test_file(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    return (
        any(p in {"tests", "test"} for p in parts[:-1])
        or (name.startswith("test_") and name.endswith(".py"))
        or name.endswith("_test.py")
    )


def copy_project(src: Path, dst: Path) -> None:
    def ignore(folder: str, names: list[str]) -> set[str]:
        out = set()
        for n in names:
            p = Path(folder, n)
            # links could point outside the copy; secrets must never reach the model
            if p.is_symlink() or is_secret(n) or (n in SKIP_DIRS and p.is_dir()) or (p / "pyvenv.cfg").is_file():
                out.add(n)
        return out

    shutil.copytree(src, dst, ignore=ignore)


class Workspace:
    def __init__(self, source: Path, root: Path, allow_test_edits: bool = False):
        self.source = Path(source).resolve()
        self.root = Path(root).resolve()
        if not self.source.is_dir():
            raise WorkspaceError(f"Project folder not found: {self.source}")
        if self.root.is_relative_to(self.source):
            raise WorkspaceError("The output folder can't be inside the project. Choose another with --out.")
        self.allow_test_edits = allow_test_edits
        self.touched: set[str] = set()
        copy_project(self.source, self.root)
        self.original = {self.rel(p) for p in self.files()}
        self._git("init", "-q")
        self._git("add", "-A", "-f")
        self._git("commit", "-q", "--allow-empty", "--no-verify", "-m", "baseline")

    # ---- paths ----
    def rel(self, p: Path) -> str:
        return p.relative_to(self.root).as_posix()

    def path(self, rel: str) -> Path:
        """Turn a path from the model into a real one, refusing anything outside the copy."""
        if not isinstance(rel, str) or "\0" in rel:
            raise WorkspaceError("path must be text")
        p = (self.root / rel.replace("\\", "/")).resolve()
        if not p.is_relative_to(self.root):
            raise WorkspaceError(f"'{rel}' is outside the project")
        parts = p.relative_to(self.root).parts
        if any(x.lower() == ".git" for x in parts):
            raise WorkspaceError("The .git folder is off limits")
        if parts and is_secret(parts[-1]):
            raise WorkspaceError("Files that may hold secrets are off limits")
        return p

    def files(self) -> list[Path]:
        out = []
        for folder, dirs, names in os.walk(self.root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            out += [Path(folder, n) for n in sorted(names)]
        return out

    # ---- files ----
    def read(self, rel: str) -> str:
        p = self.path(rel)
        if not p.is_file():
            raise WorkspaceError(f"No such file: {rel}")
        try:
            with p.open(encoding="utf-8", newline="") as f:
                return f.read()
        except UnicodeDecodeError:
            raise WorkspaceError(f"{rel} is not a text file") from None

    def write(self, rel: str, text: str) -> str:
        p = self.path(rel)
        r = self.rel(p)
        if r == "." or p.is_dir():
            raise WorkspaceError(f"'{rel}' is a folder, not a file")
        if not self.allow_test_edits:
            if p.name.lower() in TEST_CONFIG:
                raise WorkspaceError(f"{r} controls how tests run, so it can't be changed")
            if r in self.original and is_test_file(r):
                raise WorkspaceError(f"{r} is an existing test and can't be changed. Put new tests in a new file.")
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8", newline="") as f:
            f.write(text)
        self.touched.add(r)
        return r

    # ---- results ----
    def new_tests(self) -> list[str]:
        return sorted(r for r in self.touched if r not in self.original and is_test_file(r) and r.endswith(".py"))

    def diff(self) -> str:
        if not self.touched:
            return ""
        names = sorted(self.touched)
        self._git("add", "-N", "-f", "--", *names)
        return self._git("diff", "--no-ext-diff", "--no-color", "--src-prefix=a/", "--dst-prefix=b/", "HEAD", "--", *names)

    def _git(self, *args: str) -> str:
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            env.pop(k, None)
        cmd = ["git", "-c", "user.name=issuefix", "-c", "user.email=issuefix@localhost",
               "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "commit.gpgsign=false", *args]
        r = subprocess.run(cmd, cwd=self.root, env=env, capture_output=True)
        if r.returncode:
            raise RuntimeError(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip()}")
        return r.stdout.decode("utf-8", "replace")
