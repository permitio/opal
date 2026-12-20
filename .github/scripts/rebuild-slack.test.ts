import { describe, expect, it } from "vitest";

import { buildMessage, buildRebuildPayload, main, readJobs } from "./rebuild-slack.ts";
import { InputError, type Io } from "./slack.ts";

const REPO = "permitio/opal";
const WEBHOOK = "https://hooks.slack.com/services/T000/B000/planted";
const RUNNER = {
  GITHUB_SERVER_URL: "https://github.com",
  GITHUB_REPOSITORY: REPO,
  GITHUB_RUN_ID: "4242",
  GITHUB_SHA: "0123456789abcdef0123456789abcdef01234567",
};

function needsWith(results: Record<string, string>): string {
  const needs: Record<string, { result: string }> = {};
  for (const id of ["resolve", "build", "test", "publish", "verify", "attest-images"]) {
    needs[id] = { result: results[id] ?? "success" };
  }
  return JSON.stringify(needs);
}

function rebuildEnv(overrides: Record<string, string | undefined> = {}) {
  return {
    ...RUNNER,
    NEEDS: needsWith({ build: "failure" }),
    TAG: "v0.10.0",
    SLACK_WEBHOOK_URL: WEBHOOK,
    ...overrides,
  };
}

/** A recording Io: the webhook is only posted to when a fetch answers it. */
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

describe("readJobs", () => {
  it("reads the result of every job the rebuild waits for", () => {
    const jobs = readJobs(rebuildEnv());
    expect(jobs).toHaveLength(6);
    expect(jobs.find((job) => job.name === "build")?.result).toBe("failure");
  });

  it("refuses NEEDS that is missing, not JSON, or lacks a job", () => {
    expect(() => readJobs(rebuildEnv({ NEEDS: undefined }))).toThrow(InputError);
    expect(() => readJobs(rebuildEnv({ NEEDS: "{" }))).toThrow(InputError);
    expect(() => readJobs(rebuildEnv({ NEEDS: "[]" }))).toThrow(InputError);
    expect(() => readJobs(rebuildEnv({ NEEDS: "{}" }))).toThrow("NEEDS has no result for the");
    const needs = JSON.parse(needsWith({})) as Record<string, unknown>;
    needs["unlisted-job"] = { result: "success" };
    expect(() => readJobs(rebuildEnv({ NEEDS: JSON.stringify(needs) }))).toThrow(
      "NEEDS has a result for unlisted-job, which the notice does not list.",
    );
  });
});

describe("buildRebuildPayload", () => {
  it("lists each job that failed or was cancelled, and no other", () => {
    const payload = buildRebuildPayload("https://github.com/x/actions/runs/1", "v0.10.0", [
      { name: "build", result: "failure" },
      { name: "test", result: "cancelled" },
      { name: "verify", result: "success" },
    ]);
    const text = JSON.stringify(payload);
    expect(text).toContain("• build failed");
    expect(text).toContain("• test was cancelled");
    expect(text).not.toContain("• verify");
  });

  it("names the latest release when the rebuild had no tag", () => {
    const payload = buildRebuildPayload("https://github.com/x/actions/runs/1", "", [
      { name: "build", result: "failure" },
    ]);
    expect(payload.text).toContain("of the latest release");
  });

  it("escapes a hostile tag so it cannot ping or link", () => {
    const payload = buildRebuildPayload("https://github.com/x/actions/runs/1", "<!channel>", [
      { name: "build", result: "failure" },
    ]);
    const mrkdwn = payload.blocks.filter((block) => block.type !== "header");
    expect(JSON.stringify(mrkdwn)).not.toContain("<!channel>");
    expect(payload.text).not.toContain("<!channel>");
  });
});

describe("main", () => {
  it("posts the alert to the R&D webhook through the release's secret name", () => {
    const message = buildMessage(rebuildEnv());
    expect(message.secretName).toBe("SLACK_WEBHOOK_URL");
    expect(message.what).toBe("that the image rebuild failed");
  });

  it("posts the alert and logs that it did", async () => {
    const { io, posts, logs } = recording(rebuildEnv());
    expect(await main(io)).toBe(0);
    expect(posts).toHaveLength(1);
    expect(logs.join("\n")).toContain("Posted that the image rebuild failed to Slack.");
  });

  it("returns 2 and names the problem when NEEDS is bad", async () => {
    const { io, logs } = recording(rebuildEnv({ NEEDS: "{}" }));
    expect(await main(io)).toBe(2);
    expect(logs.join("\n")).toContain("NEEDS has no result for the");
  });

  it("returns 0 without posting on a fork that has no webhook", async () => {
    const { io, posts, logs } = recording(
      rebuildEnv({ GITHUB_REPOSITORY: "someone/fork", SLACK_WEBHOOK_URL: "" }),
    );
    expect(await main(io)).toBe(0);
    expect(posts).toEqual([]);
    expect(logs.join("\n")).toContain("::notice title=Slack not configured::");
  });
});
