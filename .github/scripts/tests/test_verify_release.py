"""Tests of .github/scripts/verify_release.py: image index, provenance and SBOM checks.

They also cover the package checks (PyPI holds exactly the built files, byte for byte, each with
its PyPI attestation) and the exit codes.

Each test runs the script in a throwaway copy of the repository where
docker and curl are fakes: ``docker buildx imagetools inspect`` prints the
manifest, provenance and SBOM the test wrote, shaped as BuildKit's, and curl
answers each URL with the body and status the test wrote. No test uses the
network. A wait that runs out, or whose pauses are the script's own, runs in this process, on a
clock that moves only when the script sleeps (FakeClock).
"""

import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from conftest import ScriptRun, ThrowawayRepo

SPEC = importlib.util.spec_from_file_location(
    "verify_release", Path(__file__).resolve().parents[1] / "verify_release.py"
)
assert SPEC is not None
assert SPEC.loader is not None
verify_release = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = verify_release
SPEC.loader.exec_module(verify_release)

SCRIPT = ".github/scripts/verify_release.py"
IMAGE = "permitio/opal-server@sha256:" + "a" * 64
COMMIT = "1" * 40
REPOSITORY = "permitio/opal"
BOTH = ("linux/amd64", "linux/arm64")
PUBLISHER = {
    "kind": "GitHub",
    "repository": REPOSITORY,
    "workflow": "on_release.yml",
    "environment": "pypi",
}

# FAKE_INSPECT_FAILS is how many of the first inspects fail.
FAKE_DOCKER = r"""set -euo pipefail
printf '%s\n' "$*" >>"$FAKE_DIR/docker.log"
[[ $1 == buildx && $2 == imagetools && $3 == inspect ]] || exit 99
calls=$(wc -l <"$FAKE_DIR/docker.log")
((calls > ${FAKE_INSPECT_FAILS:-0})) || { echo "ERROR: $4: not found" >&2; exit 1; }
[[ -z ${FAKE_INSPECT_HANGS:-} ]] || exec sleep 30
cat -- "$FAKE_DIR/inspect.json"
"""

# The fake curl answers the URL, its last argument, from FAKE_DIR/urls/<sha256 of the URL>: a
# file holding the status on its first line and the body after it, or 404 without one. Answers
# queued in <key>.1, <key>.2 and so on come first, one per call, each removed once given. It
# writes the body to --output's file, or else to stdout, then --write-out with %{http_code} filled
# in. A <key>.retried file is an answer curl retried before that one: as real curl does, it leaves
# the retried body on stdout, which it cannot take back, but not in an --output file, which it
# truncates before the next try. With FAKE_PRINTED, the file the script's stdout goes to, each call
# first copies what the script has printed so far to FAKE_DIR/printed-at-last-read.
FAKE_CURL = r"""set -euo pipefail
url=${*: -1}
output=
format=
while (($#)); do
  case $1 in
    --output) output=$2; shift ;;
    --write-out) format=$2; shift ;;
  esac
  shift
done
printf '%s\n' "$url" >>"$FAKE_DIR/curl.log"
[[ -z ${FAKE_PRINTED:-} ]] || cp -- "$FAKE_PRINTED" "$FAKE_DIR/printed-at-last-read"
[[ -z ${FAKE_CURL_FAILS:-} ]] || { echo "curl: (6) Could not resolve host" >&2; exit 6; }
[[ -z ${FAKE_CURL_NO_STATUS:-} ]] || { printf 'body only'; exit 0; }
key=$(printf '%s' "$url" | shasum -a 256 | cut -d' ' -f1)
answer=$FAKE_DIR/urls/$key
given=$answer
queued=("$answer".[0-9])
[[ ! -f ${queued[0]} ]] || given=${queued[0]}
status=404
body='Not Found'
if [[ -f $given ]]; then
  status=$(head -n 1 -- "$given")
  body=$(tail -n +2 -- "$given")
fi
[[ $given == "$answer" ]] || rm -- "$given"
if [[ -f $answer.retried && -z $output ]]; then
  tail -n +2 -- "$answer.retried"
fi
if [[ -n $output ]]; then
  printf '%s' "$body" >"$output"
else
  printf '%s' "$body"
fi
printf '%s' "${format//'%{http_code}'/$status}"
"""

# Runs the command it is given with its stdout going to the file FAKE_PRINTED names.
PRINT_TO_FILE = "print-to-file.sh"
PRINT_TO_FILE_BODY = '#!/usr/bin/env bash\nexec "$@" >"$FAKE_PRINTED"\n'


def provenance(
    target: str = "server",
    commit: str | None = COMMIT,
    source: str = "https://github.com/permitio/opal.git",
) -> dict[str, Any]:
    """One platform's provenance, as imagetools prints it for BuildKit's SLSA v1."""
    vcs = {"revision": commit, "source": source}
    return {
        "SLSA": {
            "buildDefinition": {
                "externalParameters": {
                    "request": {
                        "args": {"target": target, "source": "docker/dockerfile"},
                    },
                }
            },
            "runDetails": {
                "metadata": {
                    "buildkit_metadata": {"vcs": vcs},
                },
            },
        }
    }


def sbom(*names: str) -> dict[str, Any]:
    """One platform's SBOM: BuildKit's root entry and the named packages."""
    packages = [{"name": "/", "SPDXID": "SPDXRef-DocumentRoot-Directory-sbom"}]
    packages += [{"name": name, "SPDXID": f"SPDXRef-Package-{name}"} for name in names]
    return {"SPDX": {"packages": packages}}


def manifest(*platforms: str) -> dict[str, Any]:
    """An index of the platforms' images, each with its attestation manifest."""
    entries = []
    for platform in platforms:
        os_name, architecture = platform.split("/")
        entries.append({"platform": {"os": os_name, "architecture": architecture}})
        entries.append(
            {
                "platform": {"os": "unknown", "architecture": "unknown"},
                "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
            }
        )
    return {
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": entries,
    }


def content_of(name: str) -> str:
    """The bytes of a package file in a test: its name, so each file's sha256 differs."""
    return f"the bytes of {name}"


def sha256_of(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def file_url(name: str) -> str:
    """Where PyPI's JSON says a file is served from."""
    return f"https://files.pythonhosted.org/packages/ab/cd/{name}"


def pypi_entry(name: str, content: str) -> dict[str, Any]:
    """One file of PyPI's JSON for a version: its name, URL and digests."""
    return {
        "filename": name,
        "url": file_url(name),
        "digests": {"md5": "0" * 32, "sha256": sha256_of(content)},
    }


class Verify:
    """A throwaway repository with verify_release.py and fakes of docker and curl."""

    def __init__(self, repo: ThrowawayRepo, tmp_path: Path) -> None:
        self.repo = repo
        self.dir = tmp_path / "fake"
        self.built = tmp_path / "built"
        (self.dir / "urls").mkdir(parents=True)
        repo.copy(SCRIPT)
        repo.write(PRINT_TO_FILE, PRINT_TO_FILE_BODY, executable=True)
        repo.stub("docker", FAKE_DOCKER)
        repo.stub("curl", FAKE_CURL)
        self.image(
            {p: provenance() for p in BOTH},
            {p: sbom("opal-common", "pygit2") for p in BOTH},
        )

    def image(
        self,
        provenance_json: dict[str, Any],
        sbom_json: dict[str, Any],
        platforms: tuple[str, ...] = BOTH,
    ) -> None:
        self.inspected(
            {
                "manifest": manifest(*platforms),
                "provenance": provenance_json,
                "sbom": sbom_json,
            }
        )

    def inspected(self, content: str | dict[str, Any]) -> None:
        text = content if isinstance(content, str) else json.dumps(content)
        (self.dir / "inspect.json").write_text(text)

    def answer(
        self,
        url: str,
        status: int,
        body: str | dict[str, Any],
        suffix: str = "",
    ) -> None:
        key = hashlib.sha256(url.encode()).hexdigest()
        text = body if isinstance(body, str) else json.dumps(body)
        (self.dir / "urls" / f"{key}{suffix}").write_text(f"{status}\n{text}")

    def retried(self, url: str, status: int, body: str | dict[str, Any]) -> None:
        """An answer curl retried before the one ``answer`` wrote for the URL."""
        self.answer(url, status, body, suffix=".retried")

    def first(self, url: str, *answers: tuple[int, str | dict[str, Any]]) -> None:
        """Answers that come one per read before the one ``answer`` wrote, as PyPI catches up."""
        for number, (status, body) in enumerate(answers, start=1):
            self.answer(url, status, body, suffix=f".{number}")

    def published(
        self,
        project: str,
        version: str,
        files: list[str],
        publisher: dict[str, str] = PUBLISHER,
    ) -> None:
        """Each file built by the release, and on PyPI with its bytes and its attestation."""
        self.answer(
            f"https://pypi.org/pypi/{project}/{version}/json",
            200,
            {"urls": [pypi_entry(name, content_of(name)) for name in files]},
        )
        for name in files:
            self.build(project, name)
            self.answer(file_url(name), 200, content_of(name))
            self.answer(
                f"https://pypi.org/integrity/{project}/{version}/{name}/provenance",
                200,
                {"version": 1, "attestation_bundles": [{"publisher": publisher}]},
            )

    def build(self, project: str, name: str, content: str | None = None) -> Path:
        """A file of the project that the release built, under <built>/<project>/dist/."""
        path = self.built / project / "dist" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content_of(name) if content is None else content)
        return path

    def run(self, *args: str, path: str | None = None, **env: str) -> ScriptRun:
        """Run the script; with FAKE_PRINTED set, its stdout goes to that file, not to a pipe."""
        script = SCRIPT
        if "FAKE_PRINTED" in env:
            script, args = PRINT_TO_FILE, (SCRIPT, *args)
        return self.repo.run(
            script,
            *args,
            env={"FAKE_DIR": str(self.dir), **env},
            path=path,
        )

    def image_args(
        self, target: str = "server", commit: str = COMMIT, image: str = IMAGE
    ) -> list[str]:
        args = ["image", image, "--target", target, "--commit", commit]
        return [*args, "--repository", REPOSITORY]

    def run_image(
        self,
        target: str = "server",
        commit: str = COMMIT,
        image: str = IMAGE,
        **env: str,
    ) -> ScriptRun:
        return self.run(*self.image_args(target, commit, image), **env)

    def packages_args(
        self, *projects: str, version: str = "0.10.0", wait: tuple[str, ...] = ()
    ) -> list[str]:
        args = ["packages", version]
        for project in projects:
            args += ["--project", project]
        args += ["--built", str(self.built)]
        args += ["--repository", REPOSITORY, "--workflow", "on_release.yml"]
        args += ["--environment", "pypi", *wait]
        return args

    def run_packages(
        self,
        *projects: str,
        version: str = "0.10.0",
        wait: tuple[str, ...] = (),
        **env: str,
    ) -> ScriptRun:
        return self.run(*self.packages_args(*projects, version=version, wait=wait), **env)

    def logged(self, name: str) -> list[str]:
        path = self.dir / name
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def verify(throwaway_repo: ThrowawayRepo, tmp_path: Path) -> Verify:
    return Verify(throwaway_repo, tmp_path)


class FakeClock:
    """The script's ``time`` module: its clock moves only when the script sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert len(self.slept) < 100, "the wait never ended"
        self.slept.append(seconds)
        self.now += seconds


def run_on_a_clock(
    verify: Verify, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> tuple[int, FakeClock]:
    """Run the script's main in this process on a FakeClock; its exit code, and the clock.

    What it prints goes to the test's captured stdout.
    """
    clock = FakeClock()
    monkeypatch.setattr(verify_release, "time", clock)
    monkeypatch.setenv("PATH", f"{verify.repo.stubs}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DIR", str(verify.dir))
    exit_code = verify_release.main(args)
    assert isinstance(exit_code, int)
    return exit_code, clock


def test_an_index_with_its_provenance_and_sbom_passes_after_one_read(
    verify: Verify,
) -> None:
    result = verify.run_image()

    assert result.returncode == 0, result.output
    assert result.stdout.strip() == f"verify-release: {IMAGE}: PASS"
    (inspected,) = verify.logged("docker.log")
    assert inspected.startswith(f"buildx imagetools inspect {IMAGE} --format ")


@pytest.mark.parametrize(
    "image",
    [
        pytest.param("permitio/opal-server:0.10.0", id="a tag"),
        pytest.param("permitio/opal-server@sha256:abc", id="a short digest"),
    ],
)
def test_an_image_not_named_by_digest_is_refused(verify: Verify, image: str) -> None:
    result = verify.run_image(image=image)

    assert result.returncode == 2
    assert "does not name an image by digest" in result.stderr
    assert verify.logged("docker.log") == []


@pytest.mark.parametrize(
    ("arm64", "problem"),
    [
        pytest.param(
            provenance(commit="2" * 40),
            f"linux/arm64: built from revision '{'2' * 40}', not {COMMIT}",
            id="another commit",
        ),
        pytest.param(
            provenance(commit=COMMIT[:12]),
            f"linux/arm64: built from revision '{COMMIT[:12]}', not {COMMIT}",
            id="a prefix of the commit",
        ),
        pytest.param(
            provenance(commit=COMMIT + "x"),
            f"linux/arm64: built from revision '{COMMIT}x', not {COMMIT}",
            id="the commit and more",
        ),
        pytest.param(
            provenance(commit=f"{COMMIT}-dirty"),
            f"linux/arm64: built from revision '{COMMIT}-dirty', not {COMMIT}",
            id="a dirty revision",
        ),
        pytest.param(
            provenance(commit=None),
            f"linux/arm64: built from revision None, not {COMMIT}",
            id="no revision",
        ),
        pytest.param(
            provenance(target="client"),
            "linux/arm64: built for target 'client', not server",
            id="another target",
        ),
        pytest.param(
            provenance(target="server-test"),
            "linux/arm64: built for target 'server-test', not server",
            id="a target that starts with the target",
        ),
        pytest.param(
            provenance(source="https://github.com/someone/opal.git"),
            "linux/arm64: built from 'https://github.com/someone/opal.git', not permitio/opal",
            id="another repository",
        ),
        pytest.param(
            provenance(source="https://github.com/permitio/opal-evil"),
            "linux/arm64: built from 'https://github.com/permitio/opal-evil', not permitio/opal",
            id="a repository that starts with the repository",
        ),
        pytest.param({}, "linux/arm64: no SLSA provenance", id="no provenance"),
        pytest.param(
            {"SLSA": {"buildDefinition": {}}},
            "linux/arm64: the provenance has no VCS source or build args",
            id="a provenance without the fields",
        ),
        pytest.param(
            {
                "SLSA": {
                    **provenance()["SLSA"],
                    "runDetails": {"metadata": {"buildkit_metadata": {"vcs": "x"}}},
                }
            },
            "linux/arm64: the provenance has no VCS source or build args",
            id="a vcs that is not an object",
        ),
    ],
)
def test_an_index_whose_provenance_names_something_else_fails(
    verify: Verify, arm64: dict[str, Any], problem: str
) -> None:
    verify.image(
        {"linux/amd64": provenance(), "linux/arm64": arm64},
        {p: sbom("opal-common") for p in BOTH},
    )

    result = verify.run_image()

    assert result.returncode == 1, result.output
    assert f"verify-release: {IMAGE}: {problem}" in result.stdout
    assert "linux/amd64" not in result.stdout
    assert result.stdout.splitlines()[-1] == f"verify-release: {IMAGE}: FAIL"


def test_a_client_image_does_not_pass_for_a_client_standalone_target(
    verify: Verify,
) -> None:
    verify.image(
        {p: provenance(target="client") for p in BOTH},
        {p: sbom("opal-common") for p in BOTH},
    )

    result = verify.run_image(target="client-standalone")

    assert result.returncode == 1
    assert "built for target 'client', not client-standalone" in result.stdout


@pytest.mark.parametrize(
    ("amd64", "problem"),
    [
        pytest.param({}, "no SPDX SBOM", id="no SBOM"),
        pytest.param(
            sbom(),
            "the SPDX SBOM does not list opal-common",
            id="the root only",
        ),
        pytest.param(
            sbom("pygit2"),
            "the SPDX SBOM does not list opal-common",
            id="no opal-common",
        ),
        pytest.param(
            {"SPDX": {"packages": "x"}},
            "no SPDX SBOM",
            id="packages not a list",
        ),
    ],
)
def test_an_index_without_an_sbom_of_opal_fails(
    verify: Verify, amd64: dict[str, Any], problem: str
) -> None:
    verify.image(
        {p: provenance() for p in BOTH},
        {"linux/amd64": amd64, "linux/arm64": sbom("opal-common")},
    )

    result = verify.run_image()

    assert result.returncode == 1
    assert f"linux/amd64: {problem}" in result.stdout


@pytest.mark.parametrize(
    "platforms",
    [
        pytest.param(("linux/amd64",), id="one platform"),
        pytest.param((*BOTH, "linux/s390x"), id="an unattested third platform"),
    ],
)
def test_an_index_of_other_platforms_fails(
    verify: Verify,
    platforms: tuple[str, ...],
) -> None:
    verify.image(
        {p: provenance() for p in BOTH},
        {p: sbom("opal-common") for p in BOTH},
        platforms,
    )

    result = verify.run_image()

    assert result.returncode == 1
    assert "not exactly ['linux/amd64', 'linux/arm64']" in result.stdout


@pytest.mark.parametrize(
    ("content", "message"),
    [
        pytest.param("not json", "something other than JSON", id="not JSON"),
        pytest.param("[]", "did not print the manifest", id="not an object"),
        pytest.param(
            {"manifest": {}, "provenance": {}, "sbom": {}},
            "is not an image index",
            id="not an index",
        ),
        pytest.param(
            {
                "manifest": {"manifests": [{"digest": "x"}]},
                "provenance": {},
                "sbom": {},
            },
            "without a platform",
            id="an entry without a platform",
        ),
    ],
)
def test_an_answer_that_is_not_an_image_index_did_not_run_and_is_read_once(
    verify: Verify, content: str | dict[str, Any], message: str
) -> None:
    verify.inspected(content)

    result = verify.run_image()

    assert result.returncode == 2
    assert "DID NOT RUN" in result.stdout
    assert message in result.stdout
    assert len(verify.logged("docker.log")) == 1


def test_an_index_the_registry_does_not_serve_at_first_passes_once_it_does(
    verify: Verify, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAKE_INSPECT_FAILS", "2")

    returncode, clock = run_on_a_clock(verify, monkeypatch, verify.image_args())

    again = f"docker exited 1 on {IMAGE}: ERROR: {IMAGE}: not found; checking again in 10 s"
    assert capsys.readouterr().out.splitlines() == [
        f"verify-release: {IMAGE}: {again}",
        f"verify-release: {IMAGE}: {again}",
        f"verify-release: {IMAGE}: PASS",
    ]
    assert returncode == 0
    assert clock.slept == [10, 10]


def test_an_index_the_registry_never_serves_did_not_run(
    verify: Verify, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAKE_INSPECT_FAILS", "100")

    returncode, _ = run_on_a_clock(verify, monkeypatch, verify.image_args())

    assert returncode == 2
    assert "DID NOT RUN: docker exited 1" in capsys.readouterr().out.splitlines()[-1]
    assert len(verify.logged("docker.log")) == 3


def test_a_missing_tool_did_not_run(
    verify: Verify, throwaway_repo: ThrowawayRepo, tmp_path: Path
) -> None:
    (throwaway_repo.stubs / "docker").rename(tmp_path / "docker-moved-away")

    result = verify.run(
        "image",
        IMAGE,
        "--target",
        "server",
        "--commit",
        COMMIT,
        "--repository",
        REPOSITORY,
        path=throwaway_repo.path_with_only("python3"),
    )

    assert result.returncode == 2
    assert "docker did not run" in result.stdout


def test_a_tool_that_hangs_did_not_run(verify: Verify) -> None:
    # Real time: subprocess.run's own timeout kills the hung docker, and no fake clock reaches it.
    verify.repo.write(
        SCRIPT,
        (verify.repo.root / SCRIPT)
        .read_text()
        .replace("TIMEOUT_SECONDS = 120", "TIMEOUT_SECONDS = 1"),
        executable=True,
    )

    result = verify.run_image(FAKE_INSPECT_HANGS="1")

    assert result.returncode == 2
    assert "docker timed out after 1 s" in result.stdout


def test_packages_attested_by_this_workflow_pass(verify: Verify) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl", "a.tar.gz"])
    verify.published("opal-server", "0.10.0", ["b.whl"])

    result = verify.run_packages("opal-common", "opal-server")

    assert result.returncode == 0, result.output
    assert result.stdout.strip() == "verify-release: version 0.10.0: PASS"


@pytest.mark.parametrize(
    "publisher",
    [
        pytest.param({**PUBLISHER, "workflow": "other.yml"}, id="another workflow"),
        pytest.param({**PUBLISHER, "environment": "other"}, id="another environment"),
        pytest.param({**PUBLISHER, "repository": "fork/opal"}, id="another repository"),
        pytest.param({**PUBLISHER, "kind": "GitLab"}, id="another kind"),
    ],
)
def test_a_package_attested_by_someone_else_fails(
    verify: Verify, publisher: dict[str, str]
) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"], publisher=publisher)

    result = verify.run_packages("opal-common")

    assert result.returncode == 1
    assert "a.whl: no attestation from" in result.stdout


def test_a_file_with_another_bundle_besides_this_workflows_passes(
    verify: Verify,
) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.answer(
        "https://pypi.org/integrity/opal-common/0.10.0/a.whl/provenance",
        200,
        {
            "attestation_bundles": [
                {"publisher": {**PUBLISHER, "workflow": "other.yml"}},
                {"publisher": PUBLISHER},
            ]
        },
    )

    assert verify.run_packages("opal-common").returncode == 0


def test_the_second_file_without_provenance_fails(verify: Verify) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl", "a.tar.gz"])
    verify.answer(
        "https://pypi.org/integrity/opal-common/0.10.0/a.tar.gz/provenance",
        404,
        "Not Found",
    )

    result = verify.run_packages("opal-common")

    assert result.returncode == 1
    assert "a.tar.gz: no provenance on PyPI (HTTP 404)" in result.stdout
    assert "a.whl" not in result.stdout


def test_the_second_project_that_is_not_on_pypi_fails(verify: Verify) -> None:
    """Without --wait, PyPI is read once."""
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.build("opal-client", "c.whl")

    result = verify.run_packages("opal-common", "opal-client")

    assert result.returncode == 1
    message = "opal-client 0.10.0: not on PyPI (HTTP 404); is it published?"
    assert message in result.stdout
    assert verify.logged("curl.log").count("https://pypi.org/pypi/opal-client/0.10.0/json") == 1


def test_a_version_without_files_fails(verify: Verify) -> None:
    verify.published("opal-common", "0.10.0", [])
    verify.build("opal-common", "a.whl")

    result = verify.run_packages("opal-common")

    assert result.returncode == 1
    assert "PyPI lists no files" in result.stdout


def test_a_file_whose_bytes_on_pypi_are_not_the_built_ones_fails(verify: Verify) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl", "a.tar.gz"])
    verify.answer(file_url("a.whl"), 200, "other bytes")

    result = verify.run_packages("opal-common")

    assert result.returncode == 1
    built = sha256_of(content_of("a.whl"))
    expected = f"a.whl: PyPI serves sha256 {sha256_of('other bytes')}, this run built {built}"
    assert f"verify-release: version 0.10.0: {expected}" in result.stdout
    assert "a.tar.gz" not in result.stdout


def test_a_file_whose_listed_sha256_is_not_the_built_ones_fails(verify: Verify) -> None:
    """PyPI's JSON gives the digest that a lock records and pip checks with --require-hashes."""
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.answer(
        "https://pypi.org/pypi/opal-common/0.10.0/json",
        200,
        {"urls": [pypi_entry("a.whl", "other bytes")]},
    )

    result = verify.run_packages("opal-common")

    assert result.returncode == 1
    built = sha256_of(content_of("a.whl"))
    expected = f"a.whl: PyPI lists sha256 {sha256_of('other bytes')}, this run built {built}"
    assert expected in result.stdout
    assert "PyPI serves" not in result.stdout


def test_a_file_built_by_another_run_fails(verify: Verify) -> None:
    """A re-run of every job builds new files, whose bytes differ from the published ones."""
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.build("opal-common", "a.whl", "the bytes of a later build")

    result = verify.run_packages("opal-common")

    assert result.returncode == 1
    assert "a.whl: PyPI lists sha256" in result.stdout
    assert "a.whl: PyPI serves sha256" in result.stdout


def test_a_built_file_that_is_not_on_pypi_fails(verify: Verify) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.build("opal-common", "a.tar.gz")

    result = verify.run_packages("opal-common")

    assert result.returncode == 1
    assert "a.tar.gz: built by this run, not on PyPI" in result.stdout
    assert "a.whl" not in result.stdout


def test_a_file_on_pypi_that_was_not_built_fails(verify: Verify) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl", "extra.whl"])
    (verify.built / "opal-common" / "dist" / "extra.whl").unlink()

    result = verify.run_packages("opal-common")

    assert result.returncode == 1
    assert "extra.whl: on PyPI, not built by this run" in result.stdout
    assert "version 0.10.0: a.whl:" not in result.stdout


def test_a_listed_file_that_pypi_does_not_serve_fails(verify: Verify) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.answer(file_url("a.whl"), 404, "Not Found")

    result = verify.run_packages("opal-common")

    assert result.returncode == 1
    assert f"a.whl: PyPI does not serve it (HTTP 404 from {file_url('a.whl')})" in result.stdout


def test_each_file_is_downloaded_from_pypi(verify: Verify) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl", "a.tar.gz"])

    assert verify.run_packages("opal-common").returncode == 0
    assert {file_url("a.whl"), file_url("a.tar.gz")} <= set(verify.logged("curl.log"))


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://example.com/a.whl", id="another host"),
        pytest.param("http://files.pythonhosted.org/packages/a.whl", id="http"),
        pytest.param("https://files.pythonhosted.org.example.com/a.whl", id="a longer host"),
        pytest.param(None, id="no URL"),
    ],
)
def test_a_file_served_from_elsewhere_did_not_run_and_is_not_fetched(
    verify: Verify, url: str | None
) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.answer(
        "https://pypi.org/pypi/opal-common/0.10.0/json",
        200,
        {"urls": [{**pypi_entry("a.whl", content_of("a.whl")), "url": url}]},
    )

    result = verify.run_packages("opal-common")

    assert result.returncode == 2
    assert "not from https://files.pythonhosted.org/" in result.stdout
    assert all(logged.startswith("https://pypi.org/") for logged in verify.logged("curl.log"))


def test_a_file_without_a_sha256_in_pypis_json_did_not_run(verify: Verify) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.answer(
        "https://pypi.org/pypi/opal-common/0.10.0/json",
        200,
        {"urls": [{**pypi_entry("a.whl", content_of("a.whl")), "digests": {"md5": "0" * 32}}]},
    )

    result = verify.run_packages("opal-common")

    assert result.returncode == 2
    assert "lists no files" in result.stdout


def test_a_download_that_pypi_answers_with_an_error_did_not_run(verify: Verify) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.answer(file_url("a.whl"), 503, "Service Unavailable")

    result = verify.run_packages("opal-common")

    assert result.returncode == 2
    assert f"{file_url('a.whl')} answered HTTP 503" in result.stdout


def test_a_project_without_built_files_did_not_run_and_asks_pypi_nothing(
    verify: Verify,
) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"])

    result = verify.run_packages("opal-client")

    assert result.returncode == 2
    assert f"no built file of opal-client in {verify.built / 'opal-client' / 'dist'}" in (
        result.stdout
    )
    assert verify.logged("curl.log") == []


@pytest.mark.parametrize(
    ("url", "status", "body", "message"),
    [
        pytest.param(
            "https://pypi.org/pypi/opal-common/0.10.0/json",
            200,
            "not json",
            "answered with something other than JSON",
            id="not JSON",
        ),
        pytest.param(
            "https://pypi.org/pypi/opal-common/0.10.0/json",
            200,
            {"files": []},
            "lists no files",
            id="no urls",
        ),
        pytest.param(
            "https://pypi.org/pypi/opal-common/0.10.0/json",
            503,
            "Service Unavailable",
            "answered HTTP 503",
            id="a server error",
        ),
        pytest.param(
            "https://pypi.org/integrity/opal-common/0.10.0/a.whl/provenance",
            200,
            {"bundles": []},
            "is not PyPI's",
            id="an integrity body that is not PyPI's",
        ),
        pytest.param(
            "https://pypi.org/integrity/opal-common/0.10.0/a.whl/provenance",
            429,
            "Too Many Requests",
            "answered HTTP 429",
            id="rate limited",
        ),
    ],
)
def test_pypi_answers_that_are_not_pypi_did_not_run(
    verify: Verify, url: str, status: int, body: str | dict[str, Any], message: str
) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.answer(url, status, body)

    result = verify.run_packages("opal-common")

    assert result.returncode == 2
    assert message in result.stdout


@pytest.mark.parametrize(
    ("status", "body"),
    [
        pytest.param(503, "<html>Service Unavailable</html>", id="a server error"),
        pytest.param(429, "Too Many Requests", id="rate limited"),
    ],
)
@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://pypi.org/pypi/opal-common/0.10.0/json", id="the release"),
        pytest.param(
            "https://pypi.org/integrity/opal-common/0.10.0/a.whl/provenance",
            id="a file's provenance",
        ),
    ],
)
def test_an_answer_that_passes_after_curl_retried_an_error_passes(
    verify: Verify, url: str, status: int, body: str
) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.retried(url, status, body)

    result = verify.run_packages("opal-common")

    assert result.returncode == 0, result.output
    assert result.stdout.strip() == "verify-release: version 0.10.0: PASS"


RELEASE_JSON = "https://pypi.org/pypi/opal-common/0.10.0/json"
# A wait that does not run out: the reads end once PyPI has the files.
WAIT = ("--wait", "3600", "--interval", "0.05")
# On a FakeClock: reads at 0, 15 and 30 seconds.
WAIT_ON_A_CLOCK = ("--wait", "30", "--interval", "15")


def run_packages_on_a_clock(
    verify: Verify, monkeypatch: pytest.MonkeyPatch, *projects: str
) -> tuple[int, FakeClock]:
    """Run the packages check with WAIT_ON_A_CLOCK, as ``run_on_a_clock`` does."""
    args = verify.packages_args(*projects, wait=WAIT_ON_A_CLOCK)
    return run_on_a_clock(verify, monkeypatch, args)


def provenance_url(name: str) -> str:
    return f"https://pypi.org/integrity/opal-common/0.10.0/{name}/provenance"


@pytest.mark.parametrize(
    ("url", "lagging"),
    [
        pytest.param(RELEASE_JSON, (404, "Not Found"), id="the version"),
        pytest.param(
            RELEASE_JSON,
            (200, {"urls": [pypi_entry("a.whl", content_of("a.whl"))]}),
            id="a file of the version",
        ),
        pytest.param(file_url("a.tar.gz"), (404, "Not Found"), id="a download"),
        pytest.param(provenance_url("a.tar.gz"), (404, "Not Found"), id="a provenance"),
    ],
)
def test_a_project_pypi_does_not_have_in_full_yet_passes_once_it_does(
    verify: Verify, url: str, lagging: tuple[int, str | dict[str, Any]]
) -> None:
    """PyPI can answer 404, or list part of the files, for a while after the upload."""
    verify.published("opal-common", "0.10.0", ["a.whl", "a.tar.gz"])
    verify.first(url, lagging, lagging)

    result = verify.run_packages("opal-common", wait=WAIT)

    assert result.returncode == 0, result.output
    assert result.stdout.splitlines()[-1] == "verify-release: version 0.10.0: PASS"
    assert result.stdout.count("PyPI does not have every file of opal-common yet") == 2
    assert verify.logged("curl.log").count(RELEASE_JSON) == 3


def test_a_line_of_the_wait_reaches_the_log_before_the_next_read(verify: Verify) -> None:
    """The step's log shows the wait while it lasts, not only once the script exits.

    Python buffers what it prints to a pipe or a file, as the runner's log is; the fake curl's
    copy at the last read shows what had left the script by then.
    """
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.first(RELEASE_JSON, (404, "Not Found"))
    printed = verify.dir / "printed"

    result = verify.run_packages("opal-common", wait=WAIT, FAKE_PRINTED=str(printed))

    assert result.returncode == 0, result.output + printed.read_text()
    seen = (verify.dir / "printed-at-last-read").read_text()
    assert "PyPI does not have every file of opal-common yet" in seen
    assert printed.read_text().splitlines()[-1] == "verify-release: version 0.10.0: PASS"


def test_a_file_pypi_still_does_not_have_when_the_wait_is_over_fails(
    verify: Verify, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.build("opal-common", "a.tar.gz")

    returncode, clock = run_packages_on_a_clock(verify, monkeypatch, "opal-common")

    stdout = capsys.readouterr().out
    assert returncode == 1
    assert "verify-release: version 0.10.0: a.tar.gz: built by this run, not on PyPI" in stdout
    assert stdout.splitlines()[-1] == "verify-release: version 0.10.0: FAIL"
    assert verify.logged("curl.log").count(RELEASE_JSON) == 3
    assert clock.slept == [15, 15]


@pytest.mark.parametrize(
    "url",
    [
        pytest.param(RELEASE_JSON, id="the version"),
        pytest.param(file_url("a.whl"), id="a download"),
        pytest.param(provenance_url("a.whl"), id="a provenance"),
    ],
)
def test_a_project_pypi_could_not_answer_for_passes_once_it_does(
    verify: Verify,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    url: str,
) -> None:
    """A rate limit or a server error that outlasts curl's own retries uses the wait too."""
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.first(url, (429, "Too Many Requests"), (503, "Service Unavailable"))

    returncode, clock = run_packages_on_a_clock(verify, monkeypatch, "opal-common")

    assert capsys.readouterr().out.splitlines() == [
        f"verify-release: version 0.10.0: {url} answered HTTP 429; checking again in 15 s",
        f"verify-release: version 0.10.0: {url} answered HTTP 503; checking again in 15 s",
        "verify-release: version 0.10.0: PASS",
    ]
    assert returncode == 0
    assert clock.slept == [15, 15]


@pytest.mark.parametrize(
    ("env", "message"),
    [
        pytest.param({}, f"{RELEASE_JSON} answered HTTP 503", id="a server error"),
        pytest.param({"FAKE_CURL_FAILS": "1"}, f"curl exited 6 on {RELEASE_JSON}", id="curl fails"),
    ],
)
def test_a_project_pypi_never_answers_for_did_not_run_once_the_wait_is_over(
    verify: Verify,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env: dict[str, str],
    message: str,
) -> None:
    verify.build("opal-common", "a.whl")
    verify.answer(RELEASE_JSON, 503, "Service Unavailable")
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    returncode, clock = run_packages_on_a_clock(verify, monkeypatch, "opal-common")

    assert returncode == 2
    assert f"DID NOT RUN: {message}" in capsys.readouterr().out.splitlines()[-1]
    assert verify.logged("curl.log") == [RELEASE_JSON] * 3
    assert clock.slept == [15, 15]


def test_an_answer_a_later_read_would_repeat_did_not_run_on_the_first_read(
    verify: Verify, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    verify.build("opal-common", "a.whl")
    verify.answer(RELEASE_JSON, 403, "Forbidden")

    returncode, clock = run_packages_on_a_clock(verify, monkeypatch, "opal-common")

    assert returncode == 2
    assert f"DID NOT RUN: {RELEASE_JSON} answered HTTP 403" in capsys.readouterr().out
    assert clock.slept == []


@pytest.mark.parametrize(
    ("status", "exit_code"),
    [
        pytest.param(404, 1, id="PyPI does not have it"),
        pytest.param(503, 2, id="PyPI cannot answer"),
    ],
)
def test_a_read_that_ends_after_the_wait_is_the_last_one(
    verify: Verify, monkeypatch: pytest.MonkeyPatch, status: int, exit_code: int
) -> None:
    """The time a read takes counts toward the wait."""
    verify.build("opal-common", "a.whl")
    verify.answer(RELEASE_JSON, status, "no release")
    run = verify_release.run

    def slow_run(command: list[str], what: str) -> object:
        verify_release.time.now += 31
        return run(command, what)

    monkeypatch.setattr(verify_release, "run", slow_run)

    returncode, clock = run_packages_on_a_clock(verify, monkeypatch, "opal-common")

    assert returncode == exit_code
    assert verify.logged("curl.log") == [RELEASE_JSON]
    assert clock.slept == []


def test_the_wait_is_one_for_all_the_projects(
    verify: Verify, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A project read once the wait is over is read once."""
    verify.build("opal-common", "a.whl")
    verify.build("opal-server", "b.whl")

    returncode, _ = run_packages_on_a_clock(verify, monkeypatch, "opal-common", "opal-server")

    assert returncode == 1
    assert "opal-server 0.10.0: not on PyPI (HTTP 404)" in capsys.readouterr().out
    log = verify.logged("curl.log")
    assert log.count(RELEASE_JSON) == 3
    assert log.count("https://pypi.org/pypi/opal-server/0.10.0/json") == 1


@pytest.mark.parametrize(
    ("url", "status", "body", "problem"),
    [
        pytest.param(
            RELEASE_JSON,
            200,
            {
                "urls": [
                    pypi_entry("a.whl", content_of("a.whl")),
                    pypi_entry("extra.whl", content_of("extra.whl")),
                ]
            },
            "extra.whl: on PyPI, not built by this run",
            id="a file that was not built",
        ),
        pytest.param(
            RELEASE_JSON,
            200,
            {"urls": [pypi_entry("a.whl", "other bytes")]},
            "a.whl: PyPI lists sha256",
            id="another listed sha256",
        ),
        pytest.param(
            file_url("a.whl"), 200, "other bytes", "a.whl: PyPI serves sha256", id="bytes"
        ),
        pytest.param(
            provenance_url("a.whl"),
            200,
            {"attestation_bundles": [{"publisher": {**PUBLISHER, "workflow": "other.yml"}}]},
            "a.whl: no attestation from",
            id="an attestation from someone else",
        ),
    ],
)
def test_a_problem_a_later_read_cannot_clear_fails_on_the_first_read(
    verify: Verify, url: str, status: int, body: str | dict[str, Any], problem: str
) -> None:
    """It fails at once even when the project also has a file PyPI does not list yet."""
    verify.published("opal-common", "0.10.0", ["a.whl"])
    verify.build("opal-common", "a.tar.gz")
    verify.answer(url, status, body)

    result = verify.run_packages("opal-common", wait=WAIT)

    assert result.returncode == 1
    assert problem in result.stdout
    assert "a.tar.gz: built by this run, not on PyPI" in result.stdout
    assert "checking again" not in result.stdout
    assert verify.logged("curl.log").count(RELEASE_JSON) == 1


@pytest.mark.parametrize(
    "wait",
    [
        pytest.param(("--wait", "-1"), id="a negative wait"),
        pytest.param(("--wait", "soon"), id="a wait that is not a number"),
        pytest.param(("--wait", "inf"), id="an endless wait"),
        pytest.param(("--interval", "0"), id="no interval"),
    ],
)
def test_a_wait_that_is_not_a_number_of_seconds_is_refused(
    verify: Verify, wait: tuple[str, ...]
) -> None:
    verify.published("opal-common", "0.10.0", ["a.whl"])

    result = verify.run_packages("opal-common", wait=wait)

    assert result.returncode == 2
    assert verify.logged("curl.log") == []


def test_curl_that_fails_did_not_run_and_names_the_url(verify: Verify) -> None:
    verify.build("opal-common", "a.whl")

    result = verify.run_packages("opal-common", FAKE_CURL_FAILS="1")

    assert result.returncode == 2
    message = "curl exited 6 on https://pypi.org/pypi/opal-common/0.10.0/json"
    assert message in result.stdout


def test_curl_without_a_status_did_not_run(verify: Verify) -> None:
    verify.build("opal-common", "a.whl")

    result = verify.run_packages("opal-common", FAKE_CURL_NO_STATUS="1")

    assert result.returncode == 2
    assert "curl gave no HTTP status" in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        pytest.param((), id="no command"),
        pytest.param(("image", IMAGE), id="image without its options"),
        pytest.param(
            ("packages", "0.10.0", "--repository", REPOSITORY),
            id="no project",
        ),
        pytest.param(
            (
                "packages",
                "0.10.0",
                "--project",
                "opal-common",
                "--repository",
                REPOSITORY,
                "--workflow",
                "on_release.yml",
                "--environment",
                "pypi",
            ),
            id="no built folder",
        ),
    ],
)
def test_wrong_arguments(verify: Verify, args: tuple[str, ...]) -> None:
    assert verify.run(*args).returncode == 2


# Two entries of the SBOM BuildKit (syft) wrote for the Wolfi server image (docker buildx build
# --sbom=true --target server, 527 packages), trimmed to the fields the check reads and a few
# more: syft names the package by its installed metadata, opal-common, not by its module.
BUILDKIT_SBOM_EXCERPT = {
    "SPDX": {
        "packages": [
            {
                "name": "sbom",
                "SPDXID": "SPDXRef-DocumentRoot-Directory-sbom",
                "versionInfo": None,
                "primaryPackagePurpose": "FILE",
            },
            {
                "name": "opal-common",
                "SPDXID": "SPDXRef-Package-python-opal-common-e5195126e8aec168",
                "versionInfo": "0.0.0",
                "downloadLocation": "NOASSERTION",
                "externalRefs": [
                    {
                        "referenceCategory": "PACKAGE-MANAGER",
                        "referenceType": "purl",
                        "referenceLocator": "pkg:pypi/opal-common@0.0.0",
                    }
                ],
            },
        ]
    }
}


def test_an_sbom_as_buildkit_writes_it_for_an_opal_image_passes(verify: Verify) -> None:
    verify.image(
        {p: provenance() for p in BOTH},
        dict.fromkeys(BOTH, BUILDKIT_SBOM_EXCERPT),
    )

    result = verify.run_image()

    assert result.returncode == 0, result.output
