import { describe, expect, it } from "vitest";

import {
  buildFailurePayload,
  buildMessage,
  buildReleasePayload,
  main,
  type Release,
  RELEASE_JOBS,
  readJobs,
  readRelease,
} from "./release-slack.ts";
import { InputError, type Io, validatePayload } from "./slack.ts";

const REPO = "permitio/opal";
const SHA = "0123456789abcdef0123456789abcdef01234567";
const WEBHOOK = "https://hooks.slack.com/services/T000/B000/planted";
const RELEASE_URL = `https://github.com/${REPO}/releases/tag/v0.10.0`;

const RUNNER = {
  GITHUB_SERVER_URL: "https://github.com",
  GITHUB_REPOSITORY: REPO,
  GITHUB_RUN_ID: "4242",
  GITHUB_SHA: SHA,
};

function needsWith(results: Record<string, string>): string {
  const needs: Record<string, { result: string }> = {};
  for (const id of RELEASE_JOBS) {
    needs[id] = { result: results[id] ?? "success" };
  }
  return JSON.stringify(needs);
}

function releaseEnv(overrides: Record<string, string | undefined> = {}) {
  return {
    ...RUNNER,
    NEEDS: needsWith({}),
    RELEASE_TAG: "v0.10.0",
    RELEASE_NAME: "OPAL 0.10.0",
    RELEASE_URL: RELEASE_URL,
    RELEASE_PRERELEASE: "false",
    SLACK_WEBHOOK_URL: WEBHOOK,
    ...overrides,
  };
}

function allText(payload: unknown): string {
  return JSON.stringify(payload);
}

describe("buildReleasePayload", () => {
  const release: Release = {
    runUrl: `https://github.com/${REPO}/actions/runs/4242`,
    tag: "v0.10.0",
    name: "OPAL 0.10.0",
    url: RELEASE_URL,
    prerelease: false,
  };

  it("announces the version, the release and the run, and is valid Block Kit", () => {
    const payload = buildReleasePayload(release);
    expect(payload.text).toBe(":rocket: OPAL 0.10.0 is released: a release.");
    expect(() => validatePayload(payload)).not.toThrow();
    expect(allText(payload)).toContain(`<${RELEASE_URL}|OPAL 0.10.0>`);
    expect(allText(payload)).toContain("`v0.10.0`");
    expect(allText(payload)).toContain(`<${release.runUrl}|View the run>`);
  });

  it("says a pre-release is a pre-release", () => {
    const payload = buildReleasePayload({ ...release, prerelease: true });
    expect(payload.text).toContain("is released: a pre-release.");
  });

  it("names the release by its tag when the release has no name", () => {
    expect(allText(buildReleasePayload({ ...release, name: "" }))).toContain(
      `<${RELEASE_URL}|v0.10.0>`,
    );
  });

  it("keeps a release name that pings, links or formats from doing any of it", () => {
    const payload = buildReleasePayload({ ...release, name: "<!channel> *x* <https://e.x|y>" });
    expect(() => validatePayload(payload)).not.toThrow();
    expect(allText(payload)).not.toMatch(/<!channel>|<https:\/\/e\.x/);
  });
});

describe("buildFailurePayload", () => {
  const release: Release = {
    runUrl: `https://github.com/${REPO}/actions/runs/4242`,
    tag: "v0.10.0",
    name: "",
    url: RELEASE_URL,
    prerelease: false,
  };

  it("names each job that failed or was cancelled, and marks every job that did not pass", () => {
    const jobs = [
      { name: "version", result: "success" as const },
      { name: "publish-images", result: "failure" as const },
      { name: "verify", result: "cancelled" as const },
    ];
    const payload = buildFailurePayload(release, jobs);
    expect(payload.text).toBe(
      ":x: Release failed: OPAL 0.10.0. publish-images failed; verify was cancelled.",
    );
    expect(() => validatePayload(payload)).not.toThrow();
    expect(allText(payload)).toContain(":white_check_mark: version");
    expect(allText(payload)).toContain(":x: publish-images failed");
    expect(allText(payload)).toContain(":x: verify was cancelled");
  });

  it("says no job ran when none failed or was cancelled", () => {
    const payload = buildFailurePayload(release, [{ name: "version", result: "skipped" }]);
    expect(payload.text).toContain("No job ran.");
  });
});

describe("readJobs", () => {
  it("reads each job's result from the notify job's needs", () => {
    const jobs = readJobs({ NEEDS: needsWith({ verify: "failure" }) });
    expect(jobs).toHaveLength(RELEASE_JOBS.length);
    expect(jobs.find((job) => job.name === "verify")?.result).toBe("failure");
  });

  it("fails on a job missing from NEEDS", () => {
    const needs = JSON.parse(needsWith({})) as Record<string, unknown>;
    delete needs["verify"];
    expect(() => readJobs({ NEEDS: JSON.stringify(needs) })).toThrow(InputError);
  });

  it("fails on a job in NEEDS that the notice does not list", () => {
    const needs = JSON.parse(needsWith({})) as Record<string, unknown>;
    needs["unlisted-job"] = { result: "success" };
    expect(() => readJobs({ NEEDS: JSON.stringify(needs) })).toThrow(
      "NEEDS has a result for unlisted-job, which the notice does not list.",
    );
  });

  it("fails on a result that is not a known one", () => {
    expect(() => readJobs({ NEEDS: needsWith({ verify: "exploded" }) })).toThrow(InputError);
  });

  it("fails on NEEDS that is not a JSON object", () => {
    expect(() => readJobs({ NEEDS: "{not json" })).toThrow("NEEDS is not JSON.");
    expect(() => readJobs({ NEEDS: "[]" })).toThrow("NEEDS is not a JSON object.");
  });

  it("fails when NEEDS is not set", () => {
    expect(() => readJobs({})).toThrow("NEEDS is not set.");
  });
});

describe("readRelease", () => {
  it("reads the release from the release event and the run", () => {
    const release = readRelease(releaseEnv());
    expect(release).toEqual({
      runUrl: `https://github.com/${REPO}/actions/runs/4242`,
      tag: "v0.10.0",
      name: "OPAL 0.10.0",
      url: RELEASE_URL,
      prerelease: false,
    });
  });

  it("fails when the release URL is not a release of this repository", () => {
    expect(() =>
      readRelease(releaseEnv({ RELEASE_URL: "https://github.com/other/repo/releases/tag/v1" })),
    ).toThrow("RELEASE_URL is not a release of permitio/opal.");
  });

  it("fails when RELEASE_PRERELEASE is not true or false", () => {
    expect(() => readRelease(releaseEnv({ RELEASE_PRERELEASE: "yes" }))).toThrow(InputError);
  });
});

describe("buildMessage", () => {
  it("builds the announcement when every job passed", () => {
    const message = buildMessage(releaseEnv());
    expect(message.payload.text).toContain("is released");
    expect(message.secretName).toBe("SLACK_WEBHOOK_URL");
  });

  it("builds the alert when a job failed", () => {
    const message = buildMessage(releaseEnv({ NEEDS: needsWith({ "build-images": "failure" }) }));
    expect(message.payload.text).toContain("Release failed");
    expect(message.what).toBe("that the release did not finish");
  });

  it("does not check the release when the jobs are unreadable", () => {
    expect(() => buildMessage(releaseEnv({ NEEDS: "{}" }))).toThrow(InputError);
  });
});

describe("main", () => {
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

  it("posts the announcement to the webhook and exits 0", async () => {
    const { io, posts, logs } = recording(releaseEnv());
    expect(await main(io)).toBe(0);
    expect(posts).toHaveLength(1);
    expect(logs).toContain("Posted the release announcement to Slack.");
  });

  it("posts the alert when a job failed", async () => {
    const { io, posts } = recording(releaseEnv({ NEEDS: needsWith({ verify: "failure" }) }));
    expect(await main(io)).toBe(0);
    expect(posts[0]).toContain("Release failed");
  });

  it("fails the step, and names the secret, when the webhook is not set on this repository", async () => {
    const { io, posts, logs } = recording(releaseEnv({ SLACK_WEBHOOK_URL: "" }));
    expect(await main(io)).toBe(1);
    expect(posts).toHaveLength(0);
    expect(logs.join("\n")).toContain("::error title=Slack not configured::");
    expect(logs.join("\n")).not.toContain("planted");
  });

  it("skips the post with a notice on a fork or a pull request", async () => {
    const forkUrl = "https://github.com/someone/opal/releases/tag/v0.10.0";
    const fork = recording(
      releaseEnv({
        SLACK_WEBHOOK_URL: "",
        GITHUB_REPOSITORY: "someone/opal",
        RELEASE_URL: forkUrl,
      }),
    );
    expect(await main(fork.io)).toBe(0);
    expect(fork.logs[0]).toContain("::notice title=Slack not configured::");

    const pull = recording(
      releaseEnv({ SLACK_WEBHOOK_URL: "", GITHUB_EVENT_NAME: "pull_request" }),
    );
    expect(await main(pull.io)).toBe(0);
    expect(pull.posts).toHaveLength(0);
  });

  it("fails the step when the secret is not a Slack webhook", async () => {
    const { io, posts } = recording(releaseEnv({ SLACK_WEBHOOK_URL: "https://example.com/x" }));
    expect(await main(io)).toBe(1);
    expect(posts).toHaveLength(0);
  });

  it("exits 2 on bad input, without posting", async () => {
    const { io, posts } = recording(releaseEnv({ NEEDS: undefined }));
    expect(await main(io)).toBe(2);
    expect(posts).toHaveLength(0);
  });

  it("exits 1 when Slack refuses the post", async () => {
    const { io, logs } = recording(releaseEnv(), 403);
    expect(await main(io)).toBe(1);
    expect(logs.join("\n")).toContain("Slack answered 403");
  });

  it("escapes a hostile release name, so the post still goes through", async () => {
    const { io, posts } = recording(releaseEnv({ RELEASE_NAME: "<!channel>" }));
    expect(await main(io)).toBe(0);
    expect(posts[0]).not.toContain("<!channel>");
  });
});
