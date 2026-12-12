"""Helpers for the demo and the tests: run the server in a background thread."""

from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from typing import Iterator

import httpx2
import uvicorn

from .config import Settings
from .framework.dispatcher import Dispatcher
from .server import create_app


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def running_server(settings: Settings) -> Iterator[tuple[Settings, Dispatcher]]:
    port = free_port()
    settings = replace(settings, public_url=f"http://127.0.0.1:{port}")
    app, dispatcher = create_app(settings)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            if httpx2.get(f"{settings.public_url}/health", timeout=1).status_code == 200:
                break
        except httpx2.HTTPError:
            time.sleep(0.05)
    else:
        raise RuntimeError("server did not start")
    try:
        yield settings, dispatcher
    finally:
        server.should_exit = True
        thread.join(timeout=5)
