"""The only things the model can do. There is deliberately no "run any command" tool."""

from __future__ import annotations

import ast
import json

from .runner import TestRunner
from .workspace import Workspace, WorkspaceError

MAX_OUTPUT = 12_000


def _tool(name: str, description: str, required: list[str], **props: dict) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": props, "required": required}}}


def _s(d: str) -> dict:
    return {"type": "string", "description": d}


def _i(d: str) -> dict:
    return {"type": "integer", "description": d}


SCHEMAS = [
    _tool("list_files", "List the project's files.", [], folder=_s("Only list files under this folder")),
    _tool("search", "Find text in the project's files (not case-sensitive, not a regex).", ["text"], text=_s("Text to find")),
    _tool("read_file", "Read a file with line numbers. Long files need start and end.", ["path"],
          path=_s("File path"), start=_i("First line, from 1"), end=_i("Last line, included")),
    _tool("edit_file", "Replace one exact piece of text in a file. old_text must appear exactly once; leave out the line numbers.",
          ["path", "old_text", "new_text"], path=_s("File path"), old_text=_s("Exact text to replace"), new_text=_s("Replacement")),
    _tool("write_file", "Create a new file, or replace a whole file. Prefer edit_file for changes.", ["path", "content"],
          path=_s("File path"), content=_s("The complete file")),
    _tool("run_tests", "Run the project's tests.", [],
          target=_s("Optional test file or file::test_name. Leave out to run everything")),
    _tool("finish", "Say the fix is done. The fix is then checked independently; if the check fails you are told why and can continue.",
          ["summary"], summary=_s("What caused the bug and how you fixed it")),
]


def clip(text: str, limit: int = MAX_OUTPUT) -> str:
    """Shorten long output, keeping the end, where test errors are summed up."""
    if len(text) <= limit:
        return text
    head = limit // 3
    return f"{text[:head]}\n... [{len(text) - limit} characters left out] ...\n{text[-(limit - head):]}"


class Toolbox:
    def __init__(self, ws: Workspace, runner: TestRunner):
        self.ws, self.runner = ws, runner
        self.handlers = {"list_files": self.list_files, "search": self.search, "read_file": self.read_file,
                         "edit_file": self.edit_file, "write_file": self.write_file, "run_tests": self.run_tests}

    def call(self, name: str, args: dict) -> tuple[bool, str]:
        """Run a tool. Mistakes come back as text, so the model can correct itself."""
        fn = self.handlers.get(name)
        if not fn:
            return False, f"Unknown tool '{name}'. Available: {', '.join([*self.handlers, 'finish'])}"
        try:
            return True, clip(fn(**args))
        except WorkspaceError as e:
            return False, f"Error: {e}"
        except TypeError as e:
            return False, f"Error: wrong arguments for {name}: {e}"
        except OSError as e:
            return False, f"Error: {e.strerror or e}"

    def list_files(self, folder: str = "") -> str:
        top = self.ws.path(folder or ".")
        names = [self.ws.rel(p) for p in self.ws.files() if p.is_relative_to(top)]
        extra = f"\n... and {len(names) - 400} more. Use folder to narrow this down." if len(names) > 400 else ""
        return "\n".join(names[:400]) + extra or "No files there."

    def search(self, text: str) -> str:
        if not text.strip():
            raise WorkspaceError("text is empty")
        hits, needle = [], text.lower()
        for p in self.ws.files():
            if p.stat().st_size > 1_000_000:
                continue
            try:
                lines = p.read_text(encoding="utf-8").splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            for n, line in enumerate(lines, 1):
                if needle in line.lower():
                    hits.append(f"{self.ws.rel(p)}:{n}: {line.strip()[:200]}")
                    if len(hits) == 80:
                        return "\n".join(hits) + "\n... stopped at 80 matches"
        return "\n".join(hits) or "No matches."

    def read_file(self, path: str, start: int = 1, end: int | None = None) -> str:
        lines = self.ws.read(path).splitlines()
        start = max(1, int(start))
        last = min(len(lines), int(end) if end else start + 299)
        if not lines:
            return "(empty file)"
        if start > len(lines):
            raise WorkspaceError(f"{path} has only {len(lines)} lines")
        more = f"\n... file has {len(lines)} lines" if last < len(lines) else ""
        return "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, last + 1)) + more

    def edit_file(self, path: str, old_text: str, new_text: str) -> str:
        text = self.ws.read(path)
        if not old_text:
            raise WorkspaceError("old_text is empty")
        if "\r\n" in text:  # the model writes \n; keep the file's Windows line endings
            old_text = old_text.replace("\r\n", "\n").replace("\n", "\r\n")
            new_text = new_text.replace("\r\n", "\n").replace("\n", "\r\n")
        n = text.count(old_text)
        if n == 0:
            raise WorkspaceError("old_text was not found. Read the file again and copy the text exactly.")
        if n > 1:
            raise WorkspaceError(f"old_text appears {n} times. Include more surrounding lines so it is unique.")
        return self._save(path, text.replace(old_text, new_text))

    def write_file(self, path: str, content: str) -> str:
        return self._save(path, content)

    def _save(self, path: str, text: str) -> str:
        rel = self.ws.write(path, text)
        if rel.endswith(".py"):
            try:
                ast.parse(text)
            except (SyntaxError, ValueError) as e:
                return f"Saved {rel}, but it has a syntax error: {e}. Fix this next."
        return f"Saved {rel}"

    def run_tests(self, target: str = "") -> str:
        targets = None
        if target:
            file, sep, test = target.partition("::")
            p = self.ws.path(file)
            if not p.exists():
                raise WorkspaceError(f"No such test file: {file}")
            targets = [self.ws.rel(p) + sep + test]
        r = self.runner.run(self.ws.root, targets)
        return f"Result: {r.summary} ({r.seconds:.1f}s)\n\n{clip(r.output, MAX_OUTPUT - 200)}"


def parse_args(raw: object) -> dict:
    """Models sometimes send broken JSON. Raise a message they can act on."""
    if isinstance(raw, dict):
        return raw
    try:
        args = json.loads(raw or "{}")
    except (TypeError, ValueError) as e:
        raise WorkspaceError(f"the arguments were not valid JSON ({e})") from None
    if not isinstance(args, dict):
        raise WorkspaceError("the arguments must be a JSON object")
    return args
