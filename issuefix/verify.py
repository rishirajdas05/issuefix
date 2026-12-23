"""Decides whether a fix is real. The model's own opinion is never used here."""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .runner import TestResult, TestRunner
from .workspace import Workspace, copy_project

VERIFIED, UNPROVEN, FAILED, NO_CHANGE = "verified", "unproven", "failed", "no_change"


@dataclass
class Verdict:
    status: str
    reason: str
    after: TestResult | None = None
    regressions: list[str] = field(default_factory=list)
    proof: list[str] = field(default_factory=list)


def _list(names: list[str], n: int = 10) -> str:
    return "\n".join(f"- {x}" for x in names[:n]) + (f"\n- and {len(names) - n} more" if len(names) > n else "")


def verify(ws: Workspace, runner: TestRunner, before: TestResult) -> Verdict:
    if not ws.diff():
        return Verdict(NO_CHANGE, "No files were changed.")
    after = runner.run(ws.root)
    if after.timed_out:
        return Verdict(FAILED, f"The tests did not finish within {runner.timeout:.0f}s.", after)

    # Custom test command: there are no per-test results, only an exit code.
    if not after.cases:
        if not after.ok:
            return Verdict(FAILED, f"The test command failed ({after.summary}).", after)
        if not before.ok and before.exit_code != 5:
            return Verdict(VERIFIED, "The test command failed before the change and passes now.", after)
        return _prove_with_new_tests(ws, runner, after)

    # A test that used to pass must still pass. One that vanished counts as broken.
    broken = sorted(x for x in before.names("passed") if after.cases.get(x) != "passed")
    if broken:
        return Verdict(FAILED, f"The change broke tests that passed before:\n{_list(broken)}", after, regressions=broken)
    new_bad = sorted(x for x in after.names("failed", "error") if x not in before.names("failed", "error"))
    if new_bad:
        return Verdict(FAILED, f"New tests are failing:\n{_list(new_bad)}", after)

    fixed = sorted(x for x in before.names("failed", "error") if after.cases.get(x) == "passed")
    if fixed:
        return Verdict(VERIFIED, "Tests that failed before the change now pass, and nothing broke.", after, proof=fixed)
    return _prove_with_new_tests(ws, runner, after)


def _prove_with_new_tests(ws: Workspace, runner: TestRunner, after: TestResult) -> Verdict:
    """Run the new tests against the ORIGINAL code. A test that passes there never caught the bug."""
    tests = ws.new_tests()
    if not tests:
        return Verdict(UNPROVEN, "Nothing broke, but no test shows the bug was fixed. Add a test, in a new file, "
                                 "that fails on the original code and passes now.", after)
    now = runner.run(ws.root, tests)
    if not now.ok:
        return Verdict(FAILED, f"The new tests don't pass ({now.summary}).", after)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        old = Path(tmp, "original")
        copy_project(ws.source, old)
        for t in tests:
            (old / t).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ws.root / t, old / t)
        then = runner.run(old, tests)
    # Only a clean failure of the same test counts, not a crash while loading the file.
    proof = sorted(x for x in then.names("failed") if now.cases.get(x) == "passed")
    if proof:
        return Verdict(VERIFIED, "The new tests fail on the original code and pass now, and nothing broke.", after, proof=proof)
    if not then.names("passed", "failed", "error"):
        return Verdict(UNPROVEN, f"The new tests didn't run on the original code ({then.summary}).", after)
    if then.names("error"):
        return Verdict(UNPROVEN, "The new tests can't even load on the original code, so they don't show the bug. "
                                 "Import only names that existed before.", after)
    return Verdict(UNPROVEN, "The new tests also pass on the original code, so they don't show the bug.", after)
