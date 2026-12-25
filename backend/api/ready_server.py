"""Uvicorn server that tells the desktop app when it is ready."""

from __future__ import annotations

import json
import logging
import socket
import sys
from collections.abc import Callable
from typing import Any

import uvicorn

logger = logging.getLogger(__name__)


class ReadyAnnouncingServer(uvicorn.Server):
    """Uvicorn server that emits STELLARIS_BACKEND_READY only after startup succeeds."""

    def __init__(
        self,
        config: uvicorn.Config,
        *,
        ready_payload: dict[str, Any],
        on_ready: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(config)
        self._on_ready = on_ready
        self._ready_payload = dict(ready_payload)
        self._ready_announced = False

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if not self.should_exit and not self._ready_announced:
            self._ready_announced = True
            ready_line = f"STELLARIS_BACKEND_READY {json.dumps(self._ready_payload, separators=(',', ':'))}\n"
            if sys.stdout is not None:
                sys.stdout.write(ready_line)
                sys.stdout.flush()
            else:
                logger.warning("sys.stdout is unavailable; could not emit STELLARIS_BACKEND_READY")
            if self._on_ready is not None:
                self._on_ready()
