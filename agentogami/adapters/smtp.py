"""Send one email through the client's own SMTP account (rank 1 of docs/use-cases/PLAN.md section 4).

The capability `email` (agentogami/capabilities/email) owns the rules of a call (who may be written to, the size of a
message); this module only builds the message and talks SMTP. It never sees a model, a spec or a run.

What a lost answer means (design section 8.3: email is `WRITE_UNSAFE`). The server takes responsibility for a message only
when it answers 250 to the end of DATA (RFC 5321 section 4.1.1.4), so:

- every failure before the message's content is sent (address, connect, TLS, EHLO, AUTH, MAIL, RCPT, and a refused
  DATA command) is `NotSent`: nothing can have been delivered;
- a definite 4xx or 5xx answer to the end of DATA is `NotSent` too: the server refused the message;
- anything else once the content started (a timeout, a dropped connection, an unreadable answer) is `Unknown`: the
  message may have been delivered. It is never sent again (I7).

Ported from hermes-agent@0a374d167 plugins/platforms/email/adapter.py:_open_smtp, _tls_context, _normalize_security,
_EmailAdapter._smtp_send and SMTP_CONNECT_TIMEOUT, with changes: no plain-text mode and no unverified TLS (the client's
password travels on this connection), the socket dials a checked public address only (the platform's egress rule,
adapters/http/web.public_connect_ips), the steps are run one by one so a lost answer can be told from a refusal, and the
connection is always closed.
"""
from __future__ import annotations

import asyncio
import re
import smtplib
import socket
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from email.utils import formatdate, make_msgid
from typing import Any, Callable, Literal

__all__ = ["CONNECT_TIMEOUT_S", "SECURITY", "SmtpAccount", "NotSent", "Sent", "Unknown", "build_message", "deliver",
           "public_session", "probe"]

# OBSERVED: hermes-agent@0a374d167 plugins/platforms/email/adapter.py SMTP_CONNECT_TIMEOUT (30 s, every socket operation).
CONNECT_TIMEOUT_S = 30.0
# OBSERVED (Hermes _SECURITY_ALIASES `tls` and `starttls`); `plain` is left out: the account's password is sent on it.
SECURITY = ("starttls", "tls")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+")


@dataclass(frozen=True)
class SmtpAccount:
    """The nonsecret half of a client's mail account (the credential card's typed destination, kind `smtp`)."""
    host: str
    port: int
    security: Literal["starttls", "tls"]
    sender: str
    username: str

    def __post_init__(self):
        if not isinstance(self.host, str) or len(self.host) > 253 or not _HOST.fullmatch(self.host):
            raise ValueError("the mail server must be one host name")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("the mail server port must be a number from 1 to 65535")
        if self.security not in SECURITY:
            raise ValueError("the mail server security must be starttls or tls")
        if not isinstance(self.username, str) or not self.username or len(self.username) > 254 or any(
                ord(char) < 33 or ord(char) == 127 for char in self.username):
            raise ValueError("the mail login must be one word")


@dataclass(frozen=True)
class Sent:
    message_id: str


@dataclass(frozen=True)
class NotSent:
    """Nothing can have been delivered. `reason` is a fixed word, never the server's text (it may echo an address)."""
    reason: str


@dataclass(frozen=True)
class Unknown:
    reason: str = "answer_lost"


def build_message(account: SmtpAccount, *, to: str, subject: str, body: str) -> EmailMessage:
    """One plain-text message. The header values were checked by the capability; the SMTP policy refuses a line break in
    one again (`email.policy` raises on CR or LF in a header value)."""
    message = EmailMessage(policy=SMTP_POLICY)
    message["From"] = account.sender
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=False, usegmt=True)
    message["Message-ID"] = make_msgid(domain=account.sender.rpartition("@")[2] or None)
    message.set_content(body, subtype="plain", charset="utf-8")
    return message


def _tls() -> ssl.SSLContext:
    # Hermes _tls_context(verify=True): the default verified context; there is no switch to turn verification off.
    return ssl.create_default_context()


class _PublicSmtp(smtplib.SMTP):
    """smtplib's client that dials only a checked public address of the host; TLS still names the host itself."""

    def _get_socket(self, host, port, timeout):  # noqa: D401 - smtplib's own hook
        from agentogami.adapters.http.web import public_connect_ips
        last: Exception | None = None
        for address in public_connect_ips(host, port):
            try:
                return socket.create_connection((address, port), timeout, self.source_address)
            except OSError as error:
                last = error
        raise last or OSError("no address")


class _PublicSmtpSsl(smtplib.SMTP_SSL):
    def _get_socket(self, host, port, timeout):
        raw = _PublicSmtp._get_socket(self, host, port, timeout)
        return self.context.wrap_socket(raw, server_hostname=self._host)


def public_session(account: SmtpAccount, timeout_s: float):
    """An open, encrypted SMTP session with the account's server (blocking; run it in a thread)."""
    if account.security == "tls":
        return _PublicSmtpSsl(account.host, account.port, timeout=timeout_s, context=_tls())
    session = _PublicSmtp(account.host, account.port, timeout=timeout_s)
    try:
        session.starttls(context=_tls())
    except Exception:
        session.close()
        raise
    return session


def _close(session: Any) -> None:
    # Hermes _smtp_send: quit, else close; never raise from here
    try:
        session.quit()
    except Exception:  # noqa: BLE001
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass


def _deliver(open_session: Callable[[SmtpAccount, float], Any], account: SmtpAccount, password: str,
             message: EmailMessage, timeout_s: float):
    try:
        session = open_session(account, timeout_s)
    except Exception:  # noqa: BLE001 - nothing was sent; the server's text is not passed on
        return NotSent("connect_failed")
    try:
        try:
            session.ehlo()
            session.login(account.username, password)
        except smtplib.SMTPAuthenticationError:
            return NotSent("login_refused")
        except Exception:  # noqa: BLE001
            return NotSent("login_failed")
        try:
            code, _ = session.mail(account.sender)
            if code != 250:
                return NotSent("sender_refused")
            code, _ = session.rcpt(str(message["To"]))
            if code not in (250, 251):
                return NotSent("recipient_refused")
        except Exception:  # noqa: BLE001 - MAIL and RCPT carry no message content
            return NotSent("envelope_failed")
        try:
            code, _ = session.data(message.as_bytes())
        except smtplib.SMTPDataError:
            # a definite refusal: of the DATA command itself, or of the message at its end (4xx/5xx)
            return NotSent("message_refused")
        except Exception:  # noqa: BLE001 - the content may have reached the server
            return Unknown()
        if code != 250:
            return NotSent("message_refused") if 400 <= code < 600 else Unknown()
        return Sent(str(message["Message-ID"]))
    finally:
        _close(session)


async def deliver(account: SmtpAccount, password: str, message: EmailMessage, *, open_session=public_session,
                  timeout_s: float = CONNECT_TIMEOUT_S):
    """Send `message` once. Returns `Sent`, `NotSent` or `Unknown`; never raises for a server's fault and never retries."""
    return await asyncio.to_thread(_deliver, open_session, account, password, message, timeout_s)


def _probe(open_session, account: SmtpAccount, password: str, timeout_s: float) -> dict:
    try:
        session = open_session(account, timeout_s)
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "smtp_connect_failed"}
    try:
        session.ehlo()
        session.login(account.username, password)
        return {"ok": True, "error": None}
    except smtplib.SMTPAuthenticationError:
        return {"ok": False, "error": "smtp_login_refused"}
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "smtp_probe_failed"}
    finally:
        _close(session)


async def probe(account: SmtpAccount, password: str, *, open_session=public_session,
                timeout_s: float = CONNECT_TIMEOUT_S) -> dict:
    """The key test of a mail account: connect, encrypt, log in, quit (Hermes _probe_smtp). No message is sent."""
    return await asyncio.to_thread(_probe, open_session, account, password, timeout_s)
