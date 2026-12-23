# issuefix

An AI agent that fixes issues in Python projects and proves the fix with tests.

Give it a project and a bug report. It reads the code, writes a test that shows the bug, fixes the cause and runs all the tests. You get a patch and a report. Your own files are never changed.

![Report from a real run: the humanize bug, test results before and after, and the one-line fix](docs/report.png)

## Results so far

Two bugs, both fixed by live Gemini models on the free tier:

| Bug | Tests before | Tests after | Steps |
|---|---|---|---|
| [humanize](https://github.com/python-humanize/humanize), an open-source library: `ordinal(-1)` gave `-1th` instead of `-1st` | 747 passed | 748 passed | 12 |
| [Bill splitter](examples/bill_splitter), a small demo app: crashed when ₹100 was split three ways | 7 passed | 8 passed | 27 |

`gemini-3.5-flash-lite` wrote both fixes, after larger models were overloaded and issuefix switched over partway through. I also checked each fix with stricter tests the agent never saw, such as every ordinal from -2999 to 2999, and both passed. The [full humanize report](examples/humanize_report.html) shows every step; download it to view it. The 15 errors it lists were there before the fix: that run didn't have the `pytest-benchmark` package installed.

Two bugs are too few for a success rate. A benchmark on more bugs is next.

**Known weak spots:** the agent can leave harmless extra edits behind (it did in the bill splitter), and it accepts a fix with just one good test.

## Try it without an AI key

You need Python 3.10 or newer and Git. Open a terminal in this folder:

```
python -m pip install -r requirements.txt
python -m issuefix demo
```

The demo replays a recorded run on a small bill-splitting app that crashes on a ₹100 bill split three ways. The AI's messages are recorded; the edits, tests and checks run for real. Open the `report.html` it prints at the end.

## Use your own AI key

1. Create a Gemini key at https://aistudio.google.com/apikey. The free tier has rate limits, and Google may use what you send on it to improve its products, so don't use it on private code.
2. Copy `.env.example` to `.env` and paste the key after `GEMINI_API_KEY=`. Keep `.env` to yourself; Git ignores it.
3. Check that the key works, then try the same bug with a live model:

```
python -m issuefix check
python -m issuefix run --repo examples/bill_splitter --issue-file examples/bill_splitter_issue.md
```

If a Gemini model is busy, issuefix switches to another free one and tells you. Add `--only-model` to stop that.

Your own project, or a GitHub issue:

```
python -m issuefix run --repo D:\my_project --issue "total() is wrong for empty carts"
python -m issuefix run --github https://github.com/owner/repo/issues/12
```

If the project needs packages, install them in its own virtual environment and add `--python path\to\that\python.exe`.

Other models: `--provider anthropic`, `openai` or `ollama` (runs on your computer), with `--model NAME`. See `python -m issuefix run --help`.

To apply a fix, run this inside your project: `git apply path\to\fix.patch`

## Safety

**Running a project's tests runs its code on your computer, with your permissions.** issuefix is not a sandbox. Only use it on projects you trust, or run it in a virtual machine. Projects downloaded with `--github` ask you first.

What it does do:

- The model has seven fixed tools and can't run commands of its own, but tests it writes do run.
- It works on a copy. It can't use its file tools outside that copy, and `.env` files are left out.
- API keys in environment variables are hidden from the tests.
- It never pushes, comments or opens pull requests.

## How it decides a fix is real

The model saying "done" counts for nothing. A fix is **verified** only if:

1. every test that passed before still passes,
2. no new test fails, and
3. some test fails on the original code and passes on the fixed code.

The agent can't edit existing tests or test settings. If the check fails, it is told why and can try again, up to three times. Verified means tested, not perfect: read the patch before you use it.

## The code

| File | Job |
|---|---|
| `agent.py` | The loop: ask the model, run a tool, show it the result |
| `tools.py` | The tools the model can use |
| `workspace.py` | The private copy, path checks and the patch |
| `runner.py` | Runs tests and reads each result |
| `verify.py` | Decides whether the fix is real |
| `llm.py` | Talks to the AI service, with retries, recording and replay |
| `github.py`, `report.py`, `cli.py` | Issue download, HTML report, command line |

Run the tests with `python -m pytest`.

Built with help from AI tools.
