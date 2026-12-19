// The security scan's report: the Slack message and the job summary, built from the results that
// security-scan.sh leaves in one directory. security-scan.sh runs this once every source has ended;
// it writes the summary and the headline, then posts the message to the security channel.
//
// Each source leaves its results under its name: <name>.exit (0 clean, 1 findings, 2 did not
// complete, 3 skipped), <name>.state (one line on what it scanned), <name>.findings (one JSON
// object per line) and <name>.out (its log). A source without a usable result is shown as
// "did not complete", so the report never reads clean while one is missing.
//
// Dependabot alerts and secrets are private findings: Slack lists them, while the job summary,
// which is public, counts them only. Every value from a scanner or from GitHub is untrusted and
// is escaped here before it is shown.
//
// Arguments: --repo owner/name, --run-url, --results <dir>, --source <name> once per source in
// report order, --summary-out <file> and, optionally, --headline-out <file>. The webhook is read
// from SECURITY_SLACK_WEBHOOK_URL.
//
// Exit codes: as runStep in slack.ts (0 posted, or no webhook on a fork; 1 Slack did not take the
// message, or the webhook is not set on the upstream repository; 2 bad arguments, or a file that
// cannot be written).

import { readFileSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { parseArgs } from "node:util";

import {
  type Block,
  codeSpan,
  escapeMrkdwn,
  header,
  InputError,
  type Io,
  type Message,
  PINGS,
  processIo,
  runStep,
  type SlackPayload,
  section,
} from "./slack.ts";

export const SECRET_NAME = "SECURITY_SLACK_WEBHOOK_URL";

/** The longest text a value is escaped to; the Slack payload check cuts a block that is longer. */
const TEXT_MAX = 3000;
const MAX_LISTED = 15;
// The longest line of a list, so the blocks of a list stay within Slack's limit on their count.
const MAX_LINE = 600;
const MAX_SUMMARY_LISTED = 30;
const MAX_TITLE = 120;
const MAX_REASON = 300;
const MAX_ACTION = 200;
const NO_FIX = "no fix released";
const HTTPS_URL = /^https:\/\/[^\s<>|()[\]"]+$/;
// The name a script of .github/scripts puts in front of each line of its log.
const SCRIPT_PREFIX = /^(security-scan|trivy|vuln|fetch-tool|notify): /;
// The lines that name no cause: the end marker of a failed run, a target's verdict and its
// progress line. A target that failed and a later target that passed both write to the same log.
const NO_CAUSE = /(DID NOT RUN|: (PASS|FAIL|scanning))$/;
// Whitespace and control characters, which collapse into one space.
const WHITESPACE = /[\s\p{Cc}]+/gu;

type Severity = "critical" | "high" | "medium" | "low" | "unscored";
type SourceKind = "vulns" | "alerts" | "secrets" | "verified";

export type SourceName =
  | "image-opal-server"
  | "image-opal-client"
  | "image-opal-client-standalone"
  | "image-opal-client-cedar"
  | "cedar-agent-crates"
  | "pypi-latest"
  | "floor"
  | "ceiling"
  | "dependabot-alerts"
  | "history-secrets"
  | "verified-secrets";

const SEVERITY_ORDER: Readonly<Record<Severity, number>> = {
  critical: 0,
  high: 1,
  medium: 2,
  low: 3,
  unscored: 4,
};
const SEVERE: readonly Severity[] = ["critical", "high"];

interface SourceInfo {
  readonly scanner: string;
  readonly scope: string;
  readonly label: string;
  readonly kind: SourceKind;
  readonly private: boolean;
  /** Whether the state names what was scanned, which then replaces the fixed scope. */
  readonly scopeFromState: boolean;
}

const SOURCES: Readonly<Record<SourceName, SourceInfo>> = {
  "image-opal-server": {
    scanner: "Trivy",
    scope: "opal-server:latest",
    label: "server image",
    kind: "vulns",
    private: false,
    scopeFromState: false,
  },
  "image-opal-client": {
    scanner: "Trivy",
    scope: "opal-client:latest",
    label: "client image",
    kind: "vulns",
    private: false,
    scopeFromState: false,
  },
  "image-opal-client-standalone": {
    scanner: "Trivy",
    scope: "opal-client-standalone:latest",
    label: "client image",
    kind: "vulns",
    private: false,
    scopeFromState: false,
  },
  "image-opal-client-cedar": {
    scanner: "Trivy",
    scope: "opal-client-cedar:latest",
    label: "client image",
    kind: "vulns",
    private: false,
    scopeFromState: false,
  },
  "cedar-agent-crates": {
    scanner: "Trivy",
    scope: "cedar-agent crates",
    label: "cedar-agent",
    kind: "vulns",
    private: false,
    scopeFromState: true,
  },
  "pypi-latest": {
    scanner: "Trivy",
    scope: "PyPI",
    label: "PyPI",
    kind: "vulns",
    private: false,
    scopeFromState: true,
  },
  floor: {
    scanner: "Trivy",
    scope: "oldest allowed versions",
    label: "floor",
    kind: "vulns",
    private: false,
    scopeFromState: false,
  },
  ceiling: {
    scanner: "Trivy",
    scope: "newest allowed versions",
    label: "ceiling",
    kind: "vulns",
    private: false,
    scopeFromState: false,
  },
  "dependabot-alerts": {
    scanner: "Dependabot alerts",
    scope: "all ecosystems",
    label: "Dependabot",
    kind: "alerts",
    private: true,
    scopeFromState: false,
  },
  "history-secrets": {
    scanner: "gitleaks",
    scope: "git history",
    label: "gitleaks",
    kind: "secrets",
    private: true,
    scopeFromState: false,
  },
  "verified-secrets": {
    scanner: "TruffleHog",
    scope: "git history, verified only",
    label: "TruffleHog",
    kind: "verified",
    private: true,
    scopeFromState: false,
  },
};

/** The image scans. Their state is not shown in the result: the image name is the scope. */
const IMAGES: readonly SourceName[] = [
  "image-opal-server",
  "image-opal-client",
  "image-opal-client-standalone",
  "image-opal-client-cedar",
];

interface Finding {
  id: string;
  severity: Severity;
  score: number | null;
  title: string;
  url: string;
  remediation: string;
  packages: string[];
  sources: string[];
  aliases: Set<string>;
  private: boolean;
}

interface Secret {
  readonly rule: string;
  readonly where: string;
  readonly commit: string;
  readonly action: string;
  readonly verified: boolean;
}

export interface Source {
  readonly name: SourceName;
  readonly info: SourceInfo;
  readonly scope: string;
  readonly exitCode: number;
  readonly state: string;
  readonly reason: string;
  readonly findings: readonly Finding[];
  readonly secrets: readonly Secret[];
}

type JsonEntry = Readonly<Record<string, unknown>>;

/** A findings file's entries; badLine is the number of the first line that is not JSON, or null. */
interface Entries {
  readonly findings: Finding[];
  readonly secrets: Secret[];
  readonly badLine: number | null;
}

export interface Report {
  readonly payload: SlackPayload;
  readonly summary: string;
  readonly headline: string;
}

function isSourceName(value: string): value is SourceName {
  return Object.hasOwn(SOURCES, value);
}

/** Whether a source ended with a usable result: clean, findings, or skipped. */
function complete(source: Source): boolean {
  return source.exitCode === 0 || source.exitCode === 1 || source.exitCode === 3;
}

/** The text with whitespace and control characters collapsed into single spaces. */
function flatten(text: string): string {
  return text.replace(WHITESPACE, " ").trim();
}

/** Text for GitHub Markdown, escaped so it opens no link, tag, cell or code. */
export function escapeMarkdown(text: string): string {
  let escaped = flatten(text).replaceAll("\\", "\\\\");
  for (const char of "`*_[]|") {
    escaped = escaped.replaceAll(char, `\\${char}`);
  }
  return escaped.replaceAll("<", "&lt;").replaceAll(">", "&gt;");
}

function truncate(text: string, limit: number): string {
  const flat = flatten(text);
  return flat.length <= limit ? flat : `${flat.slice(0, limit - 1)}…`;
}

function textOf(value: unknown): string {
  return typeof value === "string" ? value : "";
}

/** A positive CVSS score, or null for anything else. */
function scoreOf(value: unknown): number | null {
  if (typeof value === "boolean") {
    return null;
  }
  const number = Number(String(value ?? "").trim());
  return Number.isFinite(number) && number > 0 ? number : null;
}

/** A scanner's severity word as one of the report's levels; else the level of the CVSS score. */
export function normaliseSeverity(value: unknown, score: number | null): Severity {
  let word = textOf(value).trim().toLowerCase();
  if (word === "moderate") {
    word = "medium";
  }
  if (word === "critical" || word === "high" || word === "medium" || word === "low") {
    return word;
  }
  if (score === null || score <= 0) {
    return "unscored";
  }
  if (score >= 9) {
    return "critical";
  }
  if (score >= 7) {
    return "high";
  }
  return score >= 4 ? "medium" : "low";
}

function remediationOf(fixed: string): string {
  return fixed === "" ? NO_FIX : `fix: ${fixed}`;
}

/** The file's text, or null when it does not exist or cannot be read. */
function readText(path: string): string | null {
  try {
    return readFileSync(path, "utf8");
  } catch {
    return null;
  }
}

/**
 * Why a source did not complete. A failed target ends with a line that says it did not run, and
 * the line before it is the cause, so that is taken first. Otherwise: the last line of the log
 * that names a cause.
 */
function reasonOf(log: string | null): string {
  if (log === null) {
    return "it left no log";
  }
  const lines = log
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line !== "");
  const ended = lines.findLastIndex((line) => line.endsWith("DID NOT RUN"));
  const before = ended > 0 ? lines[ended - 1] : undefined;
  if (before !== undefined && !NO_CAUSE.test(before)) {
    return truncate(before.replace(SCRIPT_PREFIX, ""), MAX_REASON);
  }
  const causes = lines.filter((line) => !NO_CAUSE.test(line));
  const last = causes.at(-1);
  if (last === undefined) {
    return "its log names no cause";
  }
  return truncate(last.replace(SCRIPT_PREFIX, ""), MAX_REASON);
}

function parseEntry(line: string): JsonEntry | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(line);
  } catch {
    return null;
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    return null;
  }
  return parsed as JsonEntry;
}

function vulnerabilityOf(entry: JsonEntry, info: SourceInfo): Finding {
  const score = scoreOf(entry["score"]);
  const pkg = textOf(entry["package"]) || "?";
  const version = textOf(entry["version"]);
  const ecosystem = textOf(entry["ecosystem"]);
  let shown = version === "" ? pkg : `${pkg}@${version}`;
  if (info.kind === "alerts") {
    shown = ecosystem === "" ? pkg : `${pkg} (${ecosystem})`;
  }
  const aliases = entry["aliases"];
  const list = Array.isArray(aliases) ? aliases : [];
  return {
    id: textOf(entry["id"]) || "?",
    severity: normaliseSeverity(entry["severity"], score),
    score,
    title: textOf(entry["title"]),
    url: textOf(entry["url"]),
    remediation: remediationOf(textOf(entry["fix"])),
    packages: [shown],
    sources: [info.label],
    aliases: new Set(list.filter((a): a is string => typeof a === "string" && a !== "")),
    private: info.private,
  };
}

function secretOf(entry: JsonEntry, info: SourceInfo): Secret {
  return {
    rule: textOf(entry["id"]) || "?",
    where: textOf(entry["package"]) || "?",
    commit: textOf(entry["version"]),
    action: textOf(entry["fix"]),
    verified: info.kind === "verified",
  };
}

/** The findings and secrets of a source's findings file, up to its first line that is not JSON. */
function readEntries(path: string, info: SourceInfo): Entries {
  const findings: Finding[] = [];
  const secrets: Secret[] = [];
  const lines = (readText(path) ?? "").split("\n");
  for (const [index, line] of lines.entries()) {
    if (line.trim() === "") {
      continue;
    }
    const entry = parseEntry(line);
    if (entry === null) {
      return { findings, secrets, badLine: index + 1 };
    }
    if (info.kind === "secrets" || info.kind === "verified") {
      secrets.push(secretOf(entry, info));
    } else {
      findings.push(vulnerabilityOf(entry, info));
    }
  }
  return { findings, secrets, badLine: null };
}

/** One source's result from the results directory. A broken result never reads as clean. */
export function readSource(results: string, name: SourceName): Source {
  const info = SOURCES[name];
  const rawExit = readText(join(results, `${name}.exit`));
  const trimmedExit = (rawExit ?? "").trim();
  const exitCode = /^[+-]?\d+$/.test(trimmedExit) ? Number(trimmedExit) : -1;
  const state = (readText(join(results, `${name}.state`)) ?? "").split("\n")[0]?.trim() ?? "";
  const scope = info.scopeFromState && state !== "" ? state : info.scope;
  const base = { name, info, scope, state, findings: [], secrets: [], reason: "" };
  if (rawExit === null) {
    return { ...base, exitCode: 2, reason: "it has no result" };
  }
  if (exitCode < 0 || exitCode > 3) {
    return { ...base, exitCode: 2, reason: `its exit code '${trimmedExit}' is not 0 to 3` };
  }
  const { findings, secrets, badLine } = readEntries(join(results, `${name}.findings`), info);
  if (exitCode === 2) {
    // A source that did not complete keeps the findings it reported; its reason says it is partial.
    const reason = reasonOf(readText(join(results, `${name}.out`)));
    return { ...base, exitCode, reason, findings, secrets };
  }
  if (badLine !== null) {
    return { ...base, exitCode: 2, reason: `line ${badLine} of its findings is not a JSON object` };
  }
  if (exitCode === 1 && findings.length === 0 && secrets.length === 0) {
    return { ...base, exitCode: 2, reason: "it reported findings but listed none" };
  }
  return { ...base, exitCode, findings, secrets };
}

/**
 * One finding per advisory across every source, keeping the worst severity seen. Two findings
 * are the same advisory when their IDs or aliases meet. The remediation is the first that names
 * a fix, and a finding is private when any source that saw it is private.
 */
export function merge(sources: readonly Source[]): Finding[] {
  const byKey = new Map<string, Finding>();
  const merged: Finding[] = [];
  for (const finding of sources.flatMap((source) => source.findings)) {
    const keys = [finding.id, ...finding.aliases].filter((key) => key !== "" && key !== "?");
    const found = keys.map((key) => byKey.get(key)).find((value) => value !== undefined);
    const target: Finding = found ?? {
      ...finding,
      packages: [],
      sources: [],
      aliases: new Set<string>(),
    };
    if (found === undefined) {
      merged.push(target);
    } else if (SEVERITY_ORDER[finding.severity] < SEVERITY_ORDER[target.severity]) {
      target.severity = finding.severity;
      target.score = finding.score;
    } else if (finding.severity === target.severity && (finding.score ?? 0) > (target.score ?? 0)) {
      target.score = finding.score;
    }
    if (target.remediation === NO_FIX) {
      target.remediation = finding.remediation;
    }
    target.title = target.title || finding.title;
    target.url = target.url || finding.url;
    target.private = target.private || finding.private;
    for (const key of keys) {
      target.aliases.add(key);
      byKey.set(key, target);
    }
    target.packages.push(...finding.packages.filter((p) => !target.packages.includes(p)));
    target.sources.push(...finding.sources.filter((s) => !target.sources.includes(s)));
  }
  return merged.sort(
    (a, b) =>
      SEVERITY_ORDER[a.severity] - SEVERITY_ORDER[b.severity] ||
      (b.score ?? 0) - (a.score ?? 0) ||
      (a.id < b.id ? -1 : a.id > b.id ? 1 : 0),
  );
}

function countLine(findings: readonly Finding[]): string {
  const severities = Object.keys(SEVERITY_ORDER) as Severity[];
  const parts = severities.flatMap((severity) => {
    const count = findings.filter((f) => f.severity === severity).length;
    return count === 0 ? [] : [`${count} ${severity}`];
  });
  return parts.length === 0 ? "clean" : parts.join(", ");
}

/** A source's result in plain words, without its name. */
function resultText(source: Source): string {
  if (!complete(source)) {
    return `did not complete: ${source.reason}`;
  }
  if (source.exitCode === 3) {
    return source.state === "" ? "skipped" : `skipped: ${source.state}`;
  }
  if (source.info.kind === "secrets") {
    const stripped = source.state.startsWith("history: ")
      ? source.state.slice("history: ".length)
      : source.state;
    if (stripped !== "") {
      return stripped;
    }
    return source.secrets.length > 0 ? `${source.secrets.length} new` : "clean";
  }
  if (source.info.kind === "verified") {
    return source.secrets.length > 0 ? `${source.secrets.length} verified` : "none verified";
  }
  const counted = countLine(source.findings);
  const showState =
    source.state !== "" &&
    !source.info.scopeFromState &&
    source.info.kind === "vulns" &&
    !IMAGES.includes(source.name);
  return showState ? `${counted} · ${source.state}` : counted;
}

/** The report's headline in plain words, and the Slack emoji that goes before it. */
export function headline(
  sources: readonly Source[],
  findings: readonly Finding[],
): [string, string] {
  const verified = sources.flatMap((s) => (s.info.kind === "verified" ? s.secrets : [])).length;
  const newSecrets = sources.flatMap((s) => (s.info.kind === "secrets" ? s.secrets : [])).length;
  const severe = findings.filter((f) => SEVERE.includes(f.severity)).length;
  const unscored = findings.filter((f) => f.severity === "unscored").length;
  if (verified > 0) {
    const noun = verified === 1 ? "secret that works" : "secrets that work";
    return [`TruffleHog verified ${verified} ${noun}, revoke now`, ":rotating_light:"];
  }
  const parts: string[] = [];
  if (severe > 0) {
    parts.push(`${severe} high/critical ${severe === 1 ? "vulnerability" : "vulnerabilities"}`);
  }
  if (newSecrets > 0) {
    parts.push(`${newSecrets} new ${newSecrets === 1 ? "secret" : "secrets"} in the git history`);
  }
  if (parts.length > 0) {
    return [`${parts.join(" and ")} found`, ":rotating_light:"];
  }
  if (sources.some((s) => !complete(s))) {
    return ["security scan incomplete", ":warning:"];
  }
  if (unscored > 0) {
    return [
      `no high/critical vulnerabilities, ${unscored} unscored to triage`,
      ":large_yellow_circle:",
    ];
  }
  return ["no high/critical vulnerabilities found", ":white_check_mark:"];
}

function incompleteNames(sources: readonly Source[]): string[] {
  return sources.filter((s) => !complete(s)).map((s) => `${s.info.scanner} (${s.scope})`);
}

function mrkdwn(value: string): string {
  return escapeMrkdwn(value, TEXT_MAX);
}

/** A Slack link to an https URL. A URL with a broadcast mention is not linked, only labelled. */
function slackLink(url: string, label: string): string {
  const safeLabel = mrkdwn(label).replaceAll("|", "¦");
  if (!HTTPS_URL.test(url) || PINGS.test(url)) {
    return safeLabel;
  }
  return `<${url.replaceAll("&", "&amp;")}|${safeLabel}>`;
}

function markdownLink(url: string, label: string): string {
  const safeLabel = escapeMarkdown(label);
  return HTTPS_URL.test(url) ? `[${safeLabel}](${url})` : safeLabel;
}

function slackSourceLine(source: Source): string {
  const label = `*${mrkdwn(source.info.scanner)}* (${codeSpan(source.scope, TEXT_MAX)})`;
  if (!complete(source)) {
    return `• ${label}: :warning: did not complete: ${mrkdwn(source.reason)}`;
  }
  return `• ${label}: ${mrkdwn(resultText(source))}`;
}

function scoreLabel(finding: Finding): string {
  return finding.score === null
    ? finding.severity
    : `${finding.severity} ${finding.score.toFixed(1)}`;
}

function slackFindingLine(finding: Finding): string {
  const packages = finding.packages.join(", ") || "?";
  const pieces = [`*${scoreLabel(finding)}*`, codeSpan(packages, TEXT_MAX)];
  if (finding.title !== "") {
    pieces.push(mrkdwn(truncate(finding.title, MAX_TITLE)));
  }
  pieces.push(slackLink(finding.url, finding.id));
  pieces.push(mrkdwn(finding.remediation));
  return `• ${pieces.join(" — ")} _(${mrkdwn(finding.sources.join(", "))})_`;
}

function slackSecretLine(secret: Secret): string {
  const pieces = [
    secret.verified ? "*verified*" : "*new*",
    codeSpan(secret.where, TEXT_MAX),
    mrkdwn(secret.rule),
  ];
  if (secret.commit !== "") {
    pieces.push(`commit ${codeSpan(secret.commit, TEXT_MAX)}`);
  }
  if (secret.action !== "") {
    pieces.push(mrkdwn(truncate(secret.action, MAX_ACTION)));
  }
  return `• ${pieces.join(" — ")}`;
}

/** The first `limit` lines, then a line that counts the rest. */
function capped(lines: readonly string[], limit: number, more: string): string[] {
  if (lines.length <= limit) {
    return [...lines];
  }
  return [...lines.slice(0, limit), more.replace("{}", String(lines.length - limit))];
}

/**
 * Lines in section blocks of at most TEXT_MAX characters, under an optional title in the first
 * block. A line is never split, so every line reaches Slack whole.
 */
function listBlocks(lines: readonly string[], title?: string): Block[] {
  const blocks: Block[] = [];
  let current: string[] = title === undefined ? [] : [title];
  for (const line of lines.map((entry) => truncate(entry, MAX_LINE))) {
    if (current.length > 0 && [...current, line].join("\n").length > TEXT_MAX) {
      blocks.push(section(current.join("\n")));
      current = [];
    }
    current.push(line);
  }
  if (current.length > 0) {
    blocks.push(section(current.join("\n")));
  }
  return blocks;
}

function slackPayload(
  repo: string,
  runUrl: string,
  sources: readonly Source[],
  findings: readonly Finding[],
): SlackPayload {
  const [words, emoji] = headline(sources, findings);
  const blocks: Block[] = [header(`${emoji} ${repo}: ${words}`)];
  const missing = incompleteNames(sources);
  if (missing.length > 0 && words !== "security scan incomplete") {
    const names = mrkdwn(missing.join(", "));
    blocks.push(section(`:warning: ${names} did not complete, so the results are partial.`));
  }
  blocks.push(
    section(
      "_Trivy and Dependabot: high and critical findings are listed, the rest are counted. " +
        "gitleaks and TruffleHog: every secret that needs action is listed._",
    ),
  );
  blocks.push(...listBlocks(sources.map(slackSourceLine)));
  const secrets = sources.flatMap((s) => s.secrets);
  const sortedSecrets = [...secrets].sort((a, b) => Number(b.verified) - Number(a.verified));
  if (sortedSecrets.length > 0) {
    const lines = capped(sortedSecrets.map(slackSecretLine), MAX_LISTED, "• …and {} more");
    blocks.push(...listBlocks(lines, "*Secrets*"));
  }
  const severe = findings.filter((f) => SEVERE.includes(f.severity));
  if (severe.length > 0) {
    const lines = capped(severe.map(slackFindingLine), MAX_LISTED, "• …and {} more (see the run)");
    blocks.push(...listBlocks(lines, "*High / critical*"));
  }
  const unscored = findings.filter((f) => f.severity === "unscored");
  if (unscored.length > 0) {
    const title = "*Unscored* (no severity or CVSS score, triage by hand)";
    const lines = capped(
      unscored.map(slackFindingLine),
      MAX_LISTED,
      "• …and {} more (see the run)",
    );
    blocks.push(...listBlocks(lines, title));
  }
  if (HTTPS_URL.test(runUrl)) {
    blocks.push(section(slackLink(runUrl, "Workflow run")));
  }
  return {
    text: `${emoji} ${repo}: ${words}`,
    blocks,
    unfurl_links: false,
    unfurl_media: false,
  };
}

function summaryFindingLine(finding: Finding): string {
  const pieces = [
    `**${escapeMarkdown(scoreLabel(finding))}**`,
    escapeMarkdown(finding.packages.join(", ") || "?"),
  ];
  if (finding.title !== "") {
    pieces.push(escapeMarkdown(truncate(finding.title, MAX_TITLE)));
  }
  pieces.push(markdownLink(finding.url, finding.id));
  pieces.push(escapeMarkdown(finding.remediation));
  return `- ${pieces.join(" · ")} (${escapeMarkdown(finding.sources.join(", "))})`;
}

function summaryOf(sources: readonly Source[], findings: readonly Finding[]): string {
  const [words] = headline(sources, findings);
  const body = ["## Security scan", "", escapeMarkdown(words), ""];
  const missing = incompleteNames(sources);
  if (missing.length > 0 && words !== "security scan incomplete") {
    body.push(`${escapeMarkdown(missing.join(", "))} did not complete.`, "");
  }
  body.push("| Source | Scope | Result |", "|---|---|---|");
  for (const source of sources) {
    const cells = [source.info.scanner, source.scope, resultText(source)];
    body.push(`| ${cells.map(escapeMarkdown).join(" | ")} |`);
  }
  body.push("", "The Dependabot alerts and the secrets are counted here and listed in Slack only.");
  const publicSevere = findings.filter((f) => SEVERE.includes(f.severity) && !f.private);
  if (publicSevere.length > 0) {
    const lines = capped(
      publicSevere.map(summaryFindingLine),
      MAX_SUMMARY_LISTED,
      "- …and {} more",
    );
    body.push("", "### High / critical", "", ...lines);
  }
  return body.join("\n");
}

/** Reads every named source's result and renders the report. */
export function build(
  repo: string,
  runUrl: string,
  results: string,
  names: readonly SourceName[],
): Report {
  const sources = names.map((name) => readSource(results, name));
  const findings = merge(sources);
  const [words] = headline(sources, findings);
  return {
    payload: slackPayload(repo, runUrl, sources, findings),
    summary: summaryOf(sources, findings),
    headline: words,
  };
}

interface Args {
  readonly repo: string;
  readonly runUrl: string;
  readonly results: string;
  readonly sources: readonly SourceName[];
  readonly summaryOut: string;
  readonly headlineOut: string | undefined;
}

function parseFlags(argv: readonly string[]) {
  try {
    return parseArgs({
      args: [...argv],
      strict: true,
      options: {
        repo: { type: "string" },
        "run-url": { type: "string", default: "" },
        results: { type: "string" },
        source: { type: "string", multiple: true },
        "summary-out": { type: "string" },
        "headline-out": { type: "string" },
      },
    }).values;
  } catch (error) {
    throw new InputError(`The arguments are wrong: ${(error as Error).message}`);
  }
}

function readArgs(argv: readonly string[]): Args {
  const values = parseFlags(argv);
  const { repo, results, "summary-out": summaryOut } = values;
  if (repo === undefined || results === undefined || summaryOut === undefined) {
    throw new InputError("--repo, --results and --summary-out are required.");
  }
  const names = values["source"] ?? [];
  if (names.length === 0) {
    throw new InputError("At least one --source is required.");
  }
  const sources = names.map((name) => {
    if (!isSourceName(name)) {
      throw new InputError(`--source ${name} is not a known source.`);
    }
    return name;
  });
  return {
    repo,
    runUrl: values["run-url"] ?? "",
    results,
    sources,
    summaryOut,
    headlineOut: values["headline-out"],
  };
}

function writeFile(path: string, content: string): void {
  try {
    writeFileSync(path, `${content}\n`, "utf8");
  } catch (error) {
    throw new InputError(`Writing ${path} failed: ${(error as Error).message}`);
  }
}

/** Builds the report from the arguments, writes its files and posts the message. */
export async function main(io: Io, argv: readonly string[]): Promise<number> {
  let report: Report;
  let args: Args;
  try {
    args = readArgs(argv);
    if (!statSync(args.results, { throwIfNoEntry: false })?.isDirectory()) {
      throw new InputError(`${args.results} is not a directory.`);
    }
    report = build(args.repo, args.runUrl, args.results, args.sources);
    writeFile(args.summaryOut, report.summary);
    if (args.headlineOut !== undefined) {
      writeFile(args.headlineOut, report.headline);
    }
  } catch (error) {
    if (error instanceof InputError) {
      io.log(`::error title=Security report not built::${error.message}`);
      return 2;
    }
    throw error;
  }
  const message = (): Message => ({
    payload: report.payload,
    what: "the security scan report",
    secretName: SECRET_NAME,
    notConfigured:
      `${SECRET_NAME} is not set on this repository, so the security report was not posted. ` +
      "Add the secret to post it.",
  });
  return runStep(io, message);
}

if (process.argv[1] === import.meta.filename) {
  process.exitCode = await main(processIo(), process.argv.slice(2));
}
