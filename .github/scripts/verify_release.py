#!/usr/bin/env python3
"""Check what a release published.

Each image's provenance and SBOM, and each package file's bytes and PyPI attestation, are checked.

``verify_release.py image <repository>@sha256:<digest> --target <target> --commit <sha>
--repository <owner/name>`` reads the image index that was tested and pushed, by its digest,
with one ``docker buildx imagetools inspect``, made again a few seconds later, at most twice, when
it fails. It passes when the index holds exactly the linux/amd64 and linux/arm64 images (besides
their attestations), and each carries an SLSA provenance that names the repository as its source,
exactly the commit as its revision, and exactly the Dockerfile target, and an SPDX SBOM that lists
opal-common.

``verify_release.py packages <version> --project <name>... --built <folder> --repository
<owner/name> --workflow <file> --environment <name> [--wait <seconds>] [--interval <seconds>]``
lists each project's files of that version with PyPI's JSON API, downloads each one from PyPI, and
reads its provenance from PyPI's integrity API. It passes when PyPI holds exactly the files the
release built, the ones under ``<folder>/<project>/dist/``, each with the sha256 of the built file
both in PyPI's JSON and in the bytes PyPI serves, and when every file has an attestation bundle
published by GitHub from that repository, workflow and environment, as trusted publishing makes.

PyPI can answer 404 for a while after an upload, or list only part of a version's files. With
``--wait``, a project whose only problems are such answers (the version, a built file, a download
or a provenance that PyPI does not have yet) is read again every ``--interval`` seconds, until it
passes or the wait, one for all the projects, is over. So is a project that PyPI could not answer
for: HTTP 429 or 5xx, or a curl that failed. Any other problem fails it at once.

Exit codes: 0 when everything checked passes; 1 when a file or an attestation is missing, or names
or holds something else; 2 when the check did not run: wrong arguments, no built files, a tool
that is missing or times out, one that still fails, or PyPI still answering 429 or 5xx, at the last
read, any other HTTP answer than 200 and 404, or an answer that is not what the registry or PyPI
sends.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, NamedTuple

PLATFORMS = {"linux/amd64", "linux/arm64"}
SBOM_PACKAGE = "opal-common"
PYPI = "https://pypi.org"
# Where PyPI's JSON says its files are served from; a file anywhere else is not downloaded.
PYPI_FILES = "https://files.pythonhosted.org/"
TIMEOUT_SECONDS = 120
# curl's own limits stay inside TIMEOUT_SECONDS: each try at most 30 s, all of them 90 s.
CURL_LIMITS = ["--max-time", "30", "--retry", "2", "--retry-max-time", "90"]
# A registry can fail a read of what it was just sent, or limit the rate of reads.
INSPECT_TRIES = 3
INSPECT_PAUSE_SECONDS = 10.0
_BY_DIGEST = re.compile(r"[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}")
# One read of the index: its manifest, and each platform's provenance and SBOM.
_INSPECT_FORMAT = (
    '{"manifest": {{json .Manifest}}, "provenance": {{json .Provenance}}, "sbom": {{json .SBOM}}}'
)


class NotRunError(Exception):
    """The check did not run, for the reason in the message."""


class UnansweredError(NotRunError):
    """The registry or PyPI could not answer a read, which a later read may get an answer to."""


class Problems(NamedTuple):
    """What is wrong with one project's files on PyPI.

    Attributes:
        final: What a later read cannot change: a file or a sha256 PyPI should not have, or an
            attestation from someone else.
        pending: What PyPI does not have yet: the version, a built file, a download or a
            provenance, which can still appear.
    """

    final: list[str]
    pending: list[str]


def run(command: list[str], what: str) -> str:
    """Run a command and return its standard output.

    Args:
        command: The command.
        what: What it reads, for the message when it fails.

    Returns:
        The command's standard output.

    Raises:
        UnansweredError: It fails.
        NotRunError: It cannot be started or times out.
    """
    try:
        # The arguments are a fixed command followed by values passed as argv, never via a shell.
        done = subprocess.run(  # noqa: S603  # no shell; each value is one argv entry
            command,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except OSError as e:
        message = f"{command[0]} did not run for {what}: {e}"
        raise NotRunError(message) from e
    except subprocess.TimeoutExpired as e:
        message = f"{command[0]} timed out after {TIMEOUT_SECONDS} s on {what}"
        raise NotRunError(message) from e
    if done.returncode != 0:
        last = (done.stderr.strip().splitlines() or ["no output"])[-1]
        message = f"{command[0]} exited {done.returncode} on {what}: {last[:200]}"
        raise UnansweredError(message)
    return done.stdout


def wait_to_read_again(what: str, reason: str, pause: float) -> None:
    """Print why something is read again, and wait before it is.

    Args:
        what: What is checked, as the script's other lines name it.
        reason: Why the last read does not stand.
        pause: The seconds to wait.
    """
    sys.stdout.write(f"verify-release: {what}: {reason}; checking again in {pause:.3g} s\n")
    # A pipe, as the runner's log is, holds the line in Python's buffer until it is flushed.
    sys.stdout.flush()
    time.sleep(pause)


def read_index(image: str) -> str:
    """Return what imagetools prints of an image index, trying again when it fails.

    Args:
        image: The image reference, by digest.

    Returns:
        The output of imagetools.

    Raises:
        NotRunError: imagetools is missing or times out, or its last try fails.
    """
    command = ["docker", "buildx", "imagetools", "inspect", image, "--format", _INSPECT_FORMAT]
    for _ in range(INSPECT_TRIES - 1):
        try:
            return run(command, image)
        except UnansweredError as e:
            wait_to_read_again(image, str(e), INSPECT_PAUSE_SECONDS)
    return run(command, image)


def inspect(image: str) -> dict[str, Any]:
    """Read an image index's manifest, provenance and SBOM, as imagetools prints them.

    Args:
        image: The image reference, by digest.

    Returns:
        The three objects that imagetools printed, keyed by "manifest", "provenance" and "sbom".

    Raises:
        NotRunError: imagetools fails or prints something other than those three objects.
    """
    text = read_index(image)
    try:
        found = json.loads(text)
    except ValueError as e:
        message = f"imagetools printed something other than JSON for {image}: {e}"
        raise NotRunError(message) from e
    if not isinstance(found, dict) or not all(
        isinstance(found.get(key), dict) for key in ("manifest", "provenance", "sbom")
    ):
        message = f"imagetools did not print the manifest, provenance and SBOM of {image}"
        raise NotRunError(message)
    return found


def platforms_of(manifest: dict[str, Any], image: str) -> set[str]:
    """Return the platforms of an index's images, without its attestation manifests.

    Args:
        manifest: The index's manifest.
        image: The image reference, for the messages.

    Returns:
        The "os/architecture" of each platform image.

    Raises:
        NotRunError: The manifest is not an index of platform images.
    """
    entries = manifest.get("manifests")
    if not isinstance(entries, list):
        message = f"{image} is not an image index"
        raise NotRunError(message)
    found: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("platform"), dict):
            message = f"{image} has a manifest entry without a platform"
            raise NotRunError(message)
        annotations = entry.get("annotations") or {}
        if annotations.get("vnd.docker.reference.type") == "attestation-manifest":
            continue
        platform = entry["platform"]
        found.add(f"{platform.get('os')}/{platform.get('architecture')}")
    return found


def source_matches(source: object, repository: str) -> bool:
    """Return whether a VCS source URL is the repository on GitHub."""
    pattern = rf"https://github\.com/{re.escape(repository)}(\.git)?/?"
    return isinstance(source, str) and re.fullmatch(pattern, source) is not None


def provenance_problems(slsa: object, target: str, commit: str, repository: str) -> list[str]:
    """Return what is wrong with one platform's SLSA provenance."""
    if not isinstance(slsa, dict):
        return ["no SLSA provenance"]
    try:
        vcs = slsa["runDetails"]["metadata"]["buildkit_metadata"]["vcs"]
        args = slsa["buildDefinition"]["externalParameters"]["request"]["args"]
    except KeyError, TypeError:
        return ["the provenance has no VCS source or build args"]
    if not isinstance(vcs, dict) or not isinstance(args, dict):
        return ["the provenance has no VCS source or build args"]
    problems: list[str] = []
    if not source_matches(vcs.get("source"), repository):
        problems.append(f"built from {vcs.get('source')!r}, not {repository}")
    if vcs.get("revision") != commit:
        problems.append(f"built from revision {vcs.get('revision')!r}, not {commit}")
    if args.get("target") != target:
        problems.append(f"built for target {args.get('target')!r}, not {target}")
    return problems


def sbom_problems(sbom: object) -> list[str]:
    """Return what is wrong with one platform's SBOM."""
    spdx = sbom.get("SPDX") if isinstance(sbom, dict) else None
    packages = spdx.get("packages") if isinstance(spdx, dict) else None
    if not isinstance(packages, list):
        return ["no SPDX SBOM"]
    names = {package.get("name") for package in packages if isinstance(package, dict)}
    if SBOM_PACKAGE not in names:
        return [f"the SPDX SBOM does not list {SBOM_PACKAGE}"]
    return []


def check_image(image: str, target: str, commit: str, repository: str) -> list[str]:
    """Return the problems with an image index's platforms, provenance and SBOM.

    Args:
        image: The image reference, by digest.
        target: The Dockerfile target that every platform image must be built for.
        commit: The commit that every platform image must be built from.
        repository: The GitHub repository, "owner/name", that must be the source.

    Returns:
        The problems found; empty when there are none.

    Raises:
        NotRunError: Its index cannot be read.
    """
    found = inspect(image)
    problems: list[str] = []
    platforms = platforms_of(found["manifest"], image)
    if platforms != PLATFORMS:
        problems.append(f"holds the platforms {sorted(platforms)}, not exactly {sorted(PLATFORMS)}")
    for platform in sorted(PLATFORMS):
        attested = found["provenance"].get(platform) or {}
        slsa = attested.get("SLSA") if isinstance(attested, dict) else None
        problems.extend(
            f"{platform}: {problem}"
            for problem in provenance_problems(slsa, target, commit, repository)
        )
        problems.extend(
            f"{platform}: {problem}" for problem in sbom_problems(found["sbom"].get(platform))
        )
    return problems


def fetch(url: str) -> bytes | None:
    """Fetch a URL with GET and return its body.

    The body goes to a file, which curl empties before each retry; on stdout a retried answer's
    body would stay in front of the next one's.

    Args:
        url: The URL to fetch. It must be https.

    Returns:
        The body, or None when the answer is 404.

    Raises:
        UnansweredError: curl fails, or the answer is 429 or 5xx.
        NotRunError: The answer is any other than 200 and 404.
    """
    with tempfile.NamedTemporaryFile(prefix="verify-release-", delete_on_close=False) as body_file:
        body_file.close()
        status = run(
            [
                "curl",
                "--disable",
                "--silent",
                "--show-error",
                "--proto",
                "=https",
                *CURL_LIMITS,
                "--output",
                body_file.name,
                "--write-out",
                "%{http_code}",
                "--",
                url,
            ],
            url,
        )
        body = Path(body_file.name).read_bytes()
    if not status.isdigit():
        message = f"curl gave no HTTP status for {url}"
        raise NotRunError(message)
    if status == "404":
        return None
    if status != "200":
        message = f"{url} answered HTTP {status}"
        if status == "429" or status.startswith("5"):
            raise UnansweredError(message)
        raise NotRunError(message)
    return body


def fetch_json(url: str) -> object | None:
    """Fetch a URL with GET and decode its JSON body.

    Args:
        url: The URL to fetch. It must be https.

    Returns:
        The decoded body, or None when the answer is 404.

    Raises:
        UnansweredError: curl fails, or the answer is 429 or 5xx.
        NotRunError: The answer is any other than 200 and 404, or a 200 answer is not JSON.
    """
    body = fetch(url)
    if body is None:
        return None
    try:
        return json.loads(body)
    except ValueError as e:
        message = f"{url} answered with something other than JSON: {e}"
        raise NotRunError(message) from e


def built_files(built: Path, project: str) -> dict[str, str]:
    """Return the sha256 of each file the release built for a project, by file name.

    Args:
        built: The folder that holds each project's built files under ``<project>/dist/``.
        project: The PyPI project name.

    Returns:
        The hex sha256 of each file, keyed by its name.

    Raises:
        NotRunError: The project's folder holds no file.
    """
    folder = built / project / "dist"
    paths = sorted(path for path in folder.glob("*") if path.is_file())
    if not paths:
        message = f"no built file of {project} in {folder}"
        raise NotRunError(message)
    digests: dict[str, str] = {}
    for path in paths:
        with path.open("rb") as file:
            digests[path.name] = hashlib.file_digest(file, "sha256").hexdigest()
    return digests


def served_files(release: object, project: str, version: str) -> dict[str, tuple[str, str]]:
    """Return the URL and the listed sha256 of each file in PyPI's JSON for a version.

    Args:
        release: PyPI's JSON for the version.
        project: The PyPI project name, for the messages.
        version: The version, for the messages.

    Returns:
        Each file's URL and the hex sha256 PyPI lists for it, keyed by its name.

    Raises:
        NotRunError: The JSON is not PyPI's, or names a file that PyPI does not serve.
    """
    urls = release.get("urls") if isinstance(release, dict) else None
    if not isinstance(urls, list):
        message = f"PyPI's JSON for {project} {version} lists no files"
        raise NotRunError(message)
    files: dict[str, tuple[str, str]] = {}
    for entry in urls:
        try:
            filename, url, listed = entry["filename"], entry["url"], entry["digests"]["sha256"]
        except (KeyError, TypeError) as e:
            message = f"PyPI's JSON for {project} {version} lists no files: {e!r}"
            raise NotRunError(message) from e
        if not isinstance(filename, str) or not isinstance(listed, str):
            message = f"PyPI's JSON for {project} {version} lists no files: {entry!r}"
            raise NotRunError(message)
        if not isinstance(url, str) or not url.startswith(PYPI_FILES):
            message = f"PyPI's JSON serves {filename} from {url!r}, not from {PYPI_FILES}"
            raise NotRunError(message)
        files[filename] = (url, listed)
    return files


def byte_problems(served: dict[str, tuple[str, str]], built: dict[str, str]) -> Problems:
    """Return how the files PyPI serves differ from the ones the release built.

    Each file that both hold is downloaded from PyPI and hashed.

    Args:
        served: Each file's URL and listed sha256 in PyPI's JSON, keyed by its name.
        built: The sha256 of each built file, keyed by its name.

    Returns:
        The problems found; both lists are empty when PyPI serves exactly the built files.

    Raises:
        UnansweredError: PyPI could not answer a download, for now.
        NotRunError: A file cannot be downloaded.
    """
    missing = sorted(built.keys() - served.keys())
    extra = sorted(served.keys() - built.keys())
    found = Problems(
        final=[f"{name}: on PyPI, not built by this run" for name in extra],
        pending=[f"{name}: built by this run, not on PyPI" for name in missing],
    )
    for name in sorted(served.keys() & built.keys()):
        url, listed = served[name]
        if listed != built[name]:
            found.final.append(f"{name}: PyPI lists sha256 {listed}, this run built {built[name]}")
        body = fetch(url)
        if body is None:
            found.pending.append(f"{name}: PyPI does not serve it (HTTP 404 from {url})")
            continue
        downloaded = hashlib.sha256(body).hexdigest()
        if downloaded != built[name]:
            found.final.append(
                f"{name}: PyPI serves sha256 {downloaded}, this run built {built[name]}"
            )
    return found


def check_package(project: str, version: str, built: Path, publisher: dict[str, str]) -> Problems:
    """Return the problems with one project's files of a version.

    Args:
        project: The PyPI project name.
        version: The version whose files are checked.
        built: The folder that holds each project's built files under ``<project>/dist/``.
        publisher: The publisher fields that one attestation bundle must carry.

    Returns:
        The problems found; both lists are empty when there are none.

    Raises:
        UnansweredError: PyPI could not answer a read, for now.
        NotRunError: PyPI cannot be read, answers in an unexpected shape, or no file was built.
    """
    expected = built_files(built, project)
    quoted = urllib.parse.quote(project)
    release = fetch_json(f"{PYPI}/pypi/{quoted}/{urllib.parse.quote(version)}/json")
    if release is None:
        return Problems([], [f"{project} {version}: not on PyPI (HTTP 404); is it published?"])
    served = served_files(release, project, version)
    if not served:
        return Problems([], [f"{project} {version}: PyPI lists no files"])
    found = byte_problems(served, expected)
    for filename in served:
        url = (
            f"{PYPI}/integrity/{quoted}/{urllib.parse.quote(version)}/"
            f"{urllib.parse.quote(filename)}/provenance"
        )
        provenance = fetch_json(url)
        if provenance is None:
            found.pending.append(f"{filename}: no provenance on PyPI (HTTP 404)")
            continue
        bundles = provenance.get("attestation_bundles") if isinstance(provenance, dict) else None
        if not isinstance(bundles, list):
            message = f"the provenance of {filename} is not PyPI's: no attestation_bundles list"
            raise NotRunError(message)
        try:
            publishers = [bundle["publisher"] for bundle in bundles]
        except (KeyError, TypeError) as e:
            message = f"the provenance of {filename} is not PyPI's: {e!r}"
            raise NotRunError(message) from e
        if not any(
            isinstance(attested, dict)
            and all(attested.get(key) == value for key, value in publisher.items())
            for attested in publishers
        ):
            found.final.append(f"{filename}: no attestation from {publisher}; found {publishers}")
    return found


def check_packages(
    projects: list[str],
    version: str,
    built: Path,
    publisher: dict[str, str],
    *,
    wait: float,
    interval: float,
) -> list[str]:
    """Return the problems with each project's files of a version, waiting for PyPI to catch up.

    A project whose only problems are pending ones, or that PyPI could not answer for, is read
    again every interval until the wait is over, one deadline for all the projects; then what its
    last read found stands.

    Args:
        projects: The PyPI project names.
        version: The version whose files are checked.
        built: The folder that holds each project's built files under ``<project>/dist/``.
        publisher: The publisher fields that one attestation bundle must carry.
        wait: The seconds to wait for PyPI in all.
        interval: The seconds between two reads of a project.

    Returns:
        The problems found; empty when there are none.

    Raises:
        NotRunError: PyPI cannot be read, answers in an unexpected shape, or no file was built.
    """
    deadline = time.monotonic() + wait
    problems: list[str] = []
    for project in projects:
        while (left := deadline - time.monotonic()) > 0:
            try:
                found = check_package(project, version, built, publisher)
            except UnansweredError as e:
                reason = str(e)
            else:
                if found.final or not found.pending:
                    break
                reason = (
                    f"PyPI does not have every file of {project} yet ({len(found.pending)} pending)"
                )
            wait_to_read_again(f"version {version}", reason, min(interval, left))
        else:
            # The last read, or the only one without a wait: what it finds or raises stands.
            found = check_package(project, version, built, publisher)
        problems += found.final + found.pending
    return problems


def seconds(text: str) -> float:
    """Read a number of seconds from the command line.

    Raises:
        argparse.ArgumentTypeError: The text is not a finite number of seconds, zero or more.
    """
    try:
        value = float(text)
    except ValueError:
        value = -1.0
    if not 0 <= value < float("inf"):
        message = f"{text!r} is not a number of seconds"
        raise argparse.ArgumentTypeError(message)
    return value


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the command line into the image or packages command's arguments.

    Args:
        argv: The arguments, without the program name; None reads sys.argv.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(description="Check what a release published.")
    commands = parser.add_subparsers(dest="command", required=True)
    image = commands.add_parser("image", help="an image's provenance and SBOM")
    image.add_argument("image", help="<repository>@sha256:<digest> of the pushed index")
    image.add_argument("--target", required=True)
    image.add_argument("--commit", required=True)
    image.add_argument("--repository", required=True)
    packages = commands.add_parser("packages", help="the packages' bytes and PyPI attestations")
    packages.add_argument("version")
    packages.add_argument("--project", action="append", required=True)
    packages.add_argument(
        "--built",
        type=Path,
        required=True,
        help="the folder with each project's built files under <project>/dist/",
    )
    packages.add_argument("--repository", required=True)
    packages.add_argument("--workflow", required=True)
    packages.add_argument("--environment", required=True)
    packages.add_argument(
        "--wait",
        type=seconds,
        default=0.0,
        help="seconds to wait in all for files PyPI does not have yet (default 0)",
    )
    packages.add_argument(
        "--interval",
        type=seconds,
        default=15.0,
        help="seconds between two reads of a project while waiting (default 15)",
    )
    args = parser.parse_args(argv)
    if args.command == "image" and not _BY_DIGEST.fullmatch(args.image):
        parser.error(f"{args.image} does not name an image by digest (<repository>@sha256:...)")
    if args.command == "packages" and args.interval == 0:
        parser.error("--interval must be more than 0 seconds")
    return args


def main(argv: list[str] | None = None) -> int:
    """Run the check the arguments name and print one line per problem.

    Args:
        argv: The arguments, without the program name; None reads sys.argv.

    Returns:
        0 when everything passes, 1 when a problem was found, 2 when the check did not run.
    """
    try:
        args = parse_args(argv)
    except SystemExit as e:
        return 0 if e.code in (None, 0) else 2
    what = args.image if args.command == "image" else f"version {args.version}"
    try:
        if args.command == "image":
            problems = check_image(args.image, args.target, args.commit, args.repository)
        else:
            publisher = {
                "kind": "GitHub",
                "repository": args.repository,
                "workflow": args.workflow,
                "environment": args.environment,
            }
            problems = check_packages(
                args.project,
                args.version,
                args.built,
                publisher,
                wait=args.wait,
                interval=args.interval,
            )
    except NotRunError as e:
        sys.stdout.write(f"verify-release: {what}: DID NOT RUN: {e}\n")
        return 2
    for problem in problems:
        sys.stdout.write(f"verify-release: {what}: {problem}\n")
    if problems:
        sys.stdout.write(f"verify-release: {what}: FAIL\n")
        return 1
    sys.stdout.write(f"verify-release: {what}: PASS\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
