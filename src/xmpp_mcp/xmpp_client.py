"""slixmpp-based XMPP client wrapper used by all messaging/MUC/presence tools.

Owns a single ``ClientXMPP`` connection for the life of the MCP server. The
connection is opened in the FastMCP lifespan and shared with every tool via the
lifespan context. Inbound messages are buffered in a bounded deque because the
MCP model is request/response — tools pull messages, the server does not push.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from slixmpp import JID, ClientXMPP
from slixmpp.exceptions import IqError, IqTimeout
from slixmpp.xmlstream.handler import Callback
from slixmpp.xmlstream.matcher import MatchXPath, StanzaPath

from .config import Settings
from .security_labels import SEC_LABEL_NS

OMEMO_OLD_NS = "eu.siacs.conversations.axolotl"

logger = logging.getLogger("xmpp_mcp.xmpp")


class XMPPError(RuntimeError):
    """Raised when an XMPP operation fails in a way worth surfacing to the caller."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


MUC_USER_NS = "http://jabber.org/protocol/muc#user"
DIRECT_INVITE_NS = "jabber:x:conference"
EME_NS = "urn:xmpp:eme:0"
# PEP nodes used internally by OMEMO; kept out of the pubsub event buffer.
# Reconnect back-off cap: slixmpp computes the next wait as seed*2+1, so a
# seed of 4 keeps every retry within 9s.
RECONNECT_MAX_WAIT_SEED = 4
# Connection health check (see ``_health_loop``): ping the server this often
# while the session is up, and give up on an unanswered ping after
# HEALTH_PING_TIMEOUT. A half-open TCP connection (laptop sleep, NAT/VPN
# change) otherwise looks "connected" forever while nothing arrives.
HEALTH_INTERVAL = 60.0
HEALTH_PING_TIMEOUT = 20.0
# Down this long with no connection attempt in flight → start one ourselves.
HEALTH_STUCK_AFTER = 120.0
_INTERNAL_PEP_PREFIXES = ("eu.siacs.conversations.axolotl", "urn:xmpp:omemo:")

# Room configuration applied by ``create_room``. Fields the server doesn't
# offer are skipped. ``whois=anyone`` (non-anonymous) + members-only is what
# XEP-0384 needs for OMEMO group chat: every participant must be able to see
# every other participant's real JID to fetch their OMEMO devices.
_PRIVATE_ROOM_CONFIG = {
    "muc#roomconfig_membersonly": True,
    "muc#roomconfig_whois": "anyone",
    "muc#roomconfig_publicroom": False,
    "muc#roomconfig_persistentroom": True,
    "muc#roomconfig_allowinvites": False,
    "muc#roomconfig_enablearchiving": True,
    "mam": True,
}


def _is_invite(msg: Any) -> bool:
    """True for XEP-0045 mediated or XEP-0249 direct invitation messages."""
    xml = msg.xml
    return (
        xml.find(f"{{{MUC_USER_NS}}}x/{{{MUC_USER_NS}}}invite") is not None
        or xml.find(f"{{{MUC_USER_NS}}}x/{{{MUC_USER_NS}}}decline") is not None
        or xml.find(f"{{{DIRECT_INVITE_NS}}}x") is not None
    )


def _read_displaymarking(msg: Any) -> str | None:
    """Extract the XEP-0258 display marking text from a message, if present."""
    el = msg.xml.find(f"{{{SEC_LABEL_NS}}}securitylabel/{{{SEC_LABEL_NS}}}displaymarking")
    if el is not None and el.text:
        return el.text.strip()
    return None


class XMPPClient:
    """A thin, async wrapper around ``slixmpp.ClientXMPP``.

    Lifecycle: ``await start()`` once, use the helper methods, ``await stop()``
    on shutdown. All helpers raise :class:`XMPPError` on failure so tool code can
    convert that into a clean MCP error.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self.xmpp = ClientXMPP(settings.xmpp_jid, settings.xmpp_password)
        # Constructed inside the FastMCP lifespan, so a loop is always running.
        self._ready: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._inbox: deque[dict[str, Any]] = deque(maxlen=settings.xmpp_inbox_size)
        self._joined_rooms: dict[str, str] = {}  # room bare JID -> nick in use
        # Pubsub notifications: bounded buffer that captures publish / retract /
        # purge / delete / config / subscription events on nodes we're subscribed
        # to. ``_seen_pubsub_msg_ids`` dedupes slixmpp's per-item event firing.
        self._pubsub_events: deque[dict[str, Any]] = deque(
            maxlen=settings.xmpp_inbox_size
        )
        self._seen_pubsub_msg_ids: deque[str] = deque(maxlen=200)
        # Inbound messages are decrypted/recorded by one worker task, in
        # arrival order: OMEMO ratchets are stateful and must not be advanced
        # by two concurrent handlers for the same session.
        self._rx_queue: asyncio.Queue[Any] = asyncio.Queue()
        self._rx_task: asyncio.Task[None] | None = None
        # Pending inbound contact (presence-subscription) requests, bare JID ->
        # request record. Only populated when XMPP_AUTO_AUTHORIZE=false.
        self._contact_requests: dict[str, dict[str, Any]] = {}
        self._outgoing_requests: set[str] = set()
        # Pending inbound room invitations, room bare JID -> invitation record,
        # plus declines of invitations *we* sent.
        self._room_invites: dict[str, dict[str, Any]] = {}
        self._invite_declines: deque[dict[str, Any]] = deque(maxlen=100)
        # (room, jid) memberships we granted purely to deliver an invitation.
        self._granted_by_invite: set[tuple[str, str]] = set()
        # Pulsed whenever something an agent may be waiting for arrives.
        self._activity = asyncio.Event()
        # Contact requests / room invitations / declines not yet returned by
        # wait_for_messages: they end a wait as promptly as a message does.
        self._new_events: deque[dict[str, Any]] = deque(maxlen=100)
        # Callbacks ``(kind, record)`` fired for every inbound event — used by
        # the Claude Code channel to push events into a live session.
        self._listeners: list[Any] = []

        # XEPs every tool surface depends on. xep_0258 (security labels) is
        # registered separately in start() because it is our own plugin.
        # xep_0004 (data forms) and xep_0060 (pubsub) power the pubsub tools.
        for xep in (
            "xep_0030",
            "xep_0045",
            "xep_0199",
            "xep_0203",
            "xep_0004",
            "xep_0060",
            "xep_0313",  # MAM — historical room queries via the Monitoring plugin
            "xep_0249",  # direct MUC invitations (inbound)
        ):
            self.xmpp.register_plugin(xep)

        if settings.xmpp_omemo_enabled:
            from . import omemo

            store = (
                Path(settings.xmpp_omemo_store).expanduser()
                if settings.xmpp_omemo_store
                else omemo.default_store_path(JID(settings.xmpp_jid).bare)
            )
            omemo.install(self.xmpp, store, settings.xmpp_omemo_trust)
            logger.info("OMEMO enabled (store=%s, trust=%s)", store, settings.xmpp_omemo_trust)

        if not settings.xmpp_auto_authorize:
            # None = "ask": slixmpp neither accepts nor rejects, it just raises
            # roster_subscription_request, which we queue for the agent.
            self.xmpp.roster.auto_authorize = None
            self.xmpp.roster.auto_subscribe = False

        if settings.xmpp_host:
            # When the caller pins an explicit host/port, slixmpp's default of
            # *also* attempting direct TLS on that same port produces a confusing
            # failure mode on the STARTTLS port (5222) — the TLS ClientHello is
            # parsed as XML by the server and the stream is reset before we
            # ever try STARTTLS. Pin to STARTTLS only.
            self.xmpp.enable_direct_tls = False

        if settings.xmpp_ca_file:
            # Pin a private CA (e.g. the lab CA) while keeping full verification.
            self.xmpp.ca_certs = Path(settings.xmpp_ca_file).expanduser()
            # The file may hold the server's own certificate (pinned on first
            # use by `xmpp_mcp setup`), which is not self-signed: accept it as
            # a trust anchor. Hostname and expiry checks stay on.
            self.xmpp.ssl_context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN

        if settings.xmpp_tls_insecure:
            logger.warning("XMPP_TLS_INSECURE is set — TLS certificate checks disabled")
            self.xmpp.ssl_context.check_hostname = False
            self.xmpp.ssl_context.verify_mode = ssl.CERT_NONE
            # Lab servers (e.g. ejabberd without auto-generated certs) may not
            # offer STARTTLS at all. slixmpp refuses to send SASL over a plain
            # stream by default — opt in for lab use only.
            try:
                mechs = self.xmpp["feature_mechanisms"]
                mechs.unencrypted_plain = True
                mechs.unencrypted_scram = True
            except KeyError:
                pass

        self.xmpp.add_event_handler("session_start", self._on_session_start)
        # `failed_auth` fires after **each** failed SASL mechanism — slixmpp may
        # then try the next one. Wait for `failed_all_auth`, which fires only
        # after the whole mechanism list is exhausted. (Without this distinction,
        # one server's SCRAM-PLUS quirk failing the first attempt would tear
        # down the session even though PLAIN was about to succeed.)
        self.xmpp.add_event_handler("failed_all_auth", self._on_failed_auth)
        self.xmpp.add_event_handler("connection_failed", self._on_connection_failed)
        # slixmpp does not reconnect after a dropped connection (server restart,
        # network blip): it only fires ``disconnected``. A long-running agent
        # (e.g. a channel-mode operator) must come back on its own.
        self.xmpp.add_event_handler("disconnected", self._on_disconnected)
        self._stopping = False
        self._reconnect_task: asyncio.Task[None] | None = None
        self.reconnects = 0
        # Connection state, for the health check, ``whoami`` and the heartbeat.
        self._session_up = False
        self._down_since: float | None = None
        self._last_ok: float | None = None
        self._last_disconnect_reason: str | None = None
        self._health_task: asyncio.Task[None] | None = None
        # slixmpp's retry back-off doubles up to 300s; cap it so we are back
        # within ~10s of the server returning.
        original_reschedule = self.xmpp.reschedule_connection_attempt

        def capped_reschedule() -> Any:
            self.xmpp._connect_loop_wait = min(
                self.xmpp._connect_loop_wait, RECONNECT_MAX_WAIT_SEED
            )
            return original_reschedule()

        self.xmpp.reschedule_connection_attempt = capped_reschedule
        # ``message`` fires for *every* incoming message stanza — including
        # groupchat. ``groupchat_message`` is an additional, narrower event
        # raised by xep_0045 for the same stanza, so subscribing to both
        # doubles every MUC line in the inbox. Subscribe once.
        self.xmpp.add_event_handler("message", self._on_message)
        self.xmpp.add_event_handler(
            "roster_subscription_request", self._on_subscription_request
        )
        self.xmpp.add_event_handler("groupchat_invite", self._on_muc_invite)
        self.xmpp.add_event_handler("groupchat_direct_invite", self._on_direct_invite)
        # The ``message`` event only fires for stanzas with a <body>. Two kinds
        # of body-less messages matter to us and get raw stanza handlers:
        #  * MUC invitation declines. (xep_0045's own ``groupchat_decline``
        #    never fires for clients: it checks ``msg['from'] in
        #    self.rooms.keys()`` but ``rooms`` is keyed by ``pfrom``.)
        #  * OMEMO key-transport / heartbeat messages, which complete the
        #    session handshake.
        self.xmpp.register_handler(
            Callback(
                "xmpp-mcp MUC decline",
                StanzaPath("message/muc/decline"),
                self._on_muc_decline,
            )
        )
        self.xmpp.register_handler(
            Callback(
                "xmpp-mcp bodyless OMEMO",
                MatchXPath(f"{{jabber:client}}message/{{{OMEMO_OLD_NS}}}encrypted"),
                self._on_bodyless_omemo,
            )
        )
        # Pubsub notification events. slixmpp fires `pubsub_publish` /
        # `pubsub_retract` once *per item*; the handler dedupes by msg id and
        # walks every item in one pass.
        for ev in ("pubsub_publish", "pubsub_retract"):
            self.xmpp.add_event_handler(ev, self._on_pubsub_items)
        self.xmpp.add_event_handler("pubsub_purge", self._on_pubsub_purge)
        self.xmpp.add_event_handler("pubsub_delete", self._on_pubsub_delete)
        self.xmpp.add_event_handler("pubsub_config", self._on_pubsub_config)
        self.xmpp.add_event_handler(
            "pubsub_subscription", self._on_pubsub_subscription
        )

    # --- lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        """Connect and block until the XMPP session is established."""
        s = self._settings
        if self._rx_task is None:
            self._rx_task = asyncio.create_task(self._rx_worker(), name="xmpp-rx")
        self._connect()
        try:
            await asyncio.wait_for(self._ready, timeout=s.xmpp_connect_timeout)
        except asyncio.TimeoutError as exc:
            raise XMPPError(
                f"Timed out after {s.xmpp_connect_timeout}s establishing the XMPP session"
            ) from exc
        logger.info("XMPP session established as %s", self.xmpp.boundjid.full)
        if self.omemo_enabled:
            # Make sure our identity, bundle and device list are generated and
            # published before any tool can try to encrypt or decrypt.
            try:
                await asyncio.wait_for(
                    self.xmpp.plugin["xep_0384"].get_session_manager(),
                    timeout=s.xmpp_connect_timeout,
                )
            except Exception as exc:  # noqa: BLE001
                raise XMPPError(f"OMEMO initialisation failed: {exc!r}") from exc
            own = await self.omemo_status()
            logger.info(
                "OMEMO ready: device %s, fingerprint %s",
                own["device_id"], own["fingerprint"],
            )
        if self._health_task is None:
            self._health_task = asyncio.create_task(self._health_loop(), name="xmpp-health")

    def _connect(self) -> None:
        s = self._settings
        if s.xmpp_host:
            self.xmpp.connect(host=s.xmpp_host, port=s.xmpp_port)
        else:
            self.xmpp.connect()

    def _on_disconnected(self, reason: Any) -> None:
        self._session_up = False
        if self._down_since is None:
            self._down_since = time.time()
        if reason:  # an abort() we caused has no reason; keep the one we set
            self._last_disconnect_reason = str(reason)
        if self._stopping or not self._ready.done():
            return  # our own shutdown, or start() is still handling the first connect
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        logger.warning("XMPP connection lost (%s); reconnecting", reason)
        self._reconnect_task = asyncio.create_task(self._reconnect(), name="xmpp-reconnect")

    async def _reconnect(self) -> None:
        await asyncio.sleep(1.0)
        if not self._stopping:
            # One connect() is enough: slixmpp keeps retrying (with our capped
            # back-off) until the TCP + TLS connection succeeds.
            self._connect()

    def _connect_in_flight(self) -> bool:
        attempt = getattr(self.xmpp, "_current_connection_attempt", None)
        if attempt is not None and not attempt.done():
            return True
        return self._reconnect_task is not None and not self._reconnect_task.done()

    async def _health_loop(self) -> None:
        """Keep the connection alive for the life of the process.

        * Session up: ping the server. No answer within HEALTH_PING_TIMEOUT →
          abort the socket; ``_on_disconnected`` then reconnects.
        * Session down for HEALTH_STUCK_AFTER with no connection attempt in
          flight → start one (belt and braces; should not normally happen).
        """
        while not self._stopping:
            await asyncio.sleep(HEALTH_INTERVAL)
            try:
                await self._health_check()
            except asyncio.CancelledError:
                raise
            except Exception:  # the loop must survive anything
                logger.warning("Health check failed", exc_info=True)

    async def _health_check(self) -> None:
        if self._stopping:
            return
        if self._session_up:
            try:
                await self.xmpp.plugin["xep_0199"].ping(
                    self.xmpp.boundjid.domain, timeout=HEALTH_PING_TIMEOUT
                )
            except IqTimeout:
                logger.warning("Server did not answer a ping; dropping the connection")
                self.force_reconnect("ping timeout")
                return
            except IqError:
                pass  # an error reply still proves the stream is alive
            self._last_ok = time.time()
            return
        down_for = time.time() - (self._down_since or time.time())
        if down_for >= HEALTH_STUCK_AFTER and not self._connect_in_flight():
            logger.warning("Disconnected for %.0fs with no attempt in flight; connecting", down_for)
            self._connect()

    def force_reconnect(self, reason: str = "requested") -> None:
        """Drop the current connection (if any) and connect again."""
        self._last_disconnect_reason = reason
        if self.xmpp.transport is not None:
            self.xmpp.abort()  # → connection_lost → _on_disconnected → reconnect
        elif not self._connect_in_flight():
            self._connect()

    async def reconnect_now(self, timeout: float = 30.0) -> dict[str, Any]:
        """Force a reconnect and wait (up to ``timeout``) for the new session."""
        before = self.reconnects
        self.force_reconnect("requested by agent")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            if self._session_up and self.reconnects > before:
                break
        return self.connection_state()

    def connection_state(self) -> dict[str, Any]:
        """JSON-safe summary of the XMPP connection, for agents and the heartbeat."""
        now = time.time()

        def iso(t: float | None) -> str | None:
            return datetime.fromtimestamp(t, timezone.utc).isoformat() if t else None

        return {
            "connected": self._session_up,
            "down_since": iso(self._down_since),
            "down_seconds": round(now - self._down_since) if self._down_since else 0,
            "last_ok": iso(self._last_ok),
            "reconnects": self.reconnects,
            "last_disconnect_reason": self._last_disconnect_reason,
        }

    async def _rejoin_rooms(self) -> None:
        for room, nick in list(self._joined_rooms.items()):
            try:
                await self._join_wait_presence(room, nick)
                logger.info("Rejoined %s as %s", room, nick)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not rejoin %s after reconnect: %r", room, exc)

    async def stop(self) -> None:
        """Leave joined rooms and disconnect cleanly."""
        self._stopping = True
        for task in (self._reconnect_task, self._health_task):
            if task is not None:
                task.cancel()
        self._reconnect_task = None
        self._health_task = None
        for room, nick in list(self._joined_rooms.items()):
            try:
                self.xmpp.plugin["xep_0045"].leave_muc(room, nick)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                logger.debug("Failed to leave room %s during shutdown", room, exc_info=True)
        self._joined_rooms.clear()
        if self._rx_task is not None:
            self._rx_task.cancel()
            self._rx_task = None
        try:
            await self.xmpp.disconnect()
        except Exception:  # noqa: BLE001
            logger.debug("Error during XMPP disconnect", exc_info=True)
        logger.info("XMPP connection closed")

    # --- event handlers -------------------------------------------------------

    async def _on_session_start(self, _event: Any) -> None:
        try:
            self.xmpp.send_presence()
            await self.xmpp.get_roster()
        except (IqError, IqTimeout) as exc:
            if not self._ready.done():
                self._ready.set_exception(XMPPError(f"Roster fetch failed on login: {exc}"))
            return
        self._session_up = True
        self._down_since = None
        self._last_ok = time.time()
        if not self._ready.done():
            self._ready.set_result(True)
        else:
            # A reconnect: presence and roster are back; rejoin our rooms
            # (presence-only, no history replay).
            self.reconnects += 1
            logger.info("XMPP session re-established as %s", self.xmpp.boundjid.full)
            asyncio.create_task(self._rejoin_rooms(), name="xmpp-rejoin")

    def _on_failed_auth(self, _event: Any) -> None:
        if not self._ready.done():
            self._ready.set_exception(
                XMPPError("Authentication failed — check XMPP_JID and XMPP_PASSWORD")
            )

    def _on_connection_failed(self, reason: Any) -> None:
        if not self._ready.done():
            self._ready.set_exception(XMPPError(f"Connection failed: {reason}"))

    def _on_message(self, msg: Any) -> None:
        """Queue inbound chat/groupchat messages for the in-order worker."""
        if msg["type"] not in ("chat", "normal", "groupchat"):
            return
        if _is_invite(msg):
            return  # surfaced through list_room_invitations instead
        if msg["body"] or self._is_omemo(msg):
            # OMEMO key-transport / heartbeat messages have no body but must
            # still be decrypted to complete the ratchet handshake.
            self._rx_queue.put_nowait(msg)

    def _on_bodyless_omemo(self, msg: Any) -> None:
        # Messages *with* a body arrive through the ``message`` event already.
        if not msg["body"] and self.omemo_enabled:
            self._on_message(msg)

    def _is_omemo(self, msg: Any) -> bool:
        return self.omemo_enabled and bool(self.xmpp.plugin["xep_0384"].is_encrypted(msg))

    async def _rx_worker(self) -> None:
        while True:
            msg = await self._rx_queue.get()
            try:
                await self._process_inbound(msg)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad stanza must not kill the worker
                logger.exception("Failed to process inbound message %s", msg["id"])

    async def _process_inbound(self, msg: Any) -> None:
        from .omemo import device_to_dict

        is_muc = msg["type"] == "groupchat"
        record: dict[str, Any] = {
            "from": msg["from"].full,
            "to": msg["to"].full,
            "type": msg["type"],
            "body": msg["body"],
            "encrypted": False,
            "security_label": _read_displaymarking(msg),
            "timestamp": _now_iso(),
            # For groupchat the JID splits into room (.bare) and the
            # speaker's MUC nick (.resource). For 1:1 these stay None
            # so tools/search treat them uniformly.
            "room": msg["from"].bare if is_muc else None,
            "nick": msg["from"].resource if is_muc else None,
        }
        delay = msg.get_plugin("delay", check=True)
        if delay is not None and delay["stamp"]:
            record["timestamp"] = delay["stamp"].isoformat()
            record["delayed"] = True

        if self._is_omemo(msg):
            record["encrypted"] = True
            xep = self.xmpp.plugin["xep_0384"]
            try:
                decrypted, device = await xep.decrypt_message(msg)
            except Exception as exc:  # noqa: BLE001
                if not msg["body"]:
                    # Body-less OMEMO stanza (heartbeat / key transport) we
                    # couldn't use — nothing a human would call a message.
                    logger.debug("Dropping undecryptable OMEMO control message: %r", exc)
                    return
                logger.warning("OMEMO decryption failed for %s: %r", msg["from"], exc)
                record["body"] = ""
                record["decrypt_error"] = f"{type(exc).__name__}: {exc}"
            else:
                body = decrypted["body"]
                if not body:
                    return  # OMEMO heartbeat / key transport
                record["body"] = body
                record["omemo"] = device_to_dict(device)
                record["omemo"].pop("own", None)
                # An encrypted body never carries a server-visible label, but a
                # label element *outside* the envelope is still metadata.
                record["security_label"] = _read_displaymarking(msg)
        elif not msg["body"]:
            return

        from . import identity

        who, agent, text = identity.parse(record["body"])
        record["body"] = text
        record["sender_identity"] = who
        record["sender_agent"] = agent
        self._inbox.append(record)
        self._notify_activity("message", record)

    def add_listener(self, callback: Any) -> None:
        """Register ``callback(kind, record)`` for inbound events.

        ``kind`` is one of ``message``, ``contact_request``, ``room_invitation``,
        ``invitation_declined``. Callbacks run synchronously on the event loop
        and must not block; exceptions are logged and swallowed.
        """
        self._listeners.append(callback)

    def _notify_activity(self, kind: str, record: dict[str, Any]) -> None:
        """Wake every ``wait_for_activity`` caller and inform listeners."""
        if kind != "message":
            self._new_events.append({"kind": kind, **record})
        self._activity.set()
        self._activity = asyncio.Event()
        for cb in self._listeners:
            try:
                cb(kind, dict(record))
            except Exception:  # noqa: BLE001
                logger.exception("Inbound-event listener failed")

    async def wait_for_activity(self, timeout: float) -> bool:
        """Block until a message / invitation / contact request arrives."""
        try:
            await asyncio.wait_for(self._activity.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def take_events(self) -> list[dict[str, Any]]:
        """Contact requests, room invitations and invitation declines that
        arrived since the last call (each record carries its ``kind``)."""
        events = list(self._new_events)
        self._new_events.clear()
        return events

    async def wait_for_messages(
        self,
        timeout: float,
        from_jid: str | None = None,
        room: str | None = None,
        limit: int = 20,
        wake_on_events: bool = False,
    ) -> list[dict[str, Any]]:
        """Drain matching messages, waiting up to ``timeout`` s for the first one.
        With ``wake_on_events`` it also returns (possibly empty) as soon as a
        contact request / room invitation / decline is waiting in
        :meth:`take_events`."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            got = self.drain_inbox(from_jid=from_jid, room=room, limit=limit)
            if got or (wake_on_events and self._new_events):
                return got
            remaining = deadline - loop.time()
            if remaining <= 0:
                return []
            await self.wait_for_activity(remaining)

    # --- messaging ------------------------------------------------------------

    @property
    def omemo_enabled(self) -> bool:
        return self._settings.xmpp_omemo_enabled

    def resolve_encrypt(self, encrypt: bool | None) -> bool:
        """Apply the OMEMO policy to a per-call ``encrypt`` flag.

        ``None`` means "use the default": encrypt whenever OMEMO is enabled.
        """
        s = self._settings
        if encrypt is None:
            return s.xmpp_omemo_enabled
        if encrypt and not s.xmpp_omemo_enabled:
            raise XMPPError("encrypt=true requested but OMEMO is disabled (set XMPP_OMEMO_ENABLED=true)")
        if not encrypt and s.xmpp_omemo_require:
            raise XMPPError("Plaintext sending is disabled by XMPP_OMEMO_REQUIRE=true")
        return encrypt

    async def _omemo_encrypt(self, msg: Any, recipients: set[str]) -> tuple[Any, list[str]]:
        """Encrypt ``msg`` for every OMEMO device of ``recipients`` (bare JIDs).

        Returns the encrypted stanza and a list of non-fatal warnings (e.g. one
        of several devices of a recipient had a broken bundle). Fails — rather
        than silently falling back to plaintext — if any recipient has no
        usable device.
        """
        from omemo.session_manager import NoEligibleDevices, TrustDecisionFailed

        xep = self.xmpp.plugin["xep_0384"]
        # Device lists of mutual contacts stay fresh via PEP +notify. For
        # everyone else slixmpp-omemo relies on an explicit pubsub
        # subscription, whose notifications ejabberd stamps with the pubsub
        # component as sender (the owner is lost, so they're ignored). Re-fetch
        # those lists so a peer's new/removed devices are always honoured.
        roster = self.xmpp.client_roster
        sm = await xep.get_session_manager()
        stale: set[JID] = set()
        for j in recipients:
            mutual = roster.has_jid(j) and roster[j]["subscription"] == "both"
            # Even for mutual contacts the PEP push can lag right after the
            # subscription was approved — fetch if we know no device yet.
            if not mutual or not await sm.get_device_information(j):
                stale.add(JID(j))
        if stale:
            try:
                await xep.refresh_device_lists(stale, force_download=True)
            except Exception as exc:  # noqa: BLE001
                logger.debug("OMEMO device list refresh failed: %r", exc)
        try:
            encrypted, errors = await xep.encrypt_message(msg, {JID(j) for j in recipients})
        except NoEligibleDevices as exc:
            who = ", ".join(sorted(exc.bare_jids))
            raise XMPPError(
                f"No usable OMEMO device for {who}: they have not published OMEMO "
                "keys, or every device is distrusted. Message NOT sent."
            ) from exc
        except TrustDecisionFailed as exc:
            raise XMPPError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise XMPPError(f"OMEMO encryption failed: {type(exc).__name__}: {exc}") from exc
        if encrypted is None:
            raise XMPPError("OMEMO encryption produced no message (empty body?)")
        # XEP-0380 hint so non-OMEMO clients can explain the fallback body.
        eme = ET.Element(f"{{{EME_NS}}}encryption", namespace=OMEMO_OLD_NS, name="OMEMO")
        encrypted.append(eme)
        warnings = [
            f"{e.bare_jid} device {e.device_id}: {type(e.exception).__name__}"
            for e in errors
        ]
        for w in warnings:
            logger.warning("OMEMO encryption warning: %s", w)
        return encrypted, warnings

    def _stamp(self, body: str, on_behalf_of: str | None) -> str:
        """Prefix the XMPP_IDENTITY header (see identity.py); travels encrypted."""
        from . import identity

        return identity.stamp(
            body,
            self._settings.xmpp_identity,
            on_behalf_of,
            fallback=self.xmpp.boundjid.bare,
        )

    async def send_chat(
        self,
        to: str,
        body: str,
        label: Any = None,
        encrypt: bool = False,
        on_behalf_of: str | None = None,
    ) -> dict[str, Any]:
        """Send a 1:1 chat message, optionally OMEMO-encrypted.

        ``label`` is an optional raw XEP-0258 element. It is attached *outside*
        the OMEMO envelope so a label-enforcing server (M-Link) can still apply
        its policy — the label is metadata, the body stays end-to-end.
        """
        msg = self.xmpp.make_message(mto=to, mbody=self._stamp(body, on_behalf_of), mtype="chat")
        warnings: list[str] = []
        if encrypt:
            msg, warnings = await self._omemo_encrypt(msg, {JID(to).bare})
        if label is not None:
            msg.appendxml(label)
        msg.send()
        return {"id": msg["id"], "encrypted": encrypt, "warnings": warnings}

    async def send_groupchat(
        self,
        room: str,
        body: str,
        label: Any = None,
        encrypt: bool = False,
        on_behalf_of: str | None = None,
    ) -> dict[str, Any]:
        """Send a message to a MUC room, optionally OMEMO-encrypted for all members."""
        if room not in self._joined_rooms:
            raise XMPPError(f"Not joined to room {room} — call join_room first")
        msg = self.xmpp.make_message(mto=room, mbody=self._stamp(body, on_behalf_of), mtype="groupchat")
        warnings: list[str] = []
        recipients: list[str] = []
        if encrypt:
            recipients = sorted(await self.room_member_jids(room))
            if not recipients:
                raise XMPPError(
                    f"No other members in {room} to encrypt for — invite someone first"
                )
            msg, warnings = await self._omemo_encrypt(msg, set(recipients))
        if label is not None:
            msg.appendxml(label)
        msg.send()
        return {
            "id": msg["id"],
            "encrypted": encrypt,
            "recipients": recipients,
            "warnings": warnings,
        }

    def search_inbox(
        self,
        query: str | None = None,
        room: str | None = None,
        participant: str | None = None,
        since: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Non-destructively scan the inbound buffer.

        ``query`` is a case-insensitive substring of the body. ``room`` matches
        the room bare JID for MUC messages. ``participant`` is flexible: a value
        containing ``@`` matches the sender's bare JID (1:1 chats); a bare nick
        matches the MUC ``resource`` of any joined-room message. ``since`` is
        an ISO timestamp lower bound.
        """
        needle = query.lower() if query else None
        results: list[dict[str, Any]] = []
        # Newest-first — more useful when the buffer is large.
        for item in reversed(self._inbox):
            if needle and needle not in item["body"].lower():
                continue
            if room and item.get("room") != room:
                continue
            if participant:
                if "@" in participant:
                    bare = item["from"].split("/", 1)[0]
                    if bare != participant:
                        continue
                else:
                    # Match the MUC nick (resource). Skips 1:1 chats whose
                    # resource is a generated client tag rather than a name.
                    if item.get("nick") != participant:
                        continue
            if since and item["timestamp"] < since:
                continue
            results.append(dict(item))  # shallow copy: don't share mutable state
            if len(results) >= limit:
                break
        return results

    def drain_inbox(
        self,
        from_jid: str | None = None,
        limit: int = 20,
        room: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return and remove buffered inbound messages (oldest first).

        ``from_jid`` keeps only messages whose sender's bare JID matches (for
        a room that's the room JID — use ``room`` for clarity); others stay in
        the buffer.
        """
        if from_jid is None and room is None:
            picked = list(self._inbox)[:limit]
            for item in picked:
                self._inbox.remove(item)
            return picked

        matched: list[dict[str, Any]] = []
        for item in list(self._inbox):
            sender = item["from"].split("/")[0]
            if from_jid is not None and sender != from_jid:
                continue
            if room is not None and item.get("room") != room:
                continue
            matched.append(item)
            self._inbox.remove(item)
            if len(matched) >= limit:
                break
        return matched

    # --- presence & roster ----------------------------------------------------

    def set_presence(self, show: str | None = None, status: str | None = None) -> None:
        """Update the bot's presence. ``show`` is one of chat/away/dnd/xa or None."""
        self.xmpp.send_presence(pshow=show, pstatus=status)

    def get_roster(self) -> list[dict[str, Any]]:
        """Return the current roster as a list of contact dicts."""
        roster = self.xmpp.client_roster
        contacts: list[dict[str, Any]] = []
        for jid in roster:
            item = roster[jid]
            contacts.append(
                {
                    "jid": jid,
                    "name": item["name"] or "",
                    "subscription": item["subscription"],
                    "pending_out": bool(item["pending_out"]),
                    "pending_in": bool(item["pending_in"]),
                    "groups": list(item["groups"] or []),
                }
            )
        return contacts

    # --- contact requests (presence subscriptions) ----------------------------

    def _on_subscription_request(self, pres: Any) -> None:
        if self._settings.xmpp_auto_authorize:
            return  # slixmpp already accepted it
        bare = pres["from"].bare
        item = self.xmpp.client_roster[bare]
        if bare in self._outgoing_requests or item["to"] or item["pending_out"]:
            # We asked to see *their* presence first — the reciprocal request
            # is expected; approve it like mainstream clients do.
            item.authorize()
            logger.info("Auto-approved reciprocal contact request from %s", bare)
            return
        self._contact_requests[bare] = {
            "jid": bare,
            "status": pres["status"] or None,
            "timestamp": _now_iso(),
        }
        logger.info("Contact request from %s queued for review", bare)
        self._notify_activity("contact_request", self._contact_requests[bare])

    def list_contact_requests(self) -> list[dict[str, Any]]:
        """Pending inbound presence-subscription requests (oldest first)."""
        return [dict(r) for r in self._contact_requests.values()]

    def accept_contact_request(self, jid: str, subscribe_back: bool = True) -> dict[str, Any]:
        """Approve ``jid``'s subscription request (and optionally request theirs)."""
        bare = JID(jid).bare
        item = self.xmpp.client_roster[bare]
        item.authorize()  # sends <presence type='subscribed'/>
        subscribed_back = False
        if subscribe_back and not item["to"]:
            item.subscribe()
            subscribed_back = True
        was_pending = self._contact_requests.pop(bare, None) is not None
        return {"jid": bare, "accepted": True, "was_pending": was_pending,
                "subscribed_back": subscribed_back}

    def decline_contact_request(self, jid: str) -> dict[str, Any]:
        """Refuse ``jid``'s subscription request."""
        bare = JID(jid).bare
        self.xmpp.client_roster[bare].unauthorize()  # <presence type='unsubscribed'/>
        was_pending = self._contact_requests.pop(bare, None) is not None
        return {"jid": bare, "declined": True, "was_pending": was_pending}

    async def add_contact(
        self, jid: str, name: str | None = None, message: str | None = None
    ) -> str | None:
        """Add a roster entry and send a subscription request.

        ``message`` (default: ``XMPP_IDENTITY``) rides along as the request's
        ``<status>`` so the other side knows who is asking and why. Returns the
        note actually sent.
        """
        bare = JID(jid).bare
        note = message if message is not None else self._settings.xmpp_identity
        try:
            await self.xmpp.client_roster.update(bare, name=name)
        except (IqError, IqTimeout) as exc:
            raise XMPPError(f"Failed to add contact {jid}: {exc}") from exc
        self._outgoing_requests.add(bare)
        item = self.xmpp.client_roster[bare]
        # Same as item.subscribe(), plus the introduction note.
        pres = self.xmpp.Presence()
        pres["to"] = bare
        pres["type"] = "subscribe"
        if note:
            pres["status"] = note
        item["pending_out"] = True
        item.save()
        pres.send()
        if bare in self._contact_requests:
            # They already asked us: adding them back is consent.
            self.accept_contact_request(bare, subscribe_back=False)
        return note or None

    async def remove_contact(self, jid: str) -> None:
        """Remove a roster entry and unsubscribe."""
        try:
            await self.xmpp.client_roster.remove(jid)
        except (IqError, IqTimeout) as exc:
            raise XMPPError(f"Failed to remove contact {jid}: {exc}") from exc

    # --- MUC ------------------------------------------------------------------

    async def join_room(self, room: str, nick: str | None = None) -> dict[str, Any]:
        """Join a MUC room. Returns the room JID, nick used, and current occupants.

        ``maxstanzas=0`` opts out of MUC history-on-join — old room chatter
        should not back-fill the bot's inbox and skew ``search_messages``.
        Tools that want history can query a MAM archive explicitly.
        """
        nick = nick or self._settings.xmpp_nick
        muc = self.xmpp.plugin["xep_0045"]
        try:
            await muc.join_muc_wait(
                room,
                nick,
                maxstanzas=0,
                timeout=self._settings.xmpp_connect_timeout,
            )
        except (IqError, IqTimeout, asyncio.TimeoutError) as exc:
            raise XMPPError(f"Failed to join room {room}: {exc}") from exc
        self._joined_rooms[room] = nick
        return {"room": room, "nick": nick, "occupants": self.room_occupants(room)}

    def leave_room(self, room: str) -> None:
        """Leave a previously joined MUC room."""
        nick = self._joined_rooms.pop(room, None)
        if nick is None:
            raise XMPPError(f"Not joined to room {room}")
        self.xmpp.plugin["xep_0045"].leave_muc(room, nick)

    def room_occupants(self, room: str) -> list[dict[str, Any]]:
        """Return occupants of a joined room with role/affiliation where known."""
        if room not in self._joined_rooms:
            raise XMPPError(f"Not joined to room {room} — call join_room first")
        muc = self.xmpp.plugin["xep_0045"]
        occupants: list[dict[str, Any]] = []
        for nick in muc.get_roster(room):
            occupants.append(
                {
                    "nick": nick,
                    "role": muc.get_jid_property(room, nick, "role"),
                    "affiliation": muc.get_jid_property(room, nick, "affiliation"),
                    "jid": str(muc.get_jid_property(room, nick, "jid") or ""),
                }
            )
        return occupants

    @property
    def joined_rooms(self) -> list[str]:
        return list(self._joined_rooms)

    async def room_member_jids(self, room: str) -> set[str]:
        """Real bare JIDs of everyone in/affiliated with ``room``, minus us.

        Union of current occupants (needs a non-anonymous room) and the
        owner/admin/member affiliation lists (members who are offline right now
        still need to be able to decrypt the archive / their offline copy).
        """
        if room not in self._joined_rooms:
            raise XMPPError(f"Not joined to room {room} — call join_room first")
        muc = self.xmpp.plugin["xep_0045"]
        me = self.xmpp.boundjid.bare
        jids: set[str] = set()
        for nick in muc.get_roster(room):
            real = muc.get_jid_property(room, nick, "jid")
            if not real:
                raise XMPPError(
                    f"{room} hides occupants' real JIDs (semi-anonymous room) — OMEMO "
                    "group chat needs a non-anonymous room (create_room sets this up)"
                )
            jids.add(JID(real).bare)
        for affiliation in ("owner", "admin", "member"):
            try:
                for j in await muc.get_affiliation_list(room, affiliation):
                    jids.add(JID(j).bare)
            except (IqError, IqTimeout):
                # Non-admins may not read affiliation lists; occupants suffice.
                logger.debug("Cannot read %s list of %s", affiliation, room)
        jids.discard(me)
        return jids

    async def list_room_members(self, room: str) -> dict[str, list[str]]:
        """Return the owner/admin/member affiliation lists of ``room``."""
        muc = self.xmpp.plugin["xep_0045"]
        out: dict[str, list[str]] = {}
        for affiliation in ("owner", "admin", "member"):
            try:
                out[affiliation] = sorted(
                    JID(j).bare for j in await muc.get_affiliation_list(room, affiliation)
                )
            except (IqError, IqTimeout) as exc:
                raise XMPPError(f"Cannot read {affiliation} list of {room}: {exc}") from exc
        return out

    async def _join_wait_presence(self, room: str, nick: str) -> Any:
        """Join and wait only for our self-presence (not the subject).

        A freshly created room is *locked* until its owner submits the config
        form, and some servers send no subject until then — so the stock
        ``join_muc_wait`` (which also waits for the subject) can hang.
        """
        muc = self.xmpp.plugin["xep_0045"]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()

        def done(pres: Any) -> None:
            if not fut.done():
                fut.set_result(pres)

        stanza = muc.make_join_stanza(room=JID(room), nick=nick, maxstanzas=0)
        muc.rooms[None][JID(room)] = {}
        muc.our_nicks[None][JID(room)] = nick
        with self.xmpp.event_handler(f"muc::{room}::self-presence", done), \
                self.xmpp.event_handler(f"muc::{room}::presence-error", done):
            stanza.send()
            pres = await asyncio.wait_for(fut, timeout=self._settings.xmpp_connect_timeout)
        if pres["type"] == "error":
            raise XMPPError(f"Failed to join {room}: {pres['error']['condition']}")
        return pres

    async def create_room(
        self,
        room: str,
        nick: str | None = None,
        name: str | None = None,
        description: str | None = None,
        invitees: list[str] | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Create a private (members-only, non-anonymous, persistent) room.

        That shape is what OMEMO group chat requires. The creator becomes
        owner; every ``invitees`` JID is made a member and sent an invitation.
        """
        nick = nick or self._settings.xmpp_nick
        if room in self._joined_rooms:
            raise XMPPError(f"Already joined to {room}")
        muc = self.xmpp.plugin["xep_0045"]
        pres = await self._join_wait_presence(room, nick)
        codes = {int(c) for c in pres["muc"]["status_codes"]} if pres["muc"] else set()
        created = 201 in codes
        affiliation = pres["muc"]["affiliation"]
        self._joined_rooms[room] = nick
        if not created and affiliation != "owner":
            raise XMPPError(
                f"{room} already exists and we are not its owner (affiliation={affiliation})"
            )

        wanted: dict[str, Any] = dict(_PRIVATE_ROOM_CONFIG)
        if name:
            wanted["muc#roomconfig_roomname"] = name
        if description:
            wanted["muc#roomconfig_roomdesc"] = description
        try:
            form = await muc.get_room_config(room)
            fields = form.get_fields()
            submit = self.xmpp.plugin["xep_0004"].make_form(ftype="submit")
            submit.add_field(
                var="FORM_TYPE", ftype="hidden",
                value="http://jabber.org/protocol/muc#roomconfig",
            )
            applied: dict[str, Any] = {}
            for var, value in wanted.items():
                if var in fields:
                    submit.add_field(var=var, ftype=fields[var]["type"], value=value)
                    applied[var] = value
            await muc.set_room_config(room, submit)
        except (IqError, IqTimeout, ValueError) as exc:
            raise XMPPError(f"Failed to configure {room}: {exc}") from exc

        invited = []
        for jid in invitees or []:
            invited.append(await self.invite_to_room(room, jid, reason=reason))
        return {
            "room": room,
            "nick": nick,
            "created": created,
            "config": applied,
            "invited": invited,
        }

    async def invite_to_room(self, room: str, jid: str, reason: str | None = None) -> dict[str, Any]:
        """Grant ``jid`` membership (if we can) and send a mediated invitation."""
        if room not in self._joined_rooms:
            raise XMPPError(f"Not joined to room {room} — call join_room first")
        muc = self.xmpp.plugin["xep_0045"]
        bare = JID(jid).bare
        member = False
        try:
            await muc.set_affiliation(room, "member", jid=bare)
            member = True
            self._granted_by_invite.add((room, bare))
        except (IqError, IqTimeout) as exc:
            # Not an owner/admin: rely on the room letting occupants invite.
            logger.info("Could not make %s a member of %s: %s", bare, room, exc)
        if not reason and self._settings.xmpp_identity:
            reason = f"Invitation from {self._settings.xmpp_identity}"
        muc.invite(room, bare, reason or "")
        return {"room": room, "jid": bare, "member": member, "invited": True, "reason": reason or None}

    async def destroy_room(self, room: str, reason: str | None = None) -> None:
        """Destroy a room we own."""
        try:
            await self.xmpp.plugin["xep_0045"].destroy(room, reason or "")
        except (IqError, IqTimeout) as exc:
            raise XMPPError(f"Failed to destroy {room}: {exc}") from exc
        self._joined_rooms.pop(room, None)

    # --- room invitations -----------------------------------------------------

    def _on_muc_invite(self, msg: Any) -> None:
        invite = msg["muc"]["invite"]
        room = msg["from"].bare
        self._room_invites[room] = {
            "room": room,
            "from": JID(invite["from"]).bare if invite["from"] else None,
            "reason": invite["reason"] or None,
            "password": invite["password"] or None,
            "kind": "mediated",
            "timestamp": _now_iso(),
        }
        logger.info("Invitation to %s from %s", room, invite["from"])
        self._notify_activity("room_invitation", self._room_invites[room])

    def _on_direct_invite(self, msg: Any) -> None:
        if msg.xml.find(f"{{{MUC_USER_NS}}}x/{{{MUC_USER_NS}}}invite") is not None:
            # ejabberd decorates *mediated* invites with a legacy
            # jabber:x:conference element too; _on_muc_invite owns those.
            return
        inv = msg["groupchat_invite"]
        room = JID(inv["jid"]).bare
        self._room_invites[room] = {
            "room": room,
            "from": msg["from"].bare,
            "reason": inv["reason"] or None,
            "password": inv["password"] or None,
            "kind": "direct",
            "timestamp": _now_iso(),
        }
        self._notify_activity("room_invitation", self._room_invites[room])

    def _on_muc_decline(self, msg: Any) -> None:
        decline = msg["muc"]["decline"]
        room = msg["from"].bare
        who = JID(decline["from"]).bare if decline["from"] else None
        record = {
            "room": room,
            "from": who,
            "reason": decline["reason"] or None,
            "timestamp": _now_iso(),
            "membership_revoked": False,
        }
        self._invite_declines.append(record)
        self._notify_activity("invitation_declined", record)
        if who and (room, who) in self._granted_by_invite:
            # The membership only existed to let them accept; revoke it so
            # group messages are no longer encrypted for someone who said no.
            self._granted_by_invite.discard((room, who))
            asyncio.ensure_future(self._revoke_membership(room, who, record))

    async def _revoke_membership(self, room: str, jid: str, record: dict[str, Any]) -> None:
        try:
            await self.xmpp.plugin["xep_0045"].set_affiliation(room, "none", jid=jid)
            record["membership_revoked"] = True
        except (IqError, IqTimeout) as exc:
            logger.info("Could not revoke membership of %s in %s: %s", jid, room, exc)

    def list_room_invitations(self) -> dict[str, Any]:
        return {
            "invitations": [dict(i) for i in self._room_invites.values()],
            "declined_by_invitees": [dict(d) for d in self._invite_declines],
        }

    async def accept_room_invitation(self, room: str, nick: str | None = None) -> dict[str, Any]:
        room = JID(room).bare
        self._room_invites.pop(room, None)
        return await self.join_room(room, nick=nick)

    def decline_room_invitation(self, room: str, reason: str | None = None) -> dict[str, Any]:
        room = JID(room).bare
        invite = self._room_invites.pop(room, None)
        if invite is None:
            raise XMPPError(f"No pending invitation to {room}")
        if invite["kind"] == "mediated" and invite["from"]:
            self.xmpp.plugin["xep_0045"].decline(room, invite["from"], reason or "")
        return {"room": room, "declined": True, "notified": invite["kind"] == "mediated"}

    # --- OMEMO introspection & trust -----------------------------------------

    def _omemo(self) -> Any:
        if not self.omemo_enabled:
            raise XMPPError("OMEMO is disabled (set XMPP_OMEMO_ENABLED=true)")
        return self.xmpp.plugin["xep_0384"]

    async def omemo_status(self) -> dict[str, Any]:
        from .omemo import device_to_dict

        xep = self._omemo()
        sm = await xep.get_session_manager()
        own, others = await sm.get_own_device_information()
        out = device_to_dict(own, own=True)
        out["store"] = str(xep.storage.path)
        out["trust_mode"] = self._settings.xmpp_omemo_trust
        out["require_encryption"] = self._settings.xmpp_omemo_require
        out["identity"] = self._settings.xmpp_identity
        out["other_own_devices"] = [device_to_dict(d) for d in sorted(others, key=lambda d: d.device_id)]
        return out

    async def omemo_devices(self, jid: str, refresh: bool = True) -> list[dict[str, Any]]:
        from .omemo import device_to_dict

        xep = self._omemo()
        sm = await xep.get_session_manager()
        bare = JID(jid).bare
        if bare == self.xmpp.boundjid.bare:
            own, others = await sm.get_own_device_information()
            return [device_to_dict(own, own=True)] + [
                device_to_dict(d) for d in sorted(others, key=lambda d: d.device_id)
            ]
        if refresh:
            try:
                await xep.refresh_device_lists({JID(bare)}, force_download=True)
            except Exception as exc:  # noqa: BLE001
                raise XMPPError(f"Failed to fetch OMEMO devices of {bare}: {exc!r}") from exc
        devices = await sm.get_device_information(bare)
        return [device_to_dict(d) for d in sorted(devices, key=lambda d: d.device_id)]

    async def omemo_set_trust(
        self, jid: str, device_id: int, trust: str, fingerprint: str | None = None
    ) -> dict[str, Any]:
        from .omemo import TRUST_LEVELS, device_to_dict, format_fingerprint

        level = TRUST_LEVELS.get(trust.lower())
        if level is None:
            raise XMPPError(f"trust must be one of {sorted(TRUST_LEVELS)}")
        xep = self._omemo()
        sm = await xep.get_session_manager()
        bare = JID(jid).bare
        devices = {d.device_id: d for d in await sm.get_device_information(bare)}
        device = devices.get(int(device_id))
        if device is None:
            raise XMPPError(
                f"Unknown OMEMO device {device_id} for {bare} (known: {sorted(devices)}); "
                "call omemo_list_devices first"
            )
        if fingerprint is not None:
            norm = lambda f: "".join(f.split()).lower()  # noqa: E731
            actual = format_fingerprint(device.identity_key)
            if norm(fingerprint) != norm(actual):
                raise XMPPError(
                    f"Fingerprint mismatch for {bare} device {device_id}: expected "
                    f"{fingerprint!r}, device has {actual!r}. Trust NOT changed."
                )
        await sm.set_trust(bare, device.identity_key, level.value)
        updated = {d.device_id: d for d in await sm.get_device_information(bare)}[device.device_id]
        return device_to_dict(updated)

    # --- pubsub event capture -------------------------------------------------

    def _record_event(self, event: dict[str, Any]) -> None:
        event["timestamp"] = _now_iso()
        self._pubsub_events.append(event)

    def _on_pubsub_items(self, msg: Any) -> None:
        """Capture ``pubsub_publish`` / ``pubsub_retract`` notifications.

        slixmpp fires the event once per item, with the *full* msg attached on
        every fire — so we dedupe by msg id and process all items in one pass.
        """
        # PEP notifications (e.g. ejabberd's) often carry no id — fall back to
        # the stanza content so per-item re-fires are still deduped.
        msg_id = msg["id"] or f"xml:{hash(str(msg))}"
        if msg_id in self._seen_pubsub_msg_ids:
            return
        self._seen_pubsub_msg_ids.append(msg_id)

        # Lazy imports — security_labels is already imported, but data_forms
        # is only needed for pubsub-event payload parsing.
        from .data_forms import NS as DATA_FORMS_NS, parse_form

        service = str(msg["from"])
        try:
            node = msg["pubsub_event"]["items"]["node"]
        except Exception:  # noqa: BLE001
            node = ""
        if node.startswith(_INTERNAL_PEP_PREFIXES):
            return  # OMEMO key-distribution traffic, handled by xep_0384

        from xml.etree import ElementTree as etree

        # Iterate a *snapshot*: slixmpp stanza iteration keeps its cursor on the
        # stanza object itself, and xep_0060 is iterating this very ``items``
        # element while it fires us once per item. Iterating it again here
        # would reset that shared cursor and spin xep_0060 forever.
        for item in list(msg["pubsub_event"]["items"].iterables):
            if item.name == "item":
                kind = "publish"
                payload = item["payload"]
                form = None
                payload_xml: str | None = None
                if payload is not None:
                    if payload.tag == f"{{{DATA_FORMS_NS}}}x":
                        try:
                            form = parse_form(payload)
                        except Exception:  # noqa: BLE001
                            form = None
                    if form is None:
                        payload_xml = etree.tostring(payload, encoding="unicode")
                self._record_event(
                    {
                        "kind": kind,
                        "service": service,
                        "node": node,
                        "item_id": item["id"] or None,
                        "form": form,
                        "payload_xml": payload_xml,
                    }
                )
            elif item.name == "retract":
                self._record_event(
                    {
                        "kind": "retract",
                        "service": service,
                        "node": node,
                        "item_id": item["id"] or None,
                    }
                )

    def _on_pubsub_purge(self, msg: Any) -> None:
        self._record_event(
            {
                "kind": "purge",
                "service": str(msg["from"]),
                "node": msg["pubsub_event"]["purge"]["node"],
            }
        )

    def _on_pubsub_delete(self, msg: Any) -> None:
        self._record_event(
            {
                "kind": "delete",
                "service": str(msg["from"]),
                "node": msg["pubsub_event"]["delete"]["node"],
            }
        )

    def _on_pubsub_config(self, msg: Any) -> None:
        self._record_event(
            {
                "kind": "config",
                "service": str(msg["from"]),
                "node": msg["pubsub_event"]["configuration"]["node"],
            }
        )

    def _on_pubsub_subscription(self, msg: Any) -> None:
        sub = msg["pubsub_event"]["subscription"]
        self._record_event(
            {
                "kind": "subscription",
                "service": str(msg["from"]),
                "node": sub["node"],
                "subscription": sub["subscription"],
                "subid": sub["subid"] or None,
            }
        )

    def drain_pubsub_events(
        self,
        node: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Pop matching pubsub events from the buffer (newest last)."""
        keep: deque[dict[str, Any]] = deque(maxlen=self._pubsub_events.maxlen)
        taken: list[dict[str, Any]] = []
        for ev in self._pubsub_events:
            if (
                (node is None or ev.get("node") == node)
                and (kind is None or ev.get("kind") == kind)
                and len(taken) < limit
            ):
                taken.append(ev)
            else:
                keep.append(ev)
        self._pubsub_events = keep
        return taken

    # --- pubsub ---------------------------------------------------------------

    @property
    def pubsub(self) -> Any:
        """Lazily build a :class:`PubSubClient` over the live xep_0060 plugin."""
        client = getattr(self, "_pubsub", None)
        if client is None:
            # Import here to avoid a hard dependency cycle at module import time.
            from .pubsub import PubSubClient

            client = PubSubClient(self.xmpp)
            self._pubsub = client
        return client

    @property
    def mam(self) -> Any:
        """Lazily build a :class:`MAMClient` over the live xep_0313 plugin."""
        client = getattr(self, "_mam", None)
        if client is None:
            from .mam import MAMClient

            client = MAMClient(self.xmpp)
            self._mam = client
        return client

    # --- service discovery ----------------------------------------------------

    async def disco_info(self, jid: str | None = None) -> dict[str, Any]:
        """Fetch disco#info (features + identities) for ``jid`` or the server."""
        target = jid or self.xmpp.boundjid.host
        try:
            iq = await self.xmpp.plugin["xep_0030"].get_info(jid=target, cached=False)
        except (IqError, IqTimeout) as exc:
            raise XMPPError(f"disco#info failed for {target}: {exc}") from exc
        info = iq["disco_info"]
        return {
            "jid": target,
            "features": sorted(info["features"]),
            "identities": [
                {"category": c, "type": t, "name": n}
                for (c, t, _lang, n) in info["identities"]
            ],
        }

    async def disco_items(self, jid: str | None = None) -> list[dict[str, str]]:
        """Fetch disco#items (child services) for ``jid`` or the server."""
        target = jid or self.xmpp.boundjid.host
        try:
            iq = await self.xmpp.plugin["xep_0030"].get_items(jid=target)
        except (IqError, IqTimeout) as exc:
            raise XMPPError(f"disco#items failed for {target}: {exc}") from exc
        return [
            {"jid": item[0], "node": item[1] or "", "name": item[2] or ""}
            for item in iq["disco_items"]["items"]
        ]
