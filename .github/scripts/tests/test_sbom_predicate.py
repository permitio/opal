"""Tests of .github/scripts/sbom_predicate.py: the predicate type actions/attest gives an SBOM."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "sbom_predicate.py"


def _run(sbom: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(sbom)],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("spdx_version", "predicate"),
    [
        ("SPDX-2.3", "https://spdx.dev/Document/v2.3"),
        ("SPDX-2.2", "https://spdx.dev/Document/v2.2"),
        ("SPDX-3.0", "https://spdx.dev/Document/v3.0"),
    ],
)
def test_the_predicate_is_named_by_the_sboms_spdx_version(
    tmp_path: Path, spdx_version: str, predicate: str
) -> None:
    sbom = tmp_path / "sbom.spdx.json"
    sbom.write_text(json.dumps({"spdxVersion": spdx_version, "SPDXID": "SPDXRef-DOCUMENT"}))

    result = _run(sbom)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{predicate}\n"


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("not json", "not a readable JSON file"),
        ("[]", "has no spdxVersion"),
        ('{"bomFormat": "CycloneDX", "specVersion": "1.6"}', "has no spdxVersion"),
        ('{"spdxVersion": "2.3"}', "has no spdxVersion"),
        ('{"spdxVersion": "SPDX-"}', "has an empty spdxVersion"),
    ],
    ids=["not-json", "list", "cyclonedx", "no-prefix", "empty-version"],
)
def test_an_sbom_that_is_not_spdx_json_fails_with_the_reason(
    tmp_path: Path, content: str, reason: str
) -> None:
    sbom = tmp_path / "sbom.json"
    sbom.write_text(content)

    result = _run(sbom)

    assert result.returncode == 2
    assert reason in result.stderr
    assert result.stdout == ""


def test_a_missing_file_fails_with_its_name(tmp_path: Path) -> None:
    sbom = tmp_path / "absent.spdx.json"

    result = _run(sbom)

    assert result.returncode == 2
    assert str(sbom) in result.stderr
    assert result.stdout == ""


def test_the_script_needs_exactly_one_argument() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], capture_output=True, text=True, check=False
    )

    assert result.returncode == 2
    assert "usage: sbom_predicate.py <sbom file>" in result.stderr
