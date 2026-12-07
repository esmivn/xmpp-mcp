"""Direct (1:1) messaging tools."""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from ..security_labels import SecurityLabelError, build_label
from ..xmpp_client import XMPPError
from . import get_xmpp


def register(mcp: FastMCP) -> None:
    """Register direct-messaging tools on the FastMCP app."""

    @mcp.tool
    async def send_message(
        ctx: Context,
        to: Annotated[str, Field(description="Recipient bare JID, e.g. alice@example.com")],
        body: Annotated[str, Field(description="Message text to send")],
        security_label: Annotated[
            str | None,
            Field(
                description=(
                    "Optional XEP-0258 security label selector (Isode M-Link). Must be "
                    "a selector previously returned by list_security_labels for this "
                    "recipient."
                )
            ),
        ] = None,
        encrypt: Annotated[
            bool | None,
            Field(
                description=(
                    "OMEMO end-to-end encryption. Omit to use the default (encrypt "
                    "whenever OMEMO is enabled). The message is never silently sent "
                    "in plaintext: if encryption is requested and the recipient has "
                    "no usable OMEMO device, the call fails."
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
        """Send a 1:1 chat message to an XMPP user.

        With OMEMO enabled (XMPP_OMEMO_ENABLED=true) the body is end-to-end
        encrypted for every device of the recipient (and our own other
        devices); the server only relays ciphertext. For M-Link servers that
        enforce security labels, pass `security_label` with a selector
        obtained from `list_security_labels`.
        """
        xmpp = get_xmpp(ctx)
        label = None
        if security_label:
            try:
                label = build_label(to, security_label)
            except SecurityLabelError as exc:
                raise ToolError(str(exc)) from exc
        try:
            do_encrypt = xmpp.resolve_encrypt(encrypt)
            result = await xmpp.send_chat(
                to, body, label=label, encrypt=do_encrypt, on_behalf_of=on_behalf_of
            )
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc
        return {"sent": True, "to": to, "security_label": security_label, **result}

    @mcp.tool
    def search_messages(
        ctx: Context,
        query: Annotated[
            str | None,
            Field(description="Case-insensitive substring to look for in the message body"),
        ] = None,
        room: Annotated[
            str | None,
            Field(description="Filter to messages from one MUC room (bare JID)"),
        ] = None,
        participant: Annotated[
            str | None,
            Field(
                description=(
                    "Filter to messages from one sender. Pass a bare JID "
                    "(e.g. `alice@xmpp.test`) for 1:1 chats or a MUC nickname "
                    "(e.g. `alice`) for group chats."
                )
            ),
        ] = None,
        since: Annotated[
            str | None,
            Field(
                description="ISO 8601 timestamp; only return messages received at or after this time"
            ),
        ] = None,
        limit: Annotated[
            int, Field(description="Maximum number of results", ge=1, le=500)
        ] = 50,
    ) -> dict[str, Any]:
        """Search the bot's inbound message buffer **without draining it**.

        Combine `query`, `room`, and `participant` to answer questions like
        "who is talking about X in #engineering?" or "what did Alice say
        recently?" Repeat calls see the same messages until they age out of
        the buffer (default size 500, oldest dropped first).
        """
        xmpp = get_xmpp(ctx)
        matches = xmpp.search_inbox(
            query=query, room=room, participant=participant, since=since, limit=limit
        )
        return {"count": len(matches), "messages": matches}

    @mcp.tool
    def get_recent_messages(
        ctx: Context,
        from_jid: Annotated[
            str | None,
            Field(description="If set, only return messages from this bare JID"),
        ] = None,
        limit: Annotated[
            int, Field(description="Maximum number of messages to return", ge=1, le=200)
        ] = 20,
    ) -> dict[str, Any]:
        """Retrieve buffered inbound messages received since the last call.

        Messages are removed from the buffer once returned. Includes the XEP-0258
        display marking under `security_label` when the sender applied one.
        `encrypted` tells whether the message arrived OMEMO-encrypted; if so,
        `omemo` carries the sending device id, fingerprint and trust level
        (or `decrypt_error` if it could not be decrypted).
        """
        xmpp = get_xmpp(ctx)
        messages = xmpp.drain_inbox(from_jid=from_jid, limit=limit)
        return {"count": len(messages), "messages": messages}

    @mcp.tool
    async def wait_for_messages(
        ctx: Context,
        timeout_seconds: Annotated[
            float, Field(description="How long to wait for the first message", ge=0, le=600)
        ] = 30,
        from_jid: Annotated[
            str | None, Field(description="Only messages from this bare JID (1:1)")
        ] = None,
        room: Annotated[
            str | None, Field(description="Only messages from this room (bare room JID)")
        ] = None,
        limit: Annotated[
            int, Field(description="Maximum number of messages to return", ge=1, le=200)
        ] = 20,
    ) -> dict[str, Any]:
        """Block until something new arrives (or the timeout passes), then return it.

        This is how an agent receives messages promptly: call it in a loop with
        a long timeout (e.g. 600). It returns the moment a message arrives, so
        the timeout only decides how often an idle loop comes back empty.

        Messages are removed from the buffer once returned (like
        `get_recent_messages`). Without filters, a new contact request, room
        invitation or decline of our invitation also ends the wait; those are
        listed in `events` (each with its `kind`) exactly once. The response
        also lists everything still pending, so one call covers "anything new
        for me?".
        """
        xmpp = get_xmpp(ctx)
        unfiltered = from_jid is None and room is None
        messages = await xmpp.wait_for_messages(
            timeout_seconds, from_jid=from_jid, room=room, limit=limit,
            wake_on_events=unfiltered,
        )
        events = xmpp.take_events() if unfiltered else []
        invites = xmpp.list_room_invitations()
        return {
            "count": len(messages),
            "messages": messages,
            "events": events,
            "timed_out": not messages and not events,
            "pending_contact_requests": xmpp.list_contact_requests(),
            "pending_room_invitations": invites["invitations"],
        }
