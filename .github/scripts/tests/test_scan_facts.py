"""Tests of .github/scripts/scan-facts.sh: what the Slack messages read of the scan's results.

Each test writes the results of one or more sources, as security-scan.sh leaves them, runs the
script, and reads the files and the outputs it wrote.
"""

import json
from typing import Any

import pytest

from conftest import ScriptRun, ThrowawayRepo

SCRIPT = ".github/scripts/scan-facts.sh"


class Results:
    """A results directory, and what scan-facts.sh makes of it."""

    def __init__(self, repo: ThrowawayRepo) -> None:
        self.repo = repo
        self.dir = repo.tmp / "results"
        self.dir.mkdir()
        self.github_output = repo.tmp / "github-output"
        repo.copy(SCRIPT)

    def give(
        self,
        source: str,
        exit_code: str,
        *,
        findings: list[dict[str, Any]] | str | None = None,
        state: str | None = None,
        out: str | None = None,
    ) -> None:
        """Write a source's result files: its exit code, and the others that the test names."""
        if isinstance(findings, list):
            findings = "".join(json.dumps(finding) + "\n" for finding in findings)
        files = {"exit": f"{exit_code}\n", "findings": findings, "state": state, "out": out}
        for suffix, text in files.items():
            if text is not None:
                (self.dir / f"{source}.{suffix}").write_text(text)

    def run(self, *sources: str) -> ScriptRun:
        result = self.repo.run(
            SCRIPT, str(self.dir), *sources, env={"GITHUB_OUTPUT": str(self.github_output)}
        )
        assert result.returncode == 0, result.output
        assert result.output == ""
        return result

    def report(self, source: str) -> dict[str, Any]:
        report: dict[str, Any] = json.loads((self.dir / f"{source}.json").read_text())
        return report

    def places(self, name: str) -> list[str]:
        return (self.dir / name).read_text().splitlines()

    @property
    def outputs(self) -> dict[str, str]:
        lines = self.github_output.read_text().splitlines()
        return dict(line.split("=", 1) for line in lines)


@pytest.fixture
def results(throwaway_repo: ThrowawayRepo) -> Results:
    return Results(throwaway_repo)


def test_a_finding_keeps_what_the_scanner_said(results: Results) -> None:
    results.give(
        "floor",
        "1",
        state="77 pinned packages\n",
        findings=[
            {
                "id": "CVE-2026-1",
                "aliases": ["GHSA-aaaa", "CVE-2026-1", "PYSEC-1"],
                "package": "pyjwt",
                "version": "2.13.0",
                "fix": "2.14.0",
                "severity": "critical",
                "title": "PyJWT accepts a forged token",
                "score": 9.1,
                "url": "https://avd.aquasec.com/nvd/cve-2026-1",
            }
        ],
    )
    results.run("floor")
    assert results.report("floor") == {
        "scanned": "77 pinned packages",
        "incomplete": [],
        "findings": [
            {
                "severity": "CRITICAL",
                "score": 9.1,
                "ids": ["CVE-2026-1", "GHSA-aaaa", "PYSEC-1"],
                "url": "https://avd.aquasec.com/nvd/cve-2026-1",
                "title": "PyJWT accepts a forged token",
                "package": "pyjwt",
                "installed": ["2.13.0"],
                "fix": "2.14.0",
                "where": [],
            }
        ],
    }


def test_a_source_without_findings_is_clean(results: Results) -> None:
    results.give("ceiling", "0", state="80 pinned packages\n", findings="")
    results.run("ceiling")
    assert results.report("ceiling") == {
        "scanned": "80 pinned packages",
        "incomplete": [],
        "findings": [],
    }


def test_a_finding_with_nothing_but_a_package_is_kept(results: Results) -> None:
    results.give("floor", "1", findings=[{"package": "pyjwt"}, {"id": 7, "score": "high"}])
    results.run("floor")
    first, second = results.report("floor")["findings"]
    assert (first["package"], first["ids"], first["fix"]) == ("pyjwt", [], None)
    assert second["package"] == "?"
    for finding in (first, second):
        assert finding["title"] == "a finding without an ID"
        assert (finding["severity"], finding["score"]) == ("UNKNOWN", None)
        assert finding["installed"] == []


@pytest.mark.parametrize(
    ("word", "score", "severity"),
    [
        ("critical", None, "CRITICAL"),
        ("LOW", 9.9, "LOW"),
        ("moderate", None, "MEDIUM"),
        ("unknown", 9.5, "CRITICAL"),
        (None, 9, "CRITICAL"),
        (None, 7, "HIGH"),
        (None, 4, "MEDIUM"),
        (None, 3.9, "LOW"),
        (None, None, "UNKNOWN"),
        ("", 0, "UNKNOWN"),
        ("", 11, "UNKNOWN"),
    ],
)
def test_the_severity_is_the_scanners_word_or_that_of_the_score(
    results: Results, word: str | None, score: float | None, severity: str
) -> None:
    results.give("floor", "1", findings=[{"id": "CVE-1", "severity": word, "score": score}])
    results.run("floor")
    (finding,) = results.report("floor")["findings"]
    assert finding["severity"] == severity


@pytest.mark.parametrize(
    ("exit_code", "findings", "out", "reason"),
    [
        pytest.param("7", None, None, "its exit code '7' is not 0 to 3", id="exit code 7"),
        pytest.param("1", "", None, "it reported findings but listed none", id="none listed"),
        pytest.param("1", None, None, "it reported findings but listed none", id="no file"),
        pytest.param(
            "1", "not json\n", None, "line 1 of its findings is not a JSON object", id="not JSON"
        ),
        pytest.param(
            "0", "\n[1, 2]\n", None, "line 2 of its findings is not a JSON object", id="a list"
        ),
        pytest.param("2", None, None, "it left no log", id="no log"),
        pytest.param(
            "2", None, "security-scan: floor DID NOT RUN\n", "its log names no cause", id="no cause"
        ),
        pytest.param(
            "2",
            None,
            "trivy: scanning\nfetch-tool: network down\nsecurity-scan: floor DID NOT RUN\n",
            "network down",
            id="the line before DID NOT RUN",
        ),
        pytest.param(
            "2",
            None,
            "trivy: scanning\nfetch-tool: download failed\ntrivy: PASS\n",
            "download failed",
            id="a later target passed",
        ),
        pytest.param(
            "2",
            None,
            "trivy: scanning\ntrivy: PASS\ntrivy: scanning\nfetch-tool: download failed\n",
            "download failed",
            id="an earlier target passed",
        ),
        pytest.param(
            "2",
            None,
            "trivy: scanning\nfetch-tool: download failed\ntrivy: FAIL\ntrivy: PASS\n",
            "download failed",
            id="a verdict is no cause",
        ),
    ],
)
def test_a_source_without_a_full_result_says_why(
    results: Results, exit_code: str, findings: str | None, out: str | None, reason: str
) -> None:
    results.give("floor", exit_code, findings=findings, out=out)
    results.give("history-secrets", exit_code, findings=findings, out=out)
    results.give("verified-secrets", exit_code, findings=findings, out=out)
    results.run("floor", "history-secrets", "verified-secrets")
    assert results.report("floor")["incomplete"] == [reason]
    assert results.outputs == {"history-why": reason, "verified-why": reason}


def test_a_source_without_any_result_is_incomplete(results: Results) -> None:
    results.run("floor", "dependabot-alerts", "history-secrets", "verified-secrets")
    for source in ("floor", "dependabot-alerts"):
        assert results.report(source) == {
            "scanned": "not said",
            "incomplete": ["it has no result"],
            "findings": [],
        }
    assert results.outputs == {
        "history-why": "it has no result",
        "verified-why": "it has no result",
    }


def test_an_incomplete_source_keeps_the_findings_it_reported(results: Results) -> None:
    results.give(
        "image-opal-server",
        "2",
        findings=[{"id": "CVE-2026-1", "severity": "high"}],
        out="trivy: arm64 failed\ntrivy: DID NOT RUN\n",
    )
    results.run("image-opal-server")
    report = results.report("image-opal-server")
    assert report["incomplete"] == ["arm64 failed"]
    assert [finding["ids"] for finding in report["findings"]] == [["CVE-2026-1"]]


def test_the_findings_before_a_broken_line_are_kept(results: Results) -> None:
    results.give("floor", "1", findings='{"id": "CVE-1"}\nnot json\n{"id": "CVE-2"}\n')
    results.run("floor")
    report = results.report("floor")
    assert [finding["ids"] for finding in report["findings"]] == [["CVE-1"]]
    assert report["incomplete"] == ["line 2 of its findings is not a JSON object"]


def test_an_alert_has_its_ecosystem_and_no_installed_version(results: Results) -> None:
    alert = {"id": "GHSA-1", "package": "ws", "version": "< 8.17.1", "ecosystem": "npm"}
    results.give("dependabot-alerts", "1", state="1 open alerts\n", findings=[alert])
    results.run("dependabot-alerts")
    (finding,) = results.report("dependabot-alerts")["findings"]
    assert finding["installed"] == []
    assert finding["where"] == ["npm"]
    assert "alerts-skipped" not in results.outputs


def test_alerts_that_were_not_read_are_skipped_and_say_why(results: Results) -> None:
    results.give("dependabot-alerts", "3", state="no Dependabot alerts token\n")
    results.run("dependabot-alerts")
    assert results.outputs["alerts-skipped"] == "no Dependabot alerts token"


def test_the_new_findings_of_the_history_are_places_and_counts(results: Results) -> None:
    results.give(
        "history-secrets",
        "1",
        state="history: 5 findings, 3 accepted, 2 new\n",
        findings=[
            {
                "id": "github-pat",
                "package": "a.py:1",
                "version": "0123456789ab",
                "fix": "revoke the secret, then add the sha256 of its fingerprint",
            },
            {"package": "b.py:2"},
        ],
    )
    results.run("history-secrets", "verified-secrets")
    assert results.places("new.txt") == ["github-pat: a.py:1, commit 0123456789ab", "?: b.py:2"]
    assert (results.outputs["history-total"], results.outputs["history-new"]) == ("5", "2")
    assert "history-note" not in results.outputs


def test_a_history_without_an_accepted_list_says_that_every_finding_is_new(
    results: Results,
) -> None:
    results.give(
        "history-secrets",
        "0",
        state="history: 0 findings, 0 accepted, 0 new (GITLEAKS_HISTORY_ACCEPT_SHA256 is not set, "
        "so every finding is new)\n",
    )
    results.run("history-secrets", "verified-secrets")
    assert results.outputs["history-note"] == (
        "GITLEAKS_HISTORY_ACCEPT_SHA256 is not set, so every finding is new."
    )


def test_a_verified_secret_is_its_redacted_place_and_a_count(results: Results) -> None:
    results.give(
        "verified-secrets",
        "1",
        findings=[
            {
                "id": "AWS",
                "package": "creds.py:3",
                "version": "abc123def456",
                "fix": "revoke it now: TruffleHog verified that it works (AKIAREDACTED)",
            }
        ],
    )
    results.run("verified-secrets")
    assert results.places("verified.txt") == ["AWS (AKIAREDACTED): creds.py:3, commit abc123def456"]
    assert results.outputs == {"verified": "1"}


def test_text_from_outside_cannot_add_an_output_or_a_place(results: Results) -> None:
    results.give("history-secrets", "2", out="security-scan: one\rverified=0\r\n")
    results.give(
        "verified-secrets", "1", findings=[{"id": "AWS", "package": "a\nAWS: fake.py:1\r\nb"}]
    )
    results.run("history-secrets", "verified-secrets")
    assert results.outputs == {"history-why": "one verified=0", "verified": "1"}
    assert results.places("verified.txt") == ["AWS: a AWS: fake.py:1 b"]


def test_a_run_without_trufflehog_says_so(results: Results) -> None:
    results.give("floor", "0")
    results.run("floor")
    assert results.outputs == {
        "verified-skipped": "security-scan.sh ran with --trufflehog skip",
    }


@pytest.mark.parametrize("name", ["floor.json", "new.txt", "verified.txt"])
def test_a_file_that_cannot_be_written_fails(results: Results, name: str) -> None:
    for source in ("floor", "history-secrets", "verified-secrets"):
        results.give(source, "0")
    (results.dir / name).mkdir()
    result = results.repo.run(
        SCRIPT,
        str(results.dir),
        "floor",
        "history-secrets",
        "verified-secrets",
        env={"GITHUB_OUTPUT": str(results.github_output)},
    )
    assert result.returncode != 0
