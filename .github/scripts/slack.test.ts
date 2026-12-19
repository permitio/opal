import { describe, expect, it } from "vitest";

import {
  codeSpan,
  escapeMrkdwn,
  header,
  matching,
  parseWebhookUrl,
  postToSlack,
  required,
  section,
  type SlackPayload,
  SlackFormatError,
  SlackPostError,
  truncate,
  TRUNCATED,
  validatePayload,
} from "./slack.ts";

const WEBHOOK = new URL("https://hooks.slack.com/services/T000/B000/planted");

function payloadWith(text: string): SlackPayload {
  return {
    text,
    blocks: [section(text)],
    unfurl_links: false,
    unfurl_media: false,
  };
}

describe("escapeMrkdwn", () => {
  it("escapes the characters Slack reads as control, so a ping or a link is inert", () => {
    const escaped = escapeMrkdwn("<!channel> <https://evil.example|x> @here & done");
    expect(escaped).toBe("&lt;!channel&gt; &lt;https://evil.example|x&gt; @\u200Bhere &amp; done");
  });

  it("turns mrkdwn formatting into lookalikes, so the text cannot format itself", () => {
    expect(escapeMrkdwn("*bold* _it_ ~strike~ `code`")).toBe(
      "\u2217bold\u2217 \uFF3Fit\uFF3F \uFF5Estrike\uFF5E \u2019code\u2019",
    );
  });

  it("keeps a line break from starting a line of its own", () => {
    expect(escapeMrkdwn("first\nsecond\tthird")).toBe("first second third");
  });

  it("drops bidi overrides and zero-width characters", () => {
    expect(escapeMrkdwn("ok\u202Eevil\u200B")).toBe("okevil");
  });

  it("cuts an over-long value before escaping it", () => {
    expect(escapeMrkdwn("abcdef", 3)).toBe("abc…");
  });
});

describe("codeSpan", () => {
  it("keeps underscores readable inside a code span and stops a backtick closing it", () => {
    expect(codeSpan("typing_extensions")).toBe("`typing_extensions`");
    expect(codeSpan("a`b")).toBe("`a\u2019b`");
  });
});

describe("header", () => {
  it("is one plain line, cut to fit Slack's header limit", () => {
    expect(header("one\ntwo")).toEqual({
      type: "header",
      text: { type: "plain_text", text: "one two", emoji: true },
    });
    const long = header("x".repeat(200));
    expect(long.type === "header" && long.text.text).toBe(`${"x".repeat(149)}…`);
  });
});

describe("truncate", () => {
  it("returns a text within the limit unchanged", () => {
    expect(truncate("short", 10)).toBe("short");
  });

  it("cuts at a line break when that keeps at least half the text", () => {
    const text = `${"a".repeat(20)}\n${"b".repeat(60)}`;
    expect(truncate(text, 50)).toBe(`${"a".repeat(20)}\n${TRUNCATED}`);
  });

  it("ends with the marker and never cuts a surrogate pair in two", () => {
    const cut = truncate(`${"x".repeat(10)}😀${"y".repeat(10)}`, 14);
    expect(cut.endsWith(TRUNCATED)).toBe(true);
    expect(cut).not.toMatch(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])/);
  });

  it("backs off out of an open code span so the kept text still renders", () => {
    const cut = truncate(`${"a".repeat(10)} \`${"b".repeat(30)}\``, 20);
    expect(cut.split("`").length % 2).toBe(1);
  });
});

describe("validatePayload", () => {
  it("passes a valid payload through unchanged", () => {
    const payload = payloadWith("ok");
    expect(validatePayload(payload)).toEqual(payload);
  });

  it("cuts a section text over Slack's limit, ending with the marker", () => {
    const valid = validatePayload(payloadWith("x".repeat(5000)));
    const block = valid.blocks[0];
    const text = block?.type === "section" && "text" in block ? block.text.text : "";
    expect(text.length).toBeLessThanOrEqual(3000);
    expect(text.endsWith(TRUNCATED)).toBe(true);
  });

  it("rejects a ping, a bare ampersand, an unescaped angle bracket and a non-https link", () => {
    for (const text of [
      "<!channel> hi",
      "@here hi",
      "a & b",
      "a < b",
      "<http://insecure.example|x>",
    ]) {
      expect(() => validatePayload(payloadWith(text))).toThrow(SlackFormatError);
    }
  });

  it("accepts an escaped value and an https link", () => {
    expect(() =>
      validatePayload(payloadWith(`${escapeMrkdwn("<!channel>")} <https://example.com|ok>`)),
    ).not.toThrow();
  });

  it("rejects a key that this poster does not send", () => {
    expect(() => validatePayload({ ...payloadWith("ok"), attachments: [] })).toThrow(/attachments/);
  });

  it("rejects more blocks than Slack takes", () => {
    const blocks = Array.from({ length: 51 }, () => section("ok"));
    expect(() => validatePayload({ ...payloadWith("ok"), blocks })).toThrow(/at most 50/);
  });

  it("rejects an unfurl that is not turned off", () => {
    expect(() => validatePayload({ ...payloadWith("ok"), unfurl_links: true })).toThrow(
      /unfurl_links/,
    );
  });

  it("rejects an empty text", () => {
    expect(() => validatePayload(payloadWith("   "))).toThrow(/is not text, or is empty/);
  });
});

describe("parseWebhookUrl", () => {
  it("accepts a Slack incoming webhook", () => {
    expect(parseWebhookUrl(WEBHOOK.href)?.host).toBe("hooks.slack.com");
  });

  it("rejects a URL that is not a Slack webhook, an http URL, or one with credentials", () => {
    for (const raw of [
      "http://hooks.slack.com/services/T/B/x",
      "https://example.com/services/T/B/x",
      "https://hooks.slack.com/other/T/B/x",
      "https://user:pass@hooks.slack.com/services/T/B/x",
      "not a url",
    ]) {
      expect(parseWebhookUrl(raw)).toBeNull();
    }
  });
});

describe("postToSlack", () => {
  const payload = payloadWith("ok");

  function responses(...answers: (Response | Error)[]) {
    const calls: URL[] = [];
    const fetch = (url: URL): Promise<Response> => {
      calls.push(url);
      const next = answers.shift();
      if (next === undefined) {
        throw new Error("no more answers");
      }
      if (next instanceof Error) {
        return Promise.reject(next);
      }
      return Promise.resolve(next);
    };
    return { fetch, calls };
  }

  it("posts the payload as JSON and stops at the first 2xx", async () => {
    const { fetch, calls } = responses(new Response("ok", { status: 200 }));
    await postToSlack(WEBHOOK, payload, { fetch, sleep: async () => {}, secretName: "S" });
    expect(calls).toEqual([WEBHOOK]);
  });

  it("retries a 500 and then succeeds", async () => {
    const { fetch, calls } = responses(
      new Response("oops", { status: 500 }),
      new Response("ok", { status: 200 }),
    );
    const waits: number[] = [];
    await postToSlack(WEBHOOK, payload, {
      fetch,
      sleep: async (ms) => {
        waits.push(ms);
      },
      secretName: "S",
    });
    expect(calls).toHaveLength(2);
    expect(waits).toEqual([2000]);
  });

  it("fails at once on a refused post and names the secret, not the URL", async () => {
    const { fetch, calls } = responses(new Response("invalid_token", { status: 403 }));
    const error = await postToSlack(WEBHOOK, payload, {
      fetch,
      sleep: async () => {},
      secretName: "SECURITY_SLACK",
    }).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(SlackPostError);
    expect(calls).toHaveLength(1);
    expect(String(error)).toContain("Slack answered 403 (invalid_token)");
    expect(String(error)).toContain("Check the SECURITY_SLACK secret");
    expect(String(error)).not.toContain("planted");
  });

  it("uses a 429's Retry-After, capped at 30 seconds", async () => {
    const { fetch } = responses(
      new Response("slow", { status: 429, headers: { "retry-after": "120" } }),
      new Response("ok", { status: 200 }),
    );
    const waits: number[] = [];
    await postToSlack(WEBHOOK, payload, {
      fetch,
      sleep: async (ms) => {
        waits.push(ms);
      },
      secretName: "S",
    });
    expect(waits).toEqual([30_000]);
  });

  it("retries a network error and reports its name without the message", async () => {
    const failure = new TypeError("fetch failed");
    const { fetch } = responses(failure, failure, failure);
    const error = await postToSlack(WEBHOOK, payload, {
      fetch,
      sleep: async () => {},
      secretName: "S",
    }).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(SlackPostError);
    expect(String(error)).toContain("the request to Slack failed: TypeError");
    expect(String(error)).toContain("after 3 attempts");
  });

  it("refuses a payload that is not valid Block Kit before it sends anything", async () => {
    const { fetch, calls } = responses();
    await expect(
      postToSlack(WEBHOOK, payloadWith("<!channel>"), {
        fetch,
        sleep: async () => {},
        secretName: "S",
      }),
    ).rejects.toThrow(SlackFormatError);
    expect(calls).toHaveLength(0);
  });
});

describe("required and matching", () => {
  it("names the variable that is missing or empty", () => {
    expect(() => required({ A: "" }, "A")).toThrow("A is not set.");
    expect(() => matching({ A: "x" }, "A", /^\d+$/)).toThrow("A is not in the expected form.");
  });
});
