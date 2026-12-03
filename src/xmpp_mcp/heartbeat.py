"""Heartbeat file for an external supervisor.

A long-running operator (channel mode) can lose its xmpp-mcp process: a crash,
an OOM kill, a wedged event loop. Claude Code does not restart a stdio MCP
server that died, and the agent can't reconnect it either (``/mcp`` is a
user command). So the process writes a small JSON file every
``INTERVAL`` seconds from the event loop; ``docs/operator/start-operator.sh
--ensure`` restarts the operator session when the file goes stale.

Default location (channel mode): ``.xmpp-heartbeat.json`` in the working
directory. Claude Code starts stdio servers in the project folder, i.e. the
operator folder, which is where the start script looks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger("xmpp_mcp.heartbeat")

INTERVAL = 20.0
DEFAULT_NAME = ".xmpp-heartbeat.json"


def resolve_path(configured: str | None, channel_mode: bool) -> Path | None:
    """Where to write the heartbeat: ``XMPP_HEARTBEAT_FILE``, else the default
    in channel mode, else nowhere. ``off`` disables it."""
    if configured:
        if configured.strip().lower() in {"off", "none", "false", "0"}:
            return None
        return Path(configured).expanduser()
    return Path.cwd() / DEFAULT_NAME if channel_mode else None


def write(path: Path, data: dict[str, Any]) -> None:
    """Write atomically, so a reader never sees half a file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1) + "\n")
    os.replace(tmp, path)


async def run(path: Path, state: Callable[[], dict[str, Any]], interval: float = INTERVAL) -> None:
    """Write ``state()`` plus pid/time to ``path`` every ``interval`` seconds."""
    warned = False
    while True:
        try:
            write(path, {"ts": time.time(), "pid": os.getpid(), **state()})
            warned = False
        except Exception as exc:  # noqa: BLE001 - never take the server down
            if not warned:
                logger.warning("Cannot write heartbeat %s: %r", path, exc)
                warned = True
        await asyncio.sleep(interval)
