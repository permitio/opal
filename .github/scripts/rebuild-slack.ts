// Posts a failed image rebuild to the R&D channel. The notify job of .github/workflows/rebuild_images.yml
// runs `node .github/scripts/rebuild-slack.ts` when a job of the rebuild failed or was cancelled, and
// posts through slack.ts. The alert names the release the rebuild was for, and lists each job that
// failed or was cancelled.
//
// Input, through the environment:
// - SLACK_WEBHOOK_URL: the R&D channel's incoming webhook, https://hooks.slack.com/services/...
//   When it is not set, runStep fails the step on the upstream repository, and skips the post
//   with a notice on a fork.
// - NEEDS: the notify job's `needs` as JSON, whose result gives each job's outcome.
// - TAG: the release the rebuild was for, from the resolve job; empty for the latest release.
// - GITHUB_SERVER_URL, GITHUB_REPOSITORY, GITHUB_RUN_ID and GITHUB_SHA come from the runner.
//
// Exit codes: as runStep in slack.ts. No job needs the notify job, so none of these can stop a
// rebuild.

import {
  type Env,
  ended,
  escapeMrkdwn,
  header,
  InputError,
  type Io,
  type JobResult,
  jobResult,
  type Message,
  processIo,
  runContext,
  runStep,
  section,
  type SlackPayload,
} from "./slack.ts";

export const SECRET_NAME = "SLACK_WEBHOOK_URL";

/** The jobs notify waits for, in the order of its `needs`. */
export const REBUILD_JOBS = [
  "resolve",
  "build",
  "test",
  "publish",
  "verify",
  "attest-images",
] as const;

export interface JobOutcome {
  readonly name: string;
  readonly result: JobResult;
}

type JsonObject = Readonly<Record<string, unknown>>;

/** The rebuild's label: its release's tag, or words for the latest release when there is none. */
function labelOf(tag: string): string {
  return tag === "" ? "of the latest release" : tag;
}

/** The alert: a header naming the release, and each job that failed or was cancelled. */
export function buildRebuildPayload(
  runUrl: string,
  tag: string,
  jobs: readonly JobOutcome[],
): SlackPayload {
  const label = labelOf(tag);
  const stopped = jobs.filter((job) => job.result === "failure" || job.result === "cancelled");
  const lines = stopped.map((job) => `• ${job.name} ${ended(job.result)}`);
  const listed = lines.length === 0 ? "none" : lines.join("\n");
  return {
    text: `:x: Image rebuild failed: ${escapeMrkdwn(label, 150)}`,
    blocks: [
      header(`:x: Image rebuild failed: ${label}`),
      section(
        `*The image rebuild ${escapeMrkdwn(label, 150)} did not finish.* ` +
          "The run's log says why.",
      ),
      section(`*Jobs*\n${listed}`),
      { type: "context", elements: [{ type: "mrkdwn", text: `<${runUrl}|View the run>` }] },
    ],
    unfurl_links: false,
    unfurl_media: false,
  };
}

function readNeeds(env: Env): JsonObject {
  const raw = env["NEEDS"];
  if (raw === undefined || raw === "") {
    throw new InputError("NEEDS is not set, so the rebuild's outcome cannot be read.");
  }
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
  const listed = new Set<string>(REBUILD_JOBS);
  for (const id of Object.keys(needs)) {
    if (!listed.has(id)) {
      throw new InputError(`NEEDS has a result for ${id}, which the notice does not list.`);
    }
  }
  return REBUILD_JOBS.map((id) => {
    const entry: unknown = needs[id];
    if (typeof entry !== "object" || entry === null || !("result" in entry)) {
      throw new InputError(`NEEDS has no result for the ${id} job.`);
    }
    return { name: id, result: jobResult(entry.result, id) };
  });
}

/** The alert with the secret it posts to. */
export function buildMessage(env: Env): Message {
  const run = runContext(env);
  return {
    payload: buildRebuildPayload(run.runUrl, env["TAG"] ?? "", readJobs(env)),
    what: "that the image rebuild failed",
    secretName: SECRET_NAME,
    notConfigured:
      `${SECRET_NAME} is not set on this repository, so the rebuild's failure was not posted. ` +
      "Add the secret to post it.",
  };
}

/** Builds the alert and posts it. Returns the exit code. */
export async function main(io: Io): Promise<number> {
  return runStep(io, () => buildMessage(io.env));
}

if (process.argv[1] === import.meta.filename) {
  process.exitCode = await main(processIo());
}
