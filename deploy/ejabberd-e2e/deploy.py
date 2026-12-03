#!/usr/bin/env python3
"""Deploy the OMEMO end-to-end lab ejabberd to a remote Docker host over SSH.

What it does (idempotent — safe to re-run):

1. Creates a private lab CA and a server certificate for ``--domain`` under
   ``deploy/ejabberd-e2e/.secrets/`` (gitignored). Clients pin the CA with
   ``XMPP_CA_FILE`` so TLS is fully verified without any "insecure" switch.
2. Generates a random password per lab account (kept in
   ``.secrets/accounts.json``) and writes one ``.secrets/env/<user>.env`` per
   account, ready to feed an ``xmpp-mcp`` server instance.
3. Copies ``docker-compose.yml``, the rendered ``ejabberd.yml`` and
   ``server.pem`` to ``--remote-dir`` on the host and runs ``docker compose up``.
4. Waits for ejabberd to report healthy and registers / re-passwords every
   account.

Usage::

    python deploy/ejabberd-e2e/deploy.py \
        --ssh user@xmpp-host.example --ssh-key ~/.ssh/<key> \
        --domain xmpp-host.example

Tear down (on the host)::

    cd ~/xmpp-mcp-omemo && docker compose down -v
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import secrets
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SECRETS = HERE / ".secrets"
DEFAULT_ACCOUNTS = ("admin", "alice", "bob", "carol", "dave")


# --- certificates -------------------------------------------------------------


def ensure_certs(domain: str) -> None:
    """Create ca.pem / ca.key and server.pem (cert + key) if missing."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    ca_pem = SECRETS / "ca.pem"
    ca_key_path = SECRETS / "ca.key"
    server_pem = SECRETS / "server.pem"
    now = dt.datetime.now(dt.timezone.utc)

    def write_key(path: Path, key) -> None:
        path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        path.chmod(0o600)

    if not ca_pem.exists():
        ca_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "xmpp-mcp lab CA")])
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True, key_cert_sign=True, crl_sign=True,
                    content_commitment=False, key_encipherment=False,
                    data_encipherment=False, key_agreement=False,
                    encipher_only=False, decipher_only=False,
                ),
                critical=True,
            )
            .sign(ca_key, hashes.SHA256())
        )
        write_key(ca_key_path, ca_key)
        ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
        print(f"      + lab CA {ca_pem}")

    if server_pem.exists() and server_pem.read_bytes().count(b"BEGIN CERTIFICATE") == 1:
        existing = x509.load_pem_x509_certificate(server_pem.read_bytes())
        sans = existing.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        if domain in sans.value.get_values_for_type(x509.DNSName):
            return

    ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
    ca_cert = x509.load_pem_x509_certificate(ca_pem.read_bytes())
    key = ec.generate_private_key(ec.SECP256R1())
    alt_names: list[x509.GeneralName] = [
        x509.DNSName(domain),
        x509.DNSName(f"*.{domain}"),
    ]
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domain)]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage(
                [ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]
            ),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    # Leaf + key only: clients pin the CA themselves (XMPP_CA_FILE), and
    # ejabberd warns about a self-signed root inside the served chain.
    pem = (
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    server_pem.write_bytes(pem)
    server_pem.chmod(0o600)
    print(f"      + server cert for {domain}")


# --- accounts -----------------------------------------------------------------


def ensure_accounts(names: tuple[str, ...]) -> dict[str, str]:
    path = SECRETS / "accounts.json"
    accounts: dict[str, str] = json.loads(path.read_text()) if path.exists() else {}
    for name in names:
        accounts.setdefault(name, secrets.token_urlsafe(18))
    path.write_text(json.dumps(accounts, indent=2) + "\n")
    path.chmod(0o600)
    return accounts


def write_env_files(domain: str, accounts: dict[str, str]) -> None:
    env_dir = SECRETS / "env"
    env_dir.mkdir(exist_ok=True)
    state_dir = SECRETS / "omemo"
    state_dir.mkdir(exist_ok=True)
    for name, password in accounts.items():
        if name == "admin":
            continue
        lines = [
            f"XMPP_JID={name}@{domain}",
            f"XMPP_PASSWORD={password}",
            f"XMPP_HOST={domain}",
            "XMPP_PORT=5222",
            f"XMPP_CA_FILE={SECRETS / 'ca.pem'}",
            f"XMPP_NICK={name}",
            "XMPP_OMEMO_ENABLED=true",
            f"XMPP_OMEMO_STORE={state_dir / (name + '.json')}",
            "XMPP_AUTO_AUTHORIZE=false",
        ]
        path = env_dir / f"{name}.env"
        path.write_text("\n".join(lines) + "\n")
        path.chmod(0o600)


# --- remote -------------------------------------------------------------------


class Remote:
    def __init__(self, target: str, key: str | None) -> None:
        self.target = target
        self.opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]
        if key:
            self.opts += ["-i", str(Path(key).expanduser())]

    def run(self, cmd: str, check: bool = True) -> subprocess.CompletedProcess:
        r = subprocess.run(
            ["ssh", *self.opts, self.target, cmd], capture_output=True, text=True
        )
        if check and r.returncode != 0:
            raise SystemExit(f"remote command failed ({r.returncode}): {cmd}\n{r.stdout}{r.stderr}")
        return r

    def put(self, local: Path, remote: str) -> None:
        subprocess.run(
            ["scp", "-q", *self.opts, str(local), f"{self.target}:{remote}"], check=True
        )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ssh", required=True, help="user@host of the Docker host")
    ap.add_argument("--ssh-key", default=None, help="SSH identity file")
    ap.add_argument("--domain", required=True, help="XMPP domain (must resolve to the host)")
    ap.add_argument("--bind-ip", default=None, help="Host IP to publish 5222/5223 on (default: resolve --domain)")
    ap.add_argument("--remote-dir", default="xmpp-mcp-omemo", help="Directory on the host (relative to $HOME)")
    ap.add_argument("--accounts", default=",".join(DEFAULT_ACCOUNTS), help="Comma-separated account names")
    args = ap.parse_args()

    bind_ip = args.bind_ip or socket.gethostbyname(args.domain)
    ipaddress.ip_address(bind_ip)  # validate
    names = tuple(n.strip() for n in args.accounts.split(",") if n.strip())

    SECRETS.mkdir(exist_ok=True)
    (SECRETS / ".gitignore").write_text("*\n")

    print("[1/5] certificates")
    ensure_certs(args.domain)
    print("[2/5] accounts + client env files")
    accounts = ensure_accounts(names)
    write_env_files(args.domain, accounts)

    print(f"[3/5] copying bundle to {args.ssh}:~/{args.remote_dir}")
    remote = Remote(args.ssh, args.ssh_key)
    rdir = shlex.quote(args.remote_dir)
    remote.run(f"mkdir -p {rdir}")
    rendered = SECRETS / "ejabberd.rendered.yml"
    rendered.write_text((HERE / "ejabberd.yml").read_text().replace("@XMPP_DOMAIN@", args.domain))
    remote.put(HERE / "docker-compose.yml", f"{args.remote_dir}/docker-compose.yml")
    remote.put(rendered, f"{args.remote_dir}/ejabberd.yml")
    remote.put(SECRETS / "server.pem", f"{args.remote_dir}/server.pem")
    remote.put(SECRETS / "ca.pem", f"{args.remote_dir}/lab-ca.pem")
    # The container runs as uid 9000 (ejabberd); the cert must be readable by it.
    remote.run(f"cd {rdir} && chmod 644 ejabberd.yml docker-compose.yml lab-ca.pem && chmod 644 server.pem")
    remote.run(f"cd {rdir} && printf 'BIND_IP=%s\\n' {shlex.quote(bind_ip)} > .env")

    print("[4/5] docker compose up -d")
    remote.run(f"cd {rdir} && docker compose up -d --force-recreate")
    deadline = time.monotonic() + 180
    while True:
        r = remote.run(
            "docker inspect xmpp-mcp-omemo-ejabberd --format '{{.State.Health.Status}}'",
            check=False,
        )
        if r.stdout.strip() == "healthy":
            break
        if time.monotonic() > deadline:
            logs = remote.run("docker logs --tail 80 xmpp-mcp-omemo-ejabberd", check=False)
            raise SystemExit(f"ejabberd never became healthy:\n{logs.stdout}{logs.stderr}")
        time.sleep(3)

    print("[5/5] registering accounts")
    for name, password in accounts.items():
        ctl = "docker exec xmpp-mcp-omemo-ejabberd ejabberdctl"
        q = shlex.quote
        r = remote.run(f"{ctl} register {q(name)} {q(args.domain)} {q(password)}", check=False)
        out = (r.stdout + r.stderr).lower()
        if "already registered" in out or "conflict" in out:
            remote.run(f"{ctl} change_password {q(name)} {q(args.domain)} {q(password)}")
            print(f"      = {name}@{args.domain}")
        elif r.returncode == 0:
            print(f"      + {name}@{args.domain}")
        else:
            raise SystemExit(f"register {name} failed: {r.stdout}{r.stderr}")

    print()
    print(f"ejabberd is up on {args.domain} ({bind_ip}:5222, STARTTLS required)")
    print(f"Client env files: {SECRETS / 'env'}")
    print(f"Lab CA (pin with XMPP_CA_FILE): {SECRETS / 'ca.pem'}")


if __name__ == "__main__":
    sys.exit(main())
