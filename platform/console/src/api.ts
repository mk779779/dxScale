// A mode identifier, never a credential. Authentication stays in an HttpOnly cookie.
export const LOCAL_ADMIN = "local-admin-session";
export const EXPECTED_WORKSPACE_HEADER = "X-DxScale-Expected-Workspace";
let opening: Promise<void> | undefined;
export function openLocalAdminSession(): Promise<void> {
  opening ??= fetch("/v1/console/session", {
    method: "POST",
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  })
    .then(async (response) => {
      if (!response.ok)
        throw new Error("Workspace is unavailable. Please retry.");
      const body = await response.json();
      if (body.mode !== "local_admin")
        throw new Error("Workspace is unavailable. Please retry.");
    })
    .finally(() => {
      opening = undefined;
    });
  return opening;
}
async function authenticatedFetch(
  key: string,
  path: string,
  options: RequestInit,
): Promise<Response> {
  const init: RequestInit = {
    ...options,
    credentials: key === LOCAL_ADMIN ? "same-origin" : "omit",
    redirect: "error",
    cache: "no-store",
  };
  let response = await fetch(apiPath(path), init);
  if (response.status === 401 && key === LOCAL_ADMIN && !init.signal?.aborted) {
    const method = init.method?.toUpperCase() ?? "GET";
    const scopedWrite =
      method !== "GET" &&
      method !== "HEAD" &&
      new Headers(init.headers).has(EXPECTED_WORKSPACE_HEADER);
    if (scopedWrite) return response;
    await openLocalAdminSession();
    if (!init.signal?.aborted) response = await fetch(apiPath(path), init);
  }
  return response;
}
export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message?: string,
  ) {
    super(
      message ??
        (status === 401
          ? "Key rejected or expired. Disconnect and reconnect with a valid key."
          : status === 403
            ? "This key does not have permission for this action."
            : `Request failed (${status} · ${code}).`),
    );
  }
}
// Accept only platform API paths. Never send a tenant key to a configurable origin.
export function apiPath(path: string): string {
  const parts = path.split("?");
  const pathname = parts[0];
  if (
    parts.length > 2 ||
    !/^\/v1\/[a-zA-Z0-9/_.%-]+$/.test(pathname) ||
    /%2f|%5c|%2e/i.test(pathname) ||
    pathname.includes("..") ||
    (parts[1] !== undefined && !/^[a-zA-Z0-9=&%_.+~-]*$/.test(parts[1]))
  )
    throw new Error("Invalid API path");
  return path;
}

export const segment = (id: string) => encodeURIComponent(id);
export function headers(key: string, extra?: Record<string, string>) {
  return key === LOCAL_ADMIN
    ? { ...extra }
    : { ...extra, Authorization: `Bearer ${key}` };
}
export async function request<T>(
  key: string,
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const response = await authenticatedFetch(key, path, {
    ...options,
    headers: headers(key, {
      "Content-Type": "application/json",
      ...(options.headers as Record<string, string>),
    }),
    cache: "no-store",
    credentials: "omit",
    redirect: "error",
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new ApiError(
      response.status,
      String(body.error?.code || body.code || "request_failed"),
      response.status === 401 && key === LOCAL_ADMIN
        ? "The local workspace session expired."
        : undefined,
    );
  }
  return response.status === 204 ? (undefined as T) : response.json();
}
export type ExecutionEvent = {
  sequence: number;
  type: string;
  payload: unknown;
  timestamp?: string;
  created_at?: string;
};
export class EventParser {
  private pending = "";
  private last = 0;
  constructor(
    private emit: (event: ExecutionEvent) => void,
    after = 0,
  ) {
    this.last = after;
  }
  push(chunk: string) {
    this.pending = (this.pending + chunk).replace(/\r\n/g, "\n");
    if (this.pending.length > 2_000_000)
      throw new Error("Event exceeds client limit");
    let end: number;
    while ((end = this.pending.indexOf("\n\n")) >= 0) {
      const frame = this.pending.slice(0, end);
      this.pending = this.pending.slice(end + 2);
      const data = frame
        .split("\n")
        .filter((x) => x.startsWith("data:"))
        .map((x) => x.slice(5).trimStart())
        .join("\n");
      if (!data) continue;
      const event = JSON.parse(data) as ExecutionEvent;
      if (
        !Number.isSafeInteger(event.sequence) ||
        event.sequence <= this.last ||
        typeof event.type !== "string"
      )
        continue;
      this.last = event.sequence;
      this.emit(event);
    }
  }
  reconnect() {
    this.pending = "";
  }
  get cursor() {
    return this.last;
  }
}
export async function streamEvents(
  key: string,
  run: string,
  signal: AbortSignal,
  emit: (event: ExecutionEvent) => void,
  state: (value: string) => void,
  terminal: () => Promise<boolean>,
) {
  const parser = new EventParser(emit);
  let delay = 750;
  while (!signal.aborted) {
    try {
      parser.reconnect();
      state("Connecting");
      const response = await authenticatedFetch(
        key,
        `/v1/runs/${segment(run)}/events`,
        {
          headers: headers(key, {
            "Last-Event-ID": String(parser.cursor),
            Accept: "text/event-stream",
          }),
          signal,
          cache: "no-store",
          credentials: "omit",
          redirect: "error",
        },
      );
      if (!response.ok) throw new ApiError(response.status, "stream_failed");
      if (!response.headers.get("content-type")?.includes("text/event-stream"))
        throw new Error("Unexpected event stream response");
      const reader = response.body?.getReader();
      if (!reader) throw new Error("Streaming unavailable");
      state("Live");
      const decoder = new TextDecoder();
      try {
        while (!signal.aborted) {
          const { done, value } = await reader.read();
          if (done) break;
          parser.push(decoder.decode(value, { stream: true }));
        }
      } finally {
        await reader.cancel();
      }
      // The server drains committed events before EOF on terminal runs.
      if (await terminal()) {
        state("Complete");
        return;
      }
      delay = 750;
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
        state(error.message);
        return;
      }
      state("Disconnected · retrying");
    }
    await new Promise<void>((resolve) => {
      const done = () => {
        clearTimeout(timer);
        signal.removeEventListener("abort", done);
        resolve();
      };
      const timer = setTimeout(done, delay);
      signal.addEventListener("abort", done, { once: true });
    });
    delay = Math.min(delay * 2, 10000);
  }
}
export async function artifactBlob(
  key: string,
  run: string,
  artifact: string,
  signal?: AbortSignal,
): Promise<Blob> {
  // Download only through the tenant-authorized, same-origin proxy. Reject every
  // redirect so neither credentials nor requests reach an object storage origin.
  const response = await authenticatedFetch(
    key,
    `/v1/console/runs/${segment(run)}/artifacts/${segment(artifact)}/download`,
    {
      headers: headers(key),
      redirect: "error",
      credentials: "omit",
      cache: "no-store",
      signal,
      referrerPolicy: "no-referrer",
    },
  );
  if (!response.ok)
    throw new ApiError(response.status, "artifact_download_failed");
  return response.blob();
}
export const terminalStatus = (status: string) =>
  ["completed", "failed", "cancelled"].includes(status);
export function can(roles: string[], role: string) {
  return roles.includes("admin") || roles.includes(role);
}
export function boundedEvents(events: ExecutionEvent[], event: ExecutionEvent) {
  return events.some((x) => x.sequence === event.sequence)
    ? events
    : [...events, event].slice(-1000);
}
