"""OMEMO (XEP-0384) end-to-end encryption tools: identity, devices, trust."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from ..xmpp_client import XMPPError
from . import get_xmpp


def register(mcp: FastMCP) -> None:
    """Register OMEMO tools on the FastMCP app."""

    @mcp.tool
    async def omemo_status(ctx: Context) -> dict[str, Any]:
        """Show this account's own OMEMO device: id, fingerprint, trust policy.

        Share the fingerprint with peers over a trusted channel so they can
        verify it with `omemo_set_trust`.
        """
        try:
            return await get_xmpp(ctx).omemo_status()
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool
    async def omemo_list_devices(
        ctx: Context,
        jid: Annotated[str, Field(description="Bare JID whose OMEMO devices to list")],
        refresh: Annotated[
            bool, Field(description="Re-download the device list from the server first")
        ] = True,
    ) -> dict[str, Any]:
        """List a contact's OMEMO devices with fingerprints and our trust in each."""
        try:
            devices = await get_xmpp(ctx).omemo_devices(jid, refresh=refresh)
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc
        return {"jid": jid, "count": len(devices), "devices": devices}

    @mcp.tool
    async def omemo_set_trust(
        ctx: Context,
        jid: Annotated[str, Field(description="Bare JID owning the device")],
        device_id: Annotated[int, Field(description="Device id from omemo_list_devices")],
        trust: Annotated[
            Literal["trusted", "distrusted", "undecided", "blindly_trusted"],
            Field(
                description=(
                    "'trusted' after verifying the fingerprint out of band; "
                    "'distrusted' to stop encrypting to (and accepting from) it."
                )
            ),
        ],
        fingerprint: Annotated[
            str | None,
            Field(
                description=(
                    "Expected fingerprint (as shown by the peer's omemo_status). "
                    "When given, trust is only changed if it matches exactly."
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Set our trust in one OMEMO device of a contact.

        Under the default BTBV policy, new devices are blindly trusted until you
        manually trust any device of that contact — after that, every new
        device of theirs needs an explicit decision.
        """
        try:
            return await get_xmpp(ctx).omemo_set_trust(
                jid, device_id, trust, fingerprint=fingerprint
            )
        except XMPPError as exc:
            raise ToolError(str(exc)) from exc
