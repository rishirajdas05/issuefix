"""Talks to the AI model. Every provider here accepts the same "chat completions" format."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse


class ModelError(Exception):
    pass


class Busy(Exception):
    """A problem that may go away: worth another try, or another model."""

    def __init__(self, problem: str, wait: float = 0):
        super().__init__(problem)
        self.wait = wait


# name: (address, environment variable holding the key, default model)
PROVIDERS = {
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY", "gemini-3.8-flash"),
    "anthropic": ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY", "claude-sonnet-5-6"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", None),
    "ollama": ("http://localhost:11434/v1", None, None),
}
# Used when the chosen model is overloaded or out of free quota. All have a free tier.
FALLBACKS = {"gemini": ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]}
RETRY = {408, 409, 429, 500, 502, 503, 504, 529}


class ChatModel:
    def __init__(self, base_url: str, model: str, key: str | None = None, timeout: float = 90, retries: int = 5, sleep=time.sleep,
                 notify=lambda text: None, fallbacks: list[str] | None = None):
        u = urlparse(base_url)
        if key and u.scheme != "https" and u.hostname not in {"localhost", "127.0.0.1"}:
            raise ModelError("Refusing to send an API key over an unencrypted connection.")
        self.url, self.model, self.key = base_url.rstrip("/") + "/chat/completions", model, key
        self.timeout, self.retries, self.sleep, self.notify = timeout, retries, sleep, notify
        self.others = [m for m in fallbacks or [] if m != model]
        self.used: list[str] = []
        self.tokens = 0

    @classmethod
    def from_provider(cls, name: str, model: str | None = None, base_url: str | None = None,
                      fallback: bool = False) -> "ChatModel":
        url, var, default = PROVIDERS[name]
        key = os.environ.get(var) if var else None
        if var and not key:
            raise ModelError(f"{var} is not set. See 'Use your own AI key' in README.md, or try: python -m issuefix demo")
        if not (model or default):
            raise ModelError(f"Choose a model with --model when using {name}.")
        return cls(base_url or url, model or default, key, fallbacks=FALLBACKS.get(name) if fallback else None)

    def reply(self, messages: list[dict], tools: list[dict]) -> dict:
        """Send the conversation, return the model's message exactly as received.

        "Exactly" matters: Gemini attaches a thought_signature to tool calls and rejects the next request without it.
        """
        for attempt in range(self.retries + 1):
            wait = min(60.0, 2.0 ** (attempt + 1))
            for name in [self.model, *self.others]:
                try:
                    msg = self._ask(name, messages, tools)
                except Busy as e:
                    problem, wait = str(e), max(wait, min(60.0, e.wait))
                    if self.others:
                        self.notify(f"{name}: {_short(problem)}")
                    continue
                if name != self.model:
                    self.notify(f"Switching to {name}")
                    self.others = [self.model, *(m for m in self.others if m != name)]
                    self.model = name
                if name not in self.used:
                    self.used.append(name)
                return msg
            if attempt < self.retries:
                what = "Every model is busy." if self.others else _short(problem)
                self.notify(f"{what}\n      Trying again in {wait:.0f}s ({attempt + 1} of {self.retries})")
                self.sleep(wait)
        raise ModelError(problem)

    def _ask(self, name: str, messages: list[dict], tools: list[dict]) -> dict:
        body = json.dumps({"model": name, "messages": messages, "tools": tools}).encode()
        headers = {"Content-Type": "application/json", "User-Agent": "issuefix"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url, body, headers), timeout=self.timeout) as r:
                data = json.loads(r.read())
            self.tokens += (data.get("usage") or {}).get("total_tokens") or 0
            return {k: v for k, v in data["choices"][0]["message"].items() if v is not None or k == "content"}
        except urllib.error.HTTPError as e:
            problem = f"The model service answered {e.code}: {e.read().decode('utf-8', 'replace')[:600]}"
            # a fallback model may have been retired; that shouldn't end the run
            if e.code not in RETRY and not (e.code == 404 and name != self.model):
                raise ModelError(problem) from None
            try:
                raise Busy(problem, float(e.headers.get("Retry-After") or 0)) from None
            except ValueError:
                raise Busy(problem) from None
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as e:
            raise Busy(f"The model service sent an unexpected answer ({type(e).__name__})") from None
        except OSError as e:
            raise Busy(f"Couldn't reach the model service: {getattr(e, 'reason', e)}") from None


def _short(problem: str) -> str:
    """The service's own message if there is one, on a single line."""
    m = re.search(r'"message":\s*"([^"]+)"', problem)
    head = problem.split(":")[0]
    return " ".join((f"{head}: {m[1]}" if m else problem).split())[:200]


class ReplayModel:
    """Plays back a recorded run. The tools, tests and checks still run for real."""

    tokens = 0

    def __init__(self, path: Path):
        self.messages = [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]
        self.model = "recording"

    def reply(self, messages: list[dict], tools: list[dict]) -> dict:
        if not self.messages:
            raise ModelError("The recording ended before the agent finished.")
        return self.messages.pop(0)


class ManualModel:
    """You play the model: each turn is written to a file, and the answer is read from another. Handy for debugging."""

    tokens = 0

    def __init__(self, folder: Path, timeout: float = 3600):
        self.folder, self.turn, self.timeout, self.model = Path(folder), 0, timeout, "manual"
        self.folder.mkdir(parents=True, exist_ok=True)

    def reply(self, messages: list[dict], tools: list[dict]) -> dict:
        self.turn += 1
        (self.folder / f"turn-{self.turn}.json").write_text(json.dumps(messages, indent=1), encoding="utf-8")
        answer, t0 = self.folder / f"reply-{self.turn}.json", time.monotonic()
        while time.monotonic() - t0 < self.timeout:
            try:
                return json.loads(answer.read_text(encoding="utf-8"))
            except (OSError, ValueError):  # not there yet, or still being written
                time.sleep(0.2)
        raise ModelError("No answer arrived in time.")


class Recorder:
    """Wraps any model and saves its messages, so the run can be replayed later."""

    def __init__(self, model, path: Path):
        self.inner, self.path = model, Path(path)

    @property
    def model(self) -> str:
        return self.inner.model

    @property
    def tokens(self) -> int:
        return self.inner.tokens

    def reply(self, messages: list[dict], tools: list[dict]) -> dict:
        m = self.inner.reply(messages, tools)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(m) + "\n")
        return m
