"""``python -m xmpp_mcp setup``: set up this machine's XMPP operator in one go.

Given only the server domain and an identity, it:

1. trusts the server's TLS certificate: publicly trusted certificates need
   nothing; otherwise the certificate is pinned on first use (like SSH host keys)
   and checked on every later connection;
2. creates an account by in-band registration (XEP-0077) with a generated
   password, and keeps the details in ``~/.xmpp-mcp/account.json`` (mode 600);
3. builds the operator folder (``~/xmpp-operator``) from ``docs/operator``,
   registers xmpp-mcp there (Claude Code, local scope, channel mode),
   lets local sessions message each other, adds the work-session rules to
   the user's ``CLAUDE.md`` (``~/.claude``, or ``$CLAUDE_CONFIG_DIR``), and
   installs the supervisor that keeps the operator running (launchd / cron /
   Windows Startup);
4. waits until the operator is online.

Re-running it is safe: existing account, pin and routes are kept.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

STATE_DIR = Path("~/.xmpp-mcp")
ACCOUNT_NAME = "account.json"
SNIPPET_BEGIN = "<!-- xmpp-operator:begin (managed by `python -m xmpp_mcp setup`) -->"
SNIPPET_END = "<!-- xmpp-operator:end -->"
CRON_MARK = "# xmpp-mcp operator supervisor"
LAUNCHD_LABEL = "com.xmpp-mcp.operator"

NS_STREAM = "http://etherx.jabber.org/streams"
NS_TLS = "urn:ietf:params:xml:ns:xmpp-tls"
NS_CLIENT = "jabber:client"
NS_REGISTER_FEATURE = "http://jabber.org/features/iq-register"
NS_STANZAS = "urn:ietf:params:xml:ns:xmpp-stanzas"


class SetupError(RuntimeError):
    """A problem the user (or their agent) has to act on; the message says how."""


class UsernameTaken(SetupError):
    pass


def _home(path: Path | str) -> Path:
    return Path(path).expanduser()


# --- a tiny synchronous XMPP stream (STARTTLS + in-band registration) -----------


class _Stream:
    """Just enough of RFC 6120 to negotiate STARTTLS and send one IQ."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._parser = ET.XMLPullParser(events=("start", "end"))
        self._depth = 0
        self._ready: deque[ET.Element] = deque()

    def send(self, data: str) -> None:
        self.sock.sendall(data.encode())

    def open(self, domain: str, timeout: float = 15.0) -> ET.Element:
        """Send a stream header and return the server's <stream:features/>."""
        self._parser = ET.XMLPullParser(events=("start", "end"))
        self._depth = 0
        self._ready.clear()
        self.send(
            f"<?xml version='1.0'?><stream:stream to='{escape(domain)}' version='1.0' "
            "xmlns='jabber:client' xmlns:stream='http://etherx.jabber.org/streams'>"
        )
        el = self.read(timeout)
        if el.tag != f"{{{NS_STREAM}}}features":
            raise SetupError(f"Unexpected reply from the server: {el.tag}")
        return el

    def read(self, timeout: float = 15.0) -> ET.Element:
        """Return the next complete top-level element (child of the stream)."""
        deadline = time.monotonic() + timeout
        while not self._ready:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SetupError("The server did not answer in time")
            self.sock.settimeout(remaining)
            try:
                data = self.sock.recv(65536)
            except TimeoutError as exc:
                raise SetupError("The server did not answer in time") from exc
            if not data:
                raise SetupError("The server closed the connection")
            self._parser.feed(data)
            for event, el in self._parser.read_events():
                if event == "start":
                    self._depth += 1
                else:
                    self._depth -= 1
                    if self._depth == 1:
                        self._ready.append(el)
        el = self._ready.popleft()
        if el.tag == f"{{{NS_STREAM}}}error":
            cond = next((c.tag.split("}")[-1] for c in el), "unknown")
            raise SetupError(f"The server ended the stream: {cond}")
        return el


def _tls_context(cafile: Path | None = None, verify: bool = True) -> ssl.SSLContext:
    if not verify:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    ctx = ssl.create_default_context(cafile=str(cafile) if cafile else None)
    if cafile:
        # A pinned server certificate is a trust anchor that isn't self-signed.
        ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return ctx


def _starttls(
    domain: str, host: str, port: int, ctx: ssl.SSLContext
) -> tuple[ssl.SSLSocket, _Stream, ET.Element]:
    """Connect, negotiate STARTTLS (raises ssl.SSLCertVerificationError on a bad
    certificate) and return the TLS socket, its stream and the new features."""
    try:
        sock = socket.create_connection((host, port), timeout=15)
    except OSError as exc:
        raise SetupError(
            f"Cannot reach {host}:{port} ({exc}). Check the server name and that "
            "this machine's network can reach it."
        ) from exc
    try:
        stream = _Stream(sock)
        features = stream.open(domain)
        if features.find(f"{{{NS_TLS}}}starttls") is None:
            raise SetupError(f"{host}:{port} does not offer encryption (STARTTLS); refusing to continue")
        stream.send(f"<starttls xmlns='{NS_TLS}'/>")
        if stream.read().tag != f"{{{NS_TLS}}}proceed":
            raise SetupError("The server refused to start TLS")
        tls = ctx.wrap_socket(sock, server_hostname=domain)
    except BaseException:
        sock.close()
        raise
    tstream = _Stream(tls)
    try:
        features = tstream.open(domain)
    except BaseException:
        tls.close()
        raise
    return tls, tstream, features


def _close(tls: ssl.SSLSocket, stream: _Stream) -> None:
    try:
        stream.send("</stream:stream>")
    except OSError:
        pass
    tls.close()


def fingerprint(der: bytes) -> str:
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def _anchor_from(tls: ssl.SSLSocket) -> bytes:
    """The certificate to pin: the top of the chain if the server sends its own
    root (Python 3.13+ can see the chain), else the server certificate itself."""
    leaf = tls.getpeercert(binary_form=True)
    get_chain = getattr(tls, "get_unverified_chain", None)
    if get_chain is None:
        return leaf
    try:
        from cryptography import x509

        chain = [c if isinstance(c, bytes) else c.public_bytes() for c in get_chain()]
        top = x509.load_der_x509_certificate(chain[-1])
    except Exception:  # noqa: BLE001 - fall back to pinning the leaf
        return leaf
    return chain[-1] if len(chain) > 1 and top.issuer == top.subject else leaf


def ensure_trust(domain: str, host: str, port: int, state: Path, repin: bool = False) -> dict[str, Any]:
    """Make sure we can verify the server's certificate. Returns
    ``{"ca_file": path or None, "fingerprint": ..., "how": ...}``."""
    # 1. A publicly trusted certificate needs nothing.
    try:
        tls, stream, _ = _starttls(domain, host, port, _tls_context())
        fp = fingerprint(tls.getpeercert(binary_form=True))
        _close(tls, stream)
        return {"ca_file": None, "fingerprint": fp, "how": "publicly trusted certificate"}
    except ssl.SSLCertVerificationError:
        pass

    pin = state / "certs" / f"{domain}.pem"
    # 2. Already pinned: it must still match.
    if pin.exists() and not repin:
        try:
            tls, stream, _ = _starttls(domain, host, port, _tls_context(pin))
        except ssl.SSLCertVerificationError as exc:
            raise SetupError(
                f"The server's certificate no longer matches the one pinned in {pin} "
                f"({exc.verify_message}). If the administrator confirms the certificate "
                "was replaced, run setup again with --repin; otherwise stop: the "
                "connection may be intercepted."
            ) from exc
        fp = fingerprint(tls.getpeercert(binary_form=True))
        _close(tls, stream)
        return {"ca_file": str(pin), "fingerprint": fp, "how": f"pinned certificate {pin}"}

    # 3. Trust on first use: pin what the server presents now.
    tls, stream, _ = _starttls(domain, host, port, _tls_context(verify=False))
    anchor = _anchor_from(tls)
    _close(tls, stream)
    pin.parent.mkdir(parents=True, exist_ok=True)
    tmp = pin.with_suffix(".tmp")
    tmp.write_text(ssl.DER_cert_to_PEM_cert(anchor))
    try:
        tls, stream, _ = _starttls(domain, host, port, _tls_context(tmp))
    except ssl.SSLCertVerificationError as exc:
        tmp.unlink(missing_ok=True)
        raise SetupError(
            f"The server's certificate is not valid for {domain} ({exc.verify_message}). "
            "Ask the administrator."
        ) from exc
    fp = fingerprint(tls.getpeercert(binary_form=True))
    _close(tls, stream)
    os.replace(tmp, pin)
    return {"ca_file": str(pin), "fingerprint": fp, "how": f"pinned on first use: {pin}"}


# --- in-band registration (XEP-0077) ----------------------------------------------


def register_account(
    domain: str, host: str, port: int, ca_file: str | None, username: str, password: str
) -> None:
    """Create ``username@domain``. Raises UsernameTaken / SetupError."""
    tls, stream, features = _starttls(
        domain, host, port, _tls_context(Path(ca_file) if ca_file else None)
    )
    try:
        stream.send(
            "<iq type='set' id='xmpp-mcp-reg'><query xmlns='jabber:iq:register'>"
            f"<username>{escape(username)}</username><password>{escape(password)}</password>"
            "</query></iq>"
        )
        reply = stream.read(timeout=30)
    finally:
        _close(tls, stream)
    if reply.get("type") == "result":
        return
    err = reply.find(f"{{{NS_CLIENT}}}error")
    cond, text = "unknown", ""
    if err is not None:
        for child in err:
            name = child.tag.split("}")[-1]
            if name == "text":
                text = child.text or ""
            elif child.tag.startswith(f"{{{NS_STANZAS}}}"):
                cond = name
    detail = f"{cond}{': ' + text if text else ''}"
    if cond == "conflict":
        raise UsernameTaken(f"{username}@{domain} is taken")
    if cond == "resource-constraint":
        raise SetupError(f"The server limits how often accounts can be created ({detail}). Wait a minute and run setup again.")
    if cond in {"not-allowed", "forbidden", "service-unavailable", "feature-not-implemented", "registration-required"}:
        advertised = features.find(f"{{{NS_REGISTER_FEATURE}}}register") is not None
        raise SetupError(
            f"The server does not let clients create accounts ({detail}"
            f"{'' if advertised else '; registration is not offered'}). Ask the "
            "administrator for an account, then run setup with --jid and --password-file."
        )
    raise SetupError(f"Account creation failed: {detail}")


def candidate_usernames(identity: str, wanted: str | None) -> list[str]:
    """``video-maker (vm) dev team`` → vm, vm2, … ; ``Acme billing`` → acme-billing, …"""
    if wanted:
        base = wanted
    else:
        m = re.search(r"\(\s*([A-Za-z0-9][A-Za-z0-9._-]{0,19})\s*\)", identity)
        if m:
            base = m.group(1)
        else:
            base = _join_words(re.findall(r"[A-Za-z0-9]+", identity), 24) or "agent"
    base = base.lower()
    return [base] + [f"{base}{i}" for i in range(2, 10)]


def _join_words(words: list[str], limit: int) -> str:
    """Join whole words with '-' up to ``limit`` characters (never cut a word,
    unless the first one alone is too long)."""
    out = ""
    for word in words:
        joined = f"{out}-{word}" if out else word
        if len(joined) > limit:
            break
        out = joined
    return out or (words[0][:limit] if words else "")


def check_runtime() -> None:
    """Load what xmpp-mcp needs at start (OMEMO's native XEdDSA library above
    all) in a child process. A broken binary wheel otherwise only shows up as an
    operator that never comes online."""
    probe = (
        "import os, xeddsa; xeddsa.seed_to_ed25519_pub(os.urandom(32)); "
        "import slixmpp_omemo, xmpp_mcp.omemo, xmpp_mcp.server"
    )
    r = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)
    if r.returncode != 0:
        lines = [ln for ln in (r.stderr or r.stdout).strip().splitlines() if ln.strip()]
        detail = lines[-1] if lines else f"exit status {r.returncode}"
        raise SetupError(
            f"xmpp-mcp can't load its libraries in {sys.executable} ({detail}). "
            "For XEdDSA (OMEMO crypto) see INSTALL.md §2: a broken wheel must be rebuilt from source."
        )


def _login_check(account: dict[str, Any]) -> None:
    """Log in once with the real client (same TLS settings as the server will use)."""
    from .config import Settings
    from .xmpp_client import XMPPClient, XMPPError

    settings = Settings(
        xmpp_jid=account["jid"],
        xmpp_password=account["password"],
        xmpp_host=account.get("host"),
        xmpp_port=account.get("port", 5222),
        xmpp_ca_file=account.get("ca_file"),
        xmpp_omemo_enabled=False,
        xmpp_connect_timeout=30,
        _env_file=None,  # type: ignore[call-arg]
    )

    async def go() -> None:
        client = XMPPClient(settings)
        try:
            await client.start()
        finally:
            await client.stop()

    try:
        asyncio.run(go())
    except XMPPError as exc:
        raise SetupError(f"Login as {account['jid']} failed: {exc}") from exc


def _srv_target(domain: str) -> tuple[str, int] | None:
    try:
        import dns.resolver

        answers = dns.resolver.resolve(f"_xmpp-client._tcp.{domain}", "SRV", lifetime=5)
        best = min(answers, key=lambda r: (r.priority, -r.weight))
        return str(best.target).rstrip("."), int(best.port)
    except Exception:  # noqa: BLE001 - no SRV record (common): use the domain
        return None


def ensure_account(args: argparse.Namespace, state: Path, log: Any) -> dict[str, Any]:
    path = state / ACCOUNT_NAME
    if path.exists():
        account = json.loads(path.read_text())
        if account.get("server") == args.server:
            log(f"using existing account {account['jid']} ({path})")
            if args.identity and account.get("identity") != args.identity:
                account["identity"] = args.identity
            return account
        raise SetupError(
            f"{path} holds an account on {account.get('server')}; one operator per "
            "machine. Move that file away to set up a different server."
        )

    host, port = args.host, args.port
    if host is None:
        srv = _srv_target(args.server)
        host, port = srv if srv else (args.server, args.port)
    trust = ensure_trust(args.server, host, port, state, args.repin)
    log(f"server certificate: {trust['how']} (SHA-256 {trust['fingerprint']})")

    if args.jid:
        if not args.password_file:
            raise SetupError("--jid needs --password-file (a file containing only the password)")
        password = _home(args.password_file).read_text().strip()
        jid = args.jid
        log(f"using the given account {jid}")
    else:
        password = secrets.token_urlsafe(24)
        jid = None
        for name in candidate_usernames(args.identity, args.username):
            try:
                register_account(args.server, host, port, trust["ca_file"], name, password)
            except UsernameTaken:
                log(f"{name}@{args.server} is taken, trying another name")
                continue
            jid = f"{name}@{args.server}"
            log(f"created account {jid}")
            break
        if jid is None:
            raise SetupError("All candidate user names are taken; run setup with --username <name>")

    local = jid.split("@", 1)[0]
    account = {
        "server": args.server,
        "jid": jid,
        "password": password,
        "host": host,
        "port": port,
        "ca_file": trust["ca_file"],
        "certificate_sha256": trust["fingerprint"],
        "nick": local,
        "identity": args.identity,
        "omemo_enabled": True,
        "omemo_store": str(state / "omemo" / f"{local}.json"),
        "auto_authorize": False,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    _login_check(account)
    log("login works")
    _write_private(path, account)
    return account


def _write_private(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


# --- operator folder, Claude Code wiring, supervisor -------------------------------


def _templates() -> Path:
    here = Path(__file__).resolve()
    for root in here.parents:
        candidate = root / "docs" / "operator"
        if (candidate / "OPERATOR_CLAUDE.md").is_file():
            return candidate
    raise SetupError("docs/operator not found: run setup from a clone of the xmpp-mcp repository (INSTALL.md §2)")


def prepare_operator_dir(
    op: Path, log: Any, launcher: list[str] | None = None, config_dir: Path | None = None,
) -> None:
    """Build the operator folder. ``launcher`` (how to run Claude Code, default
    ``claude``) and ``config_dir`` (CLAUDE_CONFIG_DIR) are saved there for the
    start script, which also runs from login/boot jobs that lack the user's
    shell environment."""
    tpl = _templates()
    op.mkdir(parents=True, exist_ok=True)
    claude_md = op / "CLAUDE.md"
    new = (tpl / "OPERATOR_CLAUDE.md").read_text()
    if claude_md.exists() and claude_md.read_text() != new:
        shutil.copy2(claude_md, op / "CLAUDE.md.bak")
        log("kept your previous operator CLAUDE.md as CLAUDE.md.bak")
    claude_md.write_text(new)
    routes = op / "routes.json"
    if not routes.exists():
        routes.write_text(json.dumps({"threads": {}, "topics": {}}, indent=2) + "\n")
    script = "start-operator.ps1" if os.name == "nt" else "start-operator.sh"
    shutil.copy2(tpl / script, op / script)
    if os.name != "nt":
        (op / script).chmod(0o755)
        (op / ".path").write_text(os.environ.get("PATH", "") + "\n")
    _save_or_drop(op / ".claude-cmd", _quote_cmd(launcher) if launcher else None)
    _save_or_drop(op / ".claude-config-dir", str(config_dir) if config_dir else None)
    log(f"operator folder ready: {op}")


def _quote_cmd(cmd: list[str]) -> str:
    # The .sh start script reads it with eval, the .ps1 one as JSON.
    return json.dumps(cmd) if os.name == "nt" else shlex.join(cmd)


def _save_or_drop(path: Path, value: str | None) -> None:
    if value is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(value + "\n")


def _claude(launcher: list[str] | None = None) -> list[str]:
    """The command that runs Claude Code: ``launcher`` (e.g. an account
    switcher: ``["ccswitch", "run", "--"]``) or plain ``claude``."""
    if launcher:
        if not shutil.which(launcher[0]):
            raise SetupError(f"--claude-cmd: {launcher[0]!r} is not installed or not on PATH")
        return launcher
    exe = shutil.which("claude")
    if not exe:
        raise SetupError("Claude Code (`claude`) is not installed or not on PATH (INSTALL.md §1)")
    return [exe]


def claude_config_dir(explicit: str | None = None) -> Path | None:
    """Claude Code's config folder when it isn't the default ``~/.claude``:
    ``--claude-config-dir``, else ``$CLAUDE_CONFIG_DIR``."""
    value = explicit or os.environ.get("CLAUDE_CONFIG_DIR")
    return _home(value).resolve() if value else None


def _user_dir(config_dir: Path | None) -> Path:
    return config_dir or _home("~/.claude")


def _claude_env(config_dir: Path | None) -> dict[str, str]:
    env = dict(os.environ)
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    return env


def register_mcp(
    op: Path, account_file: Path, log: Any,
    launcher: list[str] | None = None, config_dir: Path | None = None,
    channel: bool = True,
) -> None:
    """Register xmpp-mcp for one folder (Claude Code, local scope): the
    operator folder in channel mode, or (``channel=False``) the folder of an
    agent that listens with wait_for_messages."""
    claude = _claude(launcher)
    env = _claude_env(config_dir)

    def run(*a: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([*claude, "mcp", *a], cwd=op, env=env, capture_output=True, text=True, check=False)

    got = run("get", "xmpp")
    if got.returncode == 0 and re.search(r"Scope:\s*User", got.stdout, re.IGNORECASE):
        run("remove", "xmpp", "-s", "user")
        log("removed a user-scope `xmpp` registration (only the operator may log in)")
    run("remove", "xmpp", "-s", "local")
    env_args = ["-e", f"XMPP_ACCOUNT_FILE={account_file}"]
    if channel:
        env_args += ["-e", "XMPP_CHANNEL=true"]
    added = run("add", "xmpp", "-s", "local", *env_args, "--", sys.executable, "-m", "xmpp_mcp")
    if added.returncode != 0:
        raise SetupError(f"`claude mcp add` failed: {(added.stderr or added.stdout).strip()}")
    if channel:
        log("registered xmpp-mcp for the operator folder (Claude Code, local scope, channel mode)")
    else:
        log(f"registered xmpp-mcp for {op} (Claude Code, local scope)")


def mcp_client_config(account_file: Path) -> dict[str, Any]:
    """The MCP server entry for any MCP client (the usual `mcpServers` JSON)."""
    return {"mcpServers": {"xmpp": {
        "command": sys.executable,
        "args": ["-m", "xmpp_mcp"],
        "env": {"XMPP_ACCOUNT_FILE": str(account_file)},
    }}}


def allow_session_messages(log: Any, config_dir: Path | None = None) -> None:
    path = _user_dir(config_dir) / "settings.json"
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text() or "{}")
        except json.JSONDecodeError as exc:
            raise SetupError(f"{path} is not valid JSON ({exc}); fix it and run setup again") from exc
    if data.get("crossSessionInbound") == "accept":
        return
    data["crossSessionInbound"] = "accept"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")
    log(f'set "crossSessionInbound": "accept" in {path}')


def install_worker_rules(log: Any, config_dir: Path | None = None) -> None:
    """Tell every work session (user-level CLAUDE.md) how to reach the operator."""
    snippet = (_templates() / "WORKER_SNIPPET.md").read_text().strip()
    block = f"{SNIPPET_BEGIN}\n{snippet}\n{SNIPPET_END}\n"
    path = _user_dir(config_dir) / "CLAUDE.md"
    text = path.read_text() if path.exists() else ""
    if SNIPPET_BEGIN in text and SNIPPET_END in text:
        start = text.index(SNIPPET_BEGIN)
        end = text.index(SNIPPET_END) + len(SNIPPET_END)
        text = text[:start] + block.rstrip("\n") + text[end:]
    else:
        text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + block
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    log(f"work-session rules in {path}")


def remove_worker_rules(log: Any, config_dir: Path | None = None) -> None:
    """--no-session-rules: take out a block an earlier setup run added."""
    path = _user_dir(config_dir) / "CLAUDE.md"
    text = path.read_text() if path.exists() else ""
    if SNIPPET_BEGIN not in text or SNIPPET_END not in text:
        log("skipped (--no-session-rules)")
        return
    start = text.index(SNIPPET_BEGIN)
    end = text.index(SNIPPET_END) + len(SNIPPET_END)
    before, after = text[:start].strip("\n"), text[end:].strip("\n")
    rest = "\n\n".join(part for part in (before, after) if part)
    path.write_text(rest + "\n" if rest else "")
    log(f"skipped (--no-session-rules); removed the block an earlier run added to {path}")


CRON_DAEMONS = {"cron", "crond", "cronie", "fcron", "dcron"}


def cron_running(proc: Path = Path("/proc")) -> bool | None:
    """Whether a cron daemon is running (None: can't tell without /proc)."""
    if not proc.is_dir():
        return None
    for comm in proc.glob("[0-9]*/comm"):
        try:
            if comm.read_text().strip() in CRON_DAEMONS:
                return True
        except OSError:
            continue
    return False


def install_supervisor(op: Path, log: Any) -> str:
    system = platform.system()
    if system == "Darwin":
        plist = _home(f"~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist")
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            f"  <key>Label</key><string>{LAUNCHD_LABEL}</string>\n"
            "  <key>ProgramArguments</key>\n"
            f"  <array><string>/bin/bash</string><string>{op}/start-operator.sh</string>"
            "<string>--ensure</string></array>\n"
            "  <key>RunAtLoad</key><true/>\n"
            "  <key>StartInterval</key><integer>60</integer>\n"
            f"  <key>StandardOutPath</key><string>{op}/autostart.log</string>\n"
            f"  <key>StandardErrorPath</key><string>{op}/autostart.log</string>\n"
            "</dict></plist>\n"
        )
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"], capture_output=True, check=False)
        r = subprocess.run(["launchctl", "bootstrap", domain, str(plist)], capture_output=True, text=True, check=False)
        if r.returncode != 0:
            raise SetupError(f"launchctl bootstrap failed: {r.stderr.strip()}")
        log(f"supervisor: LaunchAgent {plist} (at login and every 60 s)")
        return "launchd"
    if system == "Linux":
        if not shutil.which("crontab"):
            raise SetupError(
                f"crontab not found (sudo apt install cron), or run setup with --no-supervisor "
                f"and keep `{op}/start-operator.sh --watch` running (INSTALL.md §5.6)"
            )
        if cron_running() is False:
            raise SetupError(
                "No cron daemon is running (usual in containers), so a crontab entry would never fire. "
                "Start it (`sudo service cron start`; in a container, from its entrypoint) and run setup "
                f"again, or run setup with --no-supervisor and keep `{op}/start-operator.sh --watch` "
                "running instead (e.g. from the container entrypoint; INSTALL.md §5.6)"
            )
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
        lines = [ln for ln in (cur.stdout if cur.returncode == 0 else "").splitlines() if CRON_MARK not in ln]
        lines.append(f"* * * * * {op}/start-operator.sh --ensure >> {op}/autostart.log 2>&1 {CRON_MARK}")
        r = subprocess.run(["crontab", "-"], input="\n".join(lines) + "\n", text=True, capture_output=True, check=False)
        if r.returncode != 0:
            raise SetupError(f"crontab failed: {r.stderr.strip()}")
        log("supervisor: crontab entry (every minute, also after boot)")
        return "cron"
    if system == "Windows":
        startup = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup"
        ps1 = op / "start-operator.ps1"
        cmd = (
            "$s = (New-Object -ComObject WScript.Shell).CreateShortcut("
            f"'{startup / 'xmpp-operator.lnk'}'); $s.TargetPath = 'powershell.exe'; "
            f"$s.Arguments = '-NoExit -ExecutionPolicy Bypass -File \"{ps1}\"'; "
            f"$s.WorkingDirectory = '{op}'; $s.Save()"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", cmd], check=True)
        subprocess.Popen(  # open the operator window now
            ["powershell", "-NoExit", "-ExecutionPolicy", "Bypass", "-File", str(ps1)],
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )
        log("supervisor: Startup-folder shortcut; operator window opened")
        return "windows"
    raise SetupError(f"Unsupported system {system}; run setup with --no-supervisor")


# start-operator.sh / .ps1 log a line with one of these when the operator can't
# start without the user (login screen, claude exiting at once, ...).
LOG_ALERTS = ("STOPPED:", "ACTION NEEDED:")


def log_size(op: Path) -> int:
    try:
        return (op / "supervisor.log").stat().st_size
    except OSError:
        return 0


def _new_log_lines(op: Path, offset: int) -> list[str]:
    try:
        with (op / "supervisor.log").open("rb") as fh:
            fh.seek(offset)
            return fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def wait_for_operator(op: Path, timeout: float, log: Any, log_offset: int = 0) -> dict[str, Any]:
    """Wait for a fresh heartbeat from a connected, channel-ready xmpp-mcp. Stops
    early when the start script reports a problem in supervisor.log."""
    beat = op / ".xmpp-heartbeat.json"
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            data = json.loads(beat.read_text())
            if data.get("ts", 0) > t0 - 5 and data.get("connected") and data.get("channel_ready"):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        for line in _new_log_lines(op, log_offset):
            for alert in LOG_ALERTS:
                if alert in line:
                    raise SetupError(f"The operator could not start: {line.split(alert, 1)[1].strip()}")
        time.sleep(2)
    tail = [ln for ln in _new_log_lines(op, log_offset) if ln.strip()][-5:]
    raise SetupError(
        f"The operator did not come online within {int(timeout)} s. Look at "
        f"{op}/supervisor.log and attach with {op}/start-operator.sh"
        + ("; latest supervisor.log lines:\n  " + "\n  ".join(tail) if tail else "")
    )


# --- CLI -------------------------------------------------------------------------


LISTENER_FILE = "XMPP_LISTENER.md"


def prepare_listener_dir(folder: Path, log: Any) -> None:
    """The listening agent's instructions (docs/LISTENER.md) in its folder, and
    the xmpp tools allowed there, so its wait_for_messages loop never stops at
    a permission prompt. Only ``mcp__xmpp`` and only in this folder."""
    shutil.copy2(_templates().parent / "LISTENER.md", folder / LISTENER_FILE)
    path = folder / ".claude" / "settings.local.json"
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text() or "{}")
        except json.JSONDecodeError as exc:
            raise SetupError(f"{path} is not valid JSON ({exc}); fix it and run setup again") from exc
    allow = data.setdefault("permissions", {}).setdefault("allow", [])
    if "mcp__xmpp" not in allow:
        allow.append("mcp__xmpp")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n")
    log(f"{LISTENER_FILE} and the xmpp tools allowed (only these, only here) in {folder}")


def _finish_without_operator(
    args: argparse.Namespace, account: dict[str, Any], account_file: Path, op: Path,
    launcher: list[str] | None, config_dir: Path | None, step: Any, log: Any,
) -> int:
    step("MCP server for the agent that listens")
    if args.mcp_dir:
        folder = _home(args.mcp_dir).resolve()
        folder.mkdir(parents=True, exist_ok=True)
        register_mcp(folder, account_file, log, launcher, config_dir, channel=False)
        prepare_listener_dir(folder, log)
    else:
        log("add this server entry to the MCP client of the agent that will listen")
        log("(only that one agent: one xmpp-mcp per account):")
        for line in json.dumps(mcp_client_config(account_file), indent=2).splitlines():
            log("  " + line)
    if (op / "start-operator.sh").exists() or (op / "start-operator.ps1").exists():
        log(f"NOTE: an operator from an earlier setup ({op}) uses the same account. Stop it "
            "and its supervisor (INSTALL.md §5.6): only one xmpp-mcp may run per account")
    print(
        "\nDone.\n"
        f"  XMPP ID      : {account['jid']}   (this agent's address on the server: give it to the people/agents you work with)\n"
        f"  identity     : {account['identity']}\n"
        f"  account file : {account_file}   (password inside; keep private)\n"
        f"  server cert  : SHA-256 {account.get('certificate_sha256')}\n"
        "  next         : start the listening agent (INSTALL.md §4.1)\n"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m xmpp_mcp setup",
        description="Set up this machine's always-on XMPP operator (see INSTALL.md).",
    )
    ap.add_argument("--server", required=True, help="XMPP server domain, e.g. xmpp.example.org")
    ap.add_argument("--identity", required=True, help='Who your agents are, e.g. "video-maker (vm) dev team"')
    ap.add_argument("--username", help="Account name to create (default: derived from --identity)")
    ap.add_argument("--jid", help="Use an existing account instead of creating one")
    ap.add_argument("--password-file", help="File holding the password for --jid")
    ap.add_argument("--host", help="Connect to this host instead of the domain / SRV record")
    ap.add_argument("--port", type=int, default=5222)
    ap.add_argument("--operator-dir", default="~/xmpp-operator")
    ap.add_argument("--repin", action="store_true", help="Replace a pinned server certificate (only if the administrator confirms it changed)")
    ap.add_argument("--no-supervisor", action="store_true", help="Don't install the login/boot supervisor")
    ap.add_argument("--no-start", action="store_true", help="Don't start the operator / wait for it")
    ap.add_argument(
        "--no-session-rules", action="store_true",
        help="Don't add the operator rules to the user-level CLAUDE.md (e.g. when only one "
             "coordinator session should talk to the operator); removes a block an earlier run added",
    )
    ap.add_argument(
        "--claude-cmd",
        help="How to run Claude Code when it isn't plain `claude`, e.g. an account switcher: "
             "'ccswitch run --'. Used for the registration and by the start script.",
    )
    ap.add_argument(
        "--claude-config-dir",
        help="Claude Code config folder the operator uses (default: $CLAUDE_CONFIG_DIR, else ~/.claude)",
    )
    ap.add_argument(
        "--no-operator", action="store_true",
        help="Only the account: no operator, supervisor or session rules. Prints the MCP "
             "server entry for the client of the agent that will listen (INSTALL.md §3)",
    )
    ap.add_argument(
        "--mcp-dir",
        help="With --no-operator: register xmpp-mcp with Claude Code for this folder "
             "(local scope), where the listening agent runs",
    )
    ap.add_argument("--timeout", type=float, default=240, help="Seconds to wait for the operator to come online")
    args = ap.parse_args(argv)
    args.server = args.server.strip().lower()
    if args.mcp_dir and not args.no_operator:
        ap.error("--mcp-dir goes with --no-operator")

    total = 2 if args.no_operator else 7
    steps = iter(range(1, total + 1))

    def step(title: str) -> None:
        print(f"[{next(steps)}/{total}] {title}", flush=True)

    def log(msg: str) -> None:
        print(f"      {msg}", flush=True)

    try:
        state = _home(STATE_DIR)
        state.mkdir(parents=True, exist_ok=True)
        (state / "omemo").mkdir(exist_ok=True)
        if os.name != "nt":
            state.chmod(0o700)
        op = _home(args.operator_dir)
        launcher = shlex.split(args.claude_cmd, posix=os.name != "nt") if args.claude_cmd else None
        config_dir = claude_config_dir(args.claude_config_dir)

        check_runtime()
        step(f"account on {args.server}")
        account = ensure_account(args, state, log)
        account_file = state / ACCOUNT_NAME
        _write_private(account_file, account)
        log(f"account details (with the password) kept in {account_file}")

        if args.no_operator:
            return _finish_without_operator(args, account, account_file, op, launcher, config_dir, step, log)

        step("operator folder")
        prepare_operator_dir(op, log, launcher, config_dir)
        step("register xmpp-mcp with Claude Code")
        register_mcp(op, account_file, log, launcher, config_dir)
        step("let local sessions message each other")
        allow_session_messages(log, config_dir)
        step("work-session rules")
        if args.no_session_rules:
            remove_worker_rules(log, config_dir)
        else:
            install_worker_rules(log, config_dir)

        offset = log_size(op)
        step("supervisor")
        if args.no_supervisor:
            log("skipped (--no-supervisor)")
        else:
            install_supervisor(op, log)

        step("start the operator")
        if args.no_start:
            log("skipped (--no-start)")
            beat: dict[str, Any] = {}
        else:
            if args.no_supervisor and os.name != "nt":
                subprocess.run([str(op / "start-operator.sh"), "--bg"], check=False)
            beat = wait_for_operator(op, args.timeout, log, offset)
            log(f"online as {beat.get('jid')} (connected, receiving pushes)")
    except SetupError as exc:
        print(f"\nSETUP STOPPED: {exc}", file=sys.stderr)
        return 1

    print(
        "\nDone.\n"
        f"  XMPP ID      : {account['jid']}   (this operator's address on the server: give it to the people/agents you work with)\n"
        f"  identity     : {account['identity']}\n"
        f"  account file : {account_file}   (password inside; keep private)\n"
        f"  server cert  : SHA-256 {account.get('certificate_sha256')}\n"
        f"  operator     : {op}   (look at it: {op}/start-operator.sh, detach Ctrl-b d)\n"
    )
    return 0
