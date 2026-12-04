"""The real backend and the built frontend, served together on one port.

In the compose stack the browser talks to the Vite server, which proxies
``/api`` to the backend, so UI and API share an origin. This reproduces that
for tests without Node: API paths go to the FastAPI app (with its real
lifespan — database connection, scheduler), everything else is the static
build in ``frontend/dist``.
"""
from __future__ import annotations

import asyncio
import socket
import threading
import time
from pathlib import Path

import uvicorn
from starlette.staticfiles import StaticFiles

FRONTEND_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"


class LiveSite:
    def __init__(self) -> None:
        from app.main import create_app

        api = create_app()
        static = StaticFiles(directory=FRONTEND_DIST, html=True)

        async def site(scope, receive, send):
            if scope["type"] == "lifespan" or scope.get("path", "").startswith("/api"):
                await api(scope, receive, send)
            else:
                await static(scope, receive, send)

        self.api = api
        self._asgi = site
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "LiveSite":
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        config = uvicorn.Config(
            self._asgi, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on"
        )
        self._server = uvicorn.Server(config)
        loop = asyncio.new_event_loop()

        def serve() -> None:
            asyncio.set_event_loop(loop)
            loop.run_until_complete(self._server.serve())

        self._thread = threading.Thread(target=serve, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 30
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("the live site did not start")
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        if self._server:
            self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=30)
