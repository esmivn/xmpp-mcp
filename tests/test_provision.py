"""`python -m xmpp_mcp setup`: certificate pinning, in-band registration and the
local Claude Code wiring, against a fake STARTTLS server on localhost."""

from __future__ import annotations

import datetime as dt
import json
import re
import socket
import ssl
import threading
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from xmpp_mcp import provision
from xmpp_mcp.config import load_settings

DOMAIN = "xmpp.test"


def _cert_pair(tmp: Path, name: str) -> Path:
    """A private CA and a server cert for DOMAIN signed by it (like the lab)."""
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"test CA {name}")])
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, DOMAIN)]))
        .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(DOMAIN)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    pem = tmp / f"{name}.pem"
    pem.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return pem


class FakeServer:
    """Speaks just enough XMPP: features → STARTTLS → features → register IQ."""

    def __init__(self, certfile: Path, taken: set[str] | None = None, register: str = "ok") -> None:
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(certfile)
        self.taken = taken or set()
        self.register = register  # ok | closed
        self.registered: list[tuple[str, str]] = []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.sock.close()

    @staticmethod
    def _read_until(conn: Any, pattern: str) -> str:
        buf = ""
        while not re.search(pattern, buf):
            data = conn.recv(65536)
            if not data:
                raise ConnectionError
            buf += data.decode()
        return buf

    def _header(self) -> str:
        return (
            f"<?xml version='1.0'?><stream:stream from='{DOMAIN}' id='x' version='1.0' "
            "xmlns='jabber:client' xmlns:stream='http://etherx.jabber.org/streams'>"
        )

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                self._session(conn)
            except (ConnectionError, OSError, ssl.SSLError):
                pass
            finally:
                conn.close()

    def _session(self, conn: Any) -> None:
        self._read_until(conn, r"<stream:stream[^>]*>")
        conn.sendall((self._header() + "<stream:features><starttls xmlns='urn:ietf:params:xml:ns:xmpp-tls'>"
                      "<required/></starttls></stream:features>").encode())
        self._read_until(conn, r"<starttls")
        conn.sendall(b"<proceed xmlns='urn:ietf:params:xml:ns:xmpp-tls'/>")
        tls = self.ctx.wrap_socket(conn, server_side=True)
        self._read_until(tls, r"<stream:stream[^>]*>")
        tls.sendall((self._header() + "<stream:features><register xmlns='http://jabber.org/features/iq-register'/>"
                     "<mechanisms xmlns='urn:ietf:params:xml:ns:xmpp-sasl'><mechanism>PLAIN</mechanism>"
                     "</mechanisms></stream:features>").encode())
        buf = self._read_until(tls, r"</iq>|</stream:stream>")
        m = re.search(r"<username>(.*?)</username><password>(.*?)</password>", buf)
        if m is None:
            return
        user, password = m.group(1), m.group(2)
        iq_id = re.search(r"id='([^']+)'", buf).group(1)
        if self.register == "closed":
            err = "<error type='cancel'><not-allowed xmlns='urn:ietf:params:xml:ns:xmpp-stanzas'/></error>"
            tls.sendall(f"<iq type='error' id='{iq_id}'>{err}</iq>".encode())
        elif user in self.taken:
            err = "<error type='cancel'><conflict xmlns='urn:ietf:params:xml:ns:xmpp-stanzas'/></error>"
            tls.sendall(f"<iq type='error' id='{iq_id}'>{err}</iq>".encode())
        else:
            self.registered.append((user, password))
            self.taken.add(user)
            tls.sendall(f"<iq type='result' id='{iq_id}'/>".encode())
        try:
            self._read_until(tls, r"</stream:stream>")
        except (ConnectionError, OSError, ssl.SSLError):
            pass


@pytest.fixture
def server(tmp_path: Path) -> Any:
    srv = FakeServer(_cert_pair(tmp_path, "one"), taken={"vm"})
    yield srv
    srv.close()


# --- certificate trust ---------------------------------------------------------------


def test_first_use_pins_the_server_certificate_and_reuses_it(server: FakeServer, tmp_path: Path) -> None:
    state = tmp_path / "state"
    first = provision.ensure_trust(DOMAIN, "127.0.0.1", server.port, state)
    pin = state / "certs" / f"{DOMAIN}.pem"
    assert first["ca_file"] == str(pin) and pin.exists()
    assert "first use" in first["how"]
    assert re.fullmatch(r"([0-9A-F]{2}:){31}[0-9A-F]{2}", first["fingerprint"])
    again = provision.ensure_trust(DOMAIN, "127.0.0.1", server.port, state)
    assert again["fingerprint"] == first["fingerprint"]
    assert "pinned certificate" in again["how"]


def test_changed_certificate_is_refused_until_repin(tmp_path: Path) -> None:
    state = tmp_path / "state"
    one = FakeServer(_cert_pair(tmp_path, "one"))
    try:
        provision.ensure_trust(DOMAIN, "127.0.0.1", one.port, state)
    finally:
        one.close()
    two = FakeServer(_cert_pair(tmp_path, "two"))
    try:
        with pytest.raises(provision.SetupError, match="no longer matches"):
            provision.ensure_trust(DOMAIN, "127.0.0.1", two.port, state)
        repinned = provision.ensure_trust(DOMAIN, "127.0.0.1", two.port, state, repin=True)
        assert "first use" in repinned["how"]
    finally:
        two.close()


def test_certificate_for_another_name_is_refused(server: FakeServer, tmp_path: Path) -> None:
    with pytest.raises(provision.SetupError, match="not valid for other.test"):
        provision.ensure_trust("other.test", "127.0.0.1", server.port, tmp_path / "state")


def test_unreachable_server_explains(tmp_path: Path) -> None:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(provision.SetupError, match="Cannot reach"):
        provision.ensure_trust(DOMAIN, "127.0.0.1", port, tmp_path / "state")


# --- in-band registration ----------------------------------------------------------------


def test_register_creates_account_and_detects_conflict(server: FakeServer, tmp_path: Path) -> None:
    trust = provision.ensure_trust(DOMAIN, "127.0.0.1", server.port, tmp_path / "state")
    with pytest.raises(provision.UsernameTaken):
        provision.register_account(DOMAIN, "127.0.0.1", server.port, trust["ca_file"], "vm", "pw<&>")
    provision.register_account(DOMAIN, "127.0.0.1", server.port, trust["ca_file"], "vm2", "pw<&>")
    assert server.registered == [("vm2", "pw&lt;&amp;&gt;")]  # escaped on the wire


def test_registration_closed_says_what_to_do(tmp_path: Path) -> None:
    srv = FakeServer(_cert_pair(tmp_path, "one"), register="closed")
    try:
        trust = provision.ensure_trust(DOMAIN, "127.0.0.1", srv.port, tmp_path / "state")
        with pytest.raises(provision.SetupError, match="--jid and --password-file"):
            provision.register_account(DOMAIN, "127.0.0.1", srv.port, trust["ca_file"], "vm", "x")
    finally:
        srv.close()


def test_candidate_usernames() -> None:
    assert provision.candidate_usernames("video-maker (vm) 開發團隊", None)[:3] == ["vm", "vm2", "vm3"]
    assert provision.candidate_usernames("Acme billing agents", None)[0] == "acme-billing-agents"
    assert provision.candidate_usernames("影片團隊", None)[0] == "agent"
    assert provision.candidate_usernames("x", "Ops")[0] == "ops"


def test_ensure_account_registers_saves_and_reuses(server: FakeServer, tmp_path: Path, monkeypatch: Any) -> None:
    logins: list[str] = []
    monkeypatch.setattr(provision, "_login_check", lambda acc: logins.append(acc["jid"]))
    monkeypatch.setattr(provision, "_srv_target", lambda d: None)
    state = tmp_path / "state"
    args = provision.argparse.Namespace(
        server=DOMAIN, identity="video-maker (vm) dev team", username=None, jid=None,
        password_file=None, host="127.0.0.1", port=server.port, repin=False,
    )
    account = provision.ensure_account(args, state, lambda m: None)
    assert account["jid"] == f"vm2@{DOMAIN}"  # vm is taken
    assert account["nick"] == "vm2" and account["identity"] == "video-maker (vm) dev team"
    assert len(account["password"]) >= 30 and logins == [f"vm2@{DOMAIN}"]
    path = state / provision.ACCOUNT_NAME
    assert path.stat().st_mode & 0o777 == 0o600
    again = provision.ensure_account(args, state, lambda m: None)
    assert again["jid"] == account["jid"] and len(server.registered) == 1


# --- settings from the account file ------------------------------------------------------


def test_account_file_feeds_settings_and_env_wins(tmp_path: Path, monkeypatch: Any) -> None:
    acc = tmp_path / "account.json"
    acc.write_text(json.dumps({
        "server": DOMAIN, "jid": f"vm@{DOMAIN}", "password": "secret", "host": DOMAIN,
        "port": 5222, "ca_file": None, "nick": "vm", "identity": "vm team",
        "omemo_enabled": True, "omemo_store": "~/.xmpp-mcp/omemo/vm.json", "auto_authorize": False,
    }))
    for var in ("XMPP_JID", "XMPP_PASSWORD", "XMPP_NICK", "XMPP_IDENTITY", "XMPP_OMEMO_ENABLED"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)  # no stray .env
    monkeypatch.setenv("XMPP_ACCOUNT_FILE", str(acc))
    monkeypatch.setenv("XMPP_NICK", "override")
    s = load_settings()
    assert s.xmpp_jid == f"vm@{DOMAIN}" and s.xmpp_password == "secret"
    assert s.xmpp_identity == "vm team" and s.xmpp_omemo_enabled is True
    assert s.xmpp_nick == "override"


async def test_pinned_file_enables_partial_chain() -> None:
    from xmpp_mcp.config import Settings
    from xmpp_mcp.xmpp_client import XMPPClient

    c = XMPPClient(Settings(xmpp_jid="a@b.c", xmpp_password="x", xmpp_ca_file="/tmp/x.pem", _env_file=None))
    assert c.xmpp.ssl_context.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN


# --- local Claude Code wiring ------------------------------------------------------------


def test_claude_settings_and_worker_rules_are_idempotent(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    claude = tmp_path / ".claude"
    claude.mkdir()
    (claude / "settings.json").write_text(json.dumps({"theme": "dark"}))
    (claude / "CLAUDE.md").write_text("# my rules\n")
    for _ in range(2):
        provision.allow_session_messages(lambda m: None)
        provision.install_worker_rules(lambda m: None)
    assert json.loads((claude / "settings.json").read_text()) == {
        "theme": "dark", "crossSessionInbound": "accept",
    }
    text = (claude / "CLAUDE.md").read_text()
    assert text.startswith("# my rules\n")
    assert text.count(provision.SNIPPET_BEGIN) == 1 and "switchboard" in text


def test_operator_folder_keeps_routes(tmp_path: Path) -> None:
    op = tmp_path / "xmpp-operator"
    provision.prepare_operator_dir(op, lambda m: None)
    assert json.loads((op / "routes.json").read_text()) == {"threads": {}, "topics": {}}
    (op / "routes.json").write_text('{"threads": {"a@b": "x-1"}, "topics": {"x": "y"}}')
    provision.prepare_operator_dir(op, lambda m: None)
    assert json.loads((op / "routes.json").read_text())["topics"] == {"x": "y"}
    assert (op / "CLAUDE.md").exists() and (op / ".path").exists()
    assert (op / "start-operator.sh").stat().st_mode & 0o111


def test_long_identity_is_cut_at_a_word_boundary() -> None:
    assert provision.candidate_usernames("video-maker project owner", None)[0] == "video-maker-project"
    assert provision.candidate_usernames("Supercalifragilisticexpialidocious", None)[0] == "supercalifragilisticexpi"


def test_runtime_check_names_the_broken_library(monkeypatch: Any) -> None:
    def fake_run(*a: Any, **kw: Any) -> Any:
        return provision.subprocess.CompletedProcess(a, 1, "", (
            "Traceback (most recent call last):\n"
            "ImportError: dlopen(_libxeddsa.abi3.so): symbol not found in flat namespace '_XEDDSA_VERSION_MAJOR'\n"
        ))
    monkeypatch.setattr(provision.subprocess, "run", fake_run)
    with pytest.raises(provision.SetupError, match=r"_XEDDSA_VERSION_MAJOR.*INSTALL\.md §2"):
        provision.check_runtime()


def test_runtime_check_passes_here() -> None:
    provision.check_runtime()


def test_claude_config_dir_is_honoured(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = provision.claude_config_dir()
    assert cfg == (tmp_path / "cfg").resolve()
    assert provision.claude_config_dir(str(tmp_path / "other")) == (tmp_path / "other").resolve()
    provision.allow_session_messages(lambda m: None, cfg)
    provision.install_worker_rules(lambda m: None, cfg)
    assert json.loads((cfg / "settings.json").read_text())["crossSessionInbound"] == "accept"
    assert provision.SNIPPET_BEGIN in (cfg / "CLAUDE.md").read_text()
    assert not (tmp_path / "home" / ".claude").exists()


def test_no_session_rules_removes_an_earlier_block(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    md = tmp_path / ".claude" / "CLAUDE.md"
    md.parent.mkdir()
    md.write_text("# mine\n")
    provision.install_worker_rules(lambda m: None)
    md.write_text(md.read_text() + "\n# after\n")
    provision.remove_worker_rules(lambda m: None)
    assert md.read_text() == "# mine\n\n# after\n"
    provision.remove_worker_rules(lambda m: None)  # nothing to remove: fine
    assert md.read_text() == "# mine\n\n# after\n"


def test_cron_daemon_detection(tmp_path: Path) -> None:
    for pid, comm in ((1, "bash"), (7, "sleep")):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "comm").write_text(comm + "\n")
    assert provision.cron_running(tmp_path) is False
    (tmp_path / "42").mkdir()
    (tmp_path / "42" / "comm").write_text("cron\n")
    assert provision.cron_running(tmp_path) is True
    assert provision.cron_running(tmp_path / "missing") is None


def test_wait_for_operator_reports_a_stopped_start(tmp_path: Path) -> None:
    log = tmp_path / "supervisor.log"
    log.write_text("2026-01-01 00:00:00 STOPPED: an old problem\n")
    offset = provision.log_size(tmp_path)
    log.write_text(log.read_text() + "2026-01-01 00:01:00 STOPPED: Claude Code shows its first-run / login screen\n")
    with pytest.raises(provision.SetupError, match="could not start: Claude Code shows its first-run") as err:
        provision.wait_for_operator(tmp_path, 10, lambda m: None, offset)
    assert "old problem" not in str(err.value)


def test_launcher_and_config_dir_reach_registration_and_start_script(tmp_path: Path, monkeypatch: Any) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = tmp_path / "calls.txt"
    launcher = bin_dir / "ccswitch"
    launcher.write_text(
        "#!/bin/sh\n"
        f'echo "$CLAUDE_CONFIG_DIR $*" >> {record}\n'
        '[ "$4" = get ] && exit 1\n'
        "exit 0\n"
    )
    launcher.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{provision.os.environ['PATH']}")
    op, cfg = tmp_path / "op", tmp_path / "cfg"
    cmd = ["ccswitch", "run", "--"]
    provision.prepare_operator_dir(op, lambda m: None, cmd, cfg)
    assert (op / ".claude-cmd").read_text().strip() == "ccswitch run --"
    assert (op / ".claude-config-dir").read_text().strip() == str(cfg)
    provision.register_mcp(op, tmp_path / "account.json", lambda m: None, cmd, cfg)
    calls = record.read_text().splitlines()
    assert calls[0] == f"{cfg} run -- mcp get xmpp"
    assert any(c.startswith(f"{cfg} run -- mcp add xmpp -s local -e XMPP_ACCOUNT_FILE=") for c in calls)
    provision.prepare_operator_dir(op, lambda m: None)  # rerun without: back to plain claude
    assert not (op / ".claude-cmd").exists() and not (op / ".claude-config-dir").exists()


def test_no_operator_sets_up_only_the_account(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(provision, "check_runtime", lambda: None)
    account = {"jid": "vm@xmpp.test", "identity": "vm team", "certificate_sha256": "ab"}
    monkeypatch.setattr(provision, "ensure_account", lambda *a: dict(account))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = tmp_path / "calls.txt"
    fake = bin_dir / "claude"
    fake.write_text(f'#!/bin/sh\necho "$PWD $*" >> {record}\n[ "$2" = get ] && exit 1\nexit 0\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{provision.os.environ['PATH']}")

    assert provision.main(["--server", "xmpp.test", "--identity", "vm team", "--no-operator"]) == 0
    out = capsys.readouterr().out
    assert "[2/2] MCP server for the agent that listens" in out and "XMPP ID      : vm@xmpp.test" in out
    assert '"XMPP_ACCOUNT_FILE"' in out and "XMPP_CHANNEL" not in out
    assert not (tmp_path / "xmpp-operator").exists() and not (tmp_path / ".claude").exists()
    assert not record.exists()

    work = tmp_path / "work"
    work.mkdir()
    argv = ["--server", "xmpp.test", "--identity", "vm team", "--no-operator", "--mcp-dir", str(work)]
    assert provision.main(argv) == 0
    add = [c for c in record.read_text().splitlines() if " mcp add " in c]
    assert len(add) == 1 and add[0].startswith(f"{work.resolve()} mcp add xmpp -s local -e XMPP_ACCOUNT_FILE=")
    assert "XMPP_CHANNEL" not in add[0]
    assert "wait_for_messages(timeout_seconds=600)" in (work / provision.LISTENER_FILE).read_text()
    local = work / ".claude" / "settings.local.json"
    assert json.loads(local.read_text()) == {"permissions": {"allow": ["mcp__xmpp"]}}
    local.write_text(json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}, "x": 1}))
    assert provision.main(argv) == 0  # rerun keeps the user's settings
    assert json.loads(local.read_text()) == {"permissions": {"allow": ["Bash(ls:*)", "mcp__xmpp"]}, "x": 1}
