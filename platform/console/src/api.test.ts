import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  EventParser,
  apiPath,
  artifactBlob,
  LOCAL_ADMIN,
  boundedEvents,
  can,
  request,
  streamEvents,
  type ExecutionEvent,
} from "./api";
afterEach(() => vi.unstubAllGlobals());
const event = (sequence: number): ExecutionEvent => ({
  sequence,
  type: "agent.output",
  payload: { text: "<script>untrusted</script>" },
});
const frame = (sequence: number) =>
  `id: ${sequence}\nevent: execution\ndata: ${JSON.stringify(event(sequence))}\n\n`;
describe("credential boundaries", () => {
  it.each([
    "https://evil.test/v1/runs",
    "//evil.test/v1/runs",
    "/v1/../keys",
    "/v1/%2e%2e/keys",
    "/v1/runs\\evil",
    "/v1/runs#token",
    "/console/",
  ])("rejects unsafe API path %s", (path) =>
    expect(() => apiPath(path)).toThrow(),
  );
  it("sends memory-supplied bearer only to a relative platform URL, without cookies or redirects", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response('{"items":[]}'));
    vi.stubGlobal("fetch", fetcher);
    await request("secret-key", "/v1/agents?limit=25");
    expect(fetcher).toHaveBeenCalledWith(
      "/v1/agents?limit=25",
      expect.objectContaining({
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        headers: expect.objectContaining({
          Authorization: "Bearer secret-key",
        }),
      }),
    );
  });
  it("rejects an arbitrary origin before making any request", async () => {
    const f = vi.fn();
    vi.stubGlobal("fetch", f);
    await expect(
      request("secret", "https://evil.test/v1/runs"),
    ).rejects.toThrow();
    expect(f).not.toHaveBeenCalled();
  });
  it("never includes server message content in auth errors", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            error: { code: "invalid_key", message: "sensitive content" },
          }),
          { status: 401 },
        ),
      ),
    );
    await expect(request("secret", "/v1/runs")).rejects.toThrow("Key rejected");
  });
  it("enforces role visibility rules", () => {
    expect(can(["viewer"], "deployer")).toBe(false);
    expect(can(["runner"], "runner")).toBe(true);
    expect(can(["admin"], "deployer")).toBe(true);
  });
});
describe("durable SSE parsing", () => {
  it("parses frames split at every byte, including CRLF boundaries", () => {
    const events: ExecutionEvent[] = [];
    const parser = new EventParser((e) => events.push(e));
    for (const char of (frame(1) + frame(2)).replaceAll("\n", "\r\n"))
      parser.push(char);
    expect(events.map((e) => e.sequence)).toEqual([1, 2]);
  });
  it("deduplicates sequence IDs, rejects invalid sequences and preserves text", () => {
    const events: ExecutionEvent[] = [];
    const parser = new EventParser((e) => events.push(e));
    parser.push(frame(2) + frame(1) + frame(2) + frame(3));
    expect(events.map((e) => e.sequence)).toEqual([2, 3]);
    expect(events[0].payload).toEqual({ text: "<script>untrusted</script>" });
  });
  it("drops an incomplete prior frame on reconnect while preserving the committed cursor", () => {
    const events: ExecutionEvent[] = [];
    const parser = new EventParser((e) => events.push(e));
    parser.push(frame(1) + 'data: {"sequence":');
    parser.reconnect();
    parser.push(frame(2));
    expect(events.map((e) => e.sequence)).toEqual([1, 2]);
    expect(parser.cursor).toBe(2);
  });
  it("ignores comments and supports multiline data", () => {
    const events: ExecutionEvent[] = [];
    const parser = new EventParser((e) => events.push(e));
    parser.push(
      ': keepalive\n\ndata: {"sequence":1,\ndata: "type":"message","payload":{}}\n\n',
    );
    expect(events).toHaveLength(1);
  });
  it("bounds incomplete event memory", () => {
    expect(() => new EventParser(() => {}).push("x".repeat(2_000_001))).toThrow(
      "limit",
    );
  });
  it("retains only the last thousand events without duplicates", () => {
    let events: ExecutionEvent[] = [];
    for (let i = 1; i <= 1005; i++) events = boundedEvents(events, event(i));
    expect(events).toHaveLength(1000);
    expect(events[0].sequence).toBe(6);
    expect(boundedEvents(events, event(1005))).toBe(events);
  });
  it("drains a terminal stream and stops without reconnecting", async () => {
    const f = vi.fn().mockResolvedValue(
      new Response(frame(1), {
        headers: { "content-type": "text/event-stream" },
      }),
    );
    vi.stubGlobal("fetch", f);
    const received = vi.fn(),
      state = vi.fn();
    await streamEvents(
      "key",
      "run-id",
      new AbortController().signal,
      received,
      state,
      async () => true,
    );
    expect(received).toHaveBeenCalledOnce();
    expect(state).toHaveBeenLastCalledWith("Complete");
    expect(f).toHaveBeenCalledOnce();
  });
  it("stops on denied stream authorization instead of reconnecting", async () => {
    const f = vi.fn().mockResolvedValue(new Response("", { status: 403 }));
    vi.stubGlobal("fetch", f);
    const state = vi.fn();
    await streamEvents(
      "key",
      "run",
      new AbortController().signal,
      vi.fn(),
      state,
      async () => false,
    );
    expect(f).toHaveBeenCalledOnce();
    expect(state).toHaveBeenLastCalledWith(
      expect.stringContaining("permission"),
    );
  });
});
describe("artifact downloads", () => {
  it("constructs a tenant-scoped same-origin download endpoint and rejects redirects", async () => {
    const f = vi.fn().mockResolvedValue(new Response("report"));
    vi.stubGlobal("fetch", f);
    expect(await (await artifactBlob("secret", "run", "artifact")).text()).toBe(
      "report",
    );
    expect(f).toHaveBeenCalledWith(
      "/v1/console/runs/run/artifacts/artifact/download",
      expect.objectContaining({
        headers: { Authorization: "Bearer secret" },
        credentials: "omit",
        redirect: "error",
        referrerPolicy: "no-referrer",
      }),
    );
  });
  it("rejects path injection without issuing an authenticated request", async () => {
    const f = vi.fn();
    vi.stubGlobal("fetch", f);
    await expect(artifactBlob("secret", "../other", "a")).rejects.toThrow();
    expect(f).not.toHaveBeenCalled();
  });
  it("does not save errors as artifact content", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("", { status: 403 })),
    );
    await expect(artifactBlob("secret", "run", "a")).rejects.toBeInstanceOf(
      ApiError,
    );
  });
});

it("allows encoded search data without relaxing resource-path validation", () => {
  expect(apiPath("/v1/agents?q=my+agent..v2%2Ftest%25&limit=25")).toBe(
    "/v1/agents?q=my+agent..v2%2Ftest%25&limit=25",
  );
  expect(() => apiPath("/v1/runs/%2e%2e?q=safe")).toThrow();
  expect(() => apiPath("/v1/agents?q=x#https://evil.test")).toThrow();
});

it("renews an expired admin session without exposing a bearer or changing a submission", async () => {
  const f = vi
    .fn()
    .mockResolvedValueOnce(new Response("", { status: 401 }))
    .mockResolvedValueOnce(new Response('{"mode":"local_admin"}'))
    .mockResolvedValueOnce(new Response('{"id":"run"}'));
  vi.stubGlobal("fetch", f);
  await request(LOCAL_ADMIN, "/v1/sessions/session/runs", {
    method: "POST",
    headers: { "Idempotency-Key": "same-attempt" },
    body: '{"task":"work"}',
  });
  expect(f.mock.calls[1][0]).toBe("/v1/console/session");
  expect(f.mock.calls[0][1].body).toBe(f.mock.calls[2][1].body);
  expect(f.mock.calls[0][1].headers["Idempotency-Key"]).toBe(
    f.mock.calls[2][1].headers["Idempotency-Key"],
  );
  expect(
    f.mock.calls.every(
      ([, options]) =>
        options.credentials === "same-origin" && !options.headers.Authorization,
    ),
  ).toBe(true);
});

it("returns a scoped mutation rejection without opening a new workspace session or replaying the write", async () => {
  const path = "/v1/console/samples/langgraph/deploy";
  const f = vi.fn().mockResolvedValue(
    new Response('{"error":{"code":"console_session_expired"}}', {
      status: 401,
    }),
  );
  vi.stubGlobal("fetch", f);
  await expect(
    request(LOCAL_ADMIN, path, {
      method: "POST",
      headers: { "X-DxScale-Expected-Workspace": "original-workspace" },
      body: "{}",
    }),
  ).rejects.toMatchObject({ status: 401, code: "console_session_expired" });
  expect(f).toHaveBeenCalledExactlyOnceWith(
    path,
    expect.objectContaining({ credentials: "same-origin", method: "POST" }),
  );
});
