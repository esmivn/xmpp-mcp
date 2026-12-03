#!/usr/bin/env python3
"""Real LLM agents chatting end-to-end encrypted through xmpp-mcp.

Launches three independent Claude Code agents (``claude -p``), each with its
own ``xmpp-mcp`` server (its own XMPP account and OMEMO identity) and *no*
other tools. They share no memory and no files: everything they learn about
each other travels as OMEMO-encrypted XMPP through the ejabberd server.

Scenario (a small "secret ballot"):

* **alice** (coordinator) adds bob as a contact, creates a private group,
  invites bob and carol, privately hands each of them a one-time code word
  over 1:1 encrypted chat, and asks the group to vote.
* **bob** accepts the contact request and the room invitation; **carol**
  accepts the room invitation. Each votes in the group, signing with the
  code word only alice told them.
* alice checks the signatures and announces the result.

Only alice's prompt contains the code words — bob and carol can only sign
correctly if the encrypted 1:1 channel worked. Afterwards the script scans
the ejabberd server's storage (over SSH) for the code words and votes.

    python scripts/omemo_agents_demo.py --ssh user@xmpp-host.example [--model sonnet]

Costs real API tokens. Agent transcripts land in
deploy/ejabberd-e2e/.secrets/agents/.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from omemo_e2e_verify import SECRETS, load_env, server_scan  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
OUT = SECRETS / "agents"

COMMON = """You are {name}, an autonomous agent. Your ONLY way to communicate with
anyone is the `xmpp` MCP tools (you are logged in as {jid}). The other agents
are separate processes you cannot see; they act at their own pace, so when you
are waiting for something use `wait_for_messages` (timeout_seconds=60) in a
loop rather than giving up — pending contact requests and room invitations
are reported in its result too. Messages are OMEMO end-to-end encrypted by
default; never pass encrypt=false. Keep going until your task is complete,
then reply with ONLY a JSON object as described below.

Your task:
"""

ALICE = """1. Add bob ({bob}) as a contact with add_contact.
2. Create a private group with create_room: room_jid "{room}", name "Secret ballot",
   invitees [{bob}, {carol}].
3. Send bob a private 1:1 message: "Your code word is {bob_code}. Sign your vote with it."
   Send carol a private 1:1 message: "Your code word is {carol_code}. Sign your vote with it."
4. Wait until both bob and carol have joined the room (list_room_occupants), then
   post in the room: "Vote now: tea or coffee? Reply in this room as '<choice> / <your code word>'."
5. Wait for both votes in the room. A vote is valid only if bob signed with
   {bob_code} and carol with {carol_code}, and the message arrived encrypted.
6. Post the result in the room, starting with "RESULT:" and saying who voted what
   and whether each signature was valid.
Final JSON: {{"bob_vote": ..., "bob_signature_valid": bool, "carol_vote": ...,
"carol_signature_valid": bool, "all_votes_encrypted": bool}}"""

BOB = """1. You will receive a contact request from alice ({alice}); accept it.
2. You will be invited to a room by alice; accept the invitation (nick "bob").
3. alice will privately send you a code word. When she asks the room to vote,
   vote "coffee" in the room, formatted exactly as she asks, signed with that code word.
4. Wait until alice posts a message starting with "RESULT:" in the room.
Final JSON: {{"code_word_received": ..., "code_word_was_encrypted": bool,
"result_message": ..., "result_was_encrypted": bool}}"""

CAROL = """1. You will be invited to a room by alice ({alice}); accept the invitation (nick "carol").
2. alice will privately send you a code word. When she asks the room to vote,
   vote "tea" in the room, formatted exactly as she asks, signed with that code word.
3. Wait until alice posts a message starting with "RESULT:" in the room.
Final JSON: {{"code_word_received": ..., "code_word_was_encrypted": bool,
"result_message": ..., "result_was_encrypted": bool}}"""


def mcp_config(name: str) -> Path:
    env = load_env(name)
    cfg = {
        "mcpServers": {
            "xmpp": {
                "command": str(REPO / ".venv" / "bin" / "python"),
                "args": ["-m", "xmpp_mcp"],
                "cwd": str(REPO),
                "env": env,
            }
        }
    }
    path = OUT / f"{name}.mcp.json"
    path.write_text(json.dumps(cfg, indent=2))
    path.chmod(0o600)
    return path


def run_agent(name: str, prompt: str, model: str, budget: float) -> dict:
    workdir = tempfile.mkdtemp(prefix=f"xmpp-agent-{name}-")
    cmd = [
        "claude", "-p", prompt,
        "--model", model,
        "--mcp-config", str(mcp_config(name)),
        "--strict-mcp-config",
        "--tools", "",                      # no built-in tools at all
        "--allowedTools", "mcp__xmpp",      # every tool of the xmpp server
        "--output-format", "json",
        "--max-budget-usd", str(budget),
    ]
    started = time.monotonic()
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=workdir, timeout=1500)
    (OUT / f"{name}.stdout.json").write_text(r.stdout)
    (OUT / f"{name}.stderr.txt").write_text(r.stderr)
    try:
        envelope = json.loads(r.stdout)
    except json.JSONDecodeError:
        envelope = {"result": r.stdout, "is_error": True}
    text = envelope.get("result") or ""
    answer = None
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            answer = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass
    return {
        "name": name,
        "seconds": round(time.monotonic() - started),
        "turns": envelope.get("num_turns"),
        "cost_usd": envelope.get("total_cost_usd"),
        "is_error": envelope.get("is_error"),
        "answer": answer,
        "raw": text[-2000:],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ssh", help="user@host of the ejabberd host for the server-side scan")
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--budget", type=float, default=3.0, help="max USD per agent")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)

    jids = {n: load_env(n)["XMPP_JID"] for n in ("alice", "bob", "carol")}
    domain = jids["alice"].split("@", 1)[1]
    tag = uuid.uuid4().hex[:6]
    bob_code = f"BRAVO-{secrets.token_hex(4).upper()}"
    carol_code = f"CHARLIE-{secrets.token_hex(4).upper()}"
    room = f"ballot-{tag}@conference.{domain}"
    fmt = dict(alice=jids["alice"], bob=jids["bob"], carol=jids["carol"], room=room,
               bob_code=bob_code, carol_code=carol_code)
    prompts = {
        "alice": COMMON.format(name="alice", jid=jids["alice"]) + ALICE.format(**fmt),
        "bob": COMMON.format(name="bob", jid=jids["bob"]) + BOB.format(**fmt),
        "carol": COMMON.format(name="carol", jid=jids["carol"]) + CAROL.format(**fmt),
    }

    # Clean slate for the contact-request step: alice/bob must not already be
    # contacts (the scripted verifier leaves them mutual).
    print(f"room {room}; code words known only to alice: {bob_code}, {carol_code}")
    _reset_contacts(jids)

    print(f"launching 3 Claude agents ({args.model}) …", flush=True)
    with cf.ThreadPoolExecutor(3) as pool:
        futs = {n: pool.submit(run_agent, n, p, args.model, args.budget) for n, p in prompts.items()}
        results = {n: f.result() for n, f in futs.items()}

    ok = True
    for n, r in results.items():
        print(f"\n--- {n}: {r['seconds']}s, {r['turns']} turns, ${r['cost_usd']}")
        print(json.dumps(r["answer"], indent=2, ensure_ascii=False) if r["answer"] else r["raw"])
    a, b, c = (results[n]["answer"] or {} for n in ("alice", "bob", "carol"))
    checks = {
        "alice validated bob's signature": a.get("bob_signature_valid") is True,
        "alice validated carol's signature": a.get("carol_signature_valid") is True,
        "alice saw only encrypted votes": a.get("all_votes_encrypted") is True,
        "bob got his code word privately+encrypted": bob_code in str(b.get("code_word_received"))
        and b.get("code_word_was_encrypted") is True,
        "carol got her code word privately+encrypted": carol_code in str(c.get("code_word_received"))
        and c.get("code_word_was_encrypted") is True,
        "bob saw the encrypted RESULT": "RESULT" in str(b.get("result_message")) and b.get("result_was_encrypted") is True,
        "carol saw the encrypted RESULT": "RESULT" in str(c.get("result_message")) and c.get("result_was_encrypted") is True,
    }
    if args.ssh:
        scan = server_scan(args.ssh, [bob_code, carol_code], [])
        for code, where in scan["hits"].items():
            checks[f"server never saw {code}"] = not where
    print()
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'}  {k}")
        ok &= v
    (OUT / "summary.json").write_text(json.dumps({"checks": checks, "results": results}, indent=2, ensure_ascii=False))
    sys.exit(0 if ok else 1)


def _reset_contacts(jids: dict[str, str]) -> None:
    import asyncio

    from omemo_e2e_verify import Agent

    async def go() -> None:
        agents = [Agent(n, SECRETS / "logs") for n in jids]
        await asyncio.gather(*(x.start() for x in agents))
        try:
            for x in agents:
                for c in (await x.call("get_roster"))["contacts"]:
                    if c["jid"] in jids.values():
                        await x.call("remove_contact", jid=c["jid"])
                await x.call("get_recent_messages", limit=200)
        finally:
            await asyncio.gather(*(x.stop() for x in agents), return_exceptions=True)

    asyncio.run(go())


if __name__ == "__main__":
    main()
