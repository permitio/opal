// What the Slack scripts share. Each message is built with these helpers and posted through
// runStep, which checks the payload with validatePayload before it posts. release-slack.ts
// is the only one for now: the release announcement, or that the release failed, in
// .github/workflows/on_release.yml.
//
// The webhook is never printed: only an https://hooks.slack.com/services/ URL with no user,
// password or port is posted to, and an error names the secret, never its value.

export const SLACK_TIMEOUT_MS = 10_000;
const SLACK_ATTEMPTS = 3;
const SLACK_RETRY_DELAY_MS = 2000;
// The longest a 429's Retry-After makes the next attempt wait.
const SLACK_MAX_RETRY_AFTER_MS = 30_000;
const SLACK_WEBHOOK_HOST = "hooks.slack.com";
const SLACK_WEBHOOK_PATH_PREFIX = "/services/";
// Slack answers a refused post with a short code such as `invalid_token`. Any other body
// (a proxy's error page) could echo the request URL, which is the credential.
const SLACK_ERROR_CODE = /^[a-z_]{1,64}$/;

// Slack's rules for a message, from its docs:
// - https://docs.slack.dev/block-kit/: at most 50 blocks in a message.
// - .../reference/block-kit/blocks/header-block: a plain_text object of at most 150
//   characters.
// - .../reference/block-kit/blocks/section-block: a text object of 1 to 3000
//   characters, or 1 to 10 fields of at most 2000 each, or both.
// - .../reference/block-kit/blocks/context-block: 1 to 10 elements.
// - .../reference/block-kit/composition-objects/text-object: 1 to 3000 characters.
// - .../reference/methods/chat.postMessage: the top-level text is what notifications and
//   screen readers show; Slack advises at most 4000 characters.
// - .../messaging/sending-messages-using-incoming-webhooks: a webhook cannot set the
//   channel, user name or icon.
// - .../messaging/formatting-message-text: in mrkdwn, `&`, `<` and `>` are control
//   characters, escaped as `&amp;`, `&lt;` and `&gt;`; `<https://url|label>` is a link,
//   and `<!here>` or `@here` can ping a channel.
// validatePayload takes only what this poster sends: header, section and context blocks
// of mrkdwn text, a plain_text header, and https links.
const MAX_BLOCKS = 50;
const MAX_HEADER_CHARS = 150;
const MAX_TEXT_OBJECT_CHARS = 3000;
const MAX_FIELDS = 10;
const MAX_FIELD_CHARS = 2000;
const MAX_CONTEXT_ELEMENTS = 10;
const MAX_FALLBACK_CHARS = 4000;
const VALUE_MAX_CHARS = 100;

export const JOB_RESULTS = ["success", "failure", "cancelled", "skipped"] as const;
export type JobResult = (typeof JOB_RESULTS)[number];

export interface MrkdwnText {
  readonly type: "mrkdwn";
  readonly text: string;
}

export type Block =
  | {
      readonly type: "header";
      readonly text: { readonly type: "plain_text"; readonly text: string; readonly emoji: true };
    }
  | { readonly type: "section"; readonly text: MrkdwnText }
  | { readonly type: "section"; readonly fields: readonly MrkdwnText[] }
  | { readonly type: "context"; readonly elements: readonly MrkdwnText[] };

export interface SlackPayload {
  /** The notification's text, and what clients that show no blocks show. */
  readonly text: string;
  readonly blocks: readonly Block[];
  readonly unfurl_links: false;
  readonly unfurl_media: false;
}

/** An input a script cannot use; the message says which. */
export class InputError extends Error {
  override name = "InputError";
}

/** Slack did not take the message; the message never holds the webhook. */
export class SlackPostError extends Error {
  override name = "SlackPostError";
}

/** A payload that is not valid Block Kit; the message names where, never the text. */
export class SlackFormatError extends Error {
  override name = "SlackFormatError";
}

// ---------------------------------------------------------------------------
// Text

const WHITESPACE_CONTROLS = /[\t\n\v\f\r\u0085\u2028\u2029]+/g;
const INVISIBLE_CHARS = /[\p{Cc}\p{Cf}]/gu;
const MRKDWN_FORMATTING = /[`*_~]/g;
const BACKTICK_LOOKALIKE = "\u2019";
const MRKDWN_LOOKALIKES: Readonly<Record<string, string>> = {
  "`": BACKTICK_LOOKALIKE,
  "*": "\u2217",
  _: "\uFF3F",
  "~": "\uFF5E",
};
const BROADCAST_MENTION = /@(channel|here|everyone)/gi;

/** Untrusted text on one line, with control and format characters dropped, cut at maxChars. */
function oneLine(value: string, maxChars: number): string {
  const visible = value.replaceAll(WHITESPACE_CONTROLS, " ").replaceAll(INVISIBLE_CHARS, "").trim();
  const chars = [...visible];
  return chars.length > maxChars ? `${chars.slice(0, maxChars).join("")}…` : visible;
}

/**
 * Untrusted text, cut at `maxChars` and kept on one line, that can neither ping nor link:
 * - line breaks and tabs become one space, so the text cannot start a line of its own;
 * - other control and format characters (bidi overrides, zero-width) are dropped;
 * - the text is cut at `maxChars` before escaping;
 * - `&`, `<` and `>` become entities, so `<!channel>` and `<url|label>` neither ping
 *   nor link;
 * - `@channel`, `@here` and `@everyone` get a zero-width space after the `@`.
 */
function inertText(value: string, maxChars: number): string {
  return oneLine(value, maxChars)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll(BROADCAST_MENTION, "@\u200B$1");
}

/**
 * Makes untrusted text inert in Slack mrkdwn: {@link inertText}, and `` ` ``, `*`, `_`
 * and `~` become lookalikes, so the text cannot format itself.
 */
export function escapeMrkdwn(value: string, maxChars = VALUE_MAX_CHARS): string {
  return inertText(value, maxChars).replaceAll(
    MRKDWN_FORMATTING,
    (char) => MRKDWN_LOOKALIKES[char] ?? char,
  );
}

/**
 * Untrusted text as an inline code span: {@link inertText}, and each backtick, which
 * would close the span, becomes a lookalike. Slack does not format the text of a code
 * span, so `_`, `*` and `~` stay as they are.
 */
export function codeSpan(value: string, maxChars = VALUE_MAX_CHARS): string {
  return `\`${inertText(value, maxChars).replaceAll("`", BACKTICK_LOOKALIKE)}\``;
}

/**
 * A header block's plain text: one line, cut to fit. Slack shows plain text as it is, so
 * it neither formats, links nor pings, and needs no escaping.
 */
export function header(text: string): Block {
  return {
    type: "header",
    text: { type: "plain_text", text: oneLine(text, MAX_HEADER_CHARS - 1), emoji: true },
  };
}

export function section(text: string): Block {
  return { type: "section", text: { type: "mrkdwn", text } };
}

// ---------------------------------------------------------------------------
// Block Kit

/** What ends a text cut to fit Slack's limits. */
export const TRUNCATED = "… (truncated)";

const SURROGATE_HIGH_AT_END = /[\uD800-\uDBFF]$/;
const OPEN_LINK_AT_END = /<[^>]*$/;
const PART_ENTITY_AT_END = /&[a-z]*$/;
const LINK = /^https:\/\/[^\s<>|]+(?:\|[^<>]+)?$/;
const BARE_AMPERSAND = /&(?!(?:amp|lt|gt);)/;
export const PINGS = /@(?:channel|here|everyone)/i;

/** The index of the `*` that opens bold text `line` leaves open, or -1. */
function openBoldAt(line: string): number {
  let open = -1;
  let inCode = false;
  let inLink = false;
  for (let index = 0; index < line.length; index += 1) {
    const char = line[index];
    if (char === "<") {
      inLink = true;
    } else if (char === ">") {
      inLink = false;
    } else if (char === "`" && !inLink) {
      inCode = !inCode;
    } else if (char === "*" && !inCode && !inLink) {
      open = open === -1 ? index : -1;
    }
  }
  return open;
}

/**
 * `text` cut to at most `max` characters, ending with {@link TRUNCATED}. It cuts at a
 * line break when that keeps at least half the text; otherwise it backs off out of a
 * link, an entity, a code span, bold text or a surrogate pair, so what is kept renders as
 * it was written.
 */
export function truncate(text: string, max: number): string {
  if (text.length <= max) {
    return text;
  }
  let kept = text.slice(0, max - TRUNCATED.length - 1);
  const lineBreak = kept.lastIndexOf("\n");
  if (lineBreak >= kept.length / 2) {
    return `${kept.slice(0, lineBreak)}\n${TRUNCATED}`;
  }
  kept = kept
    .replace(SURROGATE_HIGH_AT_END, "")
    .replace(OPEN_LINK_AT_END, "")
    .replace(PART_ENTITY_AT_END, "");
  const lineStart = kept.lastIndexOf("\n") + 1;
  const lastLine = kept.slice(lineStart);
  if (lastLine.split("`").length % 2 === 0) {
    kept = kept.slice(0, kept.lastIndexOf("`"));
  }
  const bold = openBoldAt(kept.slice(lineStart));
  if (bold !== -1) {
    kept = kept.slice(0, lineStart + bold);
  }
  return `${kept.trimEnd()}${TRUNCATED}`;
}

type JsonObject = Readonly<Record<string, unknown>>;

function invalid(path: string, problem: string): never {
  throw new SlackFormatError(`The Slack message is not valid Block Kit: ${path} ${problem}.`);
}

function objectAt(value: unknown, path: string, keys: readonly string[]): JsonObject {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return invalid(path, "is not an object");
  }
  const unknown = Object.keys(value).filter((key) => !keys.includes(key));
  if (unknown.length > 0) {
    invalid(path, `has ${unknown.join(", ")}, which this poster does not send`);
  }
  return value as JsonObject;
}

function listAt(value: unknown, path: string, max: number): readonly unknown[] {
  if (!Array.isArray(value) || value.length === 0) {
    return invalid(path, "is not a list with at least one item");
  }
  if (value.length > max) {
    invalid(path, `has ${value.length} items, and Slack takes at most ${max}`);
  }
  return value;
}

function stringAt(value: unknown, path: string): string {
  if (typeof value !== "string" || value.trim() === "") {
    return invalid(path, "is not text, or is empty");
  }
  return value;
}

/** Checks mrkdwn's control characters. The error never repeats the text: it can be private. */
function checkMrkdwn(text: string, path: string): void {
  const outsideLinks = text.replaceAll(/<([^<>]*)>/g, (_match, inside: string) => {
    if (!LINK.test(inside)) {
      invalid(path, "has a <…> that is not an https link; escape < and > as &lt; and &gt;");
    }
    return "";
  });
  if (/[<>]/.test(outsideLinks)) {
    invalid(path, "has a < or > outside a link; escape it as &lt; or &gt;");
  }
  if (BARE_AMPERSAND.test(text)) {
    invalid(path, "has an & that is not &amp;, &lt; or &gt;; escape it as &amp;");
  }
  if (PINGS.test(text)) {
    invalid(path, "has @channel, @here or @everyone, which pings; use escapeMrkdwn");
  }
}

function mrkdwnAt(value: unknown, path: string, max: number): MrkdwnText {
  const object = objectAt(value, path, ["type", "text"]);
  if (object["type"] !== "mrkdwn") {
    invalid(`${path}.type`, 'is not "mrkdwn"');
  }
  const text = stringAt(object["text"], `${path}.text`);
  checkMrkdwn(text, `${path}.text`);
  return { type: "mrkdwn", text: truncate(text, max) };
}

function headerAt(block: JsonObject, path: string): Block {
  const text = objectAt(block["text"], `${path}.text`, ["type", "text", "emoji"]);
  if (text["type"] !== "plain_text") {
    invalid(`${path}.text.type`, 'is not "plain_text"');
  }
  if (text["emoji"] !== true) {
    invalid(`${path}.text.emoji`, "is not true");
  }
  const plain = stringAt(text["text"], `${path}.text.text`);
  if (/[\n\r]/.test(plain)) {
    invalid(`${path}.text.text`, "has a line break; a header is one line");
  }
  return {
    type: "header",
    text: { type: "plain_text", text: truncate(plain, MAX_HEADER_CHARS), emoji: true },
  };
}

function sectionAt(block: JsonObject, path: string): Block {
  const hasText = "text" in block;
  if (hasText === "fields" in block) {
    invalid(path, hasText ? "has both text and fields" : "has neither text nor fields");
  }
  if (hasText) {
    return {
      type: "section",
      text: mrkdwnAt(block["text"], `${path}.text`, MAX_TEXT_OBJECT_CHARS),
    };
  }
  const fields = listAt(block["fields"], `${path}.fields`, MAX_FIELDS);
  return {
    type: "section",
    fields: fields.map((field, index) =>
      mrkdwnAt(field, `${path}.fields[${index}]`, MAX_FIELD_CHARS),
    ),
  };
}

function contextAt(block: JsonObject, path: string): Block {
  const elements = listAt(block["elements"], `${path}.elements`, MAX_CONTEXT_ELEMENTS);
  return {
    type: "context",
    elements: elements.map((element, index) =>
      mrkdwnAt(element, `${path}.elements[${index}]`, MAX_TEXT_OBJECT_CHARS),
    ),
  };
}

function blockAt(value: unknown, path: string): Block {
  const type = objectAt(value, path, ["type", "text", "fields", "elements"])["type"];
  switch (type) {
    case "header": {
      return headerAt(objectAt(value, path, ["type", "text"]), path);
    }
    case "section": {
      return sectionAt(objectAt(value, path, ["type", "text", "fields"]), path);
    }
    case "context": {
      return contextAt(objectAt(value, path, ["type", "elements"]), path);
    }
    default: {
      return invalid(`${path}.type`, "is not header, section or context");
    }
  }
}

/**
 * The payload as this poster sends it: Block Kit that Slack takes from an incoming
 * webhook and renders as written. A text over Slack's limit is cut, ending with
 * {@link TRUNCATED}; anything else Slack would refuse or render wrong (an unknown block
 * or key, too many blocks, fields or elements, an empty text, an unescaped `&`, `<` or
 * `>`, a link that is not https, a ping) throws a {@link SlackFormatError}.
 */
export function validatePayload(payload: unknown): SlackPayload {
  const message = objectAt(payload, "the payload", [
    "text",
    "blocks",
    "unfurl_links",
    "unfurl_media",
  ]);
  const text = stringAt(message["text"], "text");
  checkMrkdwn(text, "text");
  for (const key of ["unfurl_links", "unfurl_media"]) {
    if (message[key] !== false) {
      invalid(key, "is not false, so Slack could add a preview of a link");
    }
  }
  const blocks = listAt(message["blocks"], "blocks", MAX_BLOCKS);
  return {
    text: truncate(text, MAX_FALLBACK_CHARS),
    blocks: blocks.map((block, index) => blockAt(block, `blocks[${index}]`)),
    unfurl_links: false,
    unfurl_media: false,
  };
}

// ---------------------------------------------------------------------------
// The run

export interface RunContext {
  readonly repo: string;
  readonly sha: string;
  readonly runUrl: string;
  /** `https://github.com/owner/name`. */
  readonly repoUrl: string;
}

export type Env = Readonly<Record<string, string | undefined>>;

export function required(env: Env, name: string): string {
  const value = env[name];
  if (value === undefined || value === "") {
    throw new InputError(`${name} is not set.`);
  }
  return value;
}

export function matching(env: Env, name: string, pattern: RegExp): string {
  const value = required(env, name);
  if (!pattern.test(value)) {
    throw new InputError(`${name} is not in the expected form.`);
  }
  return value;
}

const ENDED: Readonly<Record<JobResult, string>> = {
  success: "passed",
  failure: "failed",
  cancelled: "was cancelled",
  skipped: "did not run",
};

/** How a job or step ended, in words that follow its name: "the audit job failed". */
export function ended(result: JobResult): string {
  return ENDED[result];
}

export function jobResult(value: unknown, name: string): JobResult {
  const result = JOB_RESULTS.find((known) => known === value);
  if (result === undefined) {
    throw new InputError(`${name} is "${String(value)}", not one of ${JOB_RESULTS.join(", ")}.`);
  }
  return result;
}

export function parseHttps(raw: string): URL | null {
  try {
    const url = new URL(raw);
    return url.protocol === "https:" ? url : null;
  } catch {
    return null;
  }
}

/** The run, from the variables the runner sets. */
export function runContext(env: Env): RunContext {
  const server = required(env, "GITHUB_SERVER_URL");
  if (parseHttps(server) === null) {
    throw new InputError("GITHUB_SERVER_URL is not an https URL.");
  }
  const repo = matching(env, "GITHUB_REPOSITORY", /^[\w.-]+\/[\w.-]+$/);
  const runId = matching(env, "GITHUB_RUN_ID", /^\d+$/);
  const sha = matching(env, "GITHUB_SHA", /^[0-9a-f]{40}$/);
  const repoUrl = `${server.replace(/\/+$/, "")}/${repo}`;
  return { repo, sha, repoUrl, runUrl: `${repoUrl}/actions/runs/${runId}` };
}

// ---------------------------------------------------------------------------
// Posting

/**
 * Only `https://hooks.slack.com/services/...` with no user, password or port, so a
 * misconfigured secret cannot send the message anywhere else.
 */
export function parseWebhookUrl(raw: string): URL | null {
  const url = parseHttps(raw);
  const isSlackWebhook =
    url !== null &&
    url.host === SLACK_WEBHOOK_HOST &&
    url.pathname.startsWith(SLACK_WEBHOOK_PATH_PREFIX) &&
    url.username === "" &&
    url.password === "";
  return isSlackWebhook ? url : null;
}

export type Fetch = (url: URL, init: RequestInit) => Promise<Response>;

export interface PostOptions {
  readonly fetch: Fetch;
  readonly sleep: (ms: number) => Promise<void>;
  /** The secret that holds the webhook, which an error tells the reader to check. */
  readonly secretName: string;
  readonly timeoutMs?: number;
}

async function slackErrorCode(response: Response): Promise<string | null> {
  try {
    const body = (await response.text()).trim();
    return SLACK_ERROR_CODE.test(body) ? body : null;
  } catch {
    return null;
  }
}

/** The error's name and code only: an error's message or cause can hold the URL. */
function describeError(error: unknown): string {
  if (!(error instanceof Error)) {
    return typeof error;
  }
  const cause: unknown = error.cause;
  const code =
    typeof cause === "object" && cause !== null && "code" in cause && typeof cause.code === "string"
      ? cause.code
      : null;
  return code === null ? error.name : `${error.name} (${code})`;
}

/** A 429's Retry-After in seconds, as milliseconds up to the cap; null for any other form. */
function retryAfterMs(response: Response): number | null {
  const value = response.headers.get("retry-after")?.trim() ?? "";
  return /^\d+$/.test(value) ? Math.min(Number(value) * 1000, SLACK_MAX_RETRY_AFTER_MS) : null;
}

/**
 * Posts the payload, once {@link validatePayload} has checked it and cut any text over
 * Slack's limits. A 429, a 5xx, a network error and a timeout are tried again, up to
 * three attempts, waiting 2 s then 4 s, or as long as a 429's Retry-After asks (up to
 * 30 s); any other answer that is not 2xx fails at once. Slack may have taken a post it
 * answered too late, so a timeout's retry can post the message twice.
 */
export async function postToSlack(
  webhook: URL,
  payload: SlackPayload,
  options: PostOptions,
): Promise<void> {
  const body = JSON.stringify(validatePayload(payload));
  const timeoutMs = options.timeoutMs ?? SLACK_TIMEOUT_MS;
  let failure = "";
  let delayMs = SLACK_RETRY_DELAY_MS;
  for (let attempt = 1; attempt <= SLACK_ATTEMPTS; attempt += 1) {
    if (attempt > 1) {
      await options.sleep(delayMs);
    }
    delayMs = SLACK_RETRY_DELAY_MS * attempt;
    let response: Response;
    try {
      response = await options.fetch(webhook, {
        method: "POST",
        // The payload must not leave hooks.slack.com.
        redirect: "error",
        signal: AbortSignal.timeout(timeoutMs),
        headers: { "Content-Type": "application/json" },
        body,
      });
    } catch (error) {
      failure =
        error instanceof Error && error.name === "TimeoutError"
          ? `Slack did not answer within ${timeoutMs / 1000} s`
          : `the request to Slack failed: ${describeError(error)}`;
      continue;
    }
    if (response.ok) {
      return;
    }
    const code = await slackErrorCode(response);
    failure = `Slack answered ${response.status}${code === null ? "" : ` (${code})`}`;
    if (response.status === 429) {
      delayMs = retryAfterMs(response) ?? delayMs;
    } else if (response.status < 500) {
      throw new SlackPostError(`${failure}. Check the ${options.secretName} secret.`);
    }
  }
  throw new SlackPostError(`${failure}, after ${SLACK_ATTEMPTS} attempts.`);
}

// ---------------------------------------------------------------------------
// The step

export interface Io {
  readonly env: Env;
  readonly fetch: Fetch;
  readonly sleep: (ms: number) => Promise<void>;
  readonly log: (line: string) => void;
}

/** A workflow command's data, with the characters that would end it escaped. */
export function annotation(
  kind: "error" | "warning" | "notice",
  title: string,
  message: string,
): string {
  const data = message.replaceAll("%", "%25").replaceAll("\r", "%0D").replaceAll("\n", "%0A");
  return `::${kind} title=${title}::${data}`;
}

/** What a script asks {@link runStep} to post. */
export interface Message {
  readonly payload: SlackPayload;
  /** What the message is, for the log: `the release announcement`. */
  readonly what: string;
  /** The secret that holds the webhook, read from the environment under the same name. */
  readonly secretName: string;
  /** The warning when the secret is not set: what was not posted, and how to see it. */
  readonly notConfigured: string;
}

/** The repository whose runs must post: without the webhook there, the step fails. */
export const UPSTREAM_REPOSITORY = "permitio/opal";

/**
 * Whether a run may skip the post when the secret is not set: a fork's run, or a pull
 * request's, which GitHub gives no secrets when it comes from a fork.
 */
function maySkipWithoutWebhook(env: Env): boolean {
  return (
    env["GITHUB_REPOSITORY"] !== UPSTREAM_REPOSITORY ||
    (env["GITHUB_EVENT_NAME"] ?? "").startsWith("pull_request")
  );
}

/**
 * Builds a message and posts it; returns the step's exit code. 0: posted, or no webhook on
 * a fork or a pull request (a notice); 1: Slack did not take it, the secret is not a Slack
 * webhook, or it is not set on a run of {@link UPSTREAM_REPOSITORY}; 2: an input is missing
 * or invalid, or the message is not valid Block Kit.
 */
export async function runStep(io: Io, build: () => Message): Promise<number> {
  const { env, log } = io;
  try {
    const message = build();
    const rawWebhook = env[message.secretName]?.trim() ?? "";
    if (rawWebhook === "") {
      if (maySkipWithoutWebhook(env)) {
        log(annotation("notice", "Slack not configured", message.notConfigured));
        return 0;
      }
      log(annotation("error", "Slack not configured", message.notConfigured));
      return 1;
    }
    const webhook = parseWebhookUrl(rawWebhook);
    if (webhook === null) {
      log(
        annotation(
          "error",
          "Slack post failed",
          `${message.secretName} is not an https://hooks.slack.com/services/ URL. ` +
            "Set it to the channel's incoming webhook.",
        ),
      );
      return 1;
    }
    await postToSlack(webhook, message.payload, {
      fetch: io.fetch,
      sleep: io.sleep,
      secretName: message.secretName,
    });
    log(`Posted ${message.what} to Slack.`);
    return 0;
  } catch (error) {
    if (error instanceof InputError || error instanceof SlackFormatError) {
      log(annotation("error", "Slack message not built", error.message));
      return 2;
    }
    if (error instanceof SlackPostError) {
      log(annotation("error", "Slack post failed", error.message));
      return 1;
    }
    throw error;
  }
}

/** The I/O a script runs with in a workflow step. */
export function processIo(): Io {
  return {
    env: process.env,
    fetch: (url, init) => fetch(url, init),
    sleep: (ms) =>
      new Promise((resolve) => {
        setTimeout(resolve, ms);
      }),
    log: (line) => console.log(line),
  };
}
