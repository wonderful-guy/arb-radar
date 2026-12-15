"""Web dashboard: a small FastAPI app that serves one static page and a live stream.

Written by Roman Baranov.

    GET /             the dashboard (static files, no build step)
    GET /api/state    latest frame of every source, as JSON
    GET /api/stream   Server-Sent Events, one frame per message

The page can also run with no server at all: `arb-radar export-demo` writes a
static copy that replays the recorded frames in the browser.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .runtime import Hub, load_frames

STATIC_DIR = Path(__file__).resolve().parent / "static"
REPO_URL = "https://github.com/wonderful-guy/arb-radar"
MODE_TAG = '<meta name="arb-radar-mode" content="live">'

Starter = Callable[[Hub, asyncio.Event], Coroutine[Any, Any, None]]


def create_app(hub: Hub, starters: list[Starter] | None = None) -> FastAPI:
    """Build the app. `starters` are background producers started with the server."""
    stop = asyncio.Event()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        tasks = [asyncio.create_task(start(hub, stop)) for start in starters or []]
        try:
            yield
        finally:
            stop.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="arb-radar", docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/state")
    async def state() -> JSONResponse:
        return JSONResponse({"meta": hub.meta, "frames": list(hub.latest.values())})

    @app.get("/api/stream")
    async def stream(request: Request) -> StreamingResponse:
        queue = hub.subscribe()

        async def events() -> AsyncIterator[str]:
            try:
                yield f"event: meta\ndata: {json.dumps(hub.meta)}\n\n"
                for frame in list(hub.latest.values()):
                    yield f"data: {json.dumps(frame, separators=(',', ':'))}\n\n"
                while not stop.is_set():
                    if await request.is_disconnected():
                        break
                    try:
                        frame = await asyncio.wait_for(queue.get(), timeout=10.0)
                    except TimeoutError:
                        yield ": keep-alive\n\n"
                        continue
                    yield f"data: {json.dumps(frame, separators=(',', ':'))}\n\n"
            finally:
                hub.unsubscribe(queue)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    app.mount("/", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def export_demo(out_dir: Path, frames_path: Path | None = None) -> dict[str, Any]:
    """Write a static copy of the dashboard that replays the recorded demo.

    Every URL in the page is relative, so the folder works under any sub-path,
    for example https://example.github.io/arb-radar/.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    for item in sorted(STATIC_DIR.iterdir()):
        if item.is_file() and item.name != "index.html":
            shutil.copyfile(item, out_dir / item.name)
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    if MODE_TAG not in html:
        raise RuntimeError("index.html has no mode tag")
    (out_dir / "index.html").write_text(
        html.replace(MODE_TAG, MODE_TAG.replace("live", "static")), encoding="utf-8")
    data = load_frames(frames_path)
    (out_dir / "demo.json").write_text(json.dumps(data, separators=(",", ":")),
                                       encoding="utf-8")
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    files = sorted(p.name for p in out_dir.iterdir() if p.is_file())
    return {"files": files, "bytes": sum((out_dir / f).stat().st_size for f in files),
            "frames": len(data["frames"]), "recorded_at": data["recorded_at"],
            "chains": data["chains"]}
