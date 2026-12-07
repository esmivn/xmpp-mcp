"""Unit tests for the OMEMO glue, invitation/contact-request plumbing and the
inbound pipeline — no network required.

The live, multi-agent proof (real ejabberd, real MCP subprocesses, server-side
ciphertext scan) is ``scripts/omemo_e2e_verify.py``.
"""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from typing import Any

import pytest
from omemo.types import DeviceInformation

from xmpp_mcp.config import Settings
from xmpp_mcp.omemo import (
    JSONFileStorage,
    OMEMOTrustRequired,
    XEP_0384Impl,
    device_to_dict,
    format_fingerprint,
)
from xmpp_mcp.xmpp_client import XMPPClient, XMPPError, _is_invite

# A valid Ed25519 public key (the base point) — enough for fingerprint maths.
ED25519_PUB = bytes.fromhex(
    "5866666666666666666666666666666666666666666666666666666666666666"
)


def _settings(tmp_path: Path | None = None, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        _env_file=None, xmpp_jid="bot@xmpp.test", xmpp_password="x", xmpp_inbox_size=50
    )
    if tmp_path is not None:
        base.update(xmpp_omemo_enabled=True, xmpp_omemo_store=str(tmp_path / "omemo.json"))
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


def _device(trust: str = "BLINDLY_TRUSTED") -> DeviceInformation:
    return DeviceInformation(
        namespaces=frozenset({"eu.siacs.conversations.axolotl"}),
        active=frozenset({("eu.siacs.conversations.axolotl", True)}),
        bare_jid="alice@xmpp.test",
        device_id=1234,
        identity_key=ED25519_PUB,
        trust_level_name=trust,
        label=None,
    )


# --- storage -----------------------------------------------------------------


async def test_json_storage_roundtrip_and_permissions(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "store.json"
    st = JSONFileStorage(path)
    await st.store("/a", {"x": [1, 2]})
    await st.store_bytes("/b", b"\x00\x01")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    reopened = JSONFileStorage(path)
    assert (await reopened.load("/a")).from_just() == {"x": [1, 2]}
    assert (await reopened.load_bytes("/b")).from_just() == b"\x00\x01"
    await reopened.delete("/a")
    assert (await JSONFileStorage(path).load("/a")).is_nothing
    # No temp files left behind by the atomic writes.
    assert [p.name for p in path.parent.iterdir()] == ["store.json"]


def test_fingerprint_format() -> None:
    fp = format_fingerprint(ED25519_PUB)
    groups = fp.split(" ")
    assert len(groups) == 8 and all(len(g) == 8 for g in groups)
    assert fp == fp.lower()


def test_device_to_dict() -> None:
    d = device_to_dict(_device(), own=False)
    assert d["jid"] == "alice@xmpp.test"
    assert d["device_id"] == 1234
    assert d["trust"] == "blindly_trusted"
    assert d["active"] is True
    assert d["fingerprint"] == format_fingerprint(ED25519_PUB)


async def test_manual_trust_mode_surfaces_decision(tmp_path: Path) -> None:
    client = XMPPClient(_settings(tmp_path, xmpp_omemo_trust="manual"))
    xep: XEP_0384Impl = client.xmpp.plugin["xep_0384"]
    assert xep._btbv_enabled is False
    with pytest.raises(OMEMOTrustRequired) as ei:
        await xep._prompt_manual_trust(frozenset({_device("UNDECIDED")}), None)
    assert "omemo_set_trust" in str(ei.value)
    assert "alice@xmpp.test device 1234" in str(ei.value)


async def test_btbv_is_default(tmp_path: Path) -> None:
    client = XMPPClient(_settings(tmp_path))
    assert client.xmpp.plugin["xep_0384"]._btbv_enabled is True


# --- encryption policy ---------------------------------------------------------


async def test_resolve_encrypt_policy(tmp_path: Path) -> None:
    off = XMPPClient(_settings())
    assert off.resolve_encrypt(None) is False
    assert off.resolve_encrypt(False) is False
    with pytest.raises(XMPPError, match="OMEMO is disabled"):
        off.resolve_encrypt(True)

    on = XMPPClient(_settings(tmp_path))
    assert on.resolve_encrypt(None) is True
    assert on.resolve_encrypt(False) is False

    strict = XMPPClient(_settings(tmp_path, xmpp_omemo_require=True))
    assert strict.resolve_encrypt(None) is True
    with pytest.raises(XMPPError, match="XMPP_OMEMO_REQUIRE"):
        strict.resolve_encrypt(False)


async def test_send_groupchat_requires_join(tmp_path: Path) -> None:
    client = XMPPClient(_settings(tmp_path))
    with pytest.raises(XMPPError, match="Not joined"):
        await client.send_groupchat("room@conf.xmpp.test", "hi", encrypt=True)


# --- inbound pipeline ------------------------------------------------------------


def _msg(client: XMPPClient, body: str | None, mtype: str = "chat", frm: str = "alice@xmpp.test/r") -> Any:
    msg = client.xmpp.make_message(mto="bot@xmpp.test", mbody=body, mtype=mtype, mfrom=frm)
    return msg


async def test_plaintext_message_recorded_as_unencrypted() -> None:
    client = XMPPClient(_settings())
    await client._process_inbound(_msg(client, "hello"))
    [rec] = client.search_inbox()
    assert rec["body"] == "hello" and rec["encrypted"] is False and "omemo" not in rec


async def test_omemo_message_is_decrypted_and_fallback_never_stored(tmp_path: Path) -> None:
    client = XMPPClient(_settings(tmp_path))
    xep = client.xmpp.plugin["xep_0384"]
    msg = _msg(client, "This message is OMEMO encrypted.")

    async def fake_decrypt(stanza: Any) -> Any:
        out = client.xmpp.make_message(mto="bot@xmpp.test", mbody="the real secret", mtype="chat")
        return out, _device()

    xep.is_encrypted = lambda stanza: {"eu.siacs.conversations.axolotl"}
    xep.decrypt_message = fake_decrypt
    await client._process_inbound(msg)
    [rec] = client.search_inbox()
    assert rec["body"] == "the real secret"
    assert rec["encrypted"] is True
    assert rec["omemo"]["device_id"] == 1234
    assert rec["omemo"]["fingerprint"] == format_fingerprint(ED25519_PUB)


async def test_undecryptable_message_flagged_not_leaked(tmp_path: Path) -> None:
    client = XMPPClient(_settings(tmp_path))
    xep = client.xmpp.plugin["xep_0384"]

    async def boom(stanza: Any) -> Any:
        raise RuntimeError("no session")

    xep.is_encrypted = lambda stanza: {"eu.siacs.conversations.axolotl"}
    xep.decrypt_message = boom
    await client._process_inbound(_msg(client, "This message is OMEMO encrypted."))
    [rec] = client.search_inbox()
    assert rec["encrypted"] is True
    assert rec["body"] == ""  # the fallback text is not presented as content
    assert "no session" in rec["decrypt_error"]


async def test_bodyless_omemo_heartbeat_not_recorded(tmp_path: Path) -> None:
    client = XMPPClient(_settings(tmp_path))
    xep = client.xmpp.plugin["xep_0384"]

    async def heartbeat(stanza: Any) -> Any:
        return client.xmpp.make_message(mto="bot@xmpp.test"), _device()

    xep.is_encrypted = lambda stanza: {"eu.siacs.conversations.axolotl"}
    xep.decrypt_message = heartbeat
    await client._process_inbound(_msg(client, None))
    assert client.search_inbox() == []


async def test_inbound_worker_preserves_order() -> None:
    client = XMPPClient(_settings())
    task = asyncio.create_task(client._rx_worker())
    try:
        for i in range(5):
            client._on_message(_msg(client, f"m{i}"))
        for _ in range(50):
            if len(client.search_inbox()) == 5:
                break
            await asyncio.sleep(0.01)
        assert [m["body"] for m in client.drain_inbox(limit=10)] == [f"m{i}" for i in range(5)]
    finally:
        task.cancel()


async def test_wait_for_messages_wakes_up_and_filters_by_room() -> None:
    client = XMPPClient(_settings())

    async def later() -> None:
        await asyncio.sleep(0.05)
        await client._process_inbound(_msg(client, "elsewhere", "groupchat", "other@conf.xmpp.test/x"))
        await client._process_inbound(_msg(client, "here", "groupchat", "room@conf.xmpp.test/carol"))

    asyncio.create_task(later())
    got = await client.wait_for_messages(2, room="room@conf.xmpp.test")
    assert [m["body"] for m in got] == ["here"]
    assert got[0]["nick"] == "carol"
    # The other room's message stays buffered.
    assert [m["body"] for m in client.search_inbox()] == ["elsewhere"]
    assert await client.wait_for_messages(0.05, room="room@conf.xmpp.test") == []


# --- invitations & contact requests ------------------------------------------------


async def test_invites_are_not_chat_messages() -> None:
    client = XMPPClient(_settings())
    m = client.xmpp.make_message(mto="bot@xmpp.test", mfrom="room@conf.xmpp.test",
                                 mbody="alice invites you to the room")
    m["muc"]["invite"]["from"] = "alice@xmpp.test/x"
    m["muc"]["invite"]["reason"] = "sync"
    assert _is_invite(m)
    client._on_message(m)
    assert client._rx_queue.empty()

    client._on_muc_invite(m)
    # ejabberd adds a legacy jabber:x:conference element to mediated invites;
    # the direct-invite handler must not clobber the mediated record.
    m["groupchat_invite"]["jid"] = "room@conf.xmpp.test"
    client._on_direct_invite(m)
    [inv] = client.list_room_invitations()["invitations"]
    assert inv == {**inv, "room": "room@conf.xmpp.test", "from": "alice@xmpp.test",
                   "reason": "sync", "kind": "mediated"}


async def test_decline_revokes_membership_granted_by_invite() -> None:
    client = XMPPClient(_settings())
    calls: list[tuple[Any, ...]] = []

    async def set_affiliation(room: str, aff: str, *, jid: str) -> None:
        calls.append((room, aff, jid))

    client.xmpp.plugin["xep_0045"].set_affiliation = set_affiliation
    client._granted_by_invite.add(("room@conf.xmpp.test", "dave@xmpp.test"))
    m = client.xmpp.make_message(mto="bot@xmpp.test", mfrom="room@conf.xmpp.test")
    m["muc"]["decline"]["from"] = "dave@xmpp.test/r"
    m["muc"]["decline"]["reason"] = "busy"
    client._on_muc_decline(m)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    [d] = client.list_room_invitations()["declined_by_invitees"]
    assert d["from"] == "dave@xmpp.test" and d["reason"] == "busy"
    assert d["membership_revoked"] is True
    assert calls == [("room@conf.xmpp.test", "none", "dave@xmpp.test")]


async def test_contact_requests_queue_when_not_auto_authorized() -> None:
    client = XMPPClient(_settings(xmpp_auto_authorize=False))
    assert client.xmpp.roster.auto_authorize is None
    pres = client.xmpp.make_presence(pto="bot@xmpp.test", pfrom="eve@xmpp.test/r", ptype="subscribe")
    client._on_subscription_request(pres)
    assert [r["jid"] for r in client.list_contact_requests()] == ["eve@xmpp.test"]


async def test_contact_request_ends_an_unfiltered_wait_once() -> None:
    client = XMPPClient(_settings(xmpp_auto_authorize=False))

    def request(who: str) -> None:
        pres = client.xmpp.make_presence(pto="bot@xmpp.test", pfrom=f"{who}/r", ptype="subscribe")
        client._on_subscription_request(pres)

    async def later() -> None:
        await asyncio.sleep(0.05)
        request("eve@xmpp.test")

    asyncio.create_task(later())
    t0 = asyncio.get_running_loop().time()
    assert await client.wait_for_messages(5, wake_on_events=True) == []
    assert asyncio.get_running_loop().time() - t0 < 1
    assert [(e["kind"], e["jid"]) for e in client.take_events()] == [("contact_request", "eve@xmpp.test")]
    assert client.take_events() == []
    # Arrived between two waits: the next wait returns at once.
    request("frank@xmpp.test")
    assert await client.wait_for_messages(5, wake_on_events=True) == []
    assert [e["jid"] for e in client.take_events()] == ["frank@xmpp.test"]
    # A filtered wait (one conversation) isn't interrupted by it.
    request("gina@xmpp.test")
    assert await client.wait_for_messages(0.05, from_jid="alice@xmpp.test") == []


async def test_auto_authorize_default_does_not_queue() -> None:
    client = XMPPClient(_settings())
    pres = client.xmpp.make_presence(pto="bot@xmpp.test", pfrom="eve@xmpp.test/r", ptype="subscribe")
    client._on_subscription_request(pres)
    assert client.list_contact_requests() == []


def test_settings_reject_unknown_trust_mode() -> None:
    with pytest.raises(Exception):
        _settings(xmpp_omemo_trust="yolo")


def test_report_is_json_serialisable(tmp_path: Path) -> None:
    json.dumps(device_to_dict(_device()))
