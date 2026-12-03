"""Multi-User Chat (MUC / group chat) tools."""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from ..security_labels import SecurityLabelError, build_label
from ..xmpp_client import XMPPError
from . import get_xmpp

# Room metadata travels outside the OMEMO envelope (XMPP MUC has no E2E for it).
_PLAIN_METADATA = "Not end-to-end encrypted: the server sees it; keep secrets out."

def register(mcp: FastMCP) -> None:
    """Register MUC tools on the FastMCP app."""

    @mcp.tool
    async def join_room(
        ctx: Context,
        room_jid: Annotated[
            str, Field(description="Room JID, e.g. project@conference.example.com")
        ],
        nick: Annotated[
            str | None,
            Field(description="Nickname to use in the room. Defaults to XMPP_NICK."),
        ] = None,
    ) -> dict[str, Any]:
        """Join a Multi-User Chat room. Required before sending to or reading it."""
        xmpp = get_xmpp(ctx)
        try:
            return await xmpp.join_room(room_jid, nick=nick)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool
    def leave_room(
        ctx: Context,
        room_jid: Annotated[str, Field(description="Room JID to leave")],
    ) -> dict[str, Any]:
        """Leave a previously joined Multi-User Chat room."""
        xmpp = get_xmpp(ctx)
        try:
            xmpp.leave_room(room_jid)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc
        return {"left": True, "room": room_jid}

    @mcp.tool
    async def send_room_message(
        ctx: Context,
        room_jid: Annotated[str, Field(description="Room JID to send to (must be joined)")],
        body: Annotated[str, Field(description="Message text to send to the room")],
        security_label: Annotated[
            str | None,
            Field(
                description=(
                    "Optional XEP-0258 security label selector (Isode M-Link). Must be "
                    "a selector previously returned by list_security_labels for this room."
                )
            ),
        ] = None,
        encrypt: Annotated[
            bool | None,
            Field(
                description=(
                    "OMEMO end-to-end encryption for every room member. Omit to use "
                    "the default (encrypt whenever OMEMO is enabled). Needs a private "
                    "room (members-only, non-anonymous) — create one with create_room."
                )
            ),
        ] = None,
        on_behalf_of: Annotated[
            str | None,
            Field(
                description=(
                    "Which local agent/session this message is from, when you relay "
                    "for others (operator mode), e.g. 'billing'. Sent with "
                    "XMPP_IDENTITY in the message's first line, end-to-end encrypted, "
                    "so the recipient knows who wrote and can route the reply."
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Send a message to a joined MUC room, optionally OMEMO-encrypted and/or labelled."""
        xmpp = get_xmpp(ctx)
        label = None
        if security_label:
            try:
                label = build_label(room_jid, security_label)
            except SecurityLabelError as exc:
                raise ToolError(str(exc)) from exc
        try:
            do_encrypt = xmpp.resolve_encrypt(encrypt)
            result = await xmpp.send_groupchat(
                room_jid, body, label=label, encrypt=do_encrypt, on_behalf_of=on_behalf_of
            )
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc
        return {"sent": True, "room": room_jid, "security_label": security_label, **result}

    @mcp.tool
    def list_room_occupants(
        ctx: Context,
        room_jid: Annotated[str, Field(description="Room JID to inspect (must be joined)")],
    ) -> dict[str, Any]:
        """List the occupants of a joined MUC room with role and affiliation."""
        xmpp = get_xmpp(ctx)
        try:
            occupants = xmpp.room_occupants(room_jid)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc
        return {"room": room_jid, "count": len(occupants), "occupants": occupants}

    @mcp.tool
    async def create_room(
        ctx: Context,
        room_jid: Annotated[
            str, Field(
                description=(
                    "JID of the new room, e.g. project-x@conference.example.com. "
                    + _PLAIN_METADATA
                )
            )
        ],
        invitees: Annotated[
            list[str] | None,
            Field(description="Bare JIDs to make members and invite right away"),
        ] = None,
        name: Annotated[str | None, Field(description="Human-readable room name. " + _PLAIN_METADATA)] = None,
        description: Annotated[str | None, Field(description="Room description. " + _PLAIN_METADATA)] = None,
        nick: Annotated[
            str | None, Field(description="Our nickname in the room. Defaults to XMPP_NICK.")
        ] = None,
        reason: Annotated[
            str | None, Field(description="Text included with the invitations (default: XMPP_IDENTITY). " + _PLAIN_METADATA)
        ] = None,
    ) -> dict[str, Any]:
        """Create a private group chat and invite people into it.

        The room is persistent, members-only and non-anonymous (real JIDs
        visible to members) — the configuration OMEMO group encryption
        requires. We become its owner. Invitees are granted membership and
        receive an invitation they can accept with `accept_room_invitation`.
        """
        xmpp = get_xmpp(ctx)
        try:
            return await xmpp.create_room(
                room_jid, nick=nick, name=name, description=description,
                invitees=invitees, reason=reason,
            )
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool
    async def invite_to_room(
        ctx: Context,
        room_jid: Annotated[str, Field(description="Room JID (must be joined)")],
        jid: Annotated[str, Field(description="Bare JID of the person to invite")],
        reason: Annotated[str | None, Field(description="Invitation text (default: XMPP_IDENTITY). " + _PLAIN_METADATA)] = None,
    ) -> dict[str, Any]:
        """Invite someone into a room (granting membership when we are owner/admin)."""
        xmpp = get_xmpp(ctx)
        try:
            return await xmpp.invite_to_room(room_jid, jid, reason=reason)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool
    def list_room_invitations(ctx: Context) -> dict[str, Any]:
        """List pending invitations to rooms, plus declines of invitations we sent."""
        return get_xmpp(ctx).list_room_invitations()

    @mcp.tool
    async def accept_room_invitation(
        ctx: Context,
        room_jid: Annotated[str, Field(description="Room JID from list_room_invitations")],
        nick: Annotated[
            str | None, Field(description="Nickname to use. Defaults to XMPP_NICK.")
        ] = None,
    ) -> dict[str, Any]:
        """Accept a room invitation by joining the room."""
        xmpp = get_xmpp(ctx)
        try:
            return await xmpp.accept_room_invitation(room_jid, nick=nick)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool
    def decline_room_invitation(
        ctx: Context,
        room_jid: Annotated[str, Field(description="Room JID from list_room_invitations")],
        reason: Annotated[str | None, Field(description="Optional reason sent to the inviter. " + _PLAIN_METADATA)] = None,
    ) -> dict[str, Any]:
        """Decline a room invitation (the inviter is notified for mediated invites)."""
        xmpp = get_xmpp(ctx)
        try:
            return xmpp.decline_room_invitation(room_jid, reason=reason)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool
    async def list_room_members(
        ctx: Context,
        room_jid: Annotated[str, Field(description="Room JID")],
    ) -> dict[str, Any]:
        """List a room's owners, admins and members (affiliations, not just who is online)."""
        xmpp = get_xmpp(ctx)
        try:
            return {"room": room_jid, **(await xmpp.list_room_members(room_jid))}
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool
    async def destroy_room(
        ctx: Context,
        room_jid: Annotated[str, Field(description="Room JID (we must be owner)")],
        reason: Annotated[str | None, Field(description="Optional reason shown to occupants")] = None,
    ) -> dict[str, Any]:
        """Permanently destroy a room we own."""
        xmpp = get_xmpp(ctx)
        try:
            await xmpp.destroy_room(room_jid, reason=reason)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc
        return {"destroyed": True, "room": room_jid}
