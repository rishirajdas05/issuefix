"""Writes one HTML page showing what the agent did and why the fix can be trusted."""

from __future__ import annotations

from html import escape

from .agent import Outcome
from .runner import TestResult

LABEL = {"verified": "Fix verified", "unproven": "Fix not proven", "failed": "Fix failed", "no_change": "No change made"}

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1b2130;--dim:#5b6475;--line:#dfe3ea;--good:#0f7a4a;--bad:#b3261e;--warn:#8a5a00;
--add:#e3f5ea;--del:#fde9e7;--code:#f1f3f7}
@media(prefers-color-scheme:dark){:root{--bg:#12151c;--card:#1a1f29;--ink:#e7eaf0;--dim:#a0a9b8;--line:#2d3442;--good:#5fd39a;
--bad:#ff8f85;--warn:#f0bd5c;--add:#143325;--del:#3d1f1e;--code:#12151c}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 system-ui,sans-serif}
main{max-width:920px;margin:0 auto;padding:40px 20px 80px}h1{font-size:32px;line-height:1.2;margin:0 0 8px}
h2{font-size:20px;margin:40px 0 12px}p{margin:0 0 12px}.dim{color:var(--dim)}
.verified{color:var(--good)}.failed{color:var(--bad)}.unproven,.no_change{color:var(--warn)}
.nums{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:1px;background:var(--line);
border:1px solid var(--line);border-radius:8px;overflow:hidden;margin:24px 0}.nums div{background:var(--card);padding:14px 16px}
.nums small{display:block;color:var(--dim)}.nums b{font-weight:600}
pre{background:var(--code);border:1px solid var(--line);border-radius:8px;padding:12px 14px;overflow:auto;margin:0;
font:13px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere;max-height:480px}
.diff{padding:8px 0;max-height:none}.diff span{display:block;padding:0 14px;min-height:1.5em}.diff .a{background:var(--add)}
.diff .d{background:var(--del)}.diff .h{color:var(--dim)}
ol{list-style:none;margin:0;padding:0}li{border-top:1px solid var(--line);padding:14px 0}
li p{white-space:pre-wrap;margin-bottom:8px}summary{cursor:pointer;overflow-wrap:anywhere}summary code{font-weight:600}
details pre{margin-top:10px}code{font:14px ui-monospace,Consolas,monospace;overflow-wrap:anywhere}
"""


def describe(tool: str, args: dict) -> str:
    """One line naming what a step acted on."""
    if tool == "read_file" and args.get("start"):
        return f"{args.get('path', '')} lines {args['start']}-{args.get('end') or 'end'}"
    if tool == "run_tests":
        return str(args.get("target") or "all tests")
    return str(args.get("path") or args.get("text") or args.get("folder") or "")


def _diff(text: str) -> str:
    out = []
    for line in text.splitlines():
        c = "h" if line.startswith(("diff ", "index ", "--- ", "+++ ", "@@", "new file")) else "a" if line[:1] == "+" else "d" if line[:1] == "-" else ""
        out.append(f'<span class="{c}">{escape(line)}</span>')
    return "".join(out)


def _detail(tool: str, args: dict, result: str) -> str:
    if tool == "edit_file":
        change = "".join(f'<span class="d">- {escape(x)}</span>' for x in str(args.get("old_text", "")).splitlines())
        change += "".join(f'<span class="a">+ {escape(x)}</span>' for x in str(args.get("new_text", "")).splitlines())
        return f'<pre class="diff">{change}</pre><pre>{escape(result)}</pre>'
    if tool == "write_file":
        return f"<pre>{escape(str(args.get('content', '')))}</pre><pre>{escape(result)}</pre>"
    return f"<pre>{escape(result)}</pre>"


def _num(label: str, r: TestResult | None) -> str:
    return f"<div><small>{label}</small><b>{escape(r.summary if r else 'not run')}</b></div>"


def render(o: Outcome, issue: str, project: str, model: str) -> str:
    v = o.verdict
    title, _, body = issue.strip().partition("\n")
    steps = "".join(
        f"<li>{f'<p>{escape(s.thought)}</p>' if s.thought else ''}<details><summary>"
        f"<code class='{'' if s.ok else 'failed'}'>{escape(s.tool)}</code> {escape(describe(s.tool, s.args))}"
        f"{'' if s.ok else ' <span class=failed>(rejected)</span>'}</summary>{_detail(s.tool, s.args, s.result)}</details></li>"
        for s in o.steps)
    proof = "".join(f"<li><code>{escape(x)}</code></li>" for x in v.proof[:30])
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(LABEL[v.status])}: {escape(title)}</title><style>{CSS}</style></head><body><main>
<p class="{v.status}"><b>{LABEL[v.status]}</b></p><h1>{escape(title)}</h1>
<p class="dim">{escape(project)}, model: {escape(model)}</p>
<p style="white-space:pre-wrap">{escape(v.reason)}{escape(chr(10) + o.stopped) if o.stopped else ''}</p>
<div class="nums">{_num('Tests before', o.before)}{_num('Tests after', v.after)}
<div><small>Tests proving the fix</small><b>{len(v.proof)}</b></div><div><small>Steps taken</small><b>{len(o.steps)}</b></div></div>
{f'<h2>The issue</h2><pre>{escape(body.strip(chr(10)).rstrip())}</pre>' if body.strip() else ''}
{f'<h2>What was wrong</h2><p style="white-space:pre-wrap">{escape(o.summary)}</p>' if o.summary else ''}
{f'<h2>The change</h2><pre class="diff">{_diff(o.diff)}</pre>' if o.diff else ''}
{f'<h2>Failed before, pass now</h2><ol>{proof}</ol>' if proof else ''}
<h2>What the agent did</h2><ol>{steps}</ol></main></body></html>
"""
