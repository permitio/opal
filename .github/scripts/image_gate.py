#!/usr/bin/env python3
"""Gate container images on Trivy and Grype before they are published.

``image_gate.py [--waivers FILE] [--cedar-source FILE] [--summary FILE] <image>...`` saves each
image, which must be in the local Docker daemon, with ``docker image save`` and scans that one
archive twice:

* with Trivy, through ``.github/scripts/trivy.sh report archive:<file> <findings file>`` and the
  Trivy release ``.github/binaries.lock`` pins, which ``fetch-tool.sh trivy`` installs;
* with Grype, run from the image ``docker/grype/Dockerfile`` pins by digest (Dependabot
  proposes newer releases), as the caller's own uid, with ``--by-cve``, so a finding carries
  its CVE id where it has one. Grype is a second matcher with a vulnerability database of its
  own over the same archive.

A scan counts only when the scanner found the image's OS: trivy.sh checks Trivy's, and the
gate checks that Grype's report names a distro. Without one, neither would match any OS
package, and an empty report would pass.

The cedar-agent binary in permitio/opal-client-cedar had no crate list inside it before 0.3.0, so
neither scanner saw its Rust crates. For each image named opal-client-cedar, on any registry, the
gate also scans the Cargo.lock the binary was built from. ``docker/cedar-agent/source.toml``
names the cedar-agent tag that docker/Dockerfile copies the binary from (``tag``) and that tag's
full commit (``commit``). Once per run, the gate checks with ``git ls-remote``, without a token or a
git configuration, that the tag points to that commit (for an annotated tag, the commit it peels
to), fetches Cargo.lock at that commit from raw.githubusercontent.com with curl, without a token
or a curlrc, and scans it with ``trivy.sh report cargo-lock:<file>``. Its findings count as the
Cedar image's own, seen by "Trivy on cedar-agent's Cargo.lock", and the same rule and waivers
apply to them. ``--cedar-source FILE`` reads another such file instead: the one of the checkout
the images were built from, when that is not the gate's own, so that the lock is the one their
binary was built from.

A finding blocks the image when it is of HIGH or CRITICAL severity, has a fixed version, and no
waiver in force covers it. The waivers are in ``.github/image-waivers.toml``, as ``[[waiver]]``
tables:

    id        a CVE or GHSA id; it matches a finding's id or any of its aliases
    package   the package's name as the scanner reports it, such as a crate of cedar-agent's
              Cargo.lock; case, "-", "_" and "." do not matter
    version   optional: the installed version it covers, exactly
    images    optional: the repositories (without the tag, and without docker.io/ or
              index.docker.io/) it covers, such as "permitio/opal-client"; without it, every
              image
    expires   the last day it applies, at most MAX_WAIVER_DAYS days after the run
    reason    why the finding is accepted until then

An expired waiver no longer applies: its findings block again, and the report says it expired.
A waiver that covers no finding of any image scanned is reported, so it can be deleted; when
none of the images it names was scanned, the report says so, since it may still be needed for
them. Each image is named once; an image named twice stops the gate.

``image_gate.py --list-waivers [--waivers FILE]`` scans nothing: it checks the waiver file as the
gate does and prints its waivers, the soonest expiry first, one JSON object per line with the
keys above (version and images are null when not set, expires is YYYY-MM-DD). It prints nothing
else on stdout, and a line that starts with "{" cannot be a workflow command. The weekly
security digest (digest-facts.sh) reads the waivers this way.

Everything it prints until the verdict is inside a stop-commands block, so that no scanner output
can issue a workflow command; the verdict lines are workflow commands. Neither scanner gets
GH_TOKEN or GITHUB_TOKEN. With ``--summary``, it appends a Markdown report to the file, such as
GITHUB_STEP_SUMMARY.

Exit codes: 0 when no image has a finding that blocks; 1 when one has; 2 when the gate did not
run for an image or at all: wrong arguments, a waiver file that cannot be read or has an
unknown key, a missing field or an expiry too far ahead, an image that cannot be saved, a
scanner that failed or did not write its report, or, for a Cedar image, a cedar-agent source
that cannot be read, a commit that is not its tag's, or a Cargo.lock that cannot be fetched or
scanned. With --list-waivers: 0 when it printed the waivers, and 2, with the reason on stderr,
for wrong arguments or a waiver file the gate refuses.
"""

import argparse
import datetime as dt
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
WAIVERS = ROOT / ".github" / "image-waivers.toml"
GRYPE_DOCKERFILE = ROOT / "docker" / "grype" / "Dockerfile"
_GRYPE_FROM = re.compile(
    r"^FROM (anchore/grype:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64})\s*$", re.MULTILINE
)
CEDAR_IMAGE = "opal-client-cedar"
# The registry names of Docker Hub, which a reference without a registry is on.
DOCKER_HUB = ("docker.io/", "index.docker.io/")
CEDAR_SOURCE = ROOT / "docker" / "cedar-agent" / "source.toml"
CEDAR_SOURCE_KEYS = {"tag", "commit"}
CEDAR_REMOTE = "https://github.com/permitio/cedar-agent"
CEDAR_LOCK_URL = "https://raw.githubusercontent.com/permitio/cedar-agent/{commit}/Cargo.lock"
CEDAR_LOCK_SCANNER = "Trivy on cedar-agent's Cargo.lock"
FETCH_TIMEOUT_SECONDS = 300
_COMMIT = re.compile(r"[0-9a-f]{40}")
MAX_WAIVER_DAYS = 180
BLOCKING_SEVERITIES = ("critical", "high")
WAIVER_KEYS = {"id", "package", "version", "images", "expires", "reason"}
REQUIRED_WAIVER_KEYS = {"id", "package", "expires", "reason"}
MAX_VALUE = 120
SCANNER_TIMEOUT_SECONDS = 1800
LIST_WAIVERS = "--list-waivers"

_WHITESPACE = re.compile(r"[\s\x00-\x1f\x7f]+")
_NAME_SEPARATORS = re.compile(r"[-_.]+")


class GateError(Exception):
    """The gate did not run, for the reason in the message."""


@dataclass(frozen=True)
class Finding:
    """One vulnerability one scanner reported in one image.

    Attributes:
        scanner: "Trivy" or "Grype".
        vuln_id: The id the scanner gives it.
        aliases: Its other ids, such as a CVE's GHSA id.
        package: The package's name.
        version: The installed version.
        fix: The fixed version or versions; empty when there is none.
        severity: "critical", "high", "medium", "low", or "" when unknown.
    """

    scanner: str
    vuln_id: str
    aliases: tuple[str, ...]
    package: str
    version: str
    fix: str
    severity: str

    @property
    def fixable_and_severe(self) -> bool:
        """Whether it blocks the image unless a waiver covers it."""
        return self.severity in BLOCKING_SEVERITIES and bool(self.fix)

    @property
    def key(self) -> tuple[str, str, str]:
        """What makes two scanners' findings one: id, package and version."""
        return (self.vuln_id, normalise_name(self.package), self.version)


@dataclass(frozen=True)
class Waiver:
    """One ``[[waiver]]`` of the waiver file; see the module docstring."""

    vuln_id: str
    package: str
    version: str | None
    images: tuple[str, ...] | None
    expires: dt.date
    reason: str

    def covers(self, finding: Finding, repository: str) -> bool:
        """Whether it names this finding in this image, whatever its expiry."""
        if self.vuln_id != finding.vuln_id and self.vuln_id not in finding.aliases:
            return False
        if normalise_name(self.package) != normalise_name(finding.package):
            return False
        if self.version is not None and self.version != finding.version:
            return False
        return self.images is None or repository in self.images

    def label(self) -> str:
        """How the report names it."""
        return f"{self.vuln_id} in {self.package}"


@dataclass
class ImageResult:
    """The outcome of one image.

    Attributes:
        image: The image as given.
        counts: How many findings each scanner reported.
        blocking: The findings that block it, one per key, with the scanners that saw it.
        waived: The findings a waiver in force covers, with that waiver.
        expired: The blocking findings whose only waiver expired, with that waiver.
        error: Why the gate did not run for it; empty when it did.
    """

    image: str
    counts: dict[str, int] = field(default_factory=dict)
    blocking: list[tuple[Finding, list[str]]] = field(default_factory=list)
    waived: list[tuple[Finding, list[str], Waiver]] = field(default_factory=list)
    expired: list[tuple[Finding, Waiver]] = field(default_factory=list)
    error: str = ""

    @property
    def code(self) -> int:
        """The exit code this image contributes: 2 when it did not run, 1 when it blocks."""
        if self.error:
            return 2
        return 1 if self.blocking else 0


def normalise_name(name: str) -> str:
    """Return a package name with case and the "-", "_" and "." separators made uniform."""
    return _NAME_SEPARATORS.sub("-", name).lower()


def clip(value: object, limit: int = MAX_VALUE) -> str:
    """Return an untrusted value on one line, cut to the limit."""
    text = _WHITESPACE.sub(" ", str(value)).strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


def repository_of(image: str) -> str:
    """Return the image's repository.

    That is the reference without its tag or digest, and without a Docker Hub registry name.
    """
    name = image.split("@", 1)[0]
    slash = name.rfind("/")
    colon = name.rfind(":")
    repository = name[:colon] if colon > slash else name
    for registry in DOCKER_HUB:
        repository = repository.removeprefix(registry)
    return repository


def is_cedar(image: str) -> bool:
    """Return whether the image is an OPAL Cedar image, whatever its registry or organisation."""
    return repository_of(image).rsplit("/", 1)[-1] == CEDAR_IMAGE


def load_waivers(path: Path, today: dt.date) -> list[Waiver]:
    """Read the waivers of the file, checked.

    Raises:
        GateError: The file cannot be read or parsed, or a waiver has an unknown key, misses a
            required one, has a value of the wrong type, or expires more than MAX_WAIVER_DAYS
            days after today.
    """
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as e:
        message = f"the waiver file {path} cannot be read: {e}"
        raise GateError(message) from e
    unknown_tables = set(data) - {"waiver"}
    if unknown_tables:
        message = f"{path} has keys other than [[waiver]]: {sorted(unknown_tables)}"
        raise GateError(message)
    entries = data.get("waiver", [])
    if not isinstance(entries, list):
        message = f"{path}: waiver must be an array of tables, [[waiver]]"
        raise GateError(message)
    latest = today + dt.timedelta(days=MAX_WAIVER_DAYS)
    waivers: list[Waiver] = []
    for number, entry in enumerate(entries, start=1):
        where = f"{path}: waiver {number}"
        unknown = set(entry) - WAIVER_KEYS
        missing = REQUIRED_WAIVER_KEYS - set(entry)
        if unknown or missing:
            message = f"{where}: unknown keys {sorted(unknown)}, missing keys {sorted(missing)}"
            raise GateError(message)
        texts = [
            entry["id"],
            entry["package"],
            entry["reason"],
            entry.get("version", "x"),
        ]
        if not all(isinstance(value, str) and value.strip() for value in texts):
            message = f"{where}: id, package, version and reason must be text"
            raise GateError(message)
        images = entry.get("images")
        if images is not None and not (
            isinstance(images, list)
            and images
            and all(isinstance(image, str) and image for image in images)
        ):
            message = f"{where}: images must be a list of repository names"
            raise GateError(message)
        expires = entry["expires"]
        if not isinstance(expires, dt.date) or isinstance(expires, dt.datetime):
            message = f"{where}: expires must be a date, such as 2027-01-31"
            raise GateError(message)
        if expires > latest:
            message = (
                f"{where} ({entry['id']}) expires on {expires}, more than "
                f"{MAX_WAIVER_DAYS} days ahead (after {latest}); set an earlier date"
            )
            raise GateError(message)
        waivers.append(
            Waiver(
                vuln_id=entry["id"],
                package=entry["package"],
                version=entry.get("version"),
                images=tuple(images) if images is not None else None,
                expires=expires,
                reason=entry["reason"],
            )
        )
    return waivers


def trivy_findings(path: Path, scanner: str = "Trivy") -> list[Finding]:
    """Read the findings trivy.sh wrote, one JSON object per line.

    Args:
        path: The findings file.
        scanner: The name the findings give their scanner.

    Raises:
        GateError: The file is missing, or a line is not a finding.
    """
    try:
        lines = path.read_text().splitlines()
    except OSError as e:
        message = f"trivy.sh wrote no findings file: {e}"
        raise GateError(message) from e
    findings: list[Finding] = []
    for line in lines:
        try:
            entry = json.loads(line)
            findings.append(
                Finding(
                    scanner=scanner,
                    vuln_id=str(entry["id"]),
                    aliases=tuple(str(alias) for alias in entry.get("aliases") or []),
                    package=str(entry["package"]),
                    version=str(entry.get("version") or ""),
                    fix=str(entry.get("fix") or ""),
                    severity=str(entry.get("severity") or "").lower(),
                )
            )
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            message = f"trivy.sh wrote a line that is not a finding: {e!r}"
            raise GateError(message) from e
    return findings


def grype_image(dockerfile: Path) -> str:
    """Return the Grype image the FROM line of docker/grype/Dockerfile names.

    Raises:
        GateError: The file cannot be read, or names no release tag pinned by digest.
    """
    try:
        text = dockerfile.read_text()
    except OSError as e:
        message = f"the Grype pin {dockerfile} cannot be read: {e}"
        raise GateError(message) from e
    found = _GRYPE_FROM.search(text)
    if found is None:
        message = (
            f"{dockerfile} pins no anchore/grype image by digest: write its FROM line as "
            "anchore/grype:vX.Y.Z@sha256:<digest of the tag's index>"
        )
        raise GateError(message)
    return str(found.group(1))


def grype_matches(report: dict[str, Any]) -> list[Any]:
    """Return the matches list of a Grype report.

    Raises:
        TypeError: The report's matches are not a list.
    """
    matches = report["matches"]
    if not isinstance(matches, list):
        message = "matches is not a list"
        raise TypeError(message)
    return matches


def grype_findings(output: str) -> list[Finding]:
    """Read the findings of Grype's JSON report.

    Raises:
        GateError: The output is not a Grype report, or Grype found no OS in the image.
    """
    try:
        report = json.loads(output)
        matches = grype_matches(report)
        findings: list[Finding] = []
        for match in matches:
            vulnerability = match["vulnerability"]
            artifact = match["artifact"]
            fix = vulnerability.get("fix") or {}
            fixed = (fix.get("state") == "fixed" and fix.get("versions")) or []
            findings.append(
                Finding(
                    scanner="Grype",
                    vuln_id=str(vulnerability["id"]),
                    aliases=tuple(
                        str(related["id"]) for related in match.get("relatedVulnerabilities") or []
                    ),
                    package=str(artifact["name"]),
                    version=str(artifact.get("version") or ""),
                    fix=", ".join(str(version) for version in fixed),
                    severity=str(vulnerability.get("severity") or "").lower(),
                )
            )
        distro = report.get("distro") or {}
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        message = f"Grype's output is not a JSON report of matches: {e!r}"
        raise GateError(message) from e
    if not isinstance(distro, dict) or not distro.get("name"):
        message = (
            "Grype found no OS in the image (its report names no distro), so it matched "
            "no OS package"
        )
        raise GateError(message)
    return findings


def run(command: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run a command in the repository root and capture its output.

    Raises:
        GateError: It cannot be started or does not end within the timeout.
    """
    try:
        # The arguments are a command and its values as argv entries, never a shell line.
        return subprocess.run(  # noqa: S603  # no shell; each value is one argv entry
            command,
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=SCANNER_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        message = f"{command[0]} did not run: {e}"
        raise GateError(message) from e


def last_line(text: str) -> str:
    """Return the last non-blank line of the text, clipped, or "no output"."""
    lines = [line for line in text.splitlines() if line.strip()]
    return clip(lines[-1]) if lines else "no output"


def scan(image: str, number: int, work: Path, env: dict[str, str], grype: str) -> list[Finding]:
    """Save the image and scan the archive with Trivy and Grype.

    The archive is deleted afterwards.

    Raises:
        GateError: The image cannot be saved, or a scanner did not run.
    """
    archive = work / f"image-{number}.tar"
    try:
        return _scan_archive(image, number, archive, env, grype)
    finally:
        archive.unlink(missing_ok=True)


def _scan_archive(
    image: str, number: int, archive: Path, env: dict[str, str], grype: str
) -> list[Finding]:
    work = archive.parent
    saved = run(["docker", "image", "save", "--output", str(archive), image], env)
    if saved.returncode != 0:
        message = f"docker could not save {image}: {last_line(saved.stderr)}"
        raise GateError(message)
    trivy_file = work / f"trivy-{number}.jsonl"
    trivy = run(
        [
            ".github/scripts/trivy.sh",
            "report",
            f"archive:{archive}",
            str(trivy_file),
        ],
        env,
    )
    sys.stdout.write(trivy.stdout)
    if trivy.returncode != 0:
        message = f"trivy.sh exited {trivy.returncode}: {last_line(trivy.stdout)}"
        raise GateError(message)
    found = trivy_findings(trivy_file)
    grype_db = work / "grype-db"
    grype_db.mkdir(exist_ok=True)
    grype_tmp = work / f"grype-tmp-{number}"
    grype_tmp.mkdir(exist_ok=True)
    # As the caller's uid, so that everything Grype writes (its DB, its unpacked layers) stays
    # the caller's to delete; the image sets no user of its own.
    scanned = run(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--env",
            "GRYPE_DB_CACHE_DIR=/grype-db",
            "--env",
            "GRYPE_CHECK_FOR_APP_UPDATE=false",
            "--env",
            "TMPDIR=/grype-tmp",
            "--volume",
            f"{archive}:/scan/image.tar:ro",
            "--volume",
            f"{grype_db}:/grype-db",
            "--volume",
            f"{grype_tmp}:/grype-tmp",
            grype,
            "docker-archive:/scan/image.tar",
            "--by-cve",
            "--output",
            "json",
        ],
        env,
    )
    if scanned.returncode != 0:
        message = f"Grype exited {scanned.returncode}: {last_line(scanned.stderr)}"
        raise GateError(message)
    found.extend(grype_findings(scanned.stdout))
    return found


def shown(path: Path) -> str:
    """Return how messages name a file.

    That is from the repository root when it is in the repository, else as given.
    """
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def cedar_source(path: Path) -> tuple[str, str]:
    """Return the cedar-agent tag and its commit that a source.toml names.

    An example is docker/cedar-agent/source.toml.

    Raises:
        GateError: The file cannot be read or parsed, has a key other than tag and commit or
            misses one, its tag is not text, or its commit is not a full commit id.
    """
    name = shown(path)
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except OSError as e:
        message = f"{name} cannot be read: {e.strerror}"
        raise GateError(message) from e
    except tomllib.TOMLDecodeError as e:
        message = f"{name} cannot be read: {e}"
        raise GateError(message) from e
    unknown = set(data) - CEDAR_SOURCE_KEYS
    missing = CEDAR_SOURCE_KEYS - set(data)
    if unknown or missing:
        message = f"{name}: unknown keys {sorted(unknown)}, missing keys {sorted(missing)}"
        raise GateError(message)
    tag, commit = data["tag"], data["commit"]
    if not isinstance(tag, str) or not tag.strip():
        message = f"{name}: tag must be text, the cedar-agent tag docker/Dockerfile pins"
        raise GateError(message)
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        message = f"{name}: commit must be the tag's full commit, 40 lowercase hex digits"
        raise GateError(message)
    return tag, commit


def tag_commit(tag: str, env: dict[str, str]) -> str:
    """Return the commit that cedar-agent's tag points to on GitHub.

    For an annotated tag, that is the commit it peels to.

    Raises:
        GateError: git ls-remote failed, or cedar-agent has no such tag.
    """
    ref = f"refs/tags/{tag}"
    peeled = ref + "^{}"
    listed = run(
        ["git", "ls-remote", "--", CEDAR_REMOTE, ref, peeled],
        {
            **env,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        },
    )
    if listed.returncode != 0:
        message = f"git ls-remote {CEDAR_REMOTE} failed: {last_line(listed.stderr)}"
        raise GateError(message)
    refs: dict[str, str] = {}
    for line in listed.stdout.splitlines():
        commit, _, name = line.partition("\t")
        refs[name] = commit
    commit = refs.get(peeled) or refs.get(ref)
    if commit is None:
        message = f"cedar-agent has no tag {clip(tag)}"
        raise GateError(message)
    return commit


def scan_cedar_lock(work: Path, env: dict[str, str], source: Path) -> list[Finding]:
    """Fetch the Cargo.lock that the Cedar image's cedar-agent was built from, and scan it.

    The source file names the commit; the lock is scanned with Trivy.

    Raises:
        GateError: The source cannot be read, its commit is not its tag's, or the lock cannot
            be fetched or scanned. The message says that cedar-agent's crates were not scanned.
    """
    try:
        return _scan_cedar_lock(work, env, source)
    except GateError as e:
        message = f"cedar-agent's crates were not scanned: {e}"
        raise GateError(message) from e


def _scan_cedar_lock(work: Path, env: dict[str, str], source: Path) -> list[Finding]:
    tag, commit = cedar_source(source)
    tagged = tag_commit(tag, env)
    if tagged != commit:
        message = (
            f"{shown(source)}: commit {commit} is not the commit of cedar-agent's tag "
            f"{clip(tag)}, {clip(tagged)}, so its Cargo.lock may not be the one the binary "
            "was built from"
        )
        raise GateError(message)
    url = CEDAR_LOCK_URL.format(commit=commit)
    sys.stdout.write(f"image-gate: cedar-agent {clip(tag)}'s crates, from {url}\n")
    lock = work / "cedar-agent-Cargo.lock"
    fetched = run(
        [
            "curl",
            "--disable",
            "--fail",
            "--silent",
            "--show-error",
            "--proto",
            "=https",
            "--tlsv1.2",
            "--max-time",
            str(FETCH_TIMEOUT_SECONDS),
            "--retry",
            "3",
            "--output",
            str(lock),
            url,
        ],
        env,
    )
    if fetched.returncode != 0:
        message = f"fetching {url} failed: {last_line(fetched.stderr)}"
        raise GateError(message)
    findings_file = work / "trivy-cedar-agent.jsonl"
    scanned = run(
        [
            ".github/scripts/trivy.sh",
            "report",
            f"cargo-lock:{lock}",
            str(findings_file),
        ],
        env,
    )
    sys.stdout.write(scanned.stdout)
    if scanned.returncode != 0:
        message = f"trivy.sh exited {scanned.returncode}: {last_line(scanned.stdout)}"
        raise GateError(message)
    return trivy_findings(findings_file, CEDAR_LOCK_SCANNER)


def judge(
    image: str,
    findings: list[Finding],
    waivers: list[Waiver],
    today: dt.date,
    used: set[Waiver],
) -> ImageResult:
    """Sort an image's fixable HIGH and CRITICAL findings into blocking and waived.

    The waivers that covered one are recorded in ``used``.
    """
    repository = repository_of(image)
    result = ImageResult(image=image)
    for finding in findings:
        result.counts[finding.scanner] = result.counts.get(finding.scanner, 0) + 1
    merged: dict[tuple[str, str, str], tuple[Finding, list[str]]] = {}
    for finding in findings:
        if not finding.fixable_and_severe:
            continue
        _, scanners = merged.setdefault(finding.key, (finding, []))
        if finding.scanner not in scanners:
            scanners.append(finding.scanner)
    for finding, scanners in merged.values():
        covering = [waiver for waiver in waivers if waiver.covers(finding, repository)]
        used.update(covering)
        in_force = [waiver for waiver in covering if waiver.expires >= today]
        if in_force:
            result.waived.append((finding, scanners, in_force[0]))
            continue
        result.blocking.append((finding, scanners))
        if covering:
            result.expired.append((finding, covering[0]))
    return result


def finding_line(finding: Finding, scanners: list[str]) -> str:
    """Return one finding as one report line, naming the scanners that saw it."""
    return (
        f"{clip(finding.vuln_id)} {finding.severity} {clip(finding.package)} "
        f"{clip(finding.version)}, fixed in {clip(finding.fix)} ({', '.join(scanners)})"
    )


def markdown(value: str) -> str:
    """Return a value for a Markdown table cell."""
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("`", "'")


def render_summary(results: list[ImageResult]) -> str:
    """Return the Markdown report for the job summary."""
    lines = ["## Image gate (Trivy and Grype)", ""]
    for result in results:
        if result.error:
            verdict = f"did not run: {markdown(result.error)}"
        elif result.blocking:
            verdict = f"**{len(result.blocking)} findings block it**"
        else:
            verdict = "passes"
        lines.append(f"### `{markdown(result.image)}`: {verdict}")
        lines.append("")
        rows = [("blocks", finding, scanners) for finding, scanners in result.blocking]
        rows += [
            (f"waived until {waiver.expires}", finding, scanners)
            for finding, scanners, waiver in result.waived
        ]
        if rows:
            lines += [
                "| | Vulnerability | Severity | Package | Installed | Fixed in | Seen by |",
                "|---|---|---|---|---|---|---|",
            ]
            for status, finding, scanners in rows:
                cells = [
                    status,
                    clip(finding.vuln_id),
                    finding.severity,
                    clip(finding.package),
                    clip(finding.version),
                    clip(finding.fix),
                    ", ".join(scanners),
                ]
                lines.append("| " + " | ".join(markdown(cell) for cell in cells) + " |")
            lines.append("")
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the command line of the gate.

    Args:
        argv: The arguments, without the program name; None reads sys.argv.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(
        description="Gate container images on Trivy and Grype findings."
    )
    parser.add_argument("images", nargs="+", help="images in the local Docker daemon")
    parser.add_argument("--waivers", type=Path, default=WAIVERS, help="the waiver file")
    parser.add_argument(
        "--cedar-source",
        type=Path,
        default=CEDAR_SOURCE,
        help="the cedar-agent tag and commit of the Cedar images' binary",
    )
    parser.add_argument("--summary", type=Path, help="a file to append the report to")
    return parser.parse_args(argv)


def install_trivy(env: dict[str, str]) -> None:
    """Install Trivy with fetch-tool.sh.

    Raises:
        GateError: The install fails. Its output is written first.
    """
    fetched = run([".github/scripts/fetch-tool.sh", "trivy"], env)
    if fetched.returncode != 0:
        sys.stdout.write(fetched.stdout + fetched.stderr)
        message = "installing Trivy with fetch-tool.sh failed"
        raise GateError(message)


def local_today() -> dt.date:
    """Return today's date in the machine's time zone, as date.today() does."""
    return dt.datetime.now(dt.UTC).astimezone().date()


def make_work_dir() -> Path:
    """Create the temporary directory the scans write into.

    Raises:
        GateError: The directory cannot be created.
    """
    base = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
    try:
        return Path(tempfile.mkdtemp(prefix="image-gate.", dir=base))
    except OSError as e:
        message = f"creating a temporary directory failed: {e}"
        raise GateError(message) from e


def cedar_findings(
    args: argparse.Namespace, work: Path, env: dict[str, str]
) -> tuple[list[Finding], str]:
    """Scan the cedar-agent lock once when an image is a Cedar image.

    Returns:
        The findings, and the error that stops the Cedar images when the scan failed.
    """
    if not any(is_cedar(image) for image in args.images):
        return [], ""
    try:
        return scan_cedar_lock(work, env, args.cedar_source), ""
    except GateError as e:
        return [], str(e)


def report_image(result: ImageResult) -> None:
    """Write the verdict lines of one image to stdout."""
    counts = ", ".join(f"{name} {count}" for name, count in result.counts.items())
    sys.stdout.write(
        f"image-gate: {result.image}: findings by scanner: {counts or 'none'}; "
        f"{len(result.blocking)} block, {len(result.waived)} waived\n"
    )
    for finding, scanners in result.blocking:
        sys.stdout.write(f"image-gate:   blocks: {finding_line(finding, scanners)}\n")
    for _finding, waiver in result.expired:
        sys.stdout.write(
            f"image-gate:   the waiver of {waiver.label()} expired on {waiver.expires}\n"
        )
    for finding, scanners, waiver in result.waived:
        sys.stdout.write(
            f"image-gate:   waived until {waiver.expires}: {finding_line(finding, scanners)}\n"
        )


def report_unused_waivers(waivers: list[Waiver], used: set[Waiver], images: list[str]) -> None:
    """Write each waiver that covered no finding of any image scanned."""
    scanned = {repository_of(image) for image in images}
    for waiver in waivers:
        if waiver in used:
            continue
        note = ""
        if waiver.images is not None and scanned.isdisjoint(waiver.images):
            note = ": none of its images was scanned"
        sys.stdout.write(f"image-gate: the waiver of {waiver.label()} covers no finding{note}\n")


def gate(args: argparse.Namespace, today: dt.date) -> list[ImageResult]:
    """Scan and judge every image; the waiver file is read first.

    Raises:
        GateError: The gate cannot run as a whole: an image is named twice, the waiver file is
            refused, or Grype or Trivy cannot be set up.
    """
    twice = sorted({image for image in args.images if args.images.count(image) > 1})
    if twice:
        message = f"{', '.join(twice)} is named more than once: name each image once"
        raise GateError(message)
    waivers = load_waivers(args.waivers, today)
    grype = grype_image(GRYPE_DOCKERFILE)
    env = {
        key: value for key, value in os.environ.items() if key not in ("GH_TOKEN", "GITHUB_TOKEN")
    }
    install_trivy(env)
    work = make_work_dir()
    cedar, cedar_error = cedar_findings(args, work, env)
    results: list[ImageResult] = []
    used: set[Waiver] = set()
    for number, image in enumerate(args.images):
        sys.stdout.write(f"image-gate: {image}\n")
        cedar_image = is_cedar(image)
        if cedar_image and cedar_error:
            results.append(ImageResult(image=image, error=cedar_error))
            continue
        try:
            findings = scan(image, number, work, env, grype)
        except GateError as e:
            results.append(ImageResult(image=image, error=str(e)))
            continue
        if cedar_image:
            findings.extend(cedar)
        result = judge(image, findings, waivers, today, used)
        results.append(result)
        report_image(result)
    if all(not result.error for result in results):
        report_unused_waivers(waivers, used, args.images)
    return results


def list_waivers(argv: list[str], today: dt.date) -> int:
    """Print the waivers of the waiver file, checked as the gate checks them.

    They are printed soonest expiry first, one JSON object per line.

    Args:
        argv: The arguments other than --list-waivers.
        today: The day the expiries are checked against.

    Returns:
        0 when it printed the waivers; 2 for wrong arguments or a waiver file the gate refuses.
    """
    parser = argparse.ArgumentParser(
        prog=f"image_gate.py {LIST_WAIVERS}",
        description="Print the waivers as JSON lines, the soonest expiry first; scan nothing.",
    )
    parser.add_argument("--waivers", type=Path, default=WAIVERS, help="the waiver file")
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 0 if e.code in (None, 0) else 2
    try:
        waivers = load_waivers(args.waivers, today)
    except GateError as e:
        sys.stderr.write(f"image-gate: {e}\n")
        return 2
    for waiver in sorted(waivers, key=lambda w: (w.expires, w.vuln_id, w.package)):
        record = {
            "id": waiver.vuln_id,
            "package": waiver.package,
            "version": waiver.version,
            "images": list(waiver.images) if waiver.images is not None else None,
            "expires": waiver.expires.isoformat(),
            "reason": waiver.reason,
        }
        sys.stdout.write(f"{json.dumps(record)}\n")
    return 0


def conclude(results: list[ImageResult]) -> int:
    """Write the annotation of each image that did not pass, and the verdict.

    Returns:
        The exit code: the highest of the images' codes.
    """
    for result in results:
        if result.error:
            sys.stdout.write(
                f"::error title=Image gate::{result.image}: the gate did not run: "
                f"{clip(result.error, 300)}\n"
            )
        elif result.blocking:
            sys.stdout.write(
                f"::error title=Image gate::{result.image}: {len(result.blocking)} "
                "fixable HIGH or CRITICAL vulnerabilities; upgrade the package, or "
                "waive one in .github/image-waivers.toml with a reason and an expiry\n"
            )
    code = max(result.code for result in results)
    sys.stdout.write(f"image-gate: {['PASS', 'FAIL', 'DID NOT RUN'][code]}\n")
    return code


def main(argv: list[str] | None = None) -> int:
    """Run the gate, or list the waivers with --list-waivers.

    Args:
        argv: The arguments, without the program name; None reads sys.argv.

    Returns:
        The gate's exit code.
    """
    arguments = sys.argv[1:] if argv is None else list(argv)
    if LIST_WAIVERS in arguments:
        arguments.remove(LIST_WAIVERS)
        return list_waivers(arguments, local_today())
    token = secrets.token_hex(16)
    sys.stdout.write(f"::stop-commands::{token}\n")
    sys.stdout.flush()
    resumed = False

    def resume() -> None:
        nonlocal resumed
        if not resumed:
            sys.stdout.write(f"::{token}::\n")
            sys.stdout.flush()
            resumed = True

    try:
        try:
            args = parse_args(arguments)
        except SystemExit as e:
            resume()
            sys.stdout.write("::error title=Image gate::wrong arguments; the gate did not run\n")
            return 0 if e.code in (None, 0) else 2
        try:
            results = gate(args, local_today())
        except GateError as e:
            sys.stdout.write(f"image-gate: {e}\n")
            resume()
            sys.stdout.write(f"::error title=Image gate::the gate did not run: {clip(e, 300)}\n")
            return 2
        if args.summary is not None:
            try:
                with args.summary.open("a") as handle:
                    handle.write(render_summary(results))
            except OSError as e:
                resume()
                sys.stdout.write(f"::error title=Image gate::writing {args.summary} failed: {e}\n")
                return 2
        resume()
        return conclude(results)
    finally:
        resume()


if __name__ == "__main__":
    sys.exit(main())
