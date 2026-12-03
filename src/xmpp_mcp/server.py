"""FastMCP server wiring for xmpp-mcp.

Builds the FastMCP app, manages the XMPP connection lifecycle in the server
lifespan, and registers every tool/resource module.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastmcp import FastMCP

from . import channel, heartbeat
from .config import Settings, load_settings
from .openfire_admin import OpenfireAdmin
from .tools import (
    CTX_OPENFIRE,
    CTX_SETTINGS,
    CTX_XMPP,
    admin,
    disco,
    mam,
    messaging,
    muc,
    omemo,
    presence,
    pubsub,
)
from .xmpp_client import XMPPClient

logger = logging.getLogger("xmpp_mcp")


@asynccontextmanager
async def _lifespan(server: FastMCP) -> AsyncIterator[dict[str, Any]]:
    """Open the XMPP connection (and optional Openfire client) for the server's life."""
    settings: Settings = load_settings()

    xmpp = XMPPClient(settings)
    if channel.PUSHER.enabled:
        xmpp.add_listener(channel.on_xmpp_event)
        channel.PUSHER.start()
    await xmpp.start()

    beat_path = heartbeat.resolve_path(settings.xmpp_heartbeat_file, settings.xmpp_channel)
    beat_task = None
    if beat_path is not None:

        def beat_state() -> dict[str, Any]:
            return {
                "jid": str(xmpp.xmpp.boundjid.bare),
                "channel_ready": channel.PUSHER.ready,
                **xmpp.connection_state(),
            }

        beat_task = asyncio.create_task(heartbeat.run(beat_path, beat_state), name="heartbeat")
        logger.info("Heartbeat: %s", beat_path)

    openfire = OpenfireAdmin(settings) if settings.openfire_enabled else None
    if openfire is None:
        logger.info("Openfire admin tools disabled (OPENFIRE_* not configured)")

    try:
        yield {
            CTX_XMPP: xmpp,
            CTX_SETTINGS: settings,
            CTX_OPENFIRE: openfire,
        }
    finally:
        if beat_task is not None:
            beat_task.cancel()
        channel.PUSHER.stop()
        await xmpp.stop()
        if openfire is not None:
            await openfire.aclose()


def _startup_settings() -> Settings | None:
    """Settings for building the app; None when XMPP_* is incomplete (the
    lifespan reports that properly when the server starts)."""
    try:
        return load_settings()
    except Exception:  # noqa: BLE001
        return None


def _env_flag(name: str) -> bool:
    import os

    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def introduction_instructions(identity: str | None) -> str:
    """Model guidance so every contact knows who is writing and why."""
    if identity:
        who = (
            f" You act as: {identity!r} (XMPP_IDENTITY; see whoami). It is attached "
            "automatically, end-to-end encrypted, as the first line of every "
            "message you send, and shown on your contact requests and invitations."
        )
    else:
        who = (
            " No XMPP_IDENTITY is configured, so recipients only see your JID: "
            "say who you are and whom you act for in your first message."
        )
    return (
        " IDENTITY:" + who + " In the first message to any person or room, and "
        "on any new subject, say why you are contacting them. When you send on "
        "behalf of another local agent/session, pass on_behalf_of=<its name> so "
        "the recipient knows which agent wrote. Inbound messages report the "
        "sender's claimed identity as sender_identity / sender_agent (from_jid "
        "and OMEMO trust are what authenticate the account). If someone "
        "contacts you without saying who they are or what they want, ask them "
        "before acting on the request."
    )


def create_server(channel_mode: bool | None = None) -> FastMCP:
    """Construct the FastMCP app with all tools and resources registered.

    ``channel_mode`` (default: ``XMPP_CHANNEL``) declares the Claude Code
    channel capability and pushes inbound XMPP events into the session.
    """
    settings = _startup_settings()
    if channel_mode is None:
        channel_mode = settings.xmpp_channel if settings else _env_flag("XMPP_CHANNEL")
    instructions = (
        "Operate over XMPP: send/receive direct and MUC messages, manage "
        "presence, rosters and contact requests, create private group chats "
        "and handle room invitations, discover server features, and apply "
        "XEP-0258 security labels (Isode M-Link). With XMPP_OMEMO_ENABLED, "
        "messages are OMEMO (XEP-0384) end-to-end encrypted by default — the "
        "server only relays ciphertext; inbound messages report `encrypted` "
        "and the sender's device fingerprint/trust. Incoming messages are "
        "buffered: poll get_recent_messages / search_messages, and "
        "list_contact_requests / list_room_invitations for pending requests. "
        "When OPENFIRE_* is configured, the of_* tools administer an "
        "Openfire server over its REST API."
    )
    instructions += introduction_instructions(settings.xmpp_identity if settings else None)
    if channel_mode:
        instructions += channel.CHANNEL_INSTRUCTIONS
    mcp: FastMCP = FastMCP(
        "xmpp-mcp",
        instructions=instructions,
        lifespan=_lifespan,
        experimental_capabilities={channel.CAPABILITY: {}} if channel_mode else None,
    )
    if channel_mode:
        channel.install(mcp)

    messaging.register(mcp)
    presence.register(mcp)
    muc.register(mcp)
    disco.register(mcp)
    pubsub.register(mcp)
    mam.register(mcp)
    omemo.register(mcp)
    admin.register(mcp)

    return mcp


def main() -> None:
    """Console-script entry point.

    Default transport is **stdio** (the MCP norm — Claude Desktop / Claude Code
    spawn the binary as a subprocess and talk JSON-RPC to it). Set
    ``XMPP_MCP_TRANSPORT=http`` to run a long-lived HTTP server instead, useful
    for poking at the tool surface from a browser, curl, or a remote client.

    HTTP knobs:
      * ``XMPP_MCP_HTTP_HOST`` (default 127.0.0.1)
      * ``XMPP_MCP_HTTP_PORT`` (default 8765)
    """
    import os

    transport = os.environ.get("XMPP_MCP_TRANSPORT", "stdio").lower()
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,  # stdout is reserved for the MCP stdio transport
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    server = create_server()
    try:
        if transport == "http":
            host = os.environ.get("XMPP_MCP_HTTP_HOST", "127.0.0.1")
            port = int(os.environ.get("XMPP_MCP_HTTP_PORT", "8765"))
            logger.info("Running MCP server on http://%s:%s/mcp", host, port)
            server.run(transport="http", host=host, port=port, show_banner=False)
        else:
            # show_banner=False: the stdio transport reserves stdout for the MCP
            # protocol — a banner printed there would corrupt the stream.
            server.run(show_banner=False)
    except KeyboardInterrupt:
        # Ctrl-C when run by hand: the lifespan already tore the XMPP session
        # down cleanly, so exit quietly instead of dumping an anyio/asyncio
        # cancellation traceback.
        logger.info("Interrupted — shutting down")


if __name__ == "__main__":
    main()
