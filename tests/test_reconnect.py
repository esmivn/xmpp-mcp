"""Auto-reconnect: a long-running agent must survive server restarts."""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import pytest

from xmpp_mcp import heartbeat
from xmpp_mcp.config import Settings
from xmpp_mcp.xmpp_client import HEALTH_STUCK_AFTER, RECONNECT_MAX_WAIT_SEED, XMPPClient


def _client() -> XMPPClient:
    return XMPPClient(Settings(xmpp_jid="bot@example.org", xmpp_password="x", _env_file=None))


async def test_disconnect_after_login_schedules_one_reconnect(monkeypatch: Any) -> None:
    client = _client()
    client._ready.set_result(True)
    calls: list[int] = []
    monkeypatch.setattr(client, "_connect", lambda: calls.append(1))
    monkeypatch.setattr("xmpp_mcp.xmpp_client.asyncio.sleep", _no_sleep)
    client._on_disconnected("server restart")
    client._on_disconnected("again")  # a second event while reconnecting is ignored
    await client._reconnect_task
    assert calls == [1]


async def test_no_reconnect_during_shutdown_or_first_connect(monkeypatch: Any) -> None:
    client = _client()
    calls: list[int] = []
    monkeypatch.setattr(client, "_connect", lambda: calls.append(1))
    client._on_disconnected("before login")  # start() owns the first attempt
    assert client._reconnect_task is None
    client._ready.set_result(True)
    client._stopping = True
    client._on_disconnected("our own disconnect")
    assert client._reconnect_task is None
    assert calls == []


async def test_reconnect_backoff_is_capped(monkeypatch: Any) -> None:
    client = _client()
    xmpp = client.xmpp
    xmpp._current_connection_attempt = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(xmpp, "_connect_loop", _never)
    for _ in range(10):  # slixmpp alone would reach 300s
        fut = xmpp.reschedule_connection_attempt()
        fut.cancel()
    assert xmpp._connect_loop_wait <= RECONNECT_MAX_WAIT_SEED * 2 + 1


async def test_session_restart_rejoins_rooms(monkeypatch: Any) -> None:
    client = _client()
    client._ready.set_result(True)
    client._joined_rooms = {"r@conference.example.org": "bot"}
    joined: list[tuple[str, str]] = []

    async def fake_join(room: str, nick: str) -> None:
        joined.append((room, nick))

    async def fake_roster() -> None:
        return None

    monkeypatch.setattr(client, "_join_wait_presence", fake_join)
    monkeypatch.setattr(client.xmpp, "send_presence", lambda *a, **k: None)
    monkeypatch.setattr(client.xmpp, "get_roster", fake_roster)
    await client._on_session_start(None)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert joined == [("r@conference.example.org", "bot")]
    assert client.reconnects == 1


async def _no_sleep(_delay: float) -> None:
    return None


async def _never() -> None:
    await asyncio.Event().wait()


# --- health check / connection state ------------------------------------------


class _FakePing:
    def __init__(self, exc: BaseException | None) -> None:
        self.exc = exc
        self.calls = 0

    async def ping(self, _jid: Any, timeout: float) -> float:
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return 0.01


def _with_ping(client: XMPPClient, monkeypatch: Any, exc: BaseException | None) -> _FakePing:
    fake = _FakePing(exc)
    monkeypatch.setattr(client.xmpp.plugin["xep_0199"], "ping", fake.ping)
    return fake


async def test_unanswered_ping_forces_reconnect(monkeypatch: Any) -> None:
    from slixmpp.exceptions import IqTimeout

    client = _client()
    client._session_up = True
    _with_ping(client, monkeypatch, IqTimeout(None))
    reasons: list[str] = []
    monkeypatch.setattr(client, "force_reconnect", reasons.append)
    await client._health_check()
    assert reasons == ["ping timeout"]


async def test_ping_error_reply_counts_as_alive(monkeypatch: Any) -> None:
    from slixmpp.exceptions import IqError

    client = _client()
    client._session_up = True
    _with_ping(client, monkeypatch, IqError(client.xmpp.Iq()))
    monkeypatch.setattr(client, "force_reconnect", lambda r: pytest.fail("reconnected"))
    await client._health_check()
    assert client._last_ok is not None


async def test_stuck_disconnected_starts_a_connection(monkeypatch: Any) -> None:
    client = _client()
    calls: list[int] = []
    monkeypatch.setattr(client, "_connect", lambda: calls.append(1))
    client._session_up = False
    client._down_since = time.time() - HEALTH_STUCK_AFTER - 1
    await client._health_check()
    assert calls == [1]
    # An attempt already in flight: leave it alone.
    client._reconnect_task = asyncio.get_running_loop().create_future()  # type: ignore[assignment]
    await client._health_check()
    assert calls == [1]


async def test_connection_state_tracks_disconnect_and_session(monkeypatch: Any) -> None:
    client = _client()
    client._ready.set_result(True)
    monkeypatch.setattr(client, "_connect", lambda: None)
    monkeypatch.setattr("xmpp_mcp.xmpp_client.asyncio.sleep", _no_sleep)
    client._on_disconnected("network down")
    state = client.connection_state()
    assert state["connected"] is False
    assert state["down_since"] is not None
    assert state["last_disconnect_reason"] == "network down"
    await client._reconnect_task

    async def fake_roster() -> None:
        return None

    monkeypatch.setattr(client.xmpp, "send_presence", lambda *a, **k: None)
    monkeypatch.setattr(client.xmpp, "get_roster", fake_roster)
    await client._on_session_start(None)
    state = client.connection_state()
    assert state["connected"] is True
    assert state["down_since"] is None
    assert state["reconnects"] == 1
    json.dumps(state)


# --- heartbeat file ---------------------------------------------------------------


def test_heartbeat_path_resolution(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.chdir(tmp_path)
    assert heartbeat.resolve_path(None, channel_mode=False) is None
    assert heartbeat.resolve_path(None, channel_mode=True) == tmp_path / ".xmpp-heartbeat.json"
    assert heartbeat.resolve_path("off", channel_mode=True) is None
    assert heartbeat.resolve_path("~/hb.json", channel_mode=False).name == "hb.json"


async def test_heartbeat_writes_state_periodically(tmp_path: Any) -> None:
    path = tmp_path / "hb.json"
    n = 0

    def state() -> dict[str, Any]:
        nonlocal n
        n += 1
        return {"connected": True, "n": n}

    task = asyncio.create_task(heartbeat.run(path, state, interval=0.01))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if path.exists() and json.loads(path.read_text())["n"] >= 2:
            break
    task.cancel()
    data = json.loads(path.read_text())
    assert data["connected"] is True and data["n"] >= 2
    assert data["pid"] == os.getpid() and data["ts"] > 0
    assert not (tmp_path / "hb.json.tmp").exists()


async def test_forced_reconnect_keeps_its_reason(monkeypatch: Any) -> None:
    client = _client()
    client._ready.set_result(True)
    monkeypatch.setattr(client, "_connect", lambda: None)
    monkeypatch.setattr("xmpp_mcp.xmpp_client.asyncio.sleep", _no_sleep)
    client.xmpp.transport = object()  # type: ignore[assignment]
    monkeypatch.setattr(client.xmpp, "abort", lambda: client._on_disconnected(None))
    client.force_reconnect("ping timeout")
    assert client.connection_state()["last_disconnect_reason"] == "ping timeout"
    await client._reconnect_task
