"""Presence and roster (contact list) tools."""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from ..xmpp_client import XMPPError
from . import get_settings, get_xmpp

# RFC 6121 <show> values; absence means plain "available".
_VALID_SHOW = {"away", "chat", "dnd", "xa"}


def register(mcp: FastMCP) -> None:
    """Register presence/roster tools and the roster resource on the FastMCP app."""

    @mcp.tool
    def whoami(ctx: Context) -> dict[str, Any]:
        """Who this agent is on XMPP: JID, nick and XMPP_IDENTITY.

        The identity is stamped (encrypted) on the first line of every message
        you send, and shown on contact requests and invitations, so recipients
        know who is writing and why. Inbound messages report the sender's
        claimed identity as `sender_identity` / `sender_agent`.

        `connection` shows whether the XMPP session is up. It reconnects on
        its own (within ~10s of the server being reachable); if it stays down,
        call `reconnect`.
        """
        xmpp = get_xmpp(ctx)
        settings = get_settings(ctx)
        return {
            "jid": str(xmpp.xmpp.boundjid.bare),
            "nick": settings.xmpp_nick,
            "identity": settings.xmpp_identity,
            "omemo_enabled": settings.xmpp_omemo_enabled,
            "channel": settings.xmpp_channel,
            "connection": xmpp.connection_state(),
        }

    @mcp.tool
    async def reconnect(
        ctx: Context,
        timeout_seconds: Annotated[
            float, Field(ge=1, le=120, description="How long to wait for the new session")
        ] = 30,
    ) -> dict[str, Any]:
        """Drop the XMPP connection and connect again, then report the state.

        Normally unnecessary: the server reconnects by itself and pings the
        server every minute to catch dead connections. Use it when `whoami`
        shows `connection.connected: false` for more than a couple of minutes,
        or sends keep failing with connection errors. Joined rooms are rejoined
        and messages sent meanwhile are delivered by the server.
        """
        return await get_xmpp(ctx).reconnect_now(timeout=timeout_seconds)

    @mcp.tool
    def set_presence(
        ctx: Context,
        show: Annotated[
            str | None,
            Field(description="Presence state: away, chat, dnd, or xa. Omit for 'available'."),
        ] = None,
        status: Annotated[
            str | None, Field(description="Free-text status message")
        ] = None,
    ) -> dict[str, Any]:
        """Set the bot account's presence (availability) and status text."""
        if show is not None and show not in _VALID_SHOW:
            raise ToolError(f"show must be one of {sorted(_VALID_SHOW)} or omitted")
        xmpp = get_xmpp(ctx)
        try:
            xmpp.set_presence(show=show, status=status)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc
        return {"show": show or "available", "status": status}

    @mcp.tool
    def get_roster(ctx: Context) -> dict[str, Any]:
        """List the bot account's roster (contacts) with subscription state."""
        xmpp = get_xmpp(ctx)
        contacts = xmpp.get_roster()
        return {"count": len(contacts), "contacts": contacts}

    @mcp.tool
    async def add_contact(
        ctx: Context,
        jid: Annotated[str, Field(description="Bare JID of the contact to add")],
        name: Annotated[
            str | None, Field(description="Optional display name for the contact")
        ] = None,
        message: Annotated[
            str | None,
            Field(
                description=(
                    "Note shown with the request: who you are and why you want to "
                    "connect. Defaults to XMPP_IDENTITY. Not end-to-end encrypted "
                    "(the server sees it), so keep secrets out."
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Add a contact to the roster and send them a contact (subscription) request.

        If they already asked us, this also accepts their request.
        """
        xmpp = get_xmpp(ctx)
        try:
            note = await xmpp.add_contact(jid, name=name, message=message)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc
        return {"added": True, "jid": jid, "name": name, "message": note}

    @mcp.tool
    async def remove_contact(
        ctx: Context,
        jid: Annotated[str, Field(description="Bare JID of the contact to remove")],
    ) -> dict[str, Any]:
        """Remove a contact from the roster and cancel subscriptions."""
        xmpp = get_xmpp(ctx)
        try:
            await xmpp.remove_contact(jid)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc
        return {"removed": True, "jid": jid}

    @mcp.tool
    def list_contact_requests(ctx: Context) -> dict[str, Any]:
        """List pending inbound contact (presence-subscription) requests.

        Only populated when XMPP_AUTO_AUTHORIZE=false; otherwise requests are
        accepted automatically.
        """
        requests = get_xmpp(ctx).list_contact_requests()
        return {"count": len(requests), "requests": requests}

    @mcp.tool
    def accept_contact_request(
        ctx: Context,
        jid: Annotated[str, Field(description="Bare JID of the requester")],
        subscribe_back: Annotated[
            bool, Field(description="Also ask to see their presence (mutual contact)")
        ] = True,
    ) -> dict[str, Any]:
        """Accept a contact request, letting the requester see our presence."""
        try:
            return get_xmpp(ctx).accept_contact_request(jid, subscribe_back=subscribe_back)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool
    def decline_contact_request(
        ctx: Context,
        jid: Annotated[str, Field(description="Bare JID of the requester")],
    ) -> dict[str, Any]:
        """Decline a contact request."""
        try:
            return get_xmpp(ctx).decline_contact_request(jid)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.resource("xmpp://roster")
    def roster_resource(ctx: Context) -> dict[str, Any]:
        """The current roster snapshot for the connected bot account."""
        xmpp = get_xmpp(ctx)
        contacts = xmpp.get_roster()
        return {"count": len(contacts), "contacts": contacts}
