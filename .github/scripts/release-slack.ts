// Posts a release's outcome to the R&D channel. The notify job of .github/workflows/on_release.yml
// runs `node .github/scripts/release-slack.ts` once every other job has ended, whatever their
// results, and posts through slack.ts.
// - When every job passed, the announcement gives the version, the release's name and link,
//   and whether it is a pre-release.
// - Otherwise the alert says the release did not finish, links the release, and marks each job
//   that failed, was cancelled or did not run with :x:.
//
// Input, through the environment:
// - SLACK_WEBHOOK_URL: the R&D channel's incoming webhook, https://hooks.slack.com/services/...
//   When it is not set, runStep fails the step on the upstream repository, and skips the post
//   with a notice on a fork.
// - NEEDS: the notify job's `needs` as JSON, whose result gives each job's outcome.
// - RELEASE_TAG, RELEASE_NAME (empty when the release has none), RELEASE_URL and
//   RELEASE_PRERELEASE (`true` or `false`), from the release event.
// - GITHUB_SERVER_URL, GITHUB_REPOSITORY, GITHUB_RUN_ID and GITHUB_SHA come from the runner.
//
// Exit codes: as runStep in slack.ts. On 1 or 2 the workflow's next step posts that the release
// workflow failed, without this script. No job needs the notify job, so none of these can stop a
// release.

import {
  codeSpan,
  ended,
  type Env,
  escapeMrkdwn,
  header,
  InputError,
  type Io,
  type JobResult,
  jobResult,
  matching,
  type Message,
  processIo,
  required,
  runContext,
  runStep,
  section,
  type SlackPayload,
} from "./slack.ts";

export const SECRET_NAME = "SLACK_WEBHOOK_URL";

/** The jobs notify waits for, in the order of its `needs`; the message names each by its id. */
export const RELEASE_JOBS = [
  "version",
  "dependency-audit",
  "build-images",
  "test-images",
  "build-packages",
  "test-packages",
  "approve",
  "publish-images",
  "publish-packages",
  "verify",
  "move-latest",
  "attest-images",
] as const;

export interface JobOutcome {
  readonly name: string;
  readonly result: JobResult;
}

export interface Release {
  readonly runUrl: string;
  /** The tag, as the release has it: `v0.10.0`. */
  readonly tag: string;
  readonly name: string;
  readonly url: string;
  readonly prerelease: boolean;
}

type JsonObject = Readonly<Record<string, unknown>>;

/** The version a tag names: `0.10.0` for `v0.10.0`. */
function versionOf(tag: string): string {
  return tag.replace(/^v/, "");
}

/** The release's name, or its tag when the release has none, cut to fit a field. */
function nameOf(release: Release): string {
  return release.name === "" ? release.tag : release.name;
}

/**
 * The announcement when every job passed: the version, the release's link, and whether it is
 * a pre-release or a release.
 */
export function buildReleasePayload(release: Release): SlackPayload {
  const version = escapeMrkdwn(versionOf(release.tag));
  const what = release.prerelease ? "a pre-release" : "a release";
  return {
    text: `:rocket: OPAL ${version} is released: ${what}.`,
    blocks: [
      section(`:rocket: *OPAL ${version} is released*: ${what}.`),
      {
        type: "section",
        fields: [
          {
            type: "mrkdwn",
            text: `*Release*\n<${release.url}|${escapeMrkdwn(nameOf(release), 150)}>`,
          },
          { type: "mrkdwn", text: `*Tag*\n${codeSpan(release.tag)}` },
        ],
      },
      { type: "context", elements: [{ type: "mrkdwn", text: `<${release.runUrl}|View the run>` }] },
    ],
    unfurl_links: false,
    unfurl_media: false,
  };
}

/**
 * The alert for a release that did not finish: a header naming the version, the jobs that
 * failed or were cancelled, and each job's outcome, :x: for every one that did not pass.
 */
export function buildFailurePayload(release: Release, jobs: readonly JobOutcome[]): SlackPayload {
  const version = versionOf(release.tag);
  const stopped = jobs.flatMap((job) =>
    job.result === "failure" || job.result === "cancelled"
      ? [`${job.name} ${ended(job.result)}`]
      : [],
  );
  const why = stopped.length === 0 ? "No job ran" : stopped.join("; ");
  const lines = jobs.map((job) =>
    job.result === "success"
      ? `:white_check_mark: ${job.name}`
      : `:x: ${job.name} ${ended(job.result)}`,
  );
  const escaped = escapeMrkdwn(version);
  return {
    text: `:x: Release failed: OPAL ${escaped}. ${why}.`,
    blocks: [
      header(`:x: Release failed: OPAL ${version}`),
      section(`*OPAL ${escaped} did not finish releasing*: ${why}. The run's log says why.`),
      {
        type: "section",
        fields: [
          {
            type: "mrkdwn",
            text: `*Release*\n<${release.url}|${escapeMrkdwn(nameOf(release), 150)}>`,
          },
          { type: "mrkdwn", text: `*Jobs*\n${lines.join("\n")}` },
        ],
      },
      { type: "context", elements: [{ type: "mrkdwn", text: `<${release.runUrl}|View the run>` }] },
    ],
    unfurl_links: false,
    unfurl_media: false,
  };
}

function readNeeds(env: Env): JsonObject {
  const raw = required(env, "NEEDS");
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw new InputError("NEEDS is not JSON.");
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw new InputError("NEEDS is not a JSON object.");
  }
  return parsed as JsonObject;
}

/** The result of each job notify waits for; a job missing from NEEDS is a bad input. */
export function readJobs(env: Env): JobOutcome[] {
  const needs = readNeeds(env);
  const listed = new Set<string>(RELEASE_JOBS);
  for (const id of Object.keys(needs)) {
    if (!listed.has(id)) {
      throw new InputError(`NEEDS has a result for ${id}, which the notice does not list.`);
    }
  }
  return RELEASE_JOBS.map((id) => {
    const entry: unknown = needs[id];
    if (typeof entry !== "object" || entry === null || !("result" in entry)) {
      throw new InputError(`NEEDS has no result for the ${id} job.`);
    }
    return { name: id, result: jobResult(entry.result, id) };
  });
}

/** The release, from the release event, and the run it was published in. */
export function readRelease(env: Env): Release {
  const run = runContext(env);
  const tag = required(env, "RELEASE_TAG");
  const url = required(env, "RELEASE_URL");
  if (!url.startsWith(`${run.repoUrl}/releases/`)) {
    throw new InputError(`RELEASE_URL is not a release of ${run.repo}.`);
  }
  return {
    runUrl: run.runUrl,
    tag,
    name: env["RELEASE_NAME"] ?? "",
    url,
    prerelease: matching(env, "RELEASE_PRERELEASE", /^(true|false)$/) === "true",
  };
}

/** The announcement or the alert, with the secret it posts to. */
export function buildMessage(env: Env): Message {
  const jobs = readJobs(env);
  const notConfigured =
    `${SECRET_NAME} is not set on this repository, so the release's outcome was not posted. ` +
    "Add the secret to post it.";
  if (jobs.every((job) => job.result === "success")) {
    return {
      payload: buildReleasePayload(readRelease(env)),
      what: "the release announcement",
      secretName: SECRET_NAME,
      notConfigured,
    };
  }
  return {
    payload: buildFailurePayload(readRelease(env), jobs),
    what: "that the release did not finish",
    secretName: SECRET_NAME,
    notConfigured,
  };
}

/** Builds the announcement or the alert and posts it. Returns the exit code. */
export async function main(io: Io): Promise<number> {
  return runStep(io, () => buildMessage(io.env));
}

if (process.argv[1] === import.meta.filename) {
  process.exitCode = await main(processIo());
}
