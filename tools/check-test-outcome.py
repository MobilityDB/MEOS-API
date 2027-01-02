#!/usr/bin/env python3
# check-test-outcome.py — read a build log's own test summary and refuse the two
# ways a suite stops covering the code while the job still reports success.
#
# This is the single, runnable definition of both rules: the check-test-outcome
# GitHub action calls it, and a developer runs it over a local build log, so the
# CI answer and the by-hand answer cannot differ.
#
#   SKIPPED  A skipped test asserts nothing and is indistinguishable from a
#            passing one in the job's conclusion. Every construct that reaches
#            it is reported in the summary: a JUnit @Disabled, an unmet
#            @EnabledIf*, a failed assumeTrue, a Python skipUnless/skipTest.
#            MEASURED: MobilityFlink's binding module under
#            `-Dmeos.enabled=false` reports `Tests run: 7 ... Skipped: 7` and
#            `BUILD SUCCESS` — the whole MEOS surface disabled by one flag, with
#            a green build over it.
#
#   SHRANK   A test the build never collects is reported NOWHERE, so the skip
#            rule above is blind to it: a surefire <excludes>, a `-Dtest=`
#            filter, a class renamed out of the `*Test` convention, or a file
#            simply deleted. What moves is the TOTAL, so the total carries a
#            floor that may rise and may not fall. Once skipping is refused,
#            deleting a test is the remaining way to stop running it, and this
#            is what stands in that path.
#
# Each summary dialect is read, and every module's line is summed rather than
# the last one taken — a multi-module build prints one summary per module, and
# reading only the last understates the total (measured: MobilityKafka prints 7
# and 4, so its total is 11 rather than the 4 a tail would report).
#
# The Catch2 dialect reads the runner DuckDB builds, under which a
# MobilityDuck sqllogictest FILE is one test case. ITS SKIP COUNT CANNOT SEE A
# `mode skip`: that directive silences the statements after it while the file
# still reports as a passing test case, so a suite can retire assertions
# wholesale and this dialect reads `0 skipped` over it. What the dialect does
# hold for such a consumer is the FLOOR — the total moves when a whole file
# leaves the suite. A sqllogictest consumer needs a census of `mode skip` in the
# test SOURCES beside this, and a green answer here is not evidence about them.
#
# The Go dialect prints no counts at all: `go test -v` writes one result line
# per test and per subtest, and the totals are their tally. A run without -v
# writes only `ok <pkg> 0.42s`, which carries neither a total nor a skip count,
# so such a log reaches the no-summary rule below and fails — the log a Go
# consumer tees must come from `go test -v`.
#
# Usage:
#   tools/check-test-outcome.py <build.log> [--min-tests N]
#
# Exit status is 0 when the log satisfies both rules and 1 otherwise.

import argparse
import itertools
import re
import sys
from pathlib import Path

# `Tests run: 12, Failures: 0, Errors: 0, Skipped: 0` — surefire prints this per
# CLASS (with a trailing `-- in <class>`) and once per MODULE without it. Only
# the module lines are summed, or every test counts twice.
SUREFIRE = re.compile(
    r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+),"
    r"\s*Skipped:\s*(\d+)\s*$"
)

# `268 passed in 12.19s` / `257 passed, 11 skipped in 13.58s` — pytest's summary.
PYTEST = re.compile(r"(?:^|\s)(\d+)\s+passed(?:,\s*(\d+)\s+skipped)?")

# `--- PASS: TestName (0.01s)` / `    --- SKIP: TestName/sub (0.00s)` — the
# result line `go test -v` writes for every test and every subtest. Subtests
# count on both sides: a t.Run whose body skips is as unrun as its parent would
# be, and deleting a case from a table-driven test moves the total exactly as
# deleting a function does.
GO = re.compile(r"^\s*--- (PASS|FAIL|SKIP): ")

# `Passed!  - Failed: 0, Passed: 38, Skipped: 0, Total: 38, Duration: 182 ms` —
# the summary VSTest writes per test assembly, whichever way the run ended. An
# empty assembly writes `No test is available in ...` and NO summary at all, so
# the no-dialect failure below is what catches a suite with nothing in it.
VSTEST = re.compile(
    r"(?:Passed|Failed)!\s+-\s+Failed:\s*(\d+),\s*Passed:\s*(\d+),"
    r"\s*Skipped:\s*(\d+),\s*Total:\s*(\d+)"
)

# `tests 4` / `skipped 1` / `todo 1` — the counters `node --test` writes at the
# end of a run under its default reporter, each behind an information glyph.
# Mirrors the VSTEST block above: one dialect, its own constants.
#
# `tests` is the whole total, and the not-run tests are the sum of TWO
# counters. A run of 2 passing, 1 skipped and 1 deferred prints `tests 4`,
# `pass 2`, `skipped 1`, `todo 1` — the two are disjoint from `pass` and from
# each other, so a reader watching `skipped` alone certifies a suite whose
# every test is deferred. Node prints a deferred test with a TICK, which is
# exactly the "reads as a pass" shape this tool exists to refuse.
NODETEST_TESTS = re.compile(r"^\s*\S?\s*tests\s+(\d+)\s*$")
NODETEST_SKIPPED = re.compile(r"^\s*\S?\s*skipped\s+(\d+)\s*$")
NODETEST_DEFERRED = re.compile(r"^\s*\S?\s*todo\s+(\d+)\s*$")

# `All tests passed (2695 assertions in 102 test cases)` — what the Catch2
# console reporter writes when nothing failed, carrying a leading
# `3 skipped tests, ` when any were. The test-case count it prints EXCLUDES the
# skipped ones, so the total is the two added: the reporter writes
# `testCases.passed - skippedTests` there.
CATCH_PASSED = re.compile(
    r"All tests passed\s*\(\s*(?:(\d+)\s+skipped tests?,\s*)?"
    r"(\d+)\s+assertions?\s+in\s+(\d+)\s+test cases?\s*\)"
)

# `test cases: 102 | 101 passed | 1 failed` — the table the same reporter writes
# when anything failed. Here the leading number IS the whole total, skips
# included, and a column whose count is zero is omitted rather than printed, so
# the skipped column is read out of the tail when it is there at all. That
# column sums expected failures with skips; both are tests that did not assert,
# and the guard treats them alike.
CATCH_TOTALS = re.compile(r"\btest cases:\s*(\d+)((?:\s*\|\s*\d+\s+\w+)*)")

# `All tests were skipped (total skipped 7)` — the one form that reports no
# passing count at all, written when every test skipped.
CATCH_ALL_SKIPPED = re.compile(r"All tests were skipped\s*\(\s*total skipped\s*(\d+)\s*\)")

# `Test Summary: | Pass  Broken  Total  Time` above `MEOS.jl | 1  2  3  0.0s` — the
# table Julia's Test writes for each outermost test set. The header names the
# columns that are not all zero, so a row is read under its own header, and the
# position of the bar is the header's, since the name of a set may hold a bar. The
# first row is the set itself and carries the sums of the indented rows below it.
# `@test ... skip=true` and `@test_broken` are both counted as Broken: neither
# asserts. An empty set writes `Total 0`, or `None` in Julia 1.10.
JULIA_HEADER = re.compile(r"^Test Summary:\s*\|")


def read_julia(text: str):
    """Return (total, skipped, lines) summed over the outermost test sets of Julia."""
    total = skipped = 0
    lines = []
    rows = text.splitlines()
    for header, row in itertools.pairwise(rows):
        if not JULIA_HEADER.match(header):
            continue
        bar = header.index("|")
        cells = dict(zip(header[bar + 1 :].split(), row[bar + 1 :].split(), strict=False))
        if "Total" in cells:
            total += int(cells["Total"])
            skipped += int(cells.get("Broken", 0))
        lines.append(row.strip())
    return total, skipped, lines


def read_summaries(text: str):
    """Return (total, skipped, dialect, lines) summed over every summary found."""
    total = skipped = 0
    lines = []
    for raw in text.splitlines():
        line = raw.rstrip()
        m = SUREFIRE.search(line)
        if m:
            total += int(m.group(1))
            skipped += int(m.group(4))
            lines.append(line.strip())
    if lines:
        return total, skipped, "surefire", lines

    for raw in text.splitlines():
        m = GO.match(raw)
        if m:
            total += 1
            if m.group(1) == "SKIP":
                skipped += 1
            lines.append(raw.strip())
    if lines:
        # One line per test is a listing, not a summary; report the tally.
        return total, skipped, "go", [f"{total} result line(s), {skipped} skipped"]

    for raw in text.splitlines():
        m = VSTEST.search(raw)
        if m:
            total += int(m.group(4))
            skipped += int(m.group(3))
            lines.append(raw.strip())
    if lines:
        return total, skipped, "vstest", lines

    # node:test is read BEFORE pytest for the same reason Catch2 is: node's
    # `pass 2` line does not satisfy the pytest pattern, but its `duration_ms`
    # and per-test lines sit in the same log as anything else the job printed,
    # and reading the counters as a block keeps a partial match from standing in
    # for the summary. All three counters come from ONE run, so a log carrying
    # `tests` without `skipped` is a truncated log rather than a clean one.
    deferred = 0
    for raw in text.splitlines():
        line = raw.rstrip()
        m = NODETEST_TESTS.search(line)
        if m:
            total += int(m.group(1))
            lines.append(line.strip())
            continue
        m = NODETEST_SKIPPED.search(line)
        if m:
            skipped += int(m.group(1))
            lines.append(line.strip())
            continue
        m = NODETEST_DEFERRED.search(line)
        if m:
            deferred += int(m.group(1))
            lines.append(line.strip())
    if lines:
        # A deferred test asserts nothing and node prints it with a tick, so it
        # counts as skipped rather than as a category of its own.
        return total, skipped + deferred, "node:test", lines

    # Catch2 is read BEFORE pytest, and the order is load-bearing: the failure
    # table's `101 passed` satisfies the pytest pattern, so a failing Catch2 run
    # read pytest-first reports the passing count as the total and misses both
    # the failures and the skips.
    for raw in text.splitlines():
        line = raw.rstrip()
        m = CATCH_ALL_SKIPPED.search(line)
        if m:
            every = int(m.group(1))
            total += every
            skipped += every
            lines.append(line.strip())
            continue
        m = CATCH_PASSED.search(line)
        if m:
            some = int(m.group(1) or 0)
            total += int(m.group(3)) + some
            skipped += some
            lines.append(line.strip())
            continue
        m = CATCH_TOTALS.search(line)
        if m:
            total += int(m.group(1))
            column = re.search(r"(\d+)\s+skipped", m.group(2))
            skipped += int(column.group(1)) if column else 0
            lines.append(line.strip())
    if lines:
        return total, skipped, "catch2", lines

    # Julia is read BEFORE pytest too: a run that fails ends with `2 passed, 1
    # failed, 1 errored, 1 broken.`, which satisfies the pytest pattern and says
    # nothing of the broken tests to it.
    total, skipped, lines = read_julia(text)
    if lines:
        return total, skipped, "julia", lines

    for raw in text.splitlines():
        m = PYTEST.search(raw)
        if m:
            total += int(m.group(1))
            skipped += int(m.group(2) or 0)
            lines.append(raw.strip())
    if lines:
        return total, skipped, "pytest", lines

    return 0, 0, None, []


def build_parser() -> argparse.ArgumentParser:
    """The command line, as its own function so a test can read the options.

    There is deliberately no option that tolerates a skip. A flag permitting one
    is the rule's escape hatch — the repository holding it passes the flag and
    reports success over a suite that covers nothing — so the absence is a
    property the suite asserts rather than a convention."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("log", help="build log carrying the test summary")
    ap.add_argument("--min-tests", type=int, default=0, help="floor the total may not fall below")
    return ap


def main() -> int:
    args = build_parser().parse_args()

    path = Path(args.log)
    if not path.exists():
        print(f"check-test-outcome: no log at {path}", file=sys.stderr)
        return 1
    text = path.read_text(errors="replace")

    total, skipped, dialect, lines = read_summaries(text)

    # An extraction that finds nothing is a statement about the parser until it
    # shows it found its input, so a log with no summary at all is a failure
    # rather than a silent pass.
    if dialect is None:
        print(
            f"check-test-outcome: {path} ({len(text)} bytes) carries no test "
            f"summary in any dialect it reads — the suite did not run, or the "
            f"log is not the one the run wrote",
            file=sys.stderr,
        )
        return 1

    print(f"check-test-outcome: {dialect}, {len(lines)} summary line(s)")
    for line in lines:
        print(f"  {line}")
    print(f"  total={total} skipped={skipped} floor={args.min_tests}")

    failed = False

    if skipped:
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("SKIPPED") or " SKIPPED " in s or s.startswith("--- SKIP:"):
                print(f"  {s}")
        print(
            f"::error::{skipped} test(s) skipped. A skipped test asserts "
            f"nothing and reports as success. Supply the precondition its "
            f"guard reads, or remove the guard."
        )
        failed = True

    if total < args.min_tests:
        print(
            f"::error::the suite ran {total} tests against a floor of "
            f"{args.min_tests}. Tests that are not collected are reported "
            f"nowhere, so a total that falls is how coverage leaves without "
            f"a skip. Restore them, or lower the floor deliberately in the "
            f"same commit that removes them."
        )
        failed = True

    if failed:
        return 1
    print("check-test-outcome: nothing skipped, and the suite did not shrink")
    return 0


if __name__ == "__main__":
    sys.exit(main())
