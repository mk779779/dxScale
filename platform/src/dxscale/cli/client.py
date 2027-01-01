"""Thin API transport, with no credentials persisted or automatic mutation retries."""
from collections.abc import Iterator
from typing import Any

import httpx


class APIError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class Client:
    def __init__(self, base_url: str, api_key: str, *, transport=None, timeout: float = 30):
        url = httpx.URL(base_url)
        if url.scheme not in {"https", "http"} or not url.host or url.userinfo:
            raise APIError("API URL must be an HTTP(S) URL without embedded credentials")
        if url.scheme == "http" and url.host not in {"localhost", "127.0.0.1", "::1"}:
            raise APIError("use HTTPS for a remote API URL")
        if not api_key:
            raise APIError("set DXSCALE_API_KEY or pass --api-key")
        self.http = httpx.Client(
            base_url=base_url.rstrip("/") + "/", transport=transport,
            headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout,
            follow_redirects=False,
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.http.close()

    @staticmethod
    def check(response: httpx.Response) -> None:
        if not response.is_success:
            status = response.status_code
            message = f"API returned HTTP {status}"
            if status == 401:
                message += ". Check the Engine URL and workspace API key."
            elif status == 403:
                message += ". Use a workspace key with the required role."
            elif status == 422:
                # Match one known error code. Other response fields may reflect credentials.
                try:
                    unapproved = response.json()["error"]["code"] == "unapproved_image"
                except (ValueError, KeyError, TypeError):
                    unapproved = False
                if unapproved:
                    message += ". Ask the cluster operator to approve the exact image digest."
            raise APIError(message, status_code=status)

    def request(self, method: str, path: str, *, body=None, idempotency_key=None, params=None) -> Any:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        response = self.http.request(method, path.lstrip("/"), json=body, headers=headers, params=params)
        self.check(response)
        return response.json() if response.content else None

    def events(self, run_id: str, after: str | None = None) -> Iterator[dict]:
        headers = {"Accept": "text/event-stream"}
        if after is not None:
            headers["Last-Event-ID"] = after
        with self.http.stream(
            "GET", f"v1/runs/{run_id}/events", headers=headers,
            timeout=httpx.Timeout(30, read=None),
        ) as response:
            self.check(response)
            if "text/event-stream" not in response.headers.get("content-type", ""):
                raise APIError("event endpoint did not return text/event-stream")
            event: dict[str, str] = {}
            data: list[str] = []
            for line in response.iter_lines():
                if not line:
                    if data:
                        yield {**event, "data": "\n".join(data)}
                    event, data = {}, []
                elif not line.startswith(":"):
                    field, _, value = line.partition(":")
                    value = value.removeprefix(" ")
                    if field == "data":
                        data.append(value)
                    elif field in {"event", "id", "retry"}:
                        event[field] = value
