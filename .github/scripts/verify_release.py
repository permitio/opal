#!/usr/bin/env python3
"""Check what a release published.

Each image's provenance and SBOM, and each package file's PyPI attestation, are checked.

``verify_release.py image <repository>@sha256:<digest> --target <target> --commit <sha>
--repository <owner/name>`` reads the image index that was tested and pushed, by its digest,
with one ``docker buildx imagetools inspect``. It passes when the index holds exactly the
linux/amd64 and linux/arm64 images (besides their attestations), and each carries an SLSA
provenance that names the repository as its source, exactly the commit as its revision, and
exactly the Dockerfile target, and an SPDX SBOM that lists opal-common.

``verify_release.py packages <version> --project <name>... --repository <owner/name>
--workflow <file> --environment <name>`` lists each project's files of that version with PyPI's
JSON API and reads each file's provenance from PyPI's integrity API. It passes when every file
has an attestation bundle published by GitHub from that repository, workflow and environment, as
trusted publishing makes. It checks who published each file, not the file's bytes: a file left
on PyPI by an earlier upload of the same version from the same workflow passes too.

Exit codes: 0 when everything checked passes; 1 when an attestation is missing or names something
else; 2 when the check did not run: wrong arguments, a tool that is missing or fails or times
out, an HTTP answer other than 200 and 404, or an answer that is not what the registry or PyPI
sends.
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any

PLATFORMS = {"linux/amd64", "linux/arm64"}
SBOM_PACKAGE = "opal-common"
PYPI = "https://pypi.org"
TIMEOUT_SECONDS = 120
# curl's own limits stay inside TIMEOUT_SECONDS: each try at most 30 s, all of them 90 s.
CURL_LIMITS = ["--max-time", "30", "--retry", "2", "--retry-max-time", "90"]
_BY_DIGEST = re.compile(r"[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}")
# One read of the index: its manifest, and each platform's provenance and SBOM.
_INSPECT_FORMAT = (
    '{"manifest": {{json .Manifest}}, "provenance": {{json .Provenance}}, "sbom": {{json .SBOM}}}'
)


class NotRunError(Exception):
    """The check did not run, for the reason in the message."""


def run(command: list[str], what: str) -> str:
    """Run a command and return its standard output.

    Args:
        command: The command.
        what: What it reads, for the message when it fails.

    Returns:
        The command's standard output.

    Raises:
        NotRunError: It cannot be started, times out or fails.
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
        raise NotRunError(message)
    return done.stdout


def inspect(image: str) -> dict[str, Any]:
    """Read an image index's manifest, provenance and SBOM, as imagetools prints them.

    Args:
        image: The image reference, by digest.

    Returns:
        The three objects that imagetools printed, keyed by "manifest", "provenance" and "sbom".

    Raises:
        NotRunError: imagetools fails or prints something other than those three objects.
    """
    text = run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            image,
            "--format",
            _INSPECT_FORMAT,
        ],
        image,
    )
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


def fetch_json(url: str) -> object | None:
    """Fetch a URL with GET and decode its JSON body.

    The body goes to a file, which curl empties before each retry; on stdout a retried answer's
    body would stay in front of the next one's.

    Args:
        url: The URL to fetch. It must be https.

    Returns:
        The decoded body, or None when the answer is 404.

    Raises:
        NotRunError: curl fails, the answer is neither 200 nor 404, or a 200 answer is not JSON.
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
        raise NotRunError(message)
    try:
        return json.loads(body)
    except ValueError as e:
        message = f"{url} answered with something other than JSON: {e}"
        raise NotRunError(message) from e


def check_package(project: str, version: str, publisher: dict[str, str]) -> list[str]:
    """Return the problems with one project's files of a version.

    Args:
        project: The PyPI project name.
        version: The version whose files are checked.
        publisher: The publisher fields that one attestation bundle must carry.

    Returns:
        The problems found; empty when there are none.

    Raises:
        NotRunError: PyPI cannot be read, or answers in an unexpected shape.
    """
    quoted = urllib.parse.quote(project)
    release = fetch_json(f"{PYPI}/pypi/{quoted}/{urllib.parse.quote(version)}/json")
    if release is None:
        return [f"{project} {version}: not on PyPI (HTTP 404); is it published?"]
    urls = release.get("urls") if isinstance(release, dict) else None
    if not isinstance(urls, list):
        message = f"PyPI's JSON for {project} {version} lists no files"
        raise NotRunError(message)
    try:
        files = [entry["filename"] for entry in urls]
    except (KeyError, TypeError) as e:
        message = f"PyPI's JSON for {project} {version} lists no files: {e!r}"
        raise NotRunError(message) from e
    if not files:
        return [f"{project} {version}: PyPI lists no files"]
    problems: list[str] = []
    for filename in files:
        url = (
            f"{PYPI}/integrity/{quoted}/{urllib.parse.quote(version)}/"
            f"{urllib.parse.quote(filename)}/provenance"
        )
        provenance = fetch_json(url)
        if provenance is None:
            problems.append(f"{filename}: no provenance on PyPI (HTTP 404)")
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
            isinstance(found, dict)
            and all(found.get(key) == value for key, value in publisher.items())
            for found in publishers
        ):
            problems.append(f"{filename}: no attestation from {publisher}; found {publishers}")
    return problems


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
    packages = commands.add_parser("packages", help="the packages' PyPI attestations")
    packages.add_argument("version")
    packages.add_argument("--project", action="append", required=True)
    packages.add_argument("--repository", required=True)
    packages.add_argument("--workflow", required=True)
    packages.add_argument("--environment", required=True)
    args = parser.parse_args(argv)
    if args.command == "image" and not _BY_DIGEST.fullmatch(args.image):
        parser.error(f"{args.image} does not name an image by digest (<repository>@sha256:...)")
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
            problems = []
            for project in args.project:
                problems += check_package(project, args.version, publisher)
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
