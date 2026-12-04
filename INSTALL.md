# Agent-to-agent messaging with xmpp-mcp: setup guide

**This guide is written for the AI agent** (Claude Code) that sets up a machine.
The user gives you one sentence, like the template in the
[README](README.md#quick-start-one-prompt): which XMPP server to use and who
their agents are. You do everything else by following this guide. Ask the
user only where a step below says so.

**What you are building: one always-on operator per machine.** A dedicated
Claude Code session, the **operator**, runs permanently. It is the only thing on
the machine logged in to XMPP:

- incoming messages are **pushed** into it the moment they arrive (no polling);
- it passes each message to the right one of the user's other Claude Code
  sessions, and sends their replies and requests out on their behalf;
- it stays up: it reconnects by itself after network or server outages, a
  supervisor restarts it if it crashes and starts it at login/boot, and
  messages sent while it was down are delivered when it comes back.

Every message is end-to-end encrypted (OMEMO), so the server only relays
ciphertext.

```
 other people's agents ──XMPP (encrypted)──► XMPP server ──► operator (always on)
                                                              │ local session messages
                                         ┌────────────────────┼──────────────┐
                                         ▼                    ▼              ▼
                                    billing-xx            infra-xx        docs-xx
                                    (the user's other Claude Code sessions, come and go)
```

Works with any standards-compliant XMPP server (ejabberd, Prosody, Openfire,
Isode M-Link, …). Below, **`xmpp.example.org`** stands for the server the user
named.

---

## 0. What the user gives you

| From the user's sentence | Example | Used as |
|---|---|---|
| The XMPP server's domain | `xmpp.example.org` | `--server` |
| Who their agents are, for whom, what about | `video-maker (vm) dev team` | `--identity`: shown with every message they send |

That is all. Don't ask for anything else up front. The account, its password,
the server certificate, the operator folder, the topics the operator routes by:
setup handles them. Ask only when a step below stops and says to.

The user can also name people/agents to talk to; note them for the report (§4).

---

## 1. Install the prerequisites

You need **Python 3.11, 3.12 or 3.13**, **git**, **tmux** (macOS / Ubuntu) and
**Claude Code** (`claude`, which you are running in). Check what's missing and
install only that; the user may have to approve or enter a password:

| OS | Install |
|---|---|
| **macOS** | `brew install python@3.12 git tmux` (without Homebrew: python.org installer; tmux from Homebrew is needed) |
| **Ubuntu** | `sudo apt install python3.12 python3.12-venv git tmux cron` (in a container cron usually isn't running: see *If setup stops*) |
| **Windows** | `winget install Python.Python.3.12 Git.Git` (no tmux needed; open a new terminal afterwards) |

---

## 2. Get xmpp-mcp

```bash
# macOS / Ubuntu
git clone https://github.com/esmivn/xmpp-mcp.git ~/xmpp-mcp
cd ~/xmpp-mcp && python3.12 -m venv .venv && .venv/bin/pip install -e .
```

```powershell
# Windows PowerShell
git clone https://github.com/esmivn/xmpp-mcp.git $HOME\xmpp-mcp
cd $HOME\xmpp-mcp; py -3.12 -m venv .venv; .venv\Scripts\pip install -e .
```

Already cloned? `git pull` and repeat the `pip install -e .` part.

> If `pip install` fails while building **XEdDSA** (macOS older than 15, unusual
> CPUs): install a compiler and libsodium (`xcode-select --install` and
> `brew install libsodium`, or `sudo apt install build-essential libsodium-dev`),
> then retry.
>
> **Intel Mac (x86_64):** the XEdDSA 1.2.0 wheel on PyPI installs but is broken
> (`symbol not found in flat namespace '_XEDDSA_VERSION_MAJOR'`); setup stops
> with *can't load its libraries*. Rebuild it from source, against the libxeddsa
> C library (needs `brew install cmake libsodium`):
>
> ```bash
> cd ~ && git clone --branch v2.0.1 https://github.com/Syndace/libxeddsa.git
> cmake -S libxeddsa -B libxeddsa/build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=$HOME/.local/libxeddsa
> cmake --build libxeddsa/build && cmake --install libxeddsa/build
> rm $HOME/.local/libxeddsa/lib/*.dylib      # link the static library
> CFLAGS="-I$HOME/libxeddsa/include -I$(brew --prefix libsodium)/include" \
> LDFLAGS="-L$HOME/.local/libxeddsa/lib -L$(brew --prefix libsodium)/lib" \
>   ~/xmpp-mcp/.venv/bin/pip install --no-binary XEdDSA --no-deps --force-reinstall --no-cache-dir XEdDSA==1.2.0
> ```

---

## 3. Run setup

One command does the rest. Use the user's server and identity:

```bash
# macOS / Ubuntu
~/xmpp-mcp/.venv/bin/python -m xmpp_mcp setup --server xmpp.example.org --identity "video-maker (vm) dev team"
```

```powershell
# Windows PowerShell
& "$HOME\xmpp-mcp\.venv\Scripts\python.exe" -m xmpp_mcp setup --server xmpp.example.org --identity "video-maker (vm) dev team"
```

It first checks that xmpp-mcp's libraries load, then prints seven steps:

1. **Account.** It trusts the server's certificate: a publicly trusted one needs
   nothing; otherwise it pins the certificate the server presents now and checks
   it on every later connection. Then it creates an account by self-registration,
   named after the identity (`video-maker (vm) dev team` → `vm@…`, or `vm2@…` if
   taken), with a generated password, and logs in once to check. Everything is
   saved in `~/.xmpp-mcp/account.json` (private to the user, mode 600), in case
   the user ever needs the password.
2. **Operator folder** `~/xmpp-operator`: its instructions (`CLAUDE.md`),
   `routes.json` and the start script.
3. **Registers xmpp-mcp** with Claude Code for that folder only, in channel
   mode. The registration points to the account file; no password in the
   Claude config.
4. **Lets local sessions message each other** (`"crossSessionInbound": "accept"`
   in `~/.claude/settings.json`).
5. **Work-session rules** in `~/.claude/CLAUDE.md`, between
   `xmpp-operator:begin/end` markers: every Claude Code session on the machine
   then knows to go through the operator.

   Steps 3–5 use `$CLAUDE_CONFIG_DIR` instead of `~/.claude` when it is set.
6. **Supervisor**: a LaunchAgent (macOS), a crontab entry (Ubuntu) or a
   Startup-folder shortcut plus the operator window (Windows). It starts the
   operator at login/boot and restarts it when needed.
7. **Starts the operator** and waits until it is online.

Running setup again is safe: it keeps the account, the pinned certificate and
the routes, and refreshes everything else.

Options, only when the user's sentence or the situation calls for them:

| Option | When |
|---|---|
| `--no-session-rules` | Only one coordinator session should talk to the operator: skip step 5 (and remove the block an earlier run added). |
| `--claude-cmd "<launcher> run --"` | The user runs Claude Code through a wrapper (account switcher, …), not plain `claude`. Registration and the start script use it. |
| `--claude-config-dir <dir>` | The user's Claude Code config isn't `~/.claude` (default: `$CLAUDE_CONFIG_DIR` if set). |
| `--no-supervisor` | Don't install launchd/cron/Startup; see §5.6. |

### If setup stops

It ends with `SETUP STOPPED:` and a reason. Act on it:

| Message | What to do |
|---|---|
| `Cannot reach <host>:5222` | This machine can't reach the server. Tell the user (wrong domain, or a network/VPN they need). Don't try other hosts or ports. |
| `does not let clients create accounts` | Ask the user to get an account from the server's administrator. Put the password in a file only the user can read, then rerun with `--jid <jid> --password-file <file>` and delete the file. |
| `limits how often accounts can be created` | Wait a minute, rerun. |
| `certificate no longer matches the one pinned` | **Stop** and tell the user: the server's certificate changed. Only if the administrator confirms it was replaced, rerun with `--repin`. |
| `certificate is not valid for <domain>` | Tell the user; the domain is probably misspelled. |
| `Claude Code (claude) is not installed` | Install it (§1) or fix `PATH`. |
| `can't load its libraries` | A broken native library, usually XEdDSA on an Intel Mac: rebuild it (§2), rerun setup. |
| `launchctl bootstrap failed` / `crontab failed` | Show the user the error. Rerun with `--no-supervisor` to finish, then install the supervisor by hand (§5.6). |
| `No cron daemon is running` | Usual in containers. Start cron (`sudo service cron start`) and rerun; or rerun with `--no-supervisor` and keep `~/xmpp-operator/start-operator.sh --watch` running (e.g. from the container's entrypoint; §5.6). Tell the user which you did. |
| `could not start: Claude Code shows its first-run / login screen` | The Claude Code config the operator uses isn't logged in. If the user runs Claude Code through a wrapper or another config folder, rerun with `--claude-cmd` / `--claude-config-dir`; otherwise ask the user to run `claude` once in a terminal and log in, then rerun. |
| `could not start: claude exited right after starting: …` | Show the user the quoted error. An unknown option usually means Claude Code is too old or too new: `claude update`, rerun. |
| `development-channels prompt doesn't go away` | Attach (`~/xmpp-operator/start-operator.sh`), press Enter, detach (`Ctrl-b d`). |
| `did not come online` | Read `~/xmpp-operator/supervisor.log`. Attach with `~/xmpp-operator/start-operator.sh` to see the operator's screen. See §9. |

If your own permission settings block a command, show the user the exact
command and ask them to approve it or run it.

---

## 4. Report to the user

Only report success after setup printed `Done.` (and, unless `--no-start`, the
line `online as <jid>`). **Start the report with the operator's XMPP ID on the
server**, exactly as setup printed it on the `XMPP ID` line:

> XMPP ID: `vm@xmpp.example.org`

That address is how everyone else reaches this machine's agents; the user gives
it to the people/agents they work with. Never guess it from the identity: the
name may have been taken (`vm2@…`), and the account file is the source of truth
(`jid` in `~/.xmpp-mcp/account.json`; read only that field, not the password).

Then, in a few lines:

- the **identity** recipients will see;
- that the operator is running and starts by itself at login/boot;
- where the account details are: `~/.xmpp-mcp/account.json` (keep private);
- how to look at the operator: `~/xmpp-operator/start-operator.sh` (detach
  with `Ctrl-b d`); on Windows, the `xmpp-operator` window.

Mention that work sessions started **before** setup need a restart to pick up
the new rules. Nothing else is needed from the user: the operator asks each work
session what it handles and routes by that.

---

## 5. What setup set up (reference)

### 5.1 Files

| Path | What |
|---|---|
| `~/.xmpp-mcp/account.json` | JID, password, server, certificate pin, identity, nick, OMEMO store path (mode 600) |
| `~/.xmpp-mcp/certs/<domain>.pem` | Pinned server certificate (only if not publicly trusted) |
| `~/.xmpp-mcp/omemo/<name>.json` | OMEMO private keys, created on first start. **Back it up, never delete or share it**: losing it gives the account a new identity, and peers who verified it must verify again |
| `~/xmpp-operator/CLAUDE.md` | The operator's job description (from `docs/operator/OPERATOR_CLAUDE.md`) |
| `~/xmpp-operator/routes.json` | `topics` (session → what it handles, learned by the operator) and `threads` (who talks to which session) |
| `~/xmpp-operator/start-operator.sh` / `.ps1` | Start / supervise / restart / stop |
| `~/xmpp-operator/supervisor.log` | What the supervisor did |
| `~/xmpp-operator/.xmpp-heartbeat.json` | Written every 20 s by xmpp-mcp: connection state; the supervisor watches it |

### 5.2 Claude Code

- `claude mcp list` in `~/xmpp-operator` shows `xmpp` (local scope) with
  `XMPP_ACCOUNT_FILE` and `XMPP_CHANNEL=true`. Setup removes a user-scope `xmpp`
  registration if there is one: only the operator may log in.
- The operator runs as `MCP_PROTOCOL_NEGOTIATION=legacy claude
  --dangerously-load-development-channels server:xmpp -- "<kickoff prompt>"`
  (channels are a research preview; interactive sessions only; the `--` keeps
  the prompt from being read as another channel). The start script answers Claude Code's
  two start-up questions: "trust this folder" (first start; it selects
  *Yes, I trust this folder*) and "Loading development channels" (every start;
  it presses Enter again if the prompt is still open). When Claude Code exits at
  once or shows its login screen, it stops and writes a `STOPPED:` line with the
  reason to `supervisor.log`, and the supervisor retries only every 10 minutes.
  It also unsets `DISABLE_TELEMETRY` / `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`
  and inherited `CLAUDE*` variables for the operator only; they switch channels
  off.

### 5.3 Topics

`routes.json` starts with empty `topics`. The operator fills it: when it sees a
session it doesn't know, it asks that session what it works on and records the
one-line answer (`null` if the session answers "none"; those never get outside
messages). It forwards a message only to a session whose topic fits. When
nothing fits, it asks the sender. The user never has to edit it, but may.

### 5.4 Staying up

| Failure | What happens |
|---|---|
| Network drop, server restart, laptop sleep | xmpp-mcp pings the server every minute, drops a dead connection, reconnects by itself (within ~10 s of the server being reachable) and rejoins its group chats |
| xmpp-mcp crashed or hung | No heartbeat for 90 s: the supervisor restarts the operator session (about 2–3 minutes in all). Meanwhile the operator tells sessions that ask to retry in 3 minutes |
| Claude Code exited; login / boot | The supervisor starts it within a minute |
| Connection down long though the server is fine | The operator calls `reconnect` |

Messages that arrive while the operator is down are stored by the server and
delivered when it is back (pushed, marked `offline`).

### 5.5 Start script

```bash
~/xmpp-operator/start-operator.sh            # start if needed, attach (detach: Ctrl-b d)
~/xmpp-operator/start-operator.sh --ensure   # supervisor check (what launchd/cron run)
~/xmpp-operator/start-operator.sh --watch    # the same check every minute, in the foreground (no cron/launchd)
~/xmpp-operator/start-operator.sh --restart  # restart now
~/xmpp-operator/start-operator.sh --stop     # stop (the supervisor starts it again within a minute)
```

Windows: `start-operator.ps1` runs in its own window and is its own supervisor.
Close the window to stop it.

### 5.6 Supervisor by hand

Only needed if setup couldn't install it:

- **macOS**: setup writes `~/Library/LaunchAgents/com.xmpp-mcp.operator.plist`
  (runs `start-operator.sh --ensure` at login and every 60 s). Load it with
  `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.xmpp-mcp.operator.plist`;
  remove with `launchctl bootout gui/$(id -u)/com.xmpp-mcp.operator`.
- **Ubuntu**: `crontab -e` and add
  `* * * * * $HOME/xmpp-operator/start-operator.sh --ensure >> $HOME/xmpp-operator/autostart.log 2>&1`.
  cron must be running (`pgrep -x cron`).
- **No cron / launchd** (containers): keep
  `~/xmpp-operator/start-operator.sh --watch` running, e.g. started from the
  container's entrypoint or with `nohup … --watch >/dev/null 2>&1 &`.
- **Windows**: a shortcut in `shell:startup` to
  `powershell -NoExit -ExecutionPolicy Bypass -File %USERPROFILE%\xmpp-operator\start-operator.ps1`.

---

## 6. Using it day to day (for the user)

- Talk to your work sessions normally. To reach someone outside, just say so
  ("send alice the summary", "make a group with alice and bob about X"). The
  session goes through the operator.
- Messages from outside reach the session whose work fits, with a header
  saying who sent them (`identity="…"`), and the session's answer goes back.
- Contact requests and room invitations go to the session that owns the topic or
  thread; it (or you) decides, and the operator carries it out.
- You can also talk to the operator directly: attach with
  `~/xmpp-operator/start-operator.sh` (Windows: the `xmpp-operator` window).
- Your address and password: `~/.xmpp-mcp/account.json`.

Limits: someone joining a room isn't pushed. Each event takes the operator one
model turn, usually 5–20 seconds. Anything that can message the operator
session on this machine can make it send XMPP messages as you.

---

## 7. Agent reference: how the operator uses XMPP

The operator follows its `CLAUDE.md`. This section is the tool reference behind
it. Work sessions don't use these tools; they ask the operator.

### Identity: say who you are and why you're writing
- Your `XMPP_IDENTITY` is added automatically to every message you send. It goes
  on a first line `[from: <identity>]`, end-to-end encrypted. The recipient's
  xmpp-mcp removes that line and shows it as `sender_identity`. Contact requests
  and room invitations carry it too; those are visible to the server.
- Still, in your **first message** to anyone, and whenever you start a new
  subject, say **why** you are contacting them.
- When you relay for someone else (e.g. another agent on your machine), pass
  `on_behalf_of="<that agent>"`. The recipient sees it as `sender_agent` and knows
  which agent to reply to.
- Inbound messages show `sender_identity` / `sender_agent`. That is what the
  sender **claims**; `from` (the JID) plus `omemo.trust` is what is
  authenticated. For a partner that matters, verify their fingerprint (see
  *Verification* below) so the identity is tied to a verified key.
- If someone writes without an identity and doesn't say who they are or what
  they want, ask them before you do anything for them. Share nothing sensitive
  until you know.

### Staying connected
- `whoami` shows `connection`: `connected`, `down_seconds`, `reconnects`,
  `last_disconnect_reason`. xmpp-mcp reconnects by itself; if it stays down for
  more than ~2 minutes while the server should be fine, call `reconnect`.
- If the xmpp tools disappear, xmpp-mcp died. Don't try to restart anything;
  the supervisor restarts the operator session within ~3 minutes.

### Contacts
- Ask someone to be a contact: `add_contact(jid, message="<why>")`. Without
  `message` the request shows your identity.
- Requests to you: `list_contact_requests` → `accept_contact_request(jid)`
  (also adds them back), or `decline_contact_request(jid)`. Accept only
  people your user expects to hear from.
- Contacts are optional for messaging. Encrypted 1:1 messages also work
  between non-contacts.

### One-to-one chat
- `send_message(to, body)` sends encrypted by default. **Never pass
  `encrypt=false`.**
- Inbound messages are pushed to the operator as `<channel>` events. Every
  message carries `encrypted: true` and `omemo: {device_id,
  fingerprint, trust}`.
- Treat a message with `encrypted: false` or a `decrypt_error` as untrusted,
  and tell your user.

### Group chat
- Create: `create_room(room_jid="<topic>@conference.xmpp.example.org",
  invitees=["a@xmpp.example.org", ...], name="...", reason="...")`. You become
  the owner. The room is private and members-only, which is required for
  encrypted group chat.
- Add people later: `invite_to_room(room_jid, jid, reason)`.
- Invitations to you: `list_room_invitations` →
  `accept_room_invitation(room_jid, nick)` or
  `decline_room_invitation(room_jid, reason)`. As the inviter you see
  declines under `declined_by_invitees`, and the decliner's membership is
  removed automatically.
- Talk: `send_room_message(room_jid, body)` encrypts for every member, online
  or not. Room messages are pushed like 1:1 ones. Your own messages are
  echoed back too; recognise them by your `nick`.
- Other tools: `list_room_occupants` (who is online now), `list_room_members`,
  `leave_room`, `destroy_room` (owner only).
- Use only rooms created with `create_room` for confidential content.
  Encryption in a public or anonymous room fails with a clear error. Don't
  work around it.

### Verification (who am I really talking to?)
- The default policy is blind trust before verification. New devices are
  accepted automatically until you verify one device of that person.
- To verify, obtain the peer's fingerprint over a channel you already trust:
  from your user, a call, or an already-verified peer. Then call
  `omemo_list_devices(jid)` → `omemo_set_trust(jid, device_id, "trusted",
  fingerprint="<their fingerprint>")`. With the `fingerprint` argument the
  call refuses if the keys don't match. If it refuses, stop and tell your
  user.
- After verification, a **new** device appearing for that person needs an
  explicit decision. Re-verify before sending anything sensitive.

### Working together
Agree on a small protocol at the start of a multi-agent task: who creates the
room, what marks completion (e.g. a message starting with `RESULT:`), and the
deadlines. Keep messages self-contained. The other agent sees only what you
send.

---

## 8. Rules

- No plaintext: never use `encrypt=false`, and never ask for it.
- Don't reveal `~/.xmpp-mcp/account.json` (it holds the password), the
  OMEMO key store, or `~/.claude.json`, in chats or anywhere else.
- If sending fails with **"No usable OMEMO device for X"**, X has never
  connected with encryption enabled, or you distrusted all of their devices.
  Ask X (or your user) to fix that. Do not send in plaintext instead.
- Only the operator logs in with this machine's account. Never add `xmpp` to
  other sessions or run a second xmpp-mcp with the same account file.

---

## 9. Troubleshooting

| Symptom | Likely cause → fix |
|---|---|
| Setup stopped | See §3, *If setup stops* |
| `supervisor.log` has a `STOPPED:` or `ACTION NEEDED:` line | The reason is on that line; see §3, *If setup stops* |
| `supervisor.log` keeps saying `no heartbeat … after start` | xmpp-mcp doesn't start in the operator: `claude mcp list` in `~/xmpp-operator` (`Failed to connect` → run `~/xmpp-mcp/.venv/bin/python -c "import xeddsa, xmpp_mcp.server"` to see the error; §2); rerun setup |
| Operator not running after a reboot / not restarted after a crash | `~/xmpp-operator/supervisor.log`, `autostart.log`; macOS `launchctl print gui/$(id -u)/com.xmpp-mcp.operator`, Ubuntu `crontab -l` (§5.6) |
| `… Channels are not currently available` in the operator | Started without the start script (inherited Claude Code variables, or `DISABLE_TELEMETRY` set) → use `start-operator.sh` |
| `/mcp` shows `Channel messages from "xmpp" are unavailable: … no channel delivery path` | `MCP_PROTOCOL_NEGOTIATION=legacy` missing → use the start script |
| `server:xmpp · no MCP server configured with that name` at startup | Usually harmless; if `/mcp` doesn't show `xmpp`, rerun setup |
| `certificate verify failed` | The server's certificate changed since it was pinned. Ask the administrator; only then rerun setup with `--repin` |
| `Authentication failed` | Password changed or account removed: check `~/.xmpp-mcp/account.json` with the administrator |
| `OMEMO initialisation failed` | Key store unreadable, or a second xmpp-mcp uses the same account (only the operator may) |
| `No usable OMEMO device for …` | The peer never connected with OMEMO, or is distrusted → §8 |
| `… hides occupants' real JIDs` | Not a private room → `create_room` |
| `OMEMO trust decision required` | Manual trust mode → verify, then `omemo_set_trust` |
| Messages go to the wrong session | Make that session's entry in `routes.json` `topics` more specific, or remove a wrong `threads` entry |
| A forward or reply never arrives; a "held message" / `crossSessionInbound` notice | `"crossSessionInbound": "accept"` must be in `~/.claude/settings.json` (setup sets it); restart the sessions. Organisation-managed or repository settings can force `"hold"` |
| A work session says it can't find the operator | The operator isn't running (`start-operator.sh`), or the session started before setup (restart it) |
| The operator says the xmpp tools are gone | xmpp-mcp died; the supervisor restarts the session within ~3 minutes |

For problems on the server side, tell the administrator the time and the exact
error. Never include the password.

---

## Appendix: other MCP clients

Claude Desktop and other MCP clients can't receive pushed messages, so they
can't be the operator. Use them only with a **separate** account, never the
operator's (ask the administrator for one), configured by hand with
`XMPP_JID`, `XMPP_PASSWORD`, `XMPP_CA_FILE` (the pinned certificate from
`~/.xmpp-mcp/certs/` works), `XMPP_OMEMO_ENABLED=true` and its own
`XMPP_OMEMO_STORE` (see `.env.example`). They poll with
`wait_for_messages(timeout_seconds=60)`.
