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
