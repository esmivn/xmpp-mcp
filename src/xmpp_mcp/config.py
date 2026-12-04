"""Environment-driven configuration for the XMPP MCP server."""

from __future__ import annotations

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings loaded from environment variables (and an optional .env file).

    The XMPP_* group configures the client connection used for all messaging,
    MUC, presence and discovery tools — it works against any RFC 6120/6121
    server (Openfire, Isode M-Link, ejabberd, Prosody).

    The OPENFIRE_* group is optional and only enables the Openfire REST admin
    tools. When unset, those tools fail with a clear message.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- XMPP client connection ------------------------------------------------
    xmpp_jid: str = Field(..., description="Bare JID of the service account, e.g. bot@example.com")
    xmpp_password: str = Field(..., description="Password for the service account")
    xmpp_host: str | None = Field(
        None,
        description="Server host to connect to, if it differs from the JID domain",
    )
    xmpp_port: int = Field(5222, description="C2S port")
    xmpp_tls_insecure: bool = Field(
        False,
        description="Skip TLS certificate verification (lab/self-signed servers only)",
    )
    xmpp_nick: str = Field("xmpp-mcp", description="Default nickname used when joining MUC rooms")
    xmpp_connect_timeout: float = Field(
        30.0, description="Seconds to wait for the XMPP session to establish"
    )
    xmpp_inbox_size: int = Field(
        500, description="Max number of inbound messages buffered in memory"
    )
    xmpp_ca_file: str | None = Field(
        None,
        description=(
            "PEM file with the CA certificate(s) to trust for the server's TLS "
            "certificate (e.g. a private lab CA). Verification stays on."
        ),
    )
    xmpp_identity: str | None = Field(
        None,
        description=(
            "Who this agent is and whom it acts for, e.g. \"Alan's build agent "
            "(team Atlas, CI and release questions)\". Sent as the note on contact "
            "requests and the default invitation reason (both visible to the "
            "server), and given to the model so it introduces itself in first "
            "messages."
        ),
    )
    xmpp_auto_authorize: bool = Field(
        True,
        description=(
            "Automatically accept incoming presence-subscription (contact) requests "
            "and subscribe back. Set false to review them with list_contact_requests "
            "/ accept_contact_request / decline_contact_request."
        ),
    )

    # --- XEP-0384 OMEMO end-to-end encryption ---------------------------------
    xmpp_omemo_enabled: bool = Field(
        False,
        description=(
            "Enable OMEMO (XEP-0384) end-to-end encryption. When on, outgoing 1:1 "
            "and group messages are encrypted by default and inbound OMEMO "
            "messages are decrypted transparently."
        ),
    )
    xmpp_omemo_store: str | None = Field(
        None,
        description=(
            "JSON file holding this account's OMEMO identity, sessions and trust "
            "decisions. Must be durable and private to this account. Defaults to "
            "$XDG_STATE_HOME/xmpp-mcp/omemo/<bare-jid>.json."
        ),
    )
    xmpp_omemo_trust: Literal["btbv", "manual"] = Field(
        "btbv",
        description=(
            "OMEMO trust policy: 'btbv' (blind trust before verification) or "
            "'manual' (encryption fails until each new device is trusted with "
            "omemo_set_trust)."
        ),
    )
    xmpp_omemo_require: bool = Field(
        False,
        description=(
            "Refuse to send any message unencrypted (send_message / "
            "send_room_message with encrypt=false fail)."
        ),
    )

    # --- Claude Code channel (push mode) --------------------------------------
    xmpp_channel: bool = Field(
        False,
        description=(
            "Declare the Claude Code 'claude/channel' capability and push every "
            "inbound message / contact request / room invitation into the "
            "session as a <channel source=\"xmpp\"> event (stdio transport; "
            "launch Claude Code with --dangerously-load-development-channels "
            "server:<name>)."
        ),
    )

    xmpp_heartbeat_file: str | None = Field(
        None,
        description=(
            "Write a JSON heartbeat (connection state, pid, time) here every 20s "
            "so a supervisor can restart a dead or wedged server. Default in "
            "channel mode: .xmpp-heartbeat.json in the working directory. "
            "'off' disables it."
        ),
    )

    # --- Openfire REST API admin (optional) -----------------------------------
    openfire_base_url: str | None = Field(
        None,
        description="Base URL of the Openfire REST API plugin, e.g. http://openfire:9090",
    )
    openfire_secret_key: str | None = Field(
        None, description="Openfire REST API shared secret key (Authorization header)"
    )
    openfire_admin_user: str | None = Field(
        None, description="Openfire admin username (alternative to secret key)"
    )
    openfire_admin_password: str | None = Field(
        None, description="Openfire admin password (used with openfire_admin_user)"
    )
    openfire_verify_tls: bool = Field(
        True, description="Verify TLS certificates when calling the Openfire REST API"
    )

    @property
    def openfire_enabled(self) -> bool:
        """True when enough Openfire settings are present to attempt admin calls."""
        if not self.openfire_base_url:
            return False
        has_secret = bool(self.openfire_secret_key)
        has_basic = bool(self.openfire_admin_user and self.openfire_admin_password)
        return has_secret or has_basic


def load_settings() -> Settings:
    """Load settings from the environment. Raises if required XMPP_* vars are missing.

    ``XMPP_ACCOUNT_FILE`` (written by ``python -m xmpp_mcp setup``) points to a
    JSON file whose keys are setting names without the ``xmpp_`` prefix
    (``jid``, ``password``, ``ca_file``, ...). Environment variables win over it.
    """
    import json
    import os
    from pathlib import Path

    values: dict[str, object] = {}
    account_file = os.environ.get("XMPP_ACCOUNT_FILE")
    if account_file:
        data = json.loads(Path(account_file).expanduser().read_text())
        for key, value in data.items():
            name = f"xmpp_{key}"
            if name in Settings.model_fields and name.upper() not in os.environ and value is not None:
                values[name] = value
    return Settings(**values)  # type: ignore[arg-type]
