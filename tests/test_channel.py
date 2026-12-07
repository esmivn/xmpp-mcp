"""Claude Code channel push (XMPP_CHANNEL): event mapping, queueing, wiring."""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any

import pytest

from xmpp_mcp import channel


class FakeStream:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, msg: Any) -> None:
        self.sent.append(msg)


@pytest.fixture
def pusher() -> channel.ChannelPusher:
    return channel.ChannelPusher(ready_grace=0)


def test_chat_message_maps_to_bare_sender_and_omemo_meta() -> None:
    content, meta = channel.event_for(
        "message",
        {
            "from": "alice@example.org/phone",
            "body": "hello",
            "room": None,
            "nick": None,
            "encrypted": True,
            "omemo": {"jid": "alice@example.org", "trust": "trusted", "fingerprint": "ab cd"},
            "timestamp": "2026-12-03T00:00:00+00:00",
        },
    )
    assert content == "hello"
    assert meta["kind"] == "chat"
    assert meta["from_jid"] == "alice@example.org"
    assert meta["encrypted"] == "true"
    assert meta["trust"] == "trusted"
    assert meta["room"] is None


def test_groupchat_uses_real_jid_and_room() -> None:
    _, meta = channel.event_for(
        "message",
        {
            "from": "r@conference.example.org/bob",
            "body": "hi all",
            "room": "r@conference.example.org",
            "nick": "bob",
            "encrypted": True,
            "omemo": {"jid": "bob@example.org", "trust": "blindly_trusted"},
        },
    )
    assert meta["kind"] == "groupchat"
    assert meta["room"] == "r@conference.example.org"
    assert meta["nick"] == "bob"
    assert meta["from_jid"] == "bob@example.org"


def test_muc_history_replay_is_not_pushed_but_offline_chat_is() -> None:
    room_hist = {"from": "r@c.example/x", "body": "old", "room": "r@c.example", "delayed": True}
    assert channel.event_for("message", room_hist) is None
    offline = {"from": "a@example.org/x", "body": "while you were away", "delayed": True}
    _, meta = channel.event_for("message", offline)
    assert meta["offline"] == "true"


def test_decrypt_error_is_surfaced_in_content() -> None:
    content, meta = channel.event_for(
        "message",
        {"from": "a@example.org/x", "body": "", "encrypted": True, "decrypt_error": "KeyError: x"},
    )
    assert "undecryptable" in content
    assert meta["decrypt_error"] == "KeyError: x"


@pytest.mark.parametrize(
    ("kind", "record", "needle"),
    [
        ("contact_request", {"jid": "eve@example.org", "status": "hi"}, "asked to add you"),
        ("room_invitation", {"room": "r@c.example", "from": "bob@example.org", "reason": "x"}, "invited you"),
        ("invitation_declined", {"room": "r@c.example", "from": "carol@example.org"}, "declined"),
    ],
)
def test_non_message_events(kind: str, record: dict[str, Any], needle: str) -> None:
    content, meta = channel.event_for(kind, record)
    assert needle in content
    assert meta["kind"] == kind


def test_unknown_kind_is_ignored() -> None:
    assert channel.event_for("presence", {}) is None


def test_push_drops_invalid_meta_keys_and_none_values(pusher: channel.ChannelPusher) -> None:
    pusher.push("x", {"ok_key": 1, "bad-key": "v", "also bad": "v", "none_val": None})
    item = pusher._queue.get_nowait()
    assert item == {"content": "x", "meta": {"ok_key": "1"}}


async def test_pump_waits_for_ready_then_writes_notifications(pusher: channel.ChannelPusher) -> None:
    stream = FakeStream()
    pusher.attach_stream(stream)
    pusher.start()
    try:
        pusher.push("first", {"kind": "chat"})
        await asyncio.sleep(0.05)
        assert stream.sent == []  # handshake not finished yet
        pusher.mark_ready()
        pusher.push("second", {"kind": "chat"})
        for _ in range(50):
            if len(stream.sent) == 2:
                break
            await asyncio.sleep(0.01)
        assert [m.message.params["content"] for m in stream.sent] == ["first", "second"]
        note = stream.sent[0].message
        assert note.method == channel.METHOD
        wire = note.model_dump(by_alias=True, exclude_unset=True)
        assert wire == {
            "jsonrpc": "2.0",
            "method": "notifications/claude/channel",
            "params": {"content": "first", "meta": {"kind": "chat"}},
        }
        assert pusher.pushed == 2
    finally:
        pusher.stop()


def test_xmpp_client_listeners_receive_copies() -> None:
    from xmpp_mcp.xmpp_client import XMPPClient

    client = XMPPClient.__new__(XMPPClient)  # skip slixmpp setup
    client._activity = asyncio.Event()
    client._listeners = []
    client._new_events = deque(maxlen=100)
    got: list[tuple[str, dict[str, Any]]] = []
    client.add_listener(lambda kind, rec: got.append((kind, rec)))
    client.add_listener(lambda kind, rec: 1 / 0)  # a failing listener is isolated
    record = {"jid": "eve@example.org"}
    client._notify_activity("contact_request", record)
    assert got == [("contact_request", {"jid": "eve@example.org"})]
    got[0][1]["jid"] = "mutated"
    assert record["jid"] == "eve@example.org"


async def test_create_server_declares_channel_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastmcp.server.mixins import transport

    from xmpp_mcp.server import create_server

    monkeypatch.setattr(transport, "stdio_server", transport.stdio_server)  # restored after test
    monkeypatch.setattr(channel.PUSHER, "enabled", False)
    off = create_server(channel_mode=False)
    on = create_server(channel_mode=True)
    assert channel.PUSHER.enabled
    assert getattr(transport.stdio_server, "_xmpp_channel_wrapped", False)
    opts_on = on._mcp_server.create_initialization_options()
    opts_off = off._mcp_server.create_initialization_options()
    assert (opts_on.capabilities.experimental or {}).get(channel.CAPABILITY) == {}
    assert channel.CAPABILITY not in (opts_off.capabilities.experimental or {})
    assert "CHANNEL MODE" in (on.instructions or "")
    assert "CHANNEL MODE" not in (off.instructions or "")


async def test_backlog_waits_for_grace_period_after_handshake() -> None:
    """Offline messages delivered at login must not beat Claude Code's handler registration."""
    pusher = channel.ChannelPusher(ready_grace=0.3)
    stream = FakeStream()
    pusher.attach_stream(stream)
    pusher.start()
    try:
        pusher.push("offline message", {"kind": "chat", "offline": "true"})
        pusher.mark_ready()
        pusher.mark_ready()  # repeated readiness signals don't reschedule
        await asyncio.sleep(0.15)
        assert stream.sent == []
        await asyncio.sleep(0.3)
        assert [m.message.params["content"] for m in stream.sent] == ["offline message"]
    finally:
        pusher.stop()
