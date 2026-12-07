# xmpp-mcp

An MCP server that lets an LLM operate over XMPP — direct and group chat with
**OMEMO end-to-end encryption (XEP-0384)**, contact requests and room
invitations, roster/presence, service discovery, **XEP-0258 security labels** (Isode
M-Link), full **XEP-0060 pubsub + XEP-0004 data forms**, plus admin over the
Openfire REST API plugin.

Targets two XMPP server products in particular: **Openfire** (open-source) and
**Isode M-Link** (commercial, military-grade). The core messaging surface is
RFC 6120/6121 so it also works against ejabberd, Prosody, etc.

## Stack & layout

Python 3.11+ • FastMCP (`fastmcp` ≥ 2.0; 4.x works) • slixmpp (1.15+) •
slixmpp-omemo 2.2 (python-omemo, oldmemo/twomemo) • httpx • pydantic-settings.

```
src/xmpp_mcp/
  __init__.py
  __main__.py            # `python -m xmpp_mcp` entry; PyInstaller entry too
  server.py              # FastMCP app, lifespan, tool registration, main()
  config.py              # pydantic-settings Settings (XMPP_* + OPENFIRE_*)
  xmpp_client.py         # slixmpp ClientXMPP wrapper, inbox deque + in-order
                         #   rx worker (OMEMO decrypt), contact requests,
                         #   room invites/create, pubsub event buffer
  omemo.py               # XEP-0384: JSON-file Storage, XEP_0384Impl plugin
                         #   (btbv/manual trust), fingerprint formatting
  data_forms.py          # XEP-0004 DataForm / FormField TypedDicts;
                         #   parse_form, build_form_element, build_submit_form
  security_labels.py     # XEP-0258 catalog fetch + label builder (M-Link)
  pubsub.py              # PubSubClient — async wrapper over slixmpp xep_0060
  mam.py                 # MAMClient — XEP-0313 archive queries (xfail on this lab,
                         #   see gotcha #16)
  openfire_admin.py      # Openfire REST API client (httpx)
  identity.py            # XMPP_IDENTITY "[from: who | agent]" body header:
                         #   stamp on send, parse → sender_identity/agent
  channel.py             # XMPP_CHANNEL: Claude Code channel push (wraps the
                         #   stdio write stream; XMPPClient.add_listener feed)
  heartbeat.py           # channel mode: .xmpp-heartbeat.json every 20s for the
                         #   operator supervisor (start-operator.sh --ensure)
  provision.py           # `python -m xmpp_mcp setup`: TOFU cert pin, XEP-0077
                         #   self-registration, ~/.xmpp-mcp/account.json
                         #   (XMPP_ACCOUNT_FILE), operator folder, claude mcp
                         #   add, ~/.claude settings/CLAUDE.md, supervisor;
                         #   --no-operator [--mcp-dir]: Basic setup (account +
                         #   one listening agent, docs/LISTENER.md)
  tools/
    __init__.py          # CTX_* keys, get_xmpp / get_settings / get_openfire
    messaging.py         # send_message, get_recent_messages, search_messages
    muc.py               # join_room, leave_room, send_room_message, ...
    presence.py          # set_presence, get_roster, add/remove_contact + resource
    disco.py             # discover_features, list_security_labels + resource
    pubsub.py            # 23 pubsub tools (see "Pubsub surface" below)
    mam.py               # mam_query — XEP-0313 historical room queries
    omemo.py             # omemo_status, omemo_list_devices, omemo_set_trust
    admin.py             # Openfire of_* tools

docs/LISTENER.md         # Basic setup: the listening agent's instructions
                         #   (wait_for_messages loop); setup copies it to
                         #   <mcp-dir>/XMPP_LISTENER.md
docs/operator/           # operator ("switchboard") mode: one channel-mode
                         #   session routes XMPP to local sessions; templates,
                         #   start-operator.sh/.ps1 (keeps it running)
deploy/ejabberd-e2e/     # OMEMO lab: production-shaped ejabberd for a remote
  deploy.py              #   Docker host over SSH (lab CA, STARTTLS required,
  ejabberd.yml           #   MAM on); writes .secrets/env/<user>.env per account
  docker-compose.yml     #   (.secrets/ is gitignored: CA key, passwords, stores)
  ensure-up.sh           # boot/2-min watchdog (systemd timer) for the container

tests/                   # unit tests (no network)
  test_config.py
  test_data_forms.py
  test_search_inbox.py
  test_security_labels.py
  test_openfire_admin.py
  test_pubsub_events.py
  test_channel.py            # channel event mapping, queue/ready, capability
  test_identity.py           # identity header, contact-request note, instructions
  test_reconnect.py          # auto-reconnect, capped backoff, room rejoin
  test_provision.py          # setup: fake STARTTLS server (pin, repin, IBR)
  test_start_operator.py     # start-operator.sh vs a fake claude in tmux/screen
  test_omemo.py              # storage, trust modes, encrypt policy, inbound
                             #   decrypt pipeline, invites/declines, requests
  test_xmpp_client.py        # opt-in `integration` marker, needs live server

tests/integration/       # docker-based E2E (two labs available — see below)
  conftest.py            # session-scoped openfire fixture (compose up/down)
                         #   + function-scoped mcp / raw_* / seclabel_component
  docker/
    Dockerfile.openfire  # nasqueron/openfire:4.8.1 + REST API plugin + autosetup
    openfire.xml         # <autosetup/> pre-creates bot/alice/bob/carol
    docker-compose.yml   # project name xmpp-mcp-test; exposes 5222/5269/5275/9090
    ejabberd/            # alternative lab — MAM actually works here
      docker-compose.yml # project name xmpp-mcp-ej; same ports + 5280 admin
      ejabberd.yml       # mod_mam, mod_muc with mam=true on every room
  helpers/
    raw_client.py        # RawXMPPClient — slixmpp wrapper for the "other side"
    chat_script.py       # ChatScript — scripted multi-room conversations
    seclabel_component.py # SecurityLabelComponent — XEP-0114 stub of M-Link's
                         #   XEP-0258 catalog (on seclabel.xmpp.test)
  test_smoke.py
  test_messaging_e2e.py
  test_muc_e2e.py
  test_presence_e2e.py
  test_discovery_e2e.py
  test_openfire_admin_e2e.py
  test_chat_search_e2e.py        # scripted chat → search_messages assertions
  test_pubsub_e2e.py             # 15 tests: nodes, forms, raw, events, niche ops
  test_security_labels_e2e.py    # 4 tests vs the XEP-0258 stub component
  test_mcp_wire_e2e.py           # 4 tests over real stdio JSON-RPC to dist\\xmpp-mcp.exe
  test_resilience_e2e.py         # 3 tests — docker pause/unpause survival
  test_llm_driven_e2e.py         # 1 test — real Claude session via Anthropic SDK
                                 #   (opt-in: needs ANTHROPIC_API_KEY)

scripts/                 # one-off demo runners (use the test fixtures + an
  demo_chat_search.py    #   in-process FastMCP Client)
  demo_pubsub_forms.py
  omemo_e2e_verify.py    # 4 xmpp-mcp stdio processes vs the OMEMO lab: 42
                         #   checks + server-side ciphertext-only scan (SSH)
  omemo_agents_demo.py   # 3 real `claude -p` agents, xmpp tools only
```

## MCP tool surface (`pytest`-verified)

**Messaging / MUC / presence / discovery / admin** — see `src/xmpp_mcp/tools/`.

Notably:

- **OMEMO** (`XMPP_OMEMO_ENABLED=true`): `send_message` / `send_room_message`
  take `encrypt: bool | None` (None = encrypt when OMEMO is on). Never falls
  back to plaintext silently — no usable recipient device ⇒ ToolError.
  Inbox records carry `encrypted` and `omemo{device_id,fingerprint,trust}`
  or `decrypt_error`. Group encryption targets occupants' real JIDs ∪
  owner/admin/member lists (room must be non-anonymous).
- `wait_for_messages(timeout_seconds, from_jid?, room?)` — blocking drain;
  the agent-friendly way to converse, and the Basic setup's receive loop
  (`docs/LISTENER.md`, timeout 600). Woken by an `asyncio.Event` pulsed on
  every inbox append / invite / contact request / decline. Unfiltered, a new
  contact request / invitation / decline also ends the wait and is returned once
  in `events` (`XMPPClient._new_events` / `take_events`).
- Contact requests: `add_contact` sends `subscribe`; with
  `XMPP_AUTO_AUTHORIZE=false` inbound requests queue for
  `list/accept/decline_contact_request`. A reciprocal request (we asked first)
  is auto-approved.
- Rooms: `create_room` (members-only, whois=anyone, persistent, non-public),
  `invite_to_room` (grants `member` then mediated invite),
  `list/accept/decline_room_invitation`. A decline revokes membership that
  our own invite granted.
- `search_messages(query?, room?, participant?, since?, limit?)` — non-destructive
  search over the inbox. Powers "who said X about Y" workflows. Inbox records
  carry `room` and `nick` derived fields for clean filtering.

### Pubsub surface (23 tools — full XEP-0060 coverage)

| Area | Tools |
|---|---|
| Nodes | `pubsub_list_nodes`, `pubsub_create_node` (with optional `config_values`), `pubsub_delete_node` |
| Config | `pubsub_get_node_config`, `pubsub_configure_node` |
| Forms | `pubsub_publish_form_template`, `pubsub_submit_form`, `pubsub_read_forms`, `pubsub_get_item` |
| Raw payloads | `pubsub_publish_raw`, `pubsub_get_items_raw`, `pubsub_get_item` (auto-detects form vs raw) |
| Item ops | `pubsub_retract_item`, `pubsub_purge_node` |
| Subscriptions | `pubsub_subscribe`, `pubsub_unsubscribe`, `pubsub_list_subscriptions`, `pubsub_list_node_subscriptions`, `pubsub_get_subscription_options` (incl. `defaults=True`), `pubsub_set_subscription_options` |
| Affiliations | `pubsub_list_my_affiliations`, `pubsub_list_node_affiliations`, `pubsub_set_affiliations` |
| **Live events** | `pubsub_get_recent_events(node?, kind?, limit?)` — drains buffered pubsub-event notifications captured by slixmpp handlers; required for "react to new fills" workflows |

All form payloads exchange the `DataForm` shape from `xmpp_mcp.data_forms`
(`{type, title?, instructions?, fields[]}`) — never raw XML in the API. The
escape hatch is `pubsub_publish_raw` / `pubsub_get_items_raw` for non-form
items (PEP, ATOM, JSON-in-pubsub).

## Running

```powershell
# install
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"

# unit tests (fast, no network) — 63 tests, ~2s
.\.venv\Scripts\python.exe -m pytest -m "not docker and not integration"

# full docker-based E2E suite (boots Openfire) — 52 tests, ~70s
.\.venv\Scripts\python.exe -m pytest -m docker

# wire-protocol tests against the built .exe (subset of docker)
.\.venv\Scripts\pyinstaller.exe xmpp-mcp.spec   # rebuild if stale!
.\.venv\Scripts\python.exe -m pytest -m wire

# bring up the lab — choose the right server for the job
python start-lab.py              # Openfire (legacy, of_* admin works,
                                 #   MAM doesn't — see gotcha #16)
python start-lab-ejabberd.py     # ejabberd 25.04 (MAM works, no Openfire REST,
                                 #   what you want for cross-session history)

# OMEMO lab on a remote Docker host (key must be in ssh-agent)
python deploy/ejabberd-e2e/deploy.py --ssh user@host --domain host.example
python scripts/omemo_e2e_verify.py --ssh user@host     # ~70s, 42 checks
python scripts/omemo_agents_demo.py --ssh user@host    # real agents, costs tokens

# real-LLM tests (opt-in, costs API tokens, needs ANTHROPIC_API_KEY)
$env:ANTHROPIC_API_KEY = "sk-…"
.\.venv\Scripts\python.exe -m pytest -m llm

# everything
.\.venv\Scripts\python.exe -m pytest

# build standalone Windows .exe (no runtime needed on target)
.\.venv\Scripts\pyinstaller.exe xmpp-mcp.spec   # → dist\xmpp-mcp.exe (~32 MB)

# run the server
.\.venv\Scripts\xmpp-mcp.exe                    # stdio MCP transport
python -m xmpp_mcp                              # same thing from source

# lab demos
python scripts\demo_chat_search.py              # multi-room chat + search_messages
python scripts\demo_pubsub_forms.py             # publish form, 3 fills, read back
```

Required env vars: `XMPP_JID`, `XMPP_PASSWORD`. Optional: `XMPP_HOST`,
`XMPP_PORT`, `XMPP_TLS_INSECURE`, `XMPP_CA_FILE`, `XMPP_NICK`,
`XMPP_AUTO_AUTHORIZE`, `XMPP_OMEMO_ENABLED` / `_STORE` / `_TRUST` / `_REQUIRE`, `OPENFIRE_BASE_URL` +
`OPENFIRE_ADMIN_USER` / `OPENFIRE_ADMIN_PASSWORD` (enables `of_*` tools). See
`.env.example`.

## Architectural conventions

- **All XMPP / Openfire ops raise `XMPPError` / `OpenfireError`** at the
  wrapper layer (`xmpp_client.py`, `pubsub.py`, `openfire_admin.py`). Tools
  catch those and re-raise as `fastmcp.exceptions.ToolError` — anything else
  leaks as an unhelpful stacktrace to the client.
- **Tool modules expose `register(mcp)`** and are wired in `server.py`.
- **Shared state lives in `ctx.lifespan_context`** (keys: `xmpp`, `settings`,
  `openfire`). Helpers in `tools/__init__.py`: `get_xmpp`, `get_settings`,
  `get_openfire` (the last raises a clean ToolError when not configured).
- **DataForm dicts, never raw XML, in MCP responses.** Returning a
  `TypedDict` directly from a FastMCP tool wraps it in a Pydantic root model
  on the client side (non-subscriptable); declare return type as
  `dict[str, Any]` while still building the typed shape internally.

## Gotchas already learned (don't re-discover)

1. **slixmpp `enable_direct_tls` footgun.** When you pin a custom host/port,
   slixmpp's default tries direct TLS on that port *before* STARTTLS. On the
   standard C2S port 5222 the ClientHello bytes hit the server's plain XML
   parser → connection reset, no useful error. Always set
   `xmpp.enable_direct_tls = False` when `XMPP_HOST` is given. (Already
   handled in `XMPPClient.__init__` and `RawXMPPClient.__init__`.)
2. **slixmpp `connect()` signature changed.** 1.15.0 is `connect(host, port)`,
   *not* `connect(address=(host, port))`.
3. **FastMCP banner corrupts stdio.** `create_server().run(show_banner=False)`
   — stdout is reserved for the MCP protocol on stdio transport.
4. **slixmpp double-handler on MUC.** Subscribing to both `message` AND
   `groupchat_message` double-counts every MUC line; subscribe to `message`
   only (it fires for groupchat too).
5. **MUC history on join.** `join_muc_wait(maxstanzas=0)` to opt out — without
   it, every new connection back-fills the inbox with the room's recent
   history and `search_messages` returns duplicates.
6. **slixmpp `pubsub_publish` fires per-item.** For multi-item messages it
   fires once per item with the *full* msg attached every time; dedupe by
   `msg["id"]` to process all items exactly once. (Done in
   `XMPPClient._on_pubsub_items` via `_seen_pubsub_msg_ids`.)
7. **Openfire pubsub default `max_items=1` + `persist_items=false`.** Without
   overriding these at node creation, publishing a second item silently evicts
   the first. The form template vanishes as soon as someone submits. Tests
   that need persistence pass `config_values={"pubsub#persist_items": True,
   "pubsub#max_items": "100"}` to `pubsub_create_node`.
8. **Openfire REST API is disabled by default.** Needs two DB-backed system
   properties: `adminConsole.access.allow-wildcards-in-excludes=true` (the
   actual gate — without it AuthCheckFilter strips the plugin's URL
   exclusions) **and** `plugin.restapi.enabled=true`. Openfire has no
   facility to seed DB-backed system properties at first boot, so the test
   fixture drives the admin-console session form (`tests/integration/conftest.py
   _enable_restapi`). Same handshake is needed for any deployment.
9. **Openfire pubsub purge keeps the last item.** Even after `purge`, one
   "last-published" item may remain (configurable per node). Tests assert
   `count < before and count <= 1`, not strict equality with zero.
10. **Openfire doesn't implement per-node default subscription options.**
    `pubsub_get_subscription_options(defaults=True)` returns a clean
    `ToolError` against Openfire; works against ejabberd / Prosody / M-Link.
11. **Openfire AUTO_SETUP for embedded DB.** The autosetup `<database>` block
    only handles the "standard" (external JDBC) path. For embedded HSQLDB,
    put `<connectionProvider><className>...EmbeddedConnectionProvider</className></connectionProvider>`
    at the **top level** of `<jive>`, alongside `<autosetup>`, not inside it.
    See `tests/integration/docker/openfire.xml`.
12. **Openfire external components need three DB-backed properties.** Same
    enable-handshake as the REST API plugin: `xmpp.component.socket.active=true`,
    `xmpp.component.socket.port=5275`, `xmpp.component.defaultSecret=…`. Set
    in `conftest.py _enable_restapi`. The port doesn't bind until *after*
    these are set, so `_wait_for_tcp(host, 5275)` is required before
    connecting a component.
13. **Async fixture scope vs test loop scope.** pytest-asyncio in auto mode
    runs each test in its own event loop. A `@pytest_asyncio.fixture(scope="session")`
    that connects an XMPP/component over the network ends up with sockets
    registered in the *session* loop — the test's loop won't poll them, so
    every IQ times out. **Function-scope any async fixture that holds a live
    socket.** The seclabel_component fixture is function-scoped for this
    reason (slow but correct).
14. **slixmpp reconnect backoff is exponential and uncapped at the test level.**
    `reschedule_connection_attempt` does `_connect_loop_wait = min(300, n*2+1)`
    so a 7-second Openfire restart can land in a 15–31s wait window. The bot
    *will* reconnect, just not quickly. The resilience tests use
    `docker pause`/`unpause` instead — TCP preserved, no backoff involved.
    For production fast-reconnect, override `reschedule_connection_attempt`
    to cap the wait at a few seconds.
15. **FastMCP wire transport keeps subprocess alive by default.**
    `StdioTransport(..., keep_alive=True)` (the default) preserves the
    subprocess between `async with Client(...)` blocks. Pass `keep_alive=False`
    in test fixtures so each test gets a clean subprocess.
16. **Openfire Monitoring plugin 2.6.1 silently drops MUC MAM queries in
    this lab.** With every documented property set (`conversation.metadataArchiving`,
    `messageArchiving`, `roomArchiving`, `roomArchivingStanzas` all true, room
    created via REST with `logEnabled=true`), MAM IQs addressed to a room JID
    time out with no server response. Wire/disco shows `urn:xmpp:mam:2`
    supported, the IQ format is correct, but no `<result>`/`<fin>` ever comes
    back. Sometimes returns 404 "archive not found" instead. The
    `mam_query` tool is correctly wired — **the workaround is the ejabberd lab**
    (`python start-lab-ejabberd.py`), where MAM returns results immediately.
17. **`failed_auth` fires per-mechanism; use `failed_all_auth` instead.**
    slixmpp tries SASL mechanisms in order (SCRAM-SHA-1 → X-OAUTH2 → PLAIN
    typically) and fires `failed_auth` after each one. Treating the first
    failure as final tears down the connection mid-fallback — ejabberd's
    SCRAM-SHA-1 channel-binding rejects slixmpp's `c=y,,` flag, then PLAIN
    succeeds, but the disconnect cancels everything. Hook `failed_all_auth`
    (post-exhaustion) instead.
18. **SASL over plain TCP requires explicit opt-in.** slixmpp refuses PLAIN
    and SCRAM-SHA-1 over unencrypted streams by default. The ejabberd lab
    serves SASL on plain 5222 (no TLS configured), so the bot has to set
    `self.xmpp["feature_mechanisms"].unencrypted_plain = True` and
    `unencrypted_scram = True`. Gated on `XMPP_TLS_INSECURE=true` so it's
    lab-only behaviour, never production.
19. **ejabberd `auth_password_format: scram` + `ejabberdctl register`** —
    works. The CLI accepts plaintext passwords and the server stores the
    SCRAM-derived secrets internally. No special bootstrap needed beyond
    `ejabberdctl register <user> <domain> <password>`.

20. **slixmpp stanza iteration has a shared cursor.** `for x in stanza:`
    stores its index *on the stanza object*. xep_0060 iterates
    `msg['pubsub_event']['items']` while firing `pubsub_publish` per item;
    a handler that iterates the same object resets the cursor → xep_0060
    loops forever (event loop wedged, every timeout dead). Only bit once
    notifications lacked an `id` (ejabberd PEP) so the msg-id dedupe stopped
    masking it. Iterate a snapshot: `list(items.iterables)`.
21. **ejabberd stamps PEP notifications for *explicit* subscriptions with
    `from=pubsub.<domain>`** — the node owner is lost. slixmpp-omemo would file
    them as the component's device list; `XEP_0384Impl._on_device_list_update`
    drops device lists from JIDs without a localpart, and `_omemo_encrypt`
    force-downloads device lists of non-mutual recipients (and of anyone with
    no known device — the PEP push lags right after a new subscription).
22. **`message` event fires only for stanzas with `<body>`.** MUC declines and
    OMEMO key-transport/heartbeat messages have none → raw `Callback`
    handlers (`StanzaPath('message/muc/decline')`, `MatchXPath(...axolotl}encrypted)`).
23. **xep_0045 `groupchat_decline` never fires for clients** (checks
    `msg['from'] in self.rooms.keys()`, but `rooms` is keyed by `pfrom`).
24. **ejabberd mediated invites also carry `<x xmlns='jabber:x:conference'>`**,
    so xep_0249's `groupchat_direct_invite` fires for them too — skip it when a
    muc#user `<invite>` is present, else the record loses the real inviter.
25. **New MUC rooms are locked until configured**; `join_muc_wait` also waits
    for the subject and can stall. `create_room` uses a presence-only join
    (`_join_wait_presence`) and reads status 201 to know it created the room.
26. **OMEMO group chat needs a non-anonymous room** (decrypt maps the
    occupant nick → real JID) and members-only is strongly advised.
27. **slixmpp-omemo 2.2 only carries bodies over legacy OMEMO**
    (`eu.siacs.conversations.axolotl`); OMEMO:2 decrypt raises
    NotImplementedError (SCE). Fine for interop — every mainstream client
    speaks legacy OMEMO.
28. **Tool return values must be JSON-serialisable** — slixmpp `JID` objects
    leak out of `get_jid_property`; wrap in `str()`.

29. **ejabberd `new_sql_schema` → `sql_schema_multihost`.** The old option is
    deprecated (auto-mapped with a warning), but simply deleting it flips an
    existing SQLite DB to the old single-host schema → every roster/archive
    query fails with "Database failure". Replace it, never just remove it.

30. **Channel push needs the raw stdio write stream.** MCP SDK v2 has no
    long-lived session object to `send_notification` on, so `channel.install`
    wraps `fastmcp.server.mixins.transport.stdio_server` and sends
    `SessionMessage(JSONRPCNotification(method="notifications/claude/channel"))`
    into its write stream once a FastMCP middleware sees the first
    post-`initialize` request. Meta keys must be `[A-Za-z0-9_]` or Claude Code
    drops them.
31. **Claude Code channel launch conditions.** (a) A `claude` started from inside
    another Claude Code session (inherits `CLAUDE_CODE_CHILD_SESSION`/`CLAUDECODE`)
    says "Channels are not currently available" — launch with a clean env.
    (b) Without `MCP_PROTOCOL_NEGOTIATION=legacy`, `/mcp` reports "this
    connection's protocol version has no channel delivery path". (c) The
    `--dangerously-load-development-channels` consent prompt appears on every
    launch. (d) Interactive sessions only — not `claude -p` / the SDK.
32. **MUC metadata is never OMEMO-encrypted.** Room JID, name, description and
    invitation `reason` are stored in plaintext by the server (seen in
    ejabberd's `muc_room` and `archive` tables). Room tool descriptions warn;
    keep secrets in message bodies only.
33. **Tool param names**: room tools take `room_jid` (not `room`);
    `get_recent_messages(limit<=200)`.

34. **Sender identity lives in the body, not a stanza element.** slixmpp-omemo
    only encrypts `<body>`, so `XMPP_IDENTITY` rides as the first body line
    `[from: who | agent]` (encrypted) and is stripped on receipt. Plain XMPP
    clients just show the line. Self-asserted — JID + OMEMO trust authenticate.

35. **slixmpp 1.17 never reconnects by itself** — `connection_lost` only fires
    `disconnected`. `XMPPClient._on_disconnected` schedules one `_reconnect`
    (skipped before first login and during `stop()`), the reschedule backoff is
    capped (`RECONNECT_MAX_WAIT_SEED`), and `_on_session_start` rejoins rooms.
36. **Claude Code registers its channel handler a moment after the MCP
    handshake.** Pushes sent right away (e.g. offline messages flushed at login)
    are dropped silently → `ChannelPusher(ready_grace=3.0)`.
37. **`DISABLE_TELEMETRY` / `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` switch
    channels off** (feature flag not fetched; debug log: "channels feature is not
    currently available"). `docs/operator/start-operator.sh` / `.ps1` unset them
    plus inherited `CLAUDE*` vars for the operator only.
38. **Docker ports bound to a VPN address fail at boot** if the container starts
    before the interface exists, and Docker never retries a failed start.
    `deploy.py` installs `ensure-up.sh` on a systemd timer (cron fallback) that
    waits for the address and (re)starts the container.
39. **Claude Code never restarts a dead stdio MCP server** (`/mcp` lists it as
    failed; the agent can't reconnect it, and in auto mode it may not relaunch its
    own session). So channel mode writes `.xmpp-heartbeat.json` (cwd = operator
    folder, every 20 s; `heartbeat.py`) and `start-operator.sh --ensure`, run
    every minute by launchd/cron, restarts the session after 90 s of silence.
    In-process, `_health_loop` pings the server every 60 s and `abort()`s a
    half-open socket so the normal reconnect path takes over.
40. **Claude Code's "trust this folder" menu can default to "No, exit"** (seen
    for a new folder); a blind Enter quits. `start-operator.sh` presses Down
    until the highlighted line is "Yes, I trust this folder", then Enter.
41. **A pinned server certificate isn't self-signed** (the lab sends only its
    leaf), so OpenSSL rejects it as a trust anchor unless
    `VERIFY_X509_PARTIAL_CHAIN` is set; `XMPPClient` sets it whenever
    `XMPP_CA_FILE` is given (a CA file keeps working; hostname/expiry still
    checked). Python 3.13+ can see the chain and setup pins a sent root instead.
42. **Self-registration in the lab ejabberd** is `mod_register` with
    `ip_access: register_from` (private networks only), `password_strength: 64`
    and `registration_timeout: 60`. Docker's userland proxy makes every client
    look like one bridge IP, so the timeout is effectively global. Apply config
    changes with `ejabberdctl reload_config` (no restart; it does restart
    mod_pubsub). A rejected reload keeps the old config running but leaves the
    bad file on disk, so fix it at once or the next container start fails.
    `mod_register`'s `welcome_message` takes a map, never a string.
43. **`--dangerously-load-development-channels` is variadic** (seen in 2.1.311
    and 2.1.336): words after it are read as more channel entries, so a prompt
    there is swallowed (2.1.336: "entries must be tagged", exit 1). Put the
    prompt after `--`: `claude --dangerously-load-development-channels server:xmpp -- "$PROMPT"`.
44. **macOS `/bin/bash` is 3.2** (launchd runs the start script with it): under
    `set -u` an empty array `"${A[@]}"` is "unbound variable". Use
    `${A[@]+"${A[@]}"}`. `tests/test_start_operator.py` runs the script with
    `/bin/bash`.
45. **The multiplexer doesn't pass our environment through.** tmux gives a new
    session the tmux *server's* environment (so `start-operator.sh` passes PATH
    and CLAUDE_CONFIG_DIR via `env`), and screen resets `HOME` to the passwd
    home, so a fake `HOME=` test still runs the operator with the real
    `~/.claude` (use CLAUDE_CONFIG_DIR, or register in the real config).
46. **`claude mcp get/list` start the server for a health check**: in an
    operator folder that writes `.xmpp-heartbeat.json` (connected, but
    `channel_ready: false`), so a heartbeat file alone doesn't prove the
    operator's own xmpp-mcp is up.
47. **XEdDSA 1.2.0's macOS x86_64 wheel is broken** (`_libxeddsa.abi3.so` not
    linked to libxeddsa: "symbol not found … _XEDDSA_VERSION_MAJOR"). setup's
    `check_runtime` catches it; INSTALL.md §2 has the source rebuild.

## Test markers

- `not docker and not integration` → fast unit tests, no network/Docker
- `docker` → boots Openfire container; superset of `wire`
- `wire` → drives `dist\xmpp-mcp.exe` over real MCP stdio JSON-RPC (subset of `docker`)
- `llm` → real Claude session via Anthropic SDK (needs `ANTHROPIC_API_KEY`)
- `integration` → opt-in connect/disco test against a user-provided server

## Test fixture conventions

- Session-scoped `openfire` fixture handles compose up/down, the REST-API
  enable handshake (sets *5* DB-backed system properties — REST API, wildcard
  exclusions, external components on 5275), and pre-creates three
  persistent rooms (`r1`/`r2`/`r3`).
- Function-scoped `mcp` fixture builds a fresh `create_server()` per test
  and yields an in-process `fastmcp.Client` connected as `bot`.
- Function-scoped `raw_alice` / `raw_bob` / `raw_carol` fixtures connect
  raw slixmpp clients for the "other side" of conversations.
- Function-scoped `seclabel_component` fixture spins up a XEP-0258 stub on
  `seclabel.xmpp.test` (function-scoped on purpose — see gotcha #13).
- `temp_node` fixture in `test_pubsub_e2e.py` creates a uniquely-named node
  and cleans it up around each test.

## Known limitations / non-goals

- **PEP-typed wrappers** (XEP-0163 `user_avatar` / `user_nick` / `user_tune`):
  not exposed. Plain pubsub at a user's bare JID works today (pass
  `service=<user-jid>`).
- **Pending-subscription approve/deny** (XEP-0060 §9.5): not exposed; only
  relevant for nodes with `access_model=authorize`.
- **XEP-0248 collection-node child/parent management**: collection nodes can
  be created (`pubsub#node_type=collection`), but explicit child-membership
  tools aren't exposed.
- **Publish preconditions / publish-options form** (XEP-0060 §7.1.5):
  not exposed.
- **XEP-0313 MAM (Message Archive Management)**: `mam_query` tool exists and
  the wiring is correct, but Openfire Monitoring 2.6.1 silently fails the
  requests (see gotcha #16). Live in-memory `search_messages` is the reliable
  path. Buffer size is `XMPP_INBOX_SIZE` (default 500, sliding window).
- **TLS hardening in the lab**: lab Openfire speaks STARTTLS with a
  self-signed cert and the test env sets `XMPP_TLS_INSECURE=true`. Production
  deployments should leave it `false`.
- **Single bot account per MCP server instance.** Multi-tenant is out of
  scope — run separate instances per identity if needed (each with its own
  `XMPP_OMEMO_STORE`).
- **OMEMO scope**: message bodies only (no OMEMO-encrypted file transfer /
  aesgcm:// uploads); MAM-fetched history is not decrypted (ratchet state
  moves forward); `mam_query` returns ciphertext stanzas' fallback text.
