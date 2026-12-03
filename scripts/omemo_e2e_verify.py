#!/usr/bin/env python3
"""End-to-end verification of OMEMO-encrypted agent-to-agent chat.

Spawns one real ``xmpp-mcp`` server process per agent identity (stdio MCP
transport, exactly as Claude Code / Claude Desktop would launch it), drives
every step purely through MCP tool calls, and finally inspects the ejabberd
server's own storage over SSH to prove it only ever held ciphertext.

Scenario (every step is asserted):

  1. identities      each agent reports its OMEMO device + fingerprint
  2. contacts        alice -> bob request, bob accepts (mutual);
                     dave -> carol request, carol declines
  3. trust           alice verifies bob's fingerprint and marks it trusted;
                     a wrong fingerprint is refused
  4. 1:1 chat        alice <-> bob encrypted both ways; carol -> dave between
                     non-contacts; alice -> carol while carol is OFFLINE, then
                     carol's MCP server restarts (persistent OMEMO identity)
                     and decrypts the offline message
  5. group chat      alice creates a private room inviting bob, carol, dave;
                     bob + carol accept, dave declines (membership revoked);
                     alice / bob / carol exchange encrypted group messages;
                     dave never receives them; alice later pulls dave back in
                     ("拉人") and dave decrypts subsequent messages
  6. server check    SSH to the ejabberd host, copy its SQLite DB + logs, and
                     assert none of the secret markers appear anywhere, while
                     a deliberate plaintext control message *does* appear
                     (proving the scan would catch a leak)

Prerequisites: ``deploy/ejabberd-e2e/deploy.py`` has been run (it writes the
per-agent env files this script reads), and the SSH key for the host is
loaded in ssh-agent.

    python scripts/omemo_e2e_verify.py --ssh user@xmpp-host.example
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError

REPO = Path(__file__).resolve().parent.parent
SECRETS = REPO / "deploy" / "ejabberd-e2e" / ".secrets"
CONTAINER = "xmpp-mcp-omemo-ejabberd"
AGENTS = ("alice", "bob", "carol", "dave")


def load_env(name: str) -> dict[str, str]:
    path = SECRETS / "env" / f"{name}.env"
    env = dict(
        line.split("=", 1) for line in path.read_text().splitlines() if "=" in line
    )
    return env


class Agent:
    """One xmpp-mcp server subprocess + the MCP client talking to it."""

    def __init__(self, name: str, log_dir: Path) -> None:
        self.name = name
        self.env = load_env(name)
        self.jid = self.env["XMPP_JID"]
        self.log = log_dir / f"{name}.log"
        self.client: Client | None = None
        self._stack: AsyncExitStack | None = None

    async def start(self) -> None:
        env = dict(self.env)
        for k in ("PATH", "HOME", "TMPDIR", "LANG"):
            if k in os.environ:
                env[k] = os.environ[k]
        transport = StdioTransport(
            command=sys.executable,
            args=["-m", "xmpp_mcp"],
            env=env,
            cwd=str(REPO),
            keep_alive=False,
            log_file=self.log.open("a"),
        )
        self._stack = AsyncExitStack()
        self.client = await self._stack.enter_async_context(Client(transport, timeout=120))

    async def stop(self) -> None:
        if self._stack is not None:
            await self._stack.aclose()
        self._stack = None
        self.client = None

    async def call(self, tool: str, **args: Any) -> Any:
        assert self.client is not None, f"{self.name} not started"
        res = await self.client.call_tool(tool, args)
        data = res.structured_content
        if isinstance(data, dict) and set(data) == {"result"}:
            return data["result"]
        return data


class Report:
    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []

    def ok(self, step: str, detail: str = "") -> None:
        self.steps.append({"step": step, "ok": True, "detail": detail})
        print(f"  PASS  {step}" + (f" — {detail}" if detail else ""), flush=True)

    def check(self, cond: bool, step: str, detail: str = "") -> None:
        if not cond:
            self.steps.append({"step": step, "ok": False, "detail": detail})
            print(f"  FAIL  {step} — {detail}", flush=True)
            raise AssertionError(f"{step}: {detail}")
        self.ok(step, detail)


async def until(fn: Callable[[], Awaitable[Any]], timeout: float = 30, every: float = 0.5) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = await fn()
        if value:
            return value
        if time.monotonic() > deadline:
            raise TimeoutError("condition not met in time")
        await asyncio.sleep(every)


async def recv(agent: Agent, marker: str, timeout: float = 30, **filters: Any) -> dict[str, Any]:
    """Wait (via wait_for_messages) for a message containing ``marker``."""
    deadline = time.monotonic() + timeout
    seen: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        r = await agent.call("wait_for_messages", timeout_seconds=5, **filters)
        seen.extend(r["messages"])
        for m in seen:
            if marker in (m.get("body") or ""):
                return m
    raise TimeoutError(f"{agent.name} never received {marker!r}; got {seen}")


async def roster_entry(agent: Agent, jid: str) -> dict[str, Any] | None:
    roster = await agent.call("get_roster")
    return next((c for c in roster["contacts"] if c["jid"] == jid), None)


# --- server side ---------------------------------------------------------------

REMOTE_SCAN = r'''
import json, os, sqlite3, subprocess, sys, tempfile
cfg = json.loads(sys.stdin.read())
tmp = tempfile.mkdtemp(prefix="xmcp-scan-")
subprocess.run(["docker", "cp", cfg["container"] + ":/opt/ejabberd/database/.", tmp], check=True,
               stdout=subprocess.DEVNULL)
logs = subprocess.run(["docker", "logs", cfg["container"]], capture_output=True, text=True)
blobs = {"docker logs": (logs.stdout + logs.stderr).encode()}
for root, _dirs, files in os.walk(tmp):
    for f in files:
        p = os.path.join(root, f)
        try:
            blobs[os.path.relpath(p, tmp)] = open(p, "rb").read()
        except OSError:
            pass
db = sqlite3.connect(os.path.join(tmp, "ejabberd.db"))
rows = db.execute("select username, kind, xml, txt from archive").fetchall()
tables = {}
for (t,) in db.execute("select name from sqlite_master where type='table'"):
    try:
        tables[t] = "\n".join(repr(r) for r in db.execute(f"select * from {t}"))
    except Exception as e:
        tables[t] = repr(e)
hits = {}
for m in cfg["markers"]:
    where = [name for name, b in blobs.items() if m.encode() in b]
    where += ["table:" + t for t, dump in tables.items() if m in dump]
    hits[m] = where
by_id = {}
for mid in cfg["ids"]:
    xs = [x for (_u, _k, x, _t) in rows if ("id='%s'" % mid) in x]
    by_id[mid] = {
        "archived_copies": len(xs),
        "omemo_encrypted": all("<encrypted xmlns='eu.siacs.conversations.axolotl'" in x for x in xs) and bool(xs),
        "sample": xs[0][:400] if xs else None,
    }
subprocess.run(["rm", "-rf", tmp])
print(json.dumps({"hits": hits, "by_id": by_id, "archive_rows": len(rows),
                  "scanned": sorted(blobs) + ["table:" + t for t in tables]}))
'''


def server_scan(ssh: str, markers: list[str], ids: list[str]) -> dict[str, Any]:
    cfg = json.dumps({"container": CONTAINER, "markers": markers, "ids": ids})
    r = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", ssh, "python3 -c " + shlex.quote(REMOTE_SCAN)],
        input=cfg, capture_output=True, text=True, check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(f"remote scan failed: {r.stderr}")
    return json.loads(r.stdout)


# --- scenario -----------------------------------------------------------------


async def scenario(ssh: str | None, log_dir: Path) -> Report:
    rep = Report()
    tag = uuid.uuid4().hex[:8]
    secret = lambda label: f"SECRET-{tag}-{label}"  # noqa: E731
    secrets_sent: list[str] = []
    ids: list[str] = []
    domain = load_env("alice")["XMPP_JID"].split("@", 1)[1]
    agents = {n: Agent(n, log_dir) for n in AGENTS}
    alice, bob, carol, dave = (agents[n] for n in AGENTS)

    print(f"\n== starting {len(agents)} xmpp-mcp server processes (run tag {tag})")
    await asyncio.gather(*(a.start() for a in agents.values()))
    try:
        # Clean slate: drop lab contacts and buffered messages from earlier runs.
        for a in agents.values():
            for c in (await a.call("get_roster"))["contacts"]:
                if c["jid"] in {x.jid for x in agents.values()}:
                    await a.call("remove_contact", jid=c["jid"])
        await asyncio.sleep(1.5)
        for a in agents.values():
            await a.call("get_recent_messages", limit=200)

        print("\n== 1. OMEMO identities")
        status = {}
        for n, a in agents.items():
            st = await a.call("omemo_status")
            status[n] = st
            rep.check(bool(st["device_id"]) and len(st["fingerprint"]) > 60,
                      f"{n} has an OMEMO device", f"device {st['device_id']} fp {st['fingerprint'][:17]}…")

        print("\n== 2. contact invitations")
        await alice.call("add_contact", jid=bob.jid, name="Bob")
        reqs = await until(lambda: _requests(bob))
        rep.check(any(r["jid"] == alice.jid for r in reqs), "bob sees alice's contact request")
        await bob.call("accept_contact_request", jid=alice.jid)
        await until(lambda: _sub_is(alice, bob.jid, "both"))
        await until(lambda: _sub_is(bob, alice.jid, "both"))
        rep.ok("alice <-> bob are mutual contacts", "subscription=both on both sides")
        await dave.call("add_contact", jid=carol.jid, name="Carol")
        await until(lambda: _requests(carol))
        await carol.call("decline_contact_request", jid=dave.jid)
        entry = await until(lambda: _settled(dave, carol.jid))
        rep.check(entry["subscription"] in ("none", "from"),
                  "carol declined dave's request", f"dave's view: subscription={entry['subscription']}")

        print("\n== 3. fingerprint verification / trust")
        devs = await alice.call("omemo_list_devices", jid=bob.jid)
        bob_dev = devs["devices"][0]
        rep.check(bob_dev["fingerprint"] == status["bob"]["fingerprint"],
                  "alice sees bob's real fingerprint", "matches bob's own omemo_status")
        try:
            await alice.call("omemo_set_trust", jid=bob.jid, device_id=bob_dev["device_id"],
                             trust="trusted", fingerprint="00000000 " * 8)
            rep.check(False, "wrong fingerprint refused", "call unexpectedly succeeded")
        except ToolError as exc:
            rep.ok("wrong fingerprint refused", str(exc)[:80])
        t = await alice.call("omemo_set_trust", jid=bob.jid, device_id=bob_dev["device_id"],
                             trust="trusted", fingerprint=status["bob"]["fingerprint"])
        rep.check(t["trust"] == "trusted", "alice marks bob's device trusted")

        print("\n== 4. one-to-one encrypted chat")
        m = secret("alice-to-bob")
        r = await alice.call("send_message", to=bob.jid, body=f"hi bob, the code is {m}")
        rep.check(r["encrypted"], "alice -> bob sent encrypted"); ids.append(r["id"]); secrets_sent.append(m)
        got = await recv(bob, m, from_jid=alice.jid)
        rep.check(got["encrypted"] and got["omemo"]["fingerprint"] == status["alice"]["fingerprint"],
                  "bob decrypts it", f"sender fp verified, body={got['body']!r}")
        m = secret("bob-to-alice")
        r = await bob.call("send_message", to=alice.jid, body=f"got it, reply {m}")
        ids.append(r["id"]); secrets_sent.append(m)
        got = await recv(alice, m, from_jid=bob.jid)
        rep.check(got["encrypted"] and got["omemo"]["trust"] == "trusted",
                  "alice decrypts bob's reply", "sender device is the one alice verified")
        m = secret("carol-to-dave")
        r = await carol.call("send_message", to=dave.jid, body=f"no roster needed: {m}")
        ids.append(r["id"]); secrets_sent.append(m)
        got = await recv(dave, m, from_jid=carol.jid)
        rep.check(got["encrypted"], "carol -> dave (not contacts) decrypted")

        await carol.stop()
        m = secret("offline-for-carol")
        r = await alice.call("send_message", to=carol.jid, body=f"while you were away: {m}")
        ids.append(r["id"]); secrets_sent.append(m)
        await asyncio.sleep(2)
        await carol.start()
        st2 = await carol.call("omemo_status")
        rep.check(st2["device_id"] == status["carol"]["device_id"],
                  "carol restarts with the same OMEMO identity", f"device {st2['device_id']}")
        got = await recv(carol, m, from_jid=alice.jid, timeout=45)
        rep.check(got["encrypted"] and got.get("delayed"), "carol decrypts the offline message",
                  "delivered from ejabberd offline storage")

        print("\n== 5. private encrypted group chat")
        room = f"ops-{tag}@conference.{domain}"
        created = await alice.call("create_room", room_jid=room, name=f"Ops {tag}",
                                   invitees=[bob.jid, carol.jid, dave.jid], reason="project sync")
        rep.check(created["created"] and created["config"].get("muc#roomconfig_membersonly")
                  and created["config"].get("muc#roomconfig_whois") == "anyone",
                  "alice creates a members-only, non-anonymous room", room)
        for a in (bob, carol, dave):
            inv = await until(lambda a=a: _invites(a, room))
            rep.check(inv["from"] == alice.jid, f"{a.name} receives the invitation", f"reason={inv['reason']!r}")
        await bob.call("accept_room_invitation", room_jid=room, nick="bob")
        await carol.call("accept_room_invitation", room_jid=room, nick="carol")
        rep.ok("bob and carol accept and join")
        await dave.call("decline_room_invitation", room_jid=room, reason="busy right now")
        decl = await until(lambda: _declines(alice, room))
        rep.check(decl["from"] == dave.jid and decl["membership_revoked"],
                  "alice is told dave declined; his membership is revoked", f"reason={decl['reason']!r}")
        members = await alice.call("list_room_members", room_jid=room)
        rep.check(sorted(members["member"]) == sorted([bob.jid, carol.jid]),
                  "room members are exactly bob + carol", str(members["member"]))

        for sender, receivers in ((alice, (bob, carol)), (bob, (alice, carol)), (carol, (alice, bob))):
            m = secret(f"group-from-{sender.name}")
            r = await sender.call("send_room_message", room_jid=room, body=f"[{sender.name}] {m}")
            rep.check(r["encrypted"] and sender.jid not in r["recipients"],
                      f"{sender.name} sends encrypted group message", f"encrypted for {r['recipients']}")
            ids.append(r["id"]); secrets_sent.append(m)
            for rcv in receivers:
                got = await recv(rcv, m, room=room)
                rep.check(got["encrypted"] and got["nick"] == sender.name and not got.get("decrypt_error"),
                          f"{rcv.name} decrypts {sender.name}'s group message")
        dave_msgs = await dave.call("search_messages", query=tag, room=room)
        rep.check(dave_msgs["count"] == 0, "dave (declined) received nothing from the room")

        await alice.call("invite_to_room", room_jid=room, jid=dave.jid, reason="we need you after all")
        await until(lambda: _invites(dave, room))
        await dave.call("accept_room_invitation", room_jid=room, nick="dave")
        rep.ok("alice pulls dave back in; dave accepts")
        await asyncio.sleep(1)
        m = secret("group-after-dave-joined")
        r = await alice.call("send_room_message", room_jid=room, body=f"welcome dave: {m}")
        rep.check(dave.jid in r["recipients"], "next group message is encrypted for dave too",
                  str(r["recipients"]))
        ids.append(r["id"]); secrets_sent.append(m)
        for rcv in (bob, carol, dave):
            got = await recv(rcv, m, room=room)
            rep.check(got["encrypted"], f"{rcv.name} decrypts it")

        # Positive control for the server scan: one deliberately plaintext message.
        control = f"PLAINTEXT-CONTROL-{tag}"
        r = await alice.call("send_message", to=bob.jid, body=control, encrypt=False)
        rep.check(not r["encrypted"], "control message sent in plaintext (encrypt=false)")
        await recv(bob, control, from_jid=alice.jid)

        if ssh:
            print("\n== 6. what did the server see?")
            await asyncio.sleep(2)
            scan = server_scan(ssh, secrets_sent + [control], ids)
            rep.check(bool(scan["hits"][control]), "scanner finds the plaintext control message on the server",
                      f"found in {scan['hits'][control]}")
            leaked = {k: v for k, v in scan["hits"].items() if k != control and v}
            rep.check(not leaked, f"none of the {len(secrets_sent)} OMEMO secrets appear anywhere on the server",
                      f"scanned DB tables, files and container logs ({scan['archive_rows']} archived stanzas)"
                      if not leaked else str(leaked))
            enc = [mid for mid, v in scan["by_id"].items() if v["omemo_encrypted"]]
            rep.check(len(enc) == len(ids),
                      "every encrypted message is archived only as an OMEMO <encrypted> envelope",
                      f"{len(enc)}/{len(ids)} message ids")
            sample = next(iter(scan["by_id"].values()))["sample"]
            print(f"\n  server's view of one message:\n    {sample} …")
    finally:
        await asyncio.gather(*(a.stop() for a in agents.values()), return_exceptions=True)
    return rep


async def _requests(agent: Agent) -> list[dict[str, Any]]:
    return (await agent.call("list_contact_requests"))["requests"]


async def _sub_is(agent: Agent, jid: str, sub: str) -> bool:
    e = await roster_entry(agent, jid)
    return bool(e and e["subscription"] == sub)


async def _settled(agent: Agent, jid: str) -> dict[str, Any] | None:
    e = await roster_entry(agent, jid)
    return e if e and not e["pending_out"] else None


async def _invites(agent: Agent, room: str) -> dict[str, Any] | None:
    inv = await agent.call("list_room_invitations")
    return next((i for i in inv["invitations"] if i["room"] == room), None)


async def _declines(agent: Agent, room: str) -> dict[str, Any] | None:
    inv = await agent.call("list_room_invitations")
    return next((d for d in inv["declined_by_invitees"]
                 if d["room"] == room and d["membership_revoked"]), None)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ssh", help="user@host of the ejabberd Docker host (enables the server-side scan)")
    ap.add_argument("--report", type=Path, default=SECRETS / "omemo-e2e-report.json")
    args = ap.parse_args()
    log_dir = SECRETS / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    try:
        rep = asyncio.run(scenario(args.ssh, log_dir))
    except Exception as exc:  # noqa: BLE001
        print(f"\nFAILED: {type(exc).__name__}: {exc}\n(server logs: {log_dir})")
        sys.exit(1)
    passed = sum(s["ok"] for s in rep.steps)
    args.report.write_text(json.dumps(rep.steps, indent=2, ensure_ascii=False))
    print(f"\nALL {passed} CHECKS PASSED in {time.monotonic() - started:.0f}s  (report: {args.report})")


if __name__ == "__main__":
    main()
