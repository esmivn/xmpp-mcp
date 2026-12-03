"""XEP-0384 OMEMO end-to-end encryption glue for slixmpp.

Wraps `slixmpp-omemo <https://github.com/Syndace/slixmpp-omemo>`_ (which in
turn drives `python-omemo`). Three pieces live here:

* :class:`JSONFileStorage` — the persistent key/value store python-omemo
  needs for identity keys, pre-keys, ratchet sessions and trust decisions.
  One file per account, written atomically with ``0600`` permissions. Losing
  it means a brand-new OMEMO device (new identity key) on next start, so it
  must live somewhere durable — see ``XMPP_OMEMO_STORE``.
* :class:`XEP_0384Impl` — the concrete slixmpp plugin. Trust policy is
  configurable: ``btbv`` (Blind Trust Before Verification, the Conversations
  default — new devices are trusted until the user manually verifies any
  device of that contact) or ``manual`` (encryption to an undecided device
  fails until it is explicitly trusted via ``omemo_set_trust``).
* :func:`install` — registers the plugin on a ``ClientXMPP``.

Protocol note: slixmpp-omemo speaks both OMEMO versions but only legacy OMEMO
(``eu.siacs.conversations.axolotl``, a.k.a. OMEMO 0.3 / "siacs") can carry a
message body today — the OMEMO:2 SCE envelope is not implemented upstream.
Legacy OMEMO is what Conversations, Gajim, Dino, Monal and Cheogram all speak,
so this is fully interoperable with mainstream clients.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, FrozenSet, Optional

from omemo.session_manager import TrustDecisionFailed
from omemo.storage import Just, Maybe, Nothing, Storage
from omemo.types import DeviceInformation, JSONType
from slixmpp import ClientXMPP
from slixmpp.plugins.base import register_plugin
from slixmpp_omemo import TrustLevel, XEP_0384

logger = logging.getLogger("xmpp_mcp.omemo")

# Legacy OMEMO namespace — the one that actually carries bodies (see module doc).
OLDMEMO_NS = "eu.siacs.conversations.axolotl"
TWOMEMO_NS = "urn:xmpp:omemo:2"
OMEMO_NAMESPACES = (OLDMEMO_NS, TWOMEMO_NS)

# Public names for trust levels, as exposed through the MCP tools.
TRUST_LEVELS = {
    "trusted": TrustLevel.TRUSTED,
    "distrusted": TrustLevel.DISTRUSTED,
    "undecided": TrustLevel.UNDECIDED,
    "blindly_trusted": TrustLevel.BLINDLY_TRUSTED,
}


class OMEMOTrustRequired(TrustDecisionFailed):
    """Raised in ``manual`` trust mode when a recipient device is still undecided."""

    def __init__(self, devices: FrozenSet[DeviceInformation]) -> None:
        self.devices = devices
        listing = ", ".join(
            f"{d.bare_jid} device {d.device_id} ({format_fingerprint(d.identity_key)})"
            for d in sorted(devices, key=lambda d: (d.bare_jid, d.device_id))
        )
        super().__init__(
            "OMEMO trust decision required (XMPP_OMEMO_TRUST=manual). Verify the "
            f"fingerprints out of band, then call omemo_set_trust for: {listing}"
        )


def format_fingerprint(identity_key: bytes) -> str:
    """Render an identity key the way Conversations/Gajim show it.

    The Ed25519 identity key is converted to its Curve25519 form and printed
    as hex in groups of eight characters.
    """
    from omemo.session_manager import SessionManager

    return " ".join(SessionManager.format_identity_key(identity_key))


def default_store_path(bare_jid: str) -> Path:
    """Default per-account store location (XDG state dir)."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "xmpp-mcp" / "omemo" / f"{bare_jid}.json"


class JSONFileStorage(Storage):
    """A tiny persistent :class:`omemo.storage.Storage` backed by one JSON file.

    The base class caches every value in memory, so ``_load`` only runs once
    per key; ``_store`` / ``_delete`` rewrite the file atomically (temp file +
    ``os.replace``) so a crash mid-write cannot corrupt the key material.
    """

    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path
        self._data: dict[str, JSONType] = {}
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.parent.chmod(0o700)
        except OSError:  # pragma: no cover - best effort on exotic filesystems
            pass
        if path.exists():
            self._data = json.loads(path.read_text(encoding="utf-8") or "{}")

    @property
    def path(self) -> Path:
        return self._path

    def _flush(self) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".omemo-", dir=str(self._path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    async def _load(self, key: str) -> Maybe[JSONType]:
        if key in self._data:
            return Just(self._data[key])
        return Nothing()

    async def _store(self, key: str, value: JSONType) -> None:
        self._data[key] = value
        self._flush()

    async def _delete(self, key: str) -> None:
        if self._data.pop(key, None) is not None:
            self._flush()


class XEP_0384Impl(XEP_0384):  # noqa: N801 - slixmpp plugin naming convention
    """Concrete OMEMO plugin: JSON-file storage + configurable trust policy.

    Plugin config (``pconfig``):

    * ``storage_path`` — path of the JSON store (required)
    * ``trust_mode`` — ``"btbv"`` (default) or ``"manual"``
    """

    default_config = {
        "fallback_message": "This message is OMEMO encrypted.",
        "storage_path": None,
        "trust_mode": "btbv",
    }

    def plugin_init(self) -> None:
        if not self.storage_path:
            raise ValueError("xep_0384 requires a storage_path")
        self._storage = JSONFileStorage(Path(self.storage_path))
        super().plugin_init()

    @property
    def storage(self) -> Storage:
        return self._storage

    async def _on_device_list_update(self, msg: Any) -> None:
        # A device list always belongs to an account (PEP on a bare JID). A
        # notification from a domain-only JID (e.g. a pubsub component) is
        # not one; feeding it to python-omemo would create a bogus device
        # list for the component.
        if not msg["from"].user:
            logger.debug("Ignoring OMEMO device list from non-account %s: %s", msg["from"], msg)
            return
        await super()._on_device_list_update(msg)

    @property
    def _btbv_enabled(self) -> bool:
        return self.trust_mode != "manual"

    async def _devices_blindly_trusted(
        self,
        blindly_trusted: FrozenSet[DeviceInformation],
        identifier: Optional[str],
    ) -> None:
        for d in blindly_trusted:
            logger.info(
                "OMEMO: blindly trusting %s device %s (%s)",
                d.bare_jid, d.device_id, format_fingerprint(d.identity_key),
            )

    async def _prompt_manual_trust(
        self,
        manually_trusted: FrozenSet[DeviceInformation],
        identifier: Optional[str],
    ) -> None:
        # There is no human to prompt inside an MCP server: surface the
        # decision to the calling agent instead, which can verify the
        # fingerprints out of band and call omemo_set_trust.
        raise OMEMOTrustRequired(manually_trusted)


register_plugin(XEP_0384Impl)


def install(xmpp: ClientXMPP, storage_path: Path, trust_mode: str) -> None:
    """Register the OMEMO plugin (and its dependencies) on ``xmpp``."""
    xmpp.register_plugin(
        "xep_0384",
        {"storage_path": str(storage_path), "trust_mode": trust_mode},
        module=sys.modules[__name__],
    )


def device_to_dict(device: DeviceInformation, *, own: bool = False) -> dict[str, Any]:
    """Serialize a python-omemo ``DeviceInformation`` for MCP responses."""
    return {
        "jid": device.bare_jid,
        "device_id": device.device_id,
        "fingerprint": format_fingerprint(device.identity_key),
        "trust": device.trust_level_name.lower(),
        "active": any(active for _ns, active in device.active),
        "namespaces": sorted(device.namespaces),
        "label": device.label,
        "own": own,
    }
