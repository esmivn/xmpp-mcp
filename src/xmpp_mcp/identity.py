"""Sender identity carried inside every message body (so inside the OMEMO envelope).

An XMPP JID says *which account* wrote, not *who* that is or *which agent*
behind it. With ``XMPP_IDENTITY`` set, every outgoing message gets a first line

    [from: Alan's build agent (team Atlas) | billing]

(identity, then optionally the local agent/session it was sent for). It sits in
the body, so with OMEMO it is end-to-end encrypted like the rest of the text and
plain XMPP clients simply show it. The receiving xmpp-mcp strips the line and
reports it as ``sender_identity`` / ``sender_agent`` on the inbox record and in
channel pushes.

The line is self-asserted: it tells you what the sender *claims*. The JID and
the OMEMO fingerprint/trust are what authenticate the sender.
"""

from __future__ import annotations

import re

PREFIX = "[from: "
_MAX = 200
_HEADER = re.compile(r"\A\[from: (?P<who>[^\]\n|]+?)(?: \| (?P<agent>[^\]\n|]+?))?\]\n")


def _clean(text: str) -> str:
    text = " ".join(text.split())  # no newlines / runs of whitespace
    text = text.replace("]", ")").replace("|", "/")
    return text[:_MAX].strip()


def header(identity: str | None, agent: str | None = None, fallback: str | None = None) -> str:
    """Header line for an outgoing body, or '' when there is nothing to say."""
    if not (identity or agent):
        return ""
    who = _clean(identity or "") or _clean(fallback or "")
    if not who:
        return ""
    line = PREFIX + who
    if agent and _clean(agent):
        line += " | " + _clean(agent)
    return line + "]\n"


def stamp(body: str, identity: str | None, agent: str | None = None, fallback: str | None = None) -> str:
    """Prefix ``body`` with the identity header (no-op without identity/agent)."""
    return header(identity, agent, fallback) + body


def parse(body: str) -> tuple[str | None, str | None, str]:
    """Split a received body into (identity, agent, text)."""
    m = _HEADER.match(body or "")
    if not m:
        return None, None, body
    return m.group("who"), m.group("agent"), body[m.end() :]
