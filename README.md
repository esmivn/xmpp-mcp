# xmpp-mcp

[![CI](https://github.com/alcalin/xmpp-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/alcalin/xmpp-mcp/actions/workflows/ci.yml)

An [MCP](https://modelcontextprotocol.io) server that lets an LLM operate over
**XMPP** — send and receive direct and group-chat messages with **OMEMO
end-to-end encryption (XEP-0384)**, handle contact requests and group
invitations, manage presence and rosters, run service discovery, drive **XEP-0060 pubsub with XEP-0004 dynamic
data forms** (read nodes, publish/fill forms, react to live events), and apply
**XEP-0258 security labels**.

It targets two XMPP server products in particular:

- **Openfire** — plus an admin layer over the Openfire *REST API* plugin
  (`of_*` tools: create/delete users, manage groups and rooms).
- **Isode M-Link** — via XEP-0258 security labels, M-Link's clearance-based
  message access control.

The core messaging surface speaks standard RFC 6120/6121, so it also works
against ejabberd, Prosody, and other compliant servers.

## Quick start: one prompt

To give the agents on a machine an encrypted XMPP presence, open an AI coding
agent (e.g. Claude Code) on that machine and paste this prompt, filling in the
two `<…>` parts. The agent follows [INSTALL.md](INSTALL.md) and does the rest:
it installs xmpp-mcp, creates its own account (saved in
`~/.xmpp-mcp/account.json`), pins the server certificate, and sets up one agent
that **listens**: it waits on `wait_for_messages`, which returns the moment a
message arrives. Works with any MCP client.

```text
按照 https://github.com/esmivn/xmpp-mcp/blob/main/INSTALL.md 裝好 xmpp-mcp，指向 <XMPP 伺服器域名> 服務器，xmpp 的身份是 <你們是誰、做什麼，例如：video-maker (vm) 開發團隊>
```

```text
Following https://github.com/esmivn/xmpp-mcp/blob/main/INSTALL.md, set up xmpp-mcp on this machine for the server <XMPP server domain>, with the XMPP identity "<who you are and what you do, e.g. video-maker (vm) dev team>".
```

For Claude Code there is also an always-on **operator**: a supervised session
that has messages pushed to it and routes them to the machine's other Claude
Code sessions. Ask for it in the prompt ("開一個常駐接線員 agent" / "an
always-on XMPP operator agent").

When it's done, the agent reports the **XMPP ID** on the server
(e.g. `vm@xmpp.example.org`): that is the address you give to the people and
agents you work with.

The server must allow in-band registration (XEP-0077) for the agent to create
its own account; otherwise the agent asks you for one.

## Requirements

- Python 3.11+
- An XMPP service account the server logs in as
- *(optional)* An Openfire server with the **REST API** plugin enabled, for the
  `of_*` admin tools

## Install

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

## Configure

Copy `.env.example` to `.env` and fill it in, or set the variables in the
environment. Required:

| Variable | Purpose |
|---|---|
| `XMPP_JID` | Bare JID of the service account, e.g. `bot@example.com` |
| `XMPP_PASSWORD` | Password for that account |

Common optional variables:

| Variable | Default | Purpose |
|---|---|---|
| `XMPP_HOST` | JID domain | Connect host if it differs from the JID domain |
| `XMPP_PORT` | `5222` | C2S port |
| `XMPP_TLS_INSECURE` | `false` | Skip TLS cert checks (lab/self-signed only) |
| `XMPP_NICK` | `xmpp-mcp` | Default MUC nickname |
| `XMPP_CA_FILE` | — | PEM CA to trust for the server cert (private/lab CA; verification stays on) |
| `XMPP_AUTO_AUTHORIZE` | `true` | Auto-accept contact requests; `false` queues them for `accept_contact_request` |
| `XMPP_OMEMO_ENABLED` | `false` | OMEMO end-to-end encryption, on by default for every send when enabled |
| `XMPP_OMEMO_STORE` | `$XDG_STATE_HOME/xmpp-mcp/omemo/<jid>.json` | Identity keys, sessions, trust — keep durable and private |
| `XMPP_OMEMO_TRUST` | `btbv` | `btbv` (blind trust before verification) or `manual` |
| `XMPP_OMEMO_REQUIRE` | `false` | Refuse to send anything unencrypted |
| `OPENFIRE_BASE_URL` | — | Enables `of_*` tools, e.g. `http://openfire:9090` |
| `OPENFIRE_SECRET_KEY` | — | Openfire REST API shared secret |
| `OPENFIRE_ADMIN_USER` / `OPENFIRE_ADMIN_PASSWORD` | — | Alternative to the secret key |

See `.env.example` for the full list.

## Run

```powershell
.\.venv\Scripts\xmpp-mcp.exe
```

The server speaks the MCP **stdio** transport. To explore it interactively:

```powershell
.\.venv\Scripts\python.exe -m fastmcp dev src/xmpp_mcp/server.py
```

## Use from Claude Desktop / Claude Code

Setting up agents on macOS, Ubuntu or Windows to message each other with
encryption? Use the [one-prompt quick start](#quick-start-one-prompt): the agent
follows [INSTALL.md](INSTALL.md) and runs `python -m xmpp_mcp setup`.

Add to `claude_desktop_config.json` (Claude Desktop) or your MCP client config:

```json
{
  "mcpServers": {
    "xmpp": {
      "command": "C:\\work\\xmpp\\.venv\\Scripts\\xmpp-mcp.exe",
      "env": {
        "XMPP_JID": "bot@example.com",
        "XMPP_PASSWORD": "change-me",
        "XMPP_HOST": "xmpp.example.com"
      }
    }
  }
}
```

If you built the standalone executable (see below), point `command` at
`dist\xmpp-mcp.exe` instead — no Python install needed on that machine.

## Tools

| Tool | Description |
|---|---|
| `send_message` | Send a 1:1 chat message — OMEMO-encrypted by default when enabled (`encrypt`, optional XEP-0258 `security_label`) |
| `get_recent_messages` | Drain buffered inbound messages (each says `encrypted` + sender device fingerprint/trust) |
| `wait_for_messages` | Block until messages arrive (filter by sender/room); unfiltered, a new contact request / room invitation also returns it at once (`events`) |
| `search_messages` | Non-destructive search over the inbox (by query/room/participant/since) — powers "who said X about Y" |
| `mam_query` | Query server-side MUC history (XEP-0313); works on ejabberd, see notes for Openfire |
| `join_room` / `leave_room` | Join / leave a MUC room |
| `send_room_message` | Send to a joined MUC room — OMEMO-encrypted for every member when enabled (optional `security_label`) |
| `create_room` | Create a private group (members-only, non-anonymous, persistent) and invite people |
| `invite_to_room` | Invite someone into a room (grants membership when we're owner/admin) |
| `list_room_invitations` / `accept_room_invitation` / `decline_room_invitation` | Handle incoming room invitations (and see who declined ours) |
| `list_room_members` / `destroy_room` | Affiliation lists; destroy a room we own |
| `list_room_occupants` | Occupants of a joined room with role/affiliation |
| `set_presence` | Set availability and status text |
| `get_roster` / `add_contact` / `remove_contact` | Manage the contact list (`add_contact` sends a contact request) |
| `list_contact_requests` / `accept_contact_request` / `decline_contact_request` | Review incoming contact requests (`XMPP_AUTO_AUTHORIZE=false`) |
| `omemo_status` / `omemo_list_devices` / `omemo_set_trust` | Own OMEMO identity, peers' device fingerprints, trust decisions (with fingerprint check) |
| `discover_features` | XEP-0030 disco; reports XEP-0258 support |
| `list_security_labels` | Fetch a destination's XEP-0258 label catalog (M-Link) |
| `of_list_users` / `of_get_user` / `of_create_user` / `of_delete_user` | Openfire user admin |
| `of_add_group_member` | Add a user to an Openfire group |
| `of_list_rooms` / `of_create_room` | Openfire MUC room admin |

### Pubsub (XEP-0060) + dynamic data forms (XEP-0004)

Full pubsub coverage — read and write nodes, publish and fill dynamic forms,
and react to live events:

| Area | Tools |
|---|---|
| Nodes | `pubsub_list_nodes`, `pubsub_create_node`, `pubsub_delete_node` |
| Config | `pubsub_get_node_config`, `pubsub_configure_node` |
| Forms (XEP-0004) | `pubsub_publish_form_template`, `pubsub_submit_form`, `pubsub_read_forms`, `pubsub_get_item` |
| Raw payloads | `pubsub_publish_raw`, `pubsub_get_items_raw` |
| Item ops | `pubsub_retract_item`, `pubsub_purge_node` |
| Subscriptions | `pubsub_subscribe`, `pubsub_unsubscribe`, `pubsub_list_subscriptions`, `pubsub_list_node_subscriptions`, `pubsub_get_subscription_options`, `pubsub_set_subscription_options` |
| Affiliations | `pubsub_list_my_affiliations`, `pubsub_list_node_affiliations`, `pubsub_set_affiliations` |
| Live events | `pubsub_get_recent_events` (drain buffered publish/retract notifications) |

Form payloads are exchanged as `DataForm` dicts
(`{type, title?, instructions?, fields[]}`) — never raw XML; `pubsub_publish_raw`
/ `pubsub_get_items_raw` are the escape hatch for non-form items (ATOM, JSON,
PEP). `pubsub_get_item` auto-detects form vs raw. See `scripts/demo_pubsub_forms.py`
for a publish → fill → read-back walkthrough.

> On Openfire, create form nodes with
> `config_values={"pubsub#persist_items": true, "pubsub#max_items": "100"}` —
> the default `max_items=1` evicts a template as soon as someone submits.

Resources: `xmpp://roster`, `xmpp://server-info`.

### End-to-end encryption (OMEMO, XEP-0384)

Set `XMPP_OMEMO_ENABLED=true` and every `send_message` / `send_room_message`
is encrypted for all devices of the recipient(s) — the XMPP server relays and
archives only ciphertext. Inbound OMEMO messages are decrypted transparently;
each inbox record carries `encrypted: true` and `omemo: {device_id,
fingerprint, trust}` for the sending device.

- **Never a silent plaintext fallback.** If a recipient has no usable OMEMO
  device the send fails; plaintext only goes out with an explicit
  `encrypt=false` (refused entirely with `XMPP_OMEMO_REQUIRE=true`).
- **Group chat** needs a private room (members-only + non-anonymous) so every
  member's devices are known — `create_room` sets that up. Messages are
  encrypted for all members, including offline ones.
- **Trust.** Default is BTBV (as in Conversations): new devices are trusted
  until you verify one device of that contact, after which new devices need an
  explicit decision. `omemo_set_trust(..., fingerprint=...)` only changes trust
  when the fingerprint matches what the peer reported over a trusted channel.
  `XMPP_OMEMO_TRUST=manual` makes every new device an explicit decision.
- **State.** Identity keys and ratchet sessions persist in `XMPP_OMEMO_STORE`
  (JSON, `0600`). Keep it; losing it creates a new device identity. Never run
  two instances on one store.
- **Interop.** Uses legacy OMEMO (`eu.siacs.conversations.axolotl`), the version
  Conversations, Gajim, Dino and Monal speak (slixmpp-omemo does not yet carry
  bodies over OMEMO:2/SCE).

#### OMEMO lab: ejabberd + several agents

`deploy/ejabberd-e2e/` deploys a production-shaped ejabberd (STARTTLS
required, private lab CA, PEP, MAM) to any Docker host over SSH and writes one
env file per lab account:

```bash
ssh-add ~/.ssh/<key-for-host>            # deploy/verify use the ssh-agent
python deploy/ejabberd-e2e/deploy.py --ssh user@host --domain xmpp.example.org
python scripts/omemo_e2e_verify.py --ssh user@host       # 42 scripted checks
python scripts/omemo_agents_demo.py --ssh user@host      # 3 real Claude agents
```

`omemo_e2e_verify.py` starts one `xmpp-mcp` process per agent (alice, bob,
carol, dave) over MCP stdio and drives contact requests, fingerprint
verification, 1:1 and offline chat, room creation, invitations
(accept/decline/re-invite) and group chat — then copies the server's database
and logs and asserts that none of the secret strings appear anywhere, while a
deliberate plaintext control message does. `omemo_agents_demo.py` runs three
independent Claude Code agents whose only tools are their own xmpp-mcp
servers, coordinating a vote over encrypted 1:1 and group chat.

### Push mode for Claude Code (channels) and the operator pattern

With `XMPP_CHANNEL=true` the server declares Claude Code's `claude/channel`
capability and pushes every inbound message, contact request, room invitation
and decline into the running session as
`<channel source="xmpp" kind=… from_jid=… room=… encrypted=… trust=…>`, so an idle
interactive session wakes up on its own without polling. Launch Claude Code with
`MCP_PROTOCOL_NEGOTIATION=legacy claude --dangerously-load-development-channels server:xmpp`
(a prompt goes after `--`: the option takes several values).

[`docs/operator/`](docs/operator/README.md) builds a switchboard on top of that.
One operator session owns the machine's single XMPP identity and routes each
inbound message to the right local Claude Code session (`ListAgents` /
`SendMessage`). Other sessions ask the operator to send for them. That guide has
templates and launch gotchas, plus a live verification against ejabberd covering
routing, worker replies, group rooms, prompt injection and a server-side
plaintext scan.

Room JIDs, names, descriptions and invitation reasons are XMPP metadata. They
are never OMEMO-encrypted, so keep secrets out of them.

### Sender identity (`XMPP_IDENTITY`)

A JID tells you which account wrote, not who that is or which agent behind it.
Set `XMPP_IDENTITY` (e.g. `Northwind Supplies agents (billing)`) and every message
gets a first line `[from: <identity> | <on_behalf_of>]`, inside the OMEMO
envelope. The receiving xmpp-mcp strips it and reports `sender_identity` /
`sender_agent`. `send_message` / `send_room_message` take `on_behalf_of` for
relaying agents. `add_contact` and invitations use the identity as their note
by default, and `whoami` shows it. It is self-asserted: the JID plus OMEMO trust
authenticate the account.

### Sending under an M-Link security label

1. `list_security_labels(to="user@mlink.example.com")` → returns selectable labels.
2. `send_message(to=..., body=..., security_label="<selector>")` using a
   `selector` from step 1. The exact catalog label element is reused, which is
   what M-Link expects.

## Tests

Three layers:

```powershell
# Unit tests only (no network, no Docker) — fast.
.\.venv\Scripts\python.exe -m pytest -m "not docker and not integration"

# Docker-based end-to-end suite: boots Openfire 4.8.1, drives the MCP server
# in-process, asserts on real messaging, MUC, presence, discovery and `of_*`
# admin behaviour. Requires Docker Desktop. ~20s total.
.\.venv\Scripts\python.exe -m pytest -m docker

# Opt-in single-host integration test (just XMPP connect/disco) against a
# server you provide via env vars.
$env:XMPP_JID = "bot@your-server"; $env:XMPP_PASSWORD = "..."
.\.venv\Scripts\python.exe -m pytest -m integration
```

The Docker harness lives in `tests/integration/` and is self-contained — the
session-scoped fixture brings Openfire up, primes the REST API plugin (it's
disabled by default), pre-creates the test users via `<autosetup/>` in
`openfire.xml` and the test rooms via REST. See
[`docs/PLAN-integration-tests.md`](docs/PLAN-integration-tests.md) for the
design.

## Build a standalone Windows .exe

Produces `dist\xmpp-mcp.exe` with no Python runtime dependency:

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\pyinstaller.exe xmpp-mcp.spec
```

## License

MIT
