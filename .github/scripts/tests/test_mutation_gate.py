"""Tests of .github/scripts/mutation_gate.py.

Which lines it mutates and how, the sample, its seed and the report, the verdict and its exit
code, and whole runs on a throwaway repository with a small package whose tests do or do not kill
its mutants.

The whole runs use real git, pytest and pytest-cov (from the pinned
requirements of these tests) on the throwaway copy only.
"""

import importlib.util
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from conftest import ScriptRun, ThrowawayRepo

SCRIPT = ".github/scripts/mutation_gate.py"
SPEC = importlib.util.spec_from_file_location(
    "mutation_gate", Path(__file__).resolve().parents[1] / "mutation_gate.py"
)
assert SPEC is not None
assert SPEC.loader is not None
gate = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = gate
SPEC.loader.exec_module(gate)


def labels(source: str, lines: set[int]) -> list[str]:
    return [mutant.label() for mutant in gate.mutants_of("p.py", source, lines)]


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("packages/opal-server/opal_server/git_fetcher.py", True),
        ("packages/opal-common/opal_common/tests/thing.py", False),
        ("packages/opal-server/opal_server/x_test.py", False),
        ("packages/opal-server/opal_server/test_x.py", False),
        ("packages/opal-server/conftest.py", False),
        ("packages/opal-server/hatch_readme.py", False),
        ("packages/opal-server/README.md", False),
        ("packages/outside.py", False),
        ("packages/opal-server/opal_server/tests/fixtures/repo.py", False),
        ("scripts/check_trust_store.py", False),
    ],
)
def test_mutates_package_source_only(path: str, *, source: bool) -> None:
    assert gate.is_source(path) is source


def test_reads_the_added_lines_of_a_diff() -> None:
    lines = [
        "diff --git a/packages/a/a/x.py b/packages/a/a/x.py",
        "--- a/packages/a/a/x.py",
        "+++ b/packages/a/a/x.py",
        "@@ -3 +3,2 @@ def f():",
        "@@ -10,4 +11,0 @@",
        "@@ -20 +20 @@",
        "--- a/packages/a/a/gone.py",
        "+++ /dev/null",
        "@@ -1,2 +0,0 @@",
        "--- a/packages/a/a/tests/x_test.py",
        "+++ b/packages/a/a/tests/x_test.py",
        "@@ -1 +1,5 @@",
    ]
    diff = "\n".join(lines)

    assert gate.parse_diff(diff) == {"packages/a/a/x.py": {3, 4, 20}}


def test_mutates_each_operator_on_the_given_lines_only() -> None:
    source = (
        "def f(a, b):\n"
        "    if a == b and not a:\n"
        "        return a + b > 10 or True\n"
        "    return a != b or a <= b and a is None\n"
    )

    assert labels(source, {2, 3}) == [
        "p.py:2: == -> !=",
        "p.py:2: and -> or",
        "p.py:2: not -> (dropped)",
        "p.py:3: + -> -",
        "p.py:3: > -> >=",
        "p.py:3: 10 -> 11",
        "p.py:3: or -> and",
        "p.py:3: True -> False",
    ]
    assert labels(source, {4}) == [
        "p.py:4: != -> ==",
        "p.py:4: or -> and",
        "p.py:4: <= -> <",
        "p.py:4: and -> or",
        "p.py:4: is -> is not",
    ]


def test_is_not_and_not_in_lose_their_not() -> None:
    source = "x = a is not None and b not in c\n"

    assert labels(source, {1}) == [
        "p.py:1: not -> (dropped)",
        "p.py:1: and -> or",
        "p.py:1: not -> (dropped)",
    ]


@pytest.mark.parametrize(
    "source",
    [
        "x = -1\n",
        "f(-a, +b)\n",
        "x = [1, -2][0]\n",
        "def g():\n    return -a\n",
    ],
)
def test_a_sign_is_not_a_binary_operator(source: str) -> None:
    assert all("-> +" not in label and "-> -" not in label for label in labels(source, {1, 2}))


def test_strings_and_comments_are_not_mutated() -> None:
    source = 'x = "a == b and 1"  # c == d or True\n'

    assert labels(source, {1}) == []


def test_a_file_that_does_not_tokenize_has_no_mutants() -> None:
    assert labels('x = """never closed\n', {1}) == []


def test_a_mutant_must_compile() -> None:
    assert gate.compiles("x = a is not 1\n")
    assert not gate.compiles("x = (\n")


def test_applying_a_mutant_that_does_not_match_the_source_fails() -> None:
    mutant = gate.Mutant("p.py", 1, 4, "==", "!=")

    with pytest.raises(gate.NotRunError, match="does not match"):
        gate.apply("x = a != b\n", mutant)


def test_the_sample_is_capped_seeded_and_in_file_order() -> None:
    mutants = [gate.Mutant("p.py", line, 0, "1", "2") for line in range(1, 1001)]

    first = gate.sample(mutants, 300, "abc")
    again = gate.sample(list(reversed(mutants)), 300, "abc")
    other = gate.sample(mutants, 300, "def")

    assert len(first) == 300
    assert first == again == sorted(first)
    assert first != other
    assert gate.sample(mutants[:5], 300, "abc") == mutants[:5]
    assert gate.sample(mutants, None, "abc") == mutants


def test_the_report_lists_survivors_up_to_a_limit() -> None:
    outcomes = {gate.Mutant("p.py", line, 0, "1", "2"): "survived" for line in range(1, 61)}
    outcomes[gate.Mutant("p.py", 99, 0, "1", "2")] = "killed"

    report = gate.render(gate.Run(outcomes, [], 1 / 61), "lines changed since main", full=False)

    assert "Score 2% (gate 80%): 1 killed, 60 survived, 0 not covered, 0 not run, 0 error" in report
    assert "- `p.py:50: 1 -> 2`" in report
    assert "- `p.py:51: 1 -> 2`" not in report
    assert "- and 10 more" in report


CALC_BASE = "def double(x):\n    return x * 2\n"
CALC_HEAD = CALC_BASE + "\n\ndef is_big(n):\n    return n > 10\n"
STRONG_TESTS = (
    "from demo.calc import double, is_big\n\n\n"
    "def test_double():\n    assert double(2) == 4\n\n\n"
    "def test_is_big():\n"
    "    assert is_big(12)\n"
    "    assert is_big(11)\n"
    "    assert not is_big(10)\n"
)
WEAK_TESTS = (
    "from demo.calc import double, is_big\n\n\n"
    "def test_double():\n    assert double(2) == 4\n\n\n"
    "def test_is_big():\n    assert is_big(100)\n"
)


class Repository:
    """A throwaway git repository with the script, a package demo, and a commit to diff against."""

    def __init__(self, repo: ThrowawayRepo) -> None:
        self.repo = repo
        repo.copy(SCRIPT)
        repo.write(
            "run-gate.sh",
            f'#!/usr/bin/env bash\nexec {sys.executable} {SCRIPT} "$@"\n',
            executable=True,
        )
        repo.write("pytest.ini", "[pytest]\n")
        repo.write("packages/demo/demo/__init__.py", "")
        repo.write("packages/demo/demo/tests/__init__.py", "")
        repo.write("packages/demo/demo/calc.py", CALC_BASE)
        repo.write(
            "packages/demo/demo/tests/calc_test.py",
            "from demo.calc import double\n\n\ndef test_double():\n    assert double(2) == 4\n",
        )
        self.git("init", "-q", "-b", "main")
        self.commit("base")

    def git(self, *args: str) -> str:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.repo.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        return subprocess.run(
            ["git", *args],  # noqa: S607 -- git is found on PATH, as the test environment sets it
            cwd=self.repo.root,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def change(self, calc: str, tests: str) -> None:
        self.repo.write("packages/demo/demo/calc.py", calc)
        self.repo.write("packages/demo/demo/tests/calc_test.py", tests)
        self.commit("change")

    def run(self, *args: str, **env: str) -> ScriptRun:
        return self.repo.run("run-gate.sh", *args, env=env)


@pytest.fixture
def repository(throwaway_repo: ThrowawayRepo) -> Repository:
    return Repository(throwaway_repo)


def test_a_change_whose_tests_kill_its_mutants_passes(repository: Repository) -> None:
    repository.change(CALC_HEAD, STRONG_TESTS)

    result = repository.run("--base", "main~1")

    assert result.returncode == 0, result.output
    assert "mutation: 2 mutants in 1 files; running 2" in result.stdout
    assert "Score 100% (gate 80%): 2 killed, 0 survived" in result.stdout
    assert result.stdout.splitlines()[-1] == "mutation: PASS"


def test_a_change_whose_tests_miss_its_mutants_fails_and_names_them(
    repository: Repository, tmp_path: Path
) -> None:
    repository.change(CALC_HEAD, WEAK_TESTS)
    summary = tmp_path / "summary.md"

    result = repository.run("--base", "main~1", "--summary", str(summary))

    assert result.returncode == 1, result.output
    assert "Score 0% (gate 80%): 0 killed, 2 survived" in result.stdout
    assert "- `packages/demo/demo/calc.py:6: > -> >=`" in summary.read_text()
    assert "- `packages/demo/demo/calc.py:6: 10 -> 11`" in summary.read_text()
    assert result.stdout.splitlines()[-1] == "mutation: FAIL: the score 0% is below 80%"


def test_every_mutated_file_is_restored(repository: Repository) -> None:
    repository.change(CALC_HEAD, WEAK_TESTS)
    calc = repository.repo.root / "packages/demo/demo/calc.py"
    mtime = calc.stat().st_mtime_ns

    repository.run("--base", "main~1")

    assert repository.git("status", "--porcelain", "--untracked-files=no") == ""
    assert calc.stat().st_mtime_ns == mtime


def test_a_run_whose_mutants_no_test_covers_did_not_run(
    repository: Repository, tmp_path: Path
) -> None:
    repository.change(CALC_HEAD, "def test_nothing():\n    pass\n")
    summary = tmp_path / "summary.md"

    result = repository.run("--base", "main~1", "--summary", str(summary))

    assert result.returncode == 2, result.output
    assert "0 killed, 0 survived, 2 not covered" in result.stdout
    assert "DID NOT RUN: none of the 2 mutants ran against a covering test" in result.stdout
    assert "DID NOT RUN: none of the 2 mutants" in summary.read_text()


def test_a_change_to_tests_only_has_no_mutants(repository: Repository) -> None:
    repository.change(
        CALC_BASE,
        STRONG_TESTS.replace(", is_big", "").split("\n\n\ndef test_is_big")[0],
    )

    result = repository.run("--base", "main~1")

    assert result.returncode == 0, result.output
    assert "mutation: 0 mutants in 0 files; running 0" in result.stdout


def test_a_suite_that_fails_before_any_mutant_did_not_run(repository: Repository) -> None:
    repository.change(CALC_HEAD, WEAK_TESTS + "\n\ndef test_broken():\n    assert False\n")

    result = repository.run("--base", "main~1")

    assert result.returncode == 2
    assert "DID NOT RUN: the suite of packages/demo fails before any mutant" in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        pytest.param((), id="neither --base nor --full"),
        pytest.param(("--base", "main", "--full"), id="both"),
    ],
)
def test_wrong_arguments(repository: Repository, args: tuple[str, ...]) -> None:
    assert repository.run(*args).returncode == 2


def test_an_unknown_base_did_not_run(repository: Repository) -> None:
    result = repository.run("--base", "no-such-branch")

    assert result.returncode == 2
    assert "DID NOT RUN: git merge-base" in result.stdout


def test_mutants_past_the_budget_are_not_run(
    repository: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository.change(CALC_HEAD, WEAK_TESTS)
    monkeypatch.setattr(gate, "ROOT", repository.repo.root)
    monkeypatch.setattr(gate, "BUDGET_SECONDS", 0)
    monkeypatch.chdir(repository.repo.root)

    run = gate.gate(gate.parse_args(["--base", "main~1"]), tmp_path)

    assert set(run.outcomes.values()) == {"not run"}
    assert run.score is None
    assert gate.verdict(run, full=False)[0] == 3


def test_no_more_mutants_than_the_cap_run(
    repository: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository.change(CALC_HEAD, STRONG_TESTS)
    monkeypatch.setattr(gate, "ROOT", repository.repo.root)
    monkeypatch.setattr(gate, "MAX_MUTANTS", 1)
    monkeypatch.chdir(repository.repo.root)

    run = gate.gate(gate.parse_args(["--base", "main~1"]), tmp_path)

    assert list(run.outcomes.values()) == ["killed"]
    assert run.score == 1


def outcomes_of(**counts: int) -> dict[str, Any]:
    """Outcomes with as many mutants of each as asked, such as killed=3 or not_run=1."""
    outcomes = {}
    for name, count in counts.items():
        for _ in range(count):
            mutant = gate.Mutant("p.py", len(outcomes) + 1, 0, "1", "2")
            outcomes[mutant] = name.replace("_", " ")
    return outcomes


def run_of(**counts: int) -> object:
    """A run with no error whose score follows from its outcomes."""
    outcomes = outcomes_of(**counts)
    ran = counts.get("killed", 0) + counts.get("survived", 0)
    return gate.Run(outcomes, [], counts.get("killed", 0) / ran if ran else None)


def test_the_report_says_when_the_budget_was_reached() -> None:
    run = run_of(killed=3, not_run=1)

    report = gate.render(run, "lines changed since main", full=False)

    assert "Budget reached: 1 of 4 mutants were not run" in report
    assert "Inconclusive" not in report
    assert gate.verdict(run, full=False) == (
        0,
        "mutation: PASS (budget reached: 1 not run)",
    )


def test_the_report_says_when_too_many_were_not_run_for_a_verdict() -> None:
    run = run_of(killed=110, survived=10, not_covered=30, not_run=150)

    report = gate.render(run, "lines changed since main", full=False)

    assert (
        "Score 92% (gate 80%): 110 killed, 10 survived, 30 not covered, 150 not run, 0 error"
        in report
    )
    assert (
        "**Inconclusive:** the budget left 150 of the 300 sampled mutants not run, more than "
        "25%, so the score on the 120 that ran is no verdict." in report
    )
    assert "Budget reached" not in report
    assert gate.verdict(run, full=False) == (
        3,
        (
            "mutation: INCONCLUSIVE: 120 of the 300 sampled mutants ran and 150 were not run "
            "within the budget, more than 25% of the sample; the score is no verdict"
        ),
    )


def test_the_full_run_reports_the_budget_and_is_never_inconclusive() -> None:
    run = run_of(killed=1, survived=1, not_run=8)

    report = gate.render(run, "every line", full=True)

    assert "Budget reached: 8 of 10 mutants were not run" in report
    assert "Inconclusive" not in report
    assert gate.verdict(run, full=True) == (
        0,
        "mutation: PASS (budget reached: 8 not run)",
    )


@pytest.mark.parametrize(
    ("counts", "code"),
    [
        pytest.param({"killed": 75, "not_run": 25}, 0, id="25% not run passes"),
        pytest.param({"killed": 74, "not_run": 26}, 3, id="26% not run is inconclusive"),
        pytest.param({"survived": 75, "not_run": 25}, 1, id="25% not run fails"),
        pytest.param({"survived": 74, "not_run": 26}, 3, id="26% not run does not fail"),
        pytest.param({"killed": 3, "not_run": 1}, 0, id="1 of 4 not run"),
        pytest.param({"killed": 2, "not_run": 1}, 3, id="1 of 3 not run"),
        pytest.param(
            {"killed": 200, "not_covered": 100, "not_run": 100},
            0,
            id="100 of 400 not run",
        ),
        pytest.param(
            {"killed": 200, "not_covered": 100, "not_run": 101},
            3,
            id="101 of 401 not run",
        ),
        pytest.param({"not_run": 4}, 3, id="none run"),
        pytest.param(
            {"not_covered": 3, "not_run": 2},
            3,
            id="none covered, too many not run",
        ),
        pytest.param({"not_covered": 4}, 2, id="none covered"),
    ],
)
def test_more_than_a_quarter_of_the_sample_not_run_is_inconclusive(
    counts: dict[str, int], code: int
) -> None:
    assert gate.verdict(run_of(**counts), full=False)[0] == code


def test_a_mutant_in_error_did_not_run_however_many_were_not_run() -> None:
    run = cast(gate.Run, run_of(killed=1, not_run=3))
    run.errors.append("p.py:1: 1 -> 2: pytest exited 3: INTERNALERROR")

    assert gate.verdict(run, full=False)[0] == 2
    assert "Inconclusive" not in gate.render(run, "lines changed since main", full=False)


@pytest.mark.parametrize(
    ("run", "full", "code"),
    [
        pytest.param(gate.Run({}, [], None), False, 0, id="no mutants"),
        pytest.param(
            gate.Run({gate.Mutant("p", 1, 0, "1", "2"): "survived"}, [], 0.0),
            True,
            0,
            id="full below the gate",
        ),
        pytest.param(
            gate.Run({gate.Mutant("p", 1, 0, "1", "2"): "survived"}, [], 0.0),
            False,
            1,
            id="a change below the gate",
        ),
        pytest.param(
            gate.Run(
                {gate.Mutant("p", 1, 0, "1", "2"): "error"},
                ["x: pytest exited 4"],
                None,
            ),
            True,
            2,
            id="an error in full",
        ),
        pytest.param(run_of(killed=4, survived=1), False, 0, id="a change at the gate"),
        pytest.param(
            run_of(killed=3, survived=1, not_run=1),
            False,
            1,
            id="a change below the gate with 20% not run",
        ),
        pytest.param(run_of(killed=1, not_run=1), False, 3, id="a change inconclusive"),
        pytest.param(run_of(survived=1, not_run=1), True, 0, id="full with half not run"),
    ],
)
def test_the_verdict(run: object, *, full: bool, code: int) -> None:
    assert gate.verdict(run, full=full)[0] == code


@pytest.fixture
def sigterm_handler() -> Iterator[None]:
    """The SIGTERM handler of the tests' process.

    Back after a test that runs main(), which sets its own.
    """
    previous = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, previous)


@pytest.mark.usefixtures("sigterm_handler")
def test_an_inconclusive_run_exits_3_and_says_so_in_the_summary(
    repository: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository.change(CALC_HEAD, WEAK_TESTS)
    monkeypatch.setattr(gate, "ROOT", repository.repo.root)
    monkeypatch.setattr(gate, "BUDGET_SECONDS", 0)
    monkeypatch.chdir(repository.repo.root)
    summary = tmp_path / "summary.md"

    code = gate.main(["--base", "main~1", "--summary", str(summary)])

    assert code == 3
    written = summary.read_text()
    assert "**Inconclusive:** the budget left 2 of the 2 sampled mutants not run" in written
    assert written.splitlines()[-1] == (
        "INCONCLUSIVE: 0 of the 2 sampled mutants ran and 2 were not run within the budget, "
        "more than 25% of the sample; the score is no verdict"
    )


def test_the_run_order_takes_the_packages_in_turn_and_is_seeded() -> None:
    mutants = [
        gate.Mutant(f"packages/{package}/m/x.py", line, 0, "1", "2")
        for package in ("a", "b", "c")
        for line in range(1, 5)
    ]

    order = gate.run_order(mutants, "seed")
    again = gate.run_order(list(reversed(mutants)), "seed")

    assert order == again
    assert sorted(order) == sorted(mutants)
    assert [gate.package_of(m.path) for m in order[:6]] == [
        "packages/a",
        "packages/b",
        "packages/c",
        "packages/a",
        "packages/b",
        "packages/c",
    ]
    assert order != gate.run_order(mutants, "other seed")


MANY_MUTANTS = "".join(
    f"\n\ndef over_{n}(x):\n    return x > {n} and x != {n + 7}\n" for n in range(1, 9)
)


def test_a_change_samples_and_orders_its_mutants_by_its_base_whatever_head_is(
    repository: Repository,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Samples the same mutants for three HEADs with the same changed source lines.

    The three HEADs: the change itself, a later commit that changes no source, and a merge commit
    of the base and the change, as a pull request's checkout is.
    """
    base = repository.git("rev-parse", "HEAD").strip()
    repository.change(
        CALC_BASE + MANY_MUTANTS,
        "from demo.calc import double\n\n\ndef test_double():\n    assert double(2) == 4\n",
    )
    change = repository.git("rev-parse", "HEAD").strip()
    monkeypatch.setattr(gate, "ROOT", repository.repo.root)
    monkeypatch.setattr(gate, "BUDGET_SECONDS", 0)
    monkeypatch.setattr(gate, "MAX_MUTANTS", 10)
    monkeypatch.chdir(repository.repo.root)

    def chosen(name: str) -> list[Any]:
        work = tmp_path / name
        work.mkdir()
        run = gate.gate(gate.parse_args(["--base", base]), work)
        return list(run.outcomes)

    first = chosen("change")
    assert "mutation: 40 mutants in 1 files; running 10" in capsys.readouterr().out
    repository.repo.write("README.md", "a commit with no source\n")
    repository.commit("docs")
    later = chosen("later")
    repository.git("checkout", "-q", "--detach", base)
    repository.git("merge", "-q", "--no-ff", "-m", "merge", change)
    merged = chosen("merge")

    assert first == later == merged


def test_a_diff_path_with_a_space_keeps_its_name() -> None:
    diff = "+++ b/packages/a/a/my file.py\t\n@@ -1 +1 @@\n"

    assert gate.parse_diff(diff) == {"packages/a/a/my file.py": {1}}


def test_a_crlf_file_with_a_form_feed_and_a_line_separator_mutates_in_place() -> None:
    source = 'x = "\x0c\u2028"\r\ny = a == b\r\n'

    (mutant,) = gate.mutants_of("p.py", source, {2})

    assert gate.apply(source, mutant) == 'x = "\x0c\u2028"\r\ny = a != b\r\n'


@pytest.mark.parametrize(
    "source",
    [
        "x = 1 if a else -1\n",
        "x = a in -b\n",
        "x += -1\n",
        "x = (y := -1)\n",
        "y = a\n-x\n",
    ],
)
def test_more_signs_are_not_binary_operators(source: str) -> None:
    assert all("-> +" not in label for label in labels(source, {1, 2}))


def test_the_node_id_of_a_context_keeps_a_pipe_in_its_parameters() -> None:
    assert gate.node_id_of("t_test.py::test_x[a|b]|run") == "t_test.py::test_x[a|b]"


CALC_TWO_TESTS = (
    "from demo.calc import double, is_big\n\n\n"
    "def test_double():\n    assert double(2) == 4\n\n\n"
    "def test_is_big_first():\n    is_big(100)\n\n\n"
    "def test_is_big_second():\n"
    "    assert is_big(11)\n"
    "    assert not is_big(10)\n"
)


def test_a_mutant_runs_every_test_on_its_line_even_under_the_monitoring_core(
    repository: Repository,
) -> None:
    """The first test only runs the line; only the second kills its mutants.

    COVERAGE_CORE=sysmon is the default on Python 3.14, and it records a
    line for its first test only; the gate forces the C tracer.
    """
    repository.change(CALC_HEAD, CALC_TWO_TESTS)

    result = repository.run("--base", "main~1", COVERAGE_CORE="sysmon")

    assert result.returncode == 0, result.output
    assert "2 killed, 0 survived" in result.stdout


def test_a_line_that_runs_at_import_is_tested_by_its_modules_tests(repository: Repository) -> None:
    calc = "LIMIT = 10\n\n\ndef is_big(n):\n    return n > LIMIT\n"
    tests = (
        "from demo.calc import LIMIT, is_big\n\n\n"
        "def test_limit():\n    assert LIMIT == 10\n\n\n"
        "def test_is_big():\n    assert is_big(11)\n    assert not is_big(10)\n"
    )
    repository.change(calc, tests)

    result = repository.run("--base", "main~1")

    assert result.returncode == 0, result.output
    assert "killed: packages/demo/demo/calc.py:1: 10 -> 11" in result.stdout
    assert "0 not covered" in result.stdout


def test_the_full_run_skips_a_module_outside_a_package_and_reports_only(
    repository: Repository,
) -> None:
    repository.repo.write("packages/outside.py", "VERSION = (0, 0, 1)\n")
    repository.change(CALC_HEAD, WEAK_TESTS)

    result = repository.run("--full")

    assert result.returncode == 0, result.output
    assert "mutation: 3 mutants in 2 files; running 3" in result.stdout
    assert "packages/outside.py" not in result.stdout
    assert "Score 33% (gate 80%): 1 killed, 2 survived" in result.stdout
    assert result.stdout.splitlines()[-1] == "mutation: PASS"


def test_a_mutant_whose_tests_cannot_run_is_an_error(
    repository: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository.change(CALC_HEAD, WEAK_TESTS)
    monkeypatch.setattr(gate, "ROOT", repository.repo.root)
    monkeypatch.chdir(repository.repo.root)
    mutant = gate.Mutant("packages/demo/demo/calc.py", 6, 13, ">", ">=")

    outcome, reason = gate.run_mutant(
        mutant, ["packages/demo/demo/tests/calc_test.py::test_missing"], 0.1
    )

    assert outcome == "error"
    assert reason.startswith("pytest exited 4")


HANGS_WHEN_MUTATED = "def countdown(n):\n    while n > 0:\n        n = n - 1\n    return n\n"


@pytest.mark.parametrize("unmutated", [0.1, 0.75])
def test_a_mutant_that_hangs_its_tests_is_killed_after_the_scaled_timeout(
    repository: Repository, monkeypatch: pytest.MonkeyPatch, unmutated: float
) -> None:
    repository.change(
        HANGS_WHEN_MUTATED,
        "from demo.calc import countdown\n\n\ndef test_countdown():\n"
        "    assert countdown(3) == 0\n",
    )
    monkeypatch.setattr(gate, "ROOT", repository.repo.root)
    # Real time: communicate's own timeout kills the hung pytest, and no fake clock reaches it.
    monkeypatch.setattr(gate, "MUTANT_TIMEOUT_SECONDS", 2)
    monkeypatch.chdir(repository.repo.root)
    calc = repository.repo.root / "packages/demo/demo/calc.py"
    before = calc.read_bytes()
    mutant = gate.Mutant("packages/demo/demo/calc.py", 3, 14, "-", "+")

    started = time.monotonic()
    result = gate.run_mutant(
        mutant, ["packages/demo/demo/tests/calc_test.py::test_countdown"], unmutated
    )

    assert result == ("killed", "")
    assert time.monotonic() - started >= gate.mutant_timeout(unmutated)
    assert calc.read_bytes() == before


def test_the_timeout_scales_with_the_unmutated_tests() -> None:
    assert gate.mutant_timeout(1.0) == gate.MUTANT_TIMEOUT_SECONDS
    assert gate.mutant_timeout(300.0) == 1200.0


def test_a_mutant_whose_tests_outlast_the_rest_of_the_budget_is_not_run(
    repository: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The gate's clock stands still, so the budget is never over: what the tests took decides."""
    repository.change(
        CALC_HEAD,
        "import time\n\nfrom demo.calc import is_big\n\n\ndef test_slow():\n"
        "    time.sleep(2)\n    assert is_big(11)\n",
    )
    monkeypatch.setattr(gate, "ROOT", repository.repo.root)
    monkeypatch.setattr(gate, "BUDGET_SECONDS", 1)
    monkeypatch.setattr(gate, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.chdir(repository.repo.root)

    run = gate.gate(gate.parse_args(["--base", "main~1"]), tmp_path)

    assert set(run.outcomes.values()) == {"not run"}


IMPORT_TIME_CALC = 'CHOICES = ["a", "b"]\nDEFAULT = CHOICES[1]\n'


def test_a_mutant_that_breaks_its_modules_import_is_killed_on_node_ids(
    repository: Repository,
) -> None:
    """Pytest exits 4 (no collectors) on node ids of a module that no longer imports."""
    repository.change(
        IMPORT_TIME_CALC + "\n\ndef default():\n    return DEFAULT\n",
        "from demo.calc import default\n\n\ndef test_default():\n    assert default() == 'b'\n",
    )

    result = repository.run("--base", "main~1")

    assert result.returncode == 0, result.output
    assert "killed: packages/demo/demo/calc.py:2: 1 -> 2" in result.stdout
    assert "0 error" in result.stdout


def test_a_mutant_that_breaks_a_conftests_import_is_killed_on_node_ids(
    repository: Repository,
) -> None:
    """Pytest loads the conftest.py of the tests' directories first.

    It exits 4 without a collection error when one of them no longer imports.
    """
    repository.repo.write("packages/demo/demo/tests/conftest.py", "from demo.calc import DEFAULT\n")
    repository.change(
        IMPORT_TIME_CALC + "\n\ndef default():\n    return DEFAULT\n",
        "from demo.calc import default\n\n\ndef test_default():\n    assert default() == 'b'\n",
    )

    result = repository.run("--base", "main~1")

    assert result.returncode == 0, result.output
    assert "killed: packages/demo/demo/calc.py:2: 1 -> 2" in result.stdout
    assert "0 error" in result.stdout


def test_a_mutant_that_breaks_its_modules_import_is_killed_on_the_package_suite(
    repository: Repository,
) -> None:
    """A module whose every line runs at import is tested by the package's whole suite.

    Pytest exits 2 (a collection error) when the mutant breaks the module.
    """
    repository.change(
        IMPORT_TIME_CALC,
        "from demo.calc import DEFAULT\n\n\ndef test_default():\n    assert DEFAULT == 'b'\n",
    )

    result = repository.run("--base", "main~1")

    assert result.returncode == 0, result.output
    assert "killed: packages/demo/demo/calc.py:2: 1 -> 2" in result.stdout


def test_more_tests_than_the_limit_run_as_their_files(
    repository: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository.change(CALC_HEAD, CALC_TWO_TESTS)
    monkeypatch.setattr(gate, "ROOT", repository.repo.root)
    monkeypatch.setattr(gate, "MAX_NODE_IDS", 1)
    monkeypatch.chdir(repository.repo.root)
    data_file = tmp_path / "coverage"

    gate.coverage_run("packages/demo", data_file)
    tests = gate.Coverage().tests(data_file, "packages/demo/demo/calc.py", 6)

    assert tests == ["packages/demo/demo/tests/calc_test.py"]


def test_sigterm_restores_the_mutated_file(repository: Repository) -> None:
    """The test hangs on either mutant, so the file is still mutated when SIGTERM comes."""
    repository.change(
        CALC_HEAD,
        "import time\n\nfrom demo.calc import is_big\n\n\ndef test_is_big():\n"
        "    while is_big(10) or not is_big(11):\n        time.sleep(0.1)\n",
    )
    calc = repository.repo.root / "packages/demo/demo/calc.py"
    original = calc.read_bytes()
    mtime = calc.stat().st_mtime_ns
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(repository.repo.home),
        "TMPDIR": str(repository.repo.tmp),
    }
    process = subprocess.Popen(
        [str(repository.repo.root / "run-gate.sh"), "--base", "main~1"],
        cwd=repository.repo.root,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while calc.read_bytes() == original and time.monotonic() < deadline:
            time.sleep(0.1)
        assert calc.read_bytes() != original, "no mutant was applied within 60 s"
        process.terminate()
        assert process.wait(timeout=30) == 128 + 15
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()

    assert calc.read_bytes() == original
    assert calc.stat().st_mtime_ns == mtime


def test_the_pull_request_timeout_holds_the_budget_and_what_comes_around_it() -> None:
    """What mutation.yml's comment adds up to.

    The install (5 minutes), the coverage runs (15) and the last mutant to start (TIMEOUT_MARGIN
    times 6), around the budget, within the job's timeout and GitHub's 360.
    """
    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "workflows" / "mutation.yml").read_text()
    )
    found = re.fullmatch(
        r"\$\{\{ github\.event_name == 'pull_request' && (\d+) \|\| (\d+) \}\}",
        workflow["jobs"]["mutation"]["timeout-minutes"],
    )
    assert found is not None
    pull_request, full = int(found[1]), int(found[2])
    around = 5 + 15 + gate.TIMEOUT_MARGIN * 6

    assert gate.BUDGET_SECONDS / 60 + around <= pull_request
    assert gate.FULL_BUDGET_SECONDS / 60 + around <= full <= 360
