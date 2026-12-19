import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  build,
  type Source,
  type SourceName,
  main,
  merge,
  normaliseSeverity,
  readSource,
} from "./security-slack.ts";
import { type Io } from "./slack.ts";

const REPO = "permitio/opal";
const RUN_URL = `https://github.com/${REPO}/actions/runs/4242`;
const WEBHOOK = "https://hooks.slack.com/services/T000/B000/planted";
const RUNNER = {
  GITHUB_SERVER_URL: "https://github.com",
  GITHUB_REPOSITORY: REPO,
  GITHUB_RUN_ID: "4242",
  GITHUB_SHA: "0123456789abcdef0123456789abcdef01234567",
};

let dir: string;

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "security-slack-"));
});

afterEach(() => {
  rmSync(dir, { recursive: true, force: true });
});

/** Writes one source's result files: the exit code, and the optional state, findings and log. */
function result(
  name: SourceName,
  exit: string,
  parts: { state?: string; findings?: string; out?: string } = {},
): void {
  writeFileSync(join(dir, `${name}.exit`), `${exit}\n`);
  if (parts.state !== undefined) {
    writeFileSync(join(dir, `${name}.state`), `${parts.state}\n`);
  }
  if (parts.findings !== undefined) {
    writeFileSync(join(dir, `${name}.findings`), parts.findings);
  }
  if (parts.out !== undefined) {
    writeFileSync(join(dir, `${name}.out`), parts.out);
  }
}

function vulnerability(fields: Record<string, unknown>): string {
  return `${JSON.stringify({ id: "CVE-2026-0001", severity: "high", ...fields })}\n`;
}

function recording(env: Record<string, string | undefined>, status = 200) {
  const posts: string[] = [];
  const logs: string[] = [];
  const io: Io = {
    env,
    fetch: (_url, init) => {
      posts.push(String(init.body));
      return Promise.resolve(new Response("ok", { status }));
    },
    sleep: () => Promise.resolve(),
    log: (line) => {
      logs.push(line);
    },
  };
  return { io, posts, logs };
}

describe("readSource", () => {
  it("reports a source with no exit file as incomplete", () => {
    const source = readSource(dir, "floor");
    expect(source.exitCode).toBe(2);
    expect(source.reason).toBe("it has no result");
  });

  it("reports an exit code outside 0 to 3 as incomplete", () => {
    result("floor", "7");
    expect(readSource(dir, "floor").reason).toContain("is not 0 to 3");
  });

  it("names the last log line that is a cause, without the script prefix", () => {
    result("floor", "2", {
      out: "trivy: scanning\nfetch-tool: network down\nsecurity-scan: floor DID NOT RUN\n",
    });
    const source = readSource(dir, "floor");
    expect(source.exitCode).toBe(2);
    expect(source.reason).toBe("network down");
  });

  it("reports a log with no cause as incomplete", () => {
    result("floor", "2", { out: "security-scan: floor DID NOT RUN\n" });
    expect(readSource(dir, "floor").reason).toBe("its log names no cause");
  });

  it("treats findings without a listing as incomplete", () => {
    result("floor", "1", { findings: "" });
    expect(readSource(dir, "floor").reason).toBe("it reported findings but listed none");
  });

  it("names the line of a findings file that is not a JSON object", () => {
    result("floor", "1", { findings: `${vulnerability({ package: "a" })}not json\n` });
    const source = readSource(dir, "floor");
    expect(source.exitCode).toBe(2);
    expect(source.reason).toBe("line 2 of its findings is not a JSON object");
    expect(source.findings).toEqual([]);
  });

  it("scopes PyPI by the state it wrote", () => {
    result("pypi-latest", "0", { state: "3 packages, 2 versions" });
    expect(readSource(dir, "pypi-latest").scope).toBe("3 packages, 2 versions");
  });
});

describe("normaliseSeverity", () => {
  it("maps GitHub's moderate to medium", () => {
    expect(normaliseSeverity("moderate", null)).toBe("medium");
  });

  it("takes the level from the CVSS score when the word is unknown", () => {
    expect(normaliseSeverity("unknown", 9.5)).toBe("critical");
    expect(normaliseSeverity(null, 7)).toBe("high");
    expect(normaliseSeverity(null, 4)).toBe("medium");
    expect(normaliseSeverity(null, 3.9)).toBe("low");
  });

  it("leaves a finding unscored when it has neither a word nor a positive score", () => {
    expect(normaliseSeverity(null, null)).toBe("unscored");
    expect(normaliseSeverity("", 0)).toBe("unscored");
  });
});

describe("merge", () => {
  it("counts one advisory once, keeps its worst severity and its fix, and keeps it private", () => {
    result("image-opal-server", "1", {
      findings: vulnerability({ id: "CVE-2026-0001", severity: "medium", package: "libx" }),
    });
    result("dependabot-alerts", "1", {
      findings: vulnerability({
        id: "GHSA-aaaa",
        aliases: ["CVE-2026-0001"],
        severity: "high",
        package: "libx",
        ecosystem: "pip",
        fix: "1.2.3",
      }),
    });
    const sources = [readSource(dir, "image-opal-server"), readSource(dir, "dependabot-alerts")];
    const findings = merge(sources);
    expect(findings).toHaveLength(1);
    expect(findings[0]).toMatchObject({
      severity: "high",
      remediation: "fix: 1.2.3",
      private: true,
      sources: ["server image", "Dependabot"],
    });
  });
});

describe("build", () => {
  it("says a verified secret needs revoking, first", () => {
    result("verified-secrets", "1", {
      findings: JSON.stringify({ id: "aws", package: "a.py", version: "abc123" }) + "\n",
    });
    const report = build(REPO, RUN_URL, dir, ["verified-secrets"]);
    expect(report.headline).toBe("TruffleHog verified 1 secret that works, revoke now");
  });

  it("counts severe findings and new secrets in the headline", () => {
    result("image-opal-server", "1", { findings: vulnerability({ package: "libx" }) });
    result("history-secrets", "1", {
      state: "history: 12 commits",
      findings: JSON.stringify({ id: "generic-api-key", package: "x.py", version: "abc" }) + "\n",
    });
    const report = build(REPO, RUN_URL, dir, ["image-opal-server", "history-secrets"]);
    expect(report.headline).toBe(
      "1 high/critical vulnerability and 1 new secret in the git history found",
    );
  });

  it("says the scan is incomplete when a source did not complete and nothing else is found", () => {
    result("floor", "2", { out: "fetch-tool: network down\n" });
    expect(build(REPO, RUN_URL, dir, ["floor"]).headline).toBe("security scan incomplete");
  });

  it("says how many unscored findings there are to triage", () => {
    result("floor", "1", { findings: vulnerability({ severity: "", score: null, package: "a" }) });
    expect(build(REPO, RUN_URL, dir, ["floor"]).headline).toBe(
      "no high/critical vulnerabilities, 1 unscored to triage",
    );
  });

  it("reports a clean scan as clean", () => {
    result("floor", "0");
    expect(build(REPO, RUN_URL, dir, ["floor"]).headline).toBe(
      "no high/critical vulnerabilities found",
    );
  });

  it("lists private findings in Slack only, and counts them in the job summary", () => {
    result("dependabot-alerts", "1", {
      findings: vulnerability({ package: "private-pkg", ecosystem: "npm" }),
    });
    result("image-opal-server", "1", {
      findings: vulnerability({ id: "CVE-2026-0002", package: "public-pkg" }),
    });
    const report = build(REPO, RUN_URL, dir, ["dependabot-alerts", "image-opal-server"]);
    expect(report.summary).toContain("### High / critical");
    expect(report.summary).toContain("CVE-2026-0002");
    expect(report.summary).not.toContain("private-pkg");
    expect(JSON.stringify(report.payload)).toContain("private-pkg");
  });

  it("escapes a hostile package name so it cannot ping or link", () => {
    result("floor", "1", {
      findings: vulnerability({ package: "<!channel> <https://evil.example|x>", severity: "high" }),
    });
    const { payload } = build(REPO, RUN_URL, dir, ["floor"]);
    const text = JSON.stringify(payload);
    expect(text).not.toContain("<!channel>");
    expect(text).not.toContain("<https://evil.example|x>");
  });

  it("links the run only for a plain https URL", () => {
    result("floor", "0");
    expect(JSON.stringify(build(REPO, RUN_URL, dir, ["floor"]).payload)).toContain("Workflow run");
    expect(JSON.stringify(build(REPO, "javascript:x", dir, ["floor"]).payload)).not.toContain(
      "Workflow run",
    );
  });

  it("says the results are partial beside an incomplete source", () => {
    result("floor", "1", { findings: vulnerability({ package: "libx" }) });
    result("ceiling", "2", { out: "trivy: database download failed\n" });
    const report = build(REPO, RUN_URL, dir, ["floor", "ceiling"]);
    expect(report.summary).toContain("Trivy (newest allowed versions) did not complete.");
    expect(JSON.stringify(report.payload)).toContain(
      "did not complete, so the results are partial",
    );
  });

  it("shows a source that did not complete in its table row, with the headline saying so", () => {
    result("floor", "0");
    result("ceiling", "2", { out: "trivy: database download failed\n" });
    const report = build(REPO, RUN_URL, dir, ["floor", "ceiling"]);
    expect(report.headline).toBe("security scan incomplete");
    expect(report.summary).toContain(
      "| Trivy | newest allowed versions | did not complete: database download failed |",
    );
  });

  it("reports the image-named client scans with their own scope", () => {
    result("image-opal-client-cedar", "0", { state: "Trivy: 0 vulnerabilities" });
    const source: Source = readSource(dir, "image-opal-client-cedar");
    expect(source.scope).toBe("opal-client-cedar:latest");
    expect(build(REPO, RUN_URL, dir, ["image-opal-client-cedar"]).summary).toContain(
      "opal-client-cedar:latest",
    );
  });
});

describe("main", () => {
  function args(sources: readonly string[]): string[] {
    const flags = sources.flatMap((name) => ["--source", name]);
    return [
      "--repo",
      REPO,
      "--run-url",
      RUN_URL,
      "--results",
      dir,
      ...flags,
      "--summary-out",
      join(dir, "summary.md"),
      "--headline-out",
      join(dir, "headline.txt"),
    ];
  }

  it("writes the summary and the headline, then posts the message", async () => {
    result("floor", "0");
    const { io, posts, logs } = recording({ ...RUNNER, SECURITY_SLACK_WEBHOOK_URL: WEBHOOK });
    expect(await main(io, args(["floor"]))).toBe(0);
    expect(readFileSync(join(dir, "headline.txt"), "utf8")).toBe(
      "no high/critical vulnerabilities found\n",
    );
    expect(readFileSync(join(dir, "summary.md"), "utf8")).toContain("## Security scan");
    expect(posts).toHaveLength(1);
    expect(posts[0]).toContain("no high/critical vulnerabilities found");
    expect(logs.join("\n")).toContain("Posted the security scan report to Slack.");
  });

  it("names trivy's failure as the cause when the other platform of an image passed", async () => {
    // The log of scan_image, as security-scan.sh writes it: trivy.sh's output on the failed pull
    // for linux/amd64 (a fake trivy that exits 1), then its output for linux/arm64, which passed.
    const trivyOut =
      "fake trivy: scanning\n" +
      "trivy: Trivy exited 1\n" +
      "trivy: DID NOT RUN\n" +
      "trivy: /tmp/requirements.txt: 2 packages, 2 pins; Trivy 0.70.2\n" +
      "trivy: vulnerabilities: none; HIGH or CRITICAL with a fixed version: 0 (report)\n" +
      "trivy: PASS\n";
    result("image-opal-server", "2", { out: trivyOut });
    const { io, posts } = recording({ ...RUNNER, SECURITY_SLACK_WEBHOOK_URL: WEBHOOK });
    expect(await main(io, args(["image-opal-server"]))).toBe(0);
    expect(posts).toHaveLength(1);
    expect(posts[0]).toContain("did not complete: Trivy exited 1");
    expect(posts[0]).not.toContain("did not complete: vulnerabilities");
  });

  it("posts every listed finding in blocks that fit Slack's text limit", async () => {
    const title = `broken ${"w".repeat(110)}`;
    const findings = Array.from({ length: MAX_LISTED_FOR_TEST + 4 }, (_, n) =>
      finding({ id: `CVE-2026-${100 + n}`, title }),
    );
    result("floor", "1", { findings: lines(...findings) });
    const { io, posts } = recording({ ...RUNNER, SECURITY_SLACK_WEBHOOK_URL: WEBHOOK });
    expect(await main(io, args(["floor"]))).toBe(0);
    const message = JSON.parse(posts[0] ?? "") as { blocks: { text?: { text: string } }[] };
    const texts = message.blocks.flatMap((block) => (block.text ? [block.text.text] : []));
    expect(texts.every((text) => text.length <= 3000 && !text.includes("(truncated)"))).toBe(true);
    const listed = texts
      .join("\n")
      .split("\n")
      .filter((line) => line.startsWith("• *high*"));
    expect(listed).toHaveLength(MAX_LISTED_FOR_TEST);
    expect(texts.some((text) => text.includes("• …and 4 more (see the run)"))).toBe(true);
  });

  it("posts a finding whose advisory URL has an ampersand or a broadcast mention", async () => {
    result("floor", "1", {
      findings: lines(
        finding({ id: "CVE-2026-300", url: "https://avd.example/cve?a=1&b=2" }),
        finding({ id: "CVE-2026-301", url: "https://avd.example/@here" }),
      ),
    });
    const { io, posts } = recording({ ...RUNNER, SECURITY_SLACK_WEBHOOK_URL: WEBHOOK });
    expect(await main(io, args(["floor"]))).toBe(0);
    expect(posts[0]).toContain("<https://avd.example/cve?a=1&amp;b=2|CVE-2026-300>");
    expect(posts[0]).toContain("CVE-2026-301");
    expect(posts[0]).not.toContain("avd.example/@here");
  });

  it("returns 2 and names the argument when a source is unknown", async () => {
    result("floor", "0");
    const { io, logs } = recording({ ...RUNNER, SECURITY_SLACK_WEBHOOK_URL: WEBHOOK });
    expect(await main(io, args(["nope"]))).toBe(2);
    expect(logs.join("\n")).toContain("--source nope is not a known source.");
  });

  it("returns 2 when the results directory does not exist", async () => {
    const { io, logs } = recording({ ...RUNNER, SECURITY_SLACK_WEBHOOK_URL: WEBHOOK });
    const missing = ["--repo", REPO, "--results", join(dir, "absent"), "--source", "floor"];
    expect(await main(io, [...missing, "--summary-out", join(dir, "s.md")])).toBe(2);
    expect(logs.join("\n")).toContain("is not a directory.");
  });

  it("returns 1 when Slack refuses the message", async () => {
    result("floor", "0");
    const { io, logs } = recording({ ...RUNNER, SECURITY_SLACK_WEBHOOK_URL: WEBHOOK }, 403);
    expect(await main(io, args(["floor"]))).toBe(1);
    expect(logs.join("\n")).toContain("Slack answered 403");
  });

  it("returns 0 without posting on a fork that has no webhook", async () => {
    result("floor", "0");
    const { io, posts, logs } = recording({
      ...RUNNER,
      GITHUB_REPOSITORY: "someone/fork",
      SECURITY_SLACK_WEBHOOK_URL: "",
    });
    expect(await main(io, args(["floor"]))).toBe(0);
    expect(posts).toEqual([]);
    expect(logs.join("\n")).toContain("::notice title=Slack not configured::");
  });
});

// Parity with the Python report's tests (test_format_security_report.py): the same inputs, and the
// same rules, checked on the Block Kit payload and the job summary.

const ALL_SOURCES: readonly SourceName[] = [
  "image-opal-server",
  "image-opal-client",
  "image-opal-client-standalone",
  "image-opal-client-cedar",
  "cedar-agent-crates",
  "pypi-latest",
  "floor",
  "ceiling",
  "dependabot-alerts",
  "history-secrets",
  "verified-secrets",
];

/** A finding line as trivy.sh writes it, with the Python test's defaults. */
function finding(fields: Record<string, unknown>): Record<string, unknown> {
  const cve = typeof fields["id"] === "string" ? fields["id"].toLowerCase() : "";
  return {
    id: "CVE-2026-1",
    package: "pyjwt",
    version: "2.13.0",
    fix: "2.14.0",
    severity: "high",
    title: "pyjwt is broken",
    score: null,
    aliases: [],
    url: `https://avd.aquasec.com/nvd/${cve}`,
    ...fields,
  };
}

function lines(...entries: Record<string, unknown>[]): string {
  return entries.map((entry) => `${JSON.stringify(entry)}\n`).join("");
}

/** Every source completed clean, with the states the Python fixture gives them. */
function allClean(): void {
  const states: Partial<Record<SourceName, string>> = {
    "pypi-latest": "opal-client==0.9.9 opal-server==0.9.9",
    "history-secrets": "history: 3 findings, 3 accepted, 0 new",
  };
  for (const name of ALL_SOURCES) {
    const state = states[name];
    result(name, "0", state === undefined ? { findings: "" } : { state, findings: "" });
  }
}

/** The text of every block of the Slack payload, one block to a line. */
function slackOf(report: ReturnType<typeof build>): string {
  return report.payload.blocks
    .map((block) => {
      if (block.type === "header") {
        return block.text.text;
      }
      return "text" in block ? block.text.text : "";
    })
    .join("\n");
}

function lineWith(text: string, needle: string): string | undefined {
  return text.split("\n").find((line) => line.includes(needle));
}

describe("report parity with test_format_security_report.py", () => {
  it("reads clean and lists nothing when every source is clean", () => {
    allClean();
    const report = build(REPO, RUN_URL, dir, ALL_SOURCES);
    const slack = slackOf(report);
    expect(report.headline).toBe("no high/critical vulnerabilities found");
    expect(report.payload.text).toBe(
      ":white_check_mark: permitio/opal: no high/critical vulnerabilities found",
    );
    expect(slack).not.toContain("*High / critical*");
    expect(slack).toContain("• *Trivy* (`opal-server:latest`): clean");
    expect(slack).toContain("• *gitleaks* (`git history`): 3 findings, 3 accepted, 0 new");
    expect(slack).toContain("• *TruffleHog* (`git history, verified only`): none verified");
    expect(slack.endsWith(`<${RUN_URL}|Workflow run>`)).toBe(true);
  });

  it("names the PyPI source by the versions it scanned", () => {
    allClean();
    const slack = slackOf(build(REPO, RUN_URL, dir, ALL_SOURCES));
    expect(slack).toContain("*Trivy* (`opal-client==0.9.9 opal-server==0.9.9`): clean");
  });

  it("lists a CVE from several sources once, naming every source", () => {
    for (const name of ["image-opal-server", "image-opal-client", "floor"] as const) {
      result(name, "1", { findings: lines(finding({ id: "CVE-2026-1", severity: "critical" })) });
    }
    const report = build(REPO, RUN_URL, dir, ["image-opal-server", "image-opal-client", "floor"]);
    const slack = slackOf(report);
    const matching = slack.split("\n").filter((line) => line.includes("CVE-2026-1"));
    expect(matching).toHaveLength(1);
    expect(matching[0]).toMatch(/_\(server image, client image, floor\)_$/);
    expect(report.headline).toBe("1 high/critical vulnerability found");
  });

  it("names every package when one CVE is in several", () => {
    result("image-opal-server", "1", {
      findings: lines(
        finding({ id: "CVE-2026-2", package: "perl", version: "5.36" }),
        finding({ id: "CVE-2026-2", package: "perl-base", version: "5.36" }),
      ),
    });
    const slack = slackOf(build(REPO, RUN_URL, dir, ["image-opal-server"]));
    expect(slack).toContain("`perl@5.36, perl-base@5.36`");
  });

  it("merges a Dependabot alert into the Trivy finding by alias", () => {
    result("image-opal-server", "1", { findings: lines(finding({ id: "CVE-2026-3" })) });
    result("dependabot-alerts", "1", {
      state: "1 open alerts",
      findings: lines(
        finding({
          id: "GHSA-aaaa-bbbb-cccc",
          aliases: ["CVE-2026-3"],
          package: "pyjwt",
          ecosystem: "pip",
          url: "https://github.com/advisories/GHSA-aaaa-bbbb-cccc",
        }),
      ),
    });
    const slack = slackOf(build(REPO, RUN_URL, dir, ["image-opal-server", "dependabot-alerts"]));
    const matching = slack.split("\n").filter((line) => line.includes("CVE-2026-3"));
    expect(matching).toHaveLength(1);
    expect(matching[0]).toContain("`pyjwt@2.13.0, pyjwt (pip)`");
    expect(matching[0]).toMatch(/_\(server image, Dependabot\)_$/);
  });

  it("keeps the worst severity and the highest score on merge", () => {
    result("floor", "1", {
      findings: lines(finding({ id: "CVE-2026-4", severity: "high", score: 7.5 })),
    });
    result("ceiling", "1", {
      findings: lines(finding({ id: "CVE-2026-4", severity: "critical", score: 9.8 })),
    });
    const slack = slackOf(build(REPO, RUN_URL, dir, ["floor", "ceiling"]));
    expect(slack).toContain("• *critical 9.8* — `pyjwt@2.13.0`");
  });

  it("orders findings by severity, then by score", () => {
    result("floor", "1", {
      findings: lines(
        finding({ id: "CVE-2026-10", severity: "high", score: 7.1 }),
        finding({ id: "CVE-2026-11", severity: "critical", score: 9.1 }),
        finding({ id: "CVE-2026-12", severity: "high", score: 8.8 }),
      ),
    });
    const slack = slackOf(build(REPO, RUN_URL, dir, ["floor"]));
    const order = ["CVE-2026-11", "CVE-2026-12", "CVE-2026-10"].map((id) => slack.indexOf(id));
    expect(order).toEqual([...order].sort((a, b) => a - b));
  });

  it("counts medium and low findings without listing them", () => {
    result("floor", "1", {
      state: "77 pinned packages",
      findings: lines(
        finding({ id: "CVE-2026-5", severity: "medium" }),
        finding({ id: "CVE-2026-6", severity: "low" }),
      ),
    });
    const report = build(REPO, RUN_URL, dir, ["floor"]);
    const slack = slackOf(report);
    expect(slack).toContain("(`oldest allowed versions`): 1 medium, 1 low · 77 pinned packages");
    expect(slack).not.toContain("CVE-2026-5");
    expect(report.headline).toBe("no high/critical vulnerabilities found");
  });

  it("takes the severity of a finding without a word from its score", () => {
    result("floor", "1", {
      findings: lines(finding({ id: "CVE-2026-7", severity: "", score: 9.3 })),
    });
    expect(slackOf(build(REPO, RUN_URL, dir, ["floor"]))).toContain("• *critical 9.3*");
  });

  it("lists a finding with no severity or score as unscored", () => {
    result("floor", "1", {
      findings: lines(finding({ id: "CVE-2026-8", severity: "", score: null })),
    });
    const report = build(REPO, RUN_URL, dir, ["floor"]);
    expect(report.headline).toBe("no high/critical vulnerabilities, 1 unscored to triage");
    expect(slackOf(report)).toContain("*Unscored* (no severity or CVSS score, triage by hand)");
    expect(report.payload.text.startsWith(":large_yellow_circle:")).toBe(true);
    expect(report.payload.text).toContain("no high/critical vulnerabilities, 1 unscored to triage");
  });

  it("says out loud when no fix is released", () => {
    result("floor", "1", { findings: lines(finding({ id: "CVE-2026-9", fix: "" })) });
    const slack = slackOf(build(REPO, RUN_URL, dir, ["floor"]));
    expect(slack).toContain("— no fix released _(floor)_");
  });

  it("treats a source without results as incomplete, never clean", () => {
    allClean();
    rmSync(join(dir, "image-opal-client.exit"));
    const report = build(REPO, RUN_URL, dir, ALL_SOURCES);
    expect(report.headline).toBe("security scan incomplete");
    expect(report.payload.text).toBe(":warning: permitio/opal: security scan incomplete");
    expect(slackOf(report)).toContain(
      "(`opal-client:latest`): :warning: did not complete: it has no result",
    );
  });

  it("gives the last cause in the log of a source that did not complete", () => {
    const log =
      "security-scan: verified-secrets\n" +
      "security-scan: trufflehog exited 1: failed to stat .git\n" +
      "trivy: DID NOT RUN\n";
    result("verified-secrets", "2", { out: log });
    const report = build(REPO, RUN_URL, dir, ["verified-secrets"]);
    expect(slackOf(report)).toContain("did not complete: trufflehog exited 1: failed to stat .git");
    expect(report.summary).toContain(
      "| TruffleHog | git history, verified only | did not complete: trufflehog exited 1: " +
        "failed to stat .git |",
    );
  });

  it("keeps the failing target's cause when a later target in the log passed", () => {
    result("floor", "2", {
      out: "trivy: scanning\nfetch-tool: database download failed\ntrivy: PASS\n",
    });
    const report = build(REPO, RUN_URL, dir, ["floor"]);
    expect(slackOf(report)).toContain("did not complete: database download failed");
    expect(slackOf(report)).not.toContain("did not complete: PASS");
  });

  it("keeps the failing target's cause when an earlier target in the log passed", () => {
    result("floor", "2", {
      out: "trivy: scanning\ntrivy: PASS\ntrivy: scanning\nfetch-tool: database download failed\n",
    });
    const report = build(REPO, RUN_URL, dir, ["floor"]);
    expect(slackOf(report)).toContain("did not complete: database download failed");
  });

  it("does not take a FAIL verdict as the cause when a passing target follows it", () => {
    result("floor", "2", {
      out:
        "trivy: scanning\nfetch-tool: database download failed\ntrivy: FAIL\n" +
        "trivy: scanning\ntrivy: PASS\n",
    });
    const report = build(REPO, RUN_URL, dir, ["floor"]);
    expect(slackOf(report)).toContain("did not complete: database download failed");
  });

  it("leads with the count when findings and an incomplete source are both present", () => {
    result("floor", "1", { findings: lines(finding({ id: "CVE-2026-13" })) });
    result("ceiling", "2", { out: "security-scan: vuln.sh --prepare failed\n" });
    const report = build(REPO, RUN_URL, dir, ["floor", "ceiling"]);
    expect(report.payload.text).toBe(
      ":rotating_light: permitio/opal: 1 high/critical vulnerability found",
    );
    expect(slackOf(report)).toContain(
      ":warning: Trivy (newest allowed versions) did not complete, so the results are partial.",
    );
  });

  it.each([
    ["not json", "not json\n"],
    ["a list", "[1, 2]\n"],
    ["a string", '"a string"\n'],
  ])("treats a findings line that is %s as incomplete", (_name, content) => {
    result("floor", "1");
    writeFileSync(join(dir, "floor.findings"), content);
    expect(slackOf(build(REPO, RUN_URL, dir, ["floor"]))).toContain(
      "did not complete: line 1 of its findings is not a JSON object",
    );
  });

  it("treats findings reported with none listed as incomplete", () => {
    result("floor", "1", { findings: "" });
    expect(slackOf(build(REPO, RUN_URL, dir, ["floor"]))).toContain(
      "did not complete: it reported findings but listed none",
    );
  });

  it("treats an exit code outside 0 to 3 as incomplete", () => {
    result("floor", "7");
    expect(slackOf(build(REPO, RUN_URL, dir, ["floor"]))).toContain(
      "did not complete: its exit code '7' is not 0 to 3",
    );
  });

  it("says why a skipped source was skipped", () => {
    result("dependabot-alerts", "3", { state: "no Dependabot alerts token" });
    const report = build(REPO, RUN_URL, dir, ["dependabot-alerts"]);
    expect(slackOf(report)).toContain("(`all ecosystems`): skipped: no Dependabot alerts token");
    expect(report.headline).toBe("no high/critical vulnerabilities found");
  });

  it("leads the report with a verified secret, and keeps its path out of the summary", () => {
    result("verified-secrets", "1", {
      findings: lines({
        id: "AWS",
        package: "config.py:3",
        version: "abc123",
        fix: "revoke it now: TruffleHog verified that it works (AKIA...)",
      }),
    });
    result("floor", "1", { findings: lines(finding({ id: "CVE-2026-14" })) });
    const report = build(REPO, RUN_URL, dir, ["verified-secrets", "floor"]);
    expect(report.headline).toBe("TruffleHog verified 1 secret that works, revoke now");
    expect(slackOf(report)).toContain(
      "• *verified* — `config.py:3` — AWS — commit `abc123` — revoke it now",
    );
    expect(report.summary).not.toContain("config.py");
  });

  it("lists new history secrets in Slack and counts them in the summary", () => {
    result("history-secrets", "1", {
      state: "history: 1 findings, 0 accepted, 1 new",
      findings: lines({
        id: "generic-api-key",
        package: "a.py:1",
        version: "abc",
        fix: "revoke it",
      }),
    });
    const report = build(REPO, RUN_URL, dir, ["history-secrets"]);
    expect(report.headline).toBe("1 new secret in the git history found");
    expect(slackOf(report)).toContain(
      "• *new* — `a.py:1` — generic-api-key — commit `abc` — revoke it",
    );
    expect(report.summary).toContain("| gitleaks | git history | 1 findings, 0 accepted, 1 new |");
    expect(report.summary).not.toContain("a.py");
  });

  it("keeps Dependabot alerts out of the public summary", () => {
    result("dependabot-alerts", "1", {
      state: "1 open alerts",
      findings: lines(
        finding({ id: "GHSA-dddd-eeee-ffff", package: "private-pkg", ecosystem: "pip" }),
      ),
    });
    result("floor", "1", {
      findings: lines(finding({ id: "CVE-2026-15", package: "public-pkg" })),
    });
    const report = build(REPO, RUN_URL, dir, ["dependabot-alerts", "floor"]);
    expect(slackOf(report)).toContain("private-pkg");
    expect(report.summary).not.toContain("private-pkg");
    expect(report.summary).toContain("public-pkg@2.13.0");
  });

  it("stops untrusted text from pinging, linking or breaking lines", () => {
    result("floor", "1", {
      findings: lines(
        finding({
          id: "CVE-2026-16",
          package: "pkg`<!channel>",
          title: "<https://evil.example|click> & *bold*\n:: injected",
          url: "https://evil.example/x|y",
        }),
      ),
    });
    const report = build(REPO, RUN_URL, dir, ["floor"]);
    const slack = slackOf(report);
    const line = lineWith(slack, "CVE-2026-16");
    expect(slack).not.toContain("<!channel>");
    expect(slack).not.toContain("<https://evil.example");
    expect(line).toContain("&lt;https://evil.example|click&gt; &amp; ∗bold∗ :: injected");
    expect(line).toContain("`pkg’&lt;!channel&gt;@2.13.0`");
    expect(line).toContain("CVE-2026-16 — fix: 2.14.0");
    expect(report.summary.split("\n").some((text) => text.startsWith("::"))).toBe(false);
  });

  it("escapes Markdown in untrusted text in the summary", () => {
    result("floor", "1", {
      findings: lines(
        finding({
          id: "CVE-2026-17",
          package: "a|b",
          title: "[link](https://evil.example) <b>`x`</b>",
        }),
      ),
    });
    const summary = build(REPO, RUN_URL, dir, ["floor"]).summary;
    const line = lineWith(summary, "CVE-2026-17");
    expect(line).toContain("a\\|b@2.13.0");
    expect(line).toContain("\\[link\\](https://evil.example) &lt;b&gt;\\`x\\`&lt;/b&gt;");
    expect(line).toContain("[CVE-2026-17](https://avd.aquasec.com/nvd/cve-2026-17)");
  });

  it("caps the listing and counts what is left out", () => {
    const findings = Array.from({ length: MAX_LISTED_FOR_TEST + 4 }, (_, n) =>
      finding({ id: `CVE-2026-${100 + n}` }),
    );
    result("floor", "1", { findings: lines(...findings) });
    const slack = slackOf(build(REPO, RUN_URL, dir, ["floor"]));
    const listed = slack.split("\n").filter((line) => line.startsWith("• *high*"));
    expect(listed).toHaveLength(MAX_LISTED_FOR_TEST);
    expect(slack).toContain("• …and 4 more (see the run)");
  });

  it.each([
    ["CRITICAL", null, "critical"],
    ["moderate", null, "medium"],
    ["", 9.0, "critical"],
    ["unknown", 7.0, "high"],
    ["", 4.0, "medium"],
    ["", 0.1, "low"],
    ["", null, "unscored"],
    ["", 0, "unscored"],
  ])("normalises the severity %j with score %j to %s", (word, score, expected) => {
    expect(normaliseSeverity(word, score)).toBe(expected);
  });

  it("refuses a summary path it cannot write, with exit code 2", async () => {
    result("floor", "0");
    const { io, logs } = recording({ ...RUNNER, SECURITY_SLACK_WEBHOOK_URL: WEBHOOK });
    const code = await main(io, [
      "--repo",
      REPO,
      "--results",
      dir,
      "--source",
      "floor",
      "--summary-out",
      join(dir, "missing-dir", "summary.md"),
    ]);
    expect(code).toBe(2);
    expect(logs.join("\n")).toContain("Writing");
  });
});

const MAX_LISTED_FOR_TEST = 15;
