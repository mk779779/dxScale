"""Serve only the compiled developer console; resource APIs retain bearer auth."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from starlette.staticfiles import StaticFiles

HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "Cache-Control": "no-store",
}


def console_directory() -> Path:
    configured = os.environ.get("DXSCALE_CONSOLE_DIR")
    if configured:
        return Path(configured)
    packaged = Path(__file__).resolve().parents[1] / "static" / "console"
    if (packaged / "index.html").is_file():
        return packaged
    return Path(__file__).resolve().parents[3] / "console" / "dist"


class ConsoleFiles(StaticFiles):
    async def check_config(self):
        # An unbuilt console must not prevent the API or worker from starting.
        return None

    async def get_response(self, path, scope):
        if not (Path(self.directory) / "index.html").is_file():
            return JSONResponse(
                {"error": {"code": "console_not_built",
                           "message": "Build console/ with npm ci and npm run build."}},
                status_code=503, headers=HEADERS,
            )
        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            # Support client routing, never turn missing assets into HTML.
            if (exc.status_code != 404 or Path(path).suffix
                    or "text/html" not in dict(scope.get("headers", [])).get(b"accept", b"").decode()):
                raise
            response = FileResponse(Path(self.directory) / "index.html")
        from dxscale.api.browser_session import configured

        if (configured() and isinstance(response, FileResponse)
                and Path(response.path).name == "index.html" and response.status_code == 200):
            html = Path(response.path).read_text().replace(
                "<head>", '<head><meta name="dxscale-auth" content="local-admin">', 1
            )
            response = HTMLResponse(html)
        response.headers.update(HEADERS)
        return response


def install_console(app: FastAPI, directory: Path | None = None):
    @app.get("/", include_in_schema=False)
    async def console_home():
        return RedirectResponse("/console/", status_code=307, headers=HEADERS)

    app.mount("/console", ConsoleFiles(directory=directory or console_directory(),
                                      html=True, check_dir=False), name="console")
