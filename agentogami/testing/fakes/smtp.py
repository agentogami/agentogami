"""A fake SMTP server for the email capability's tests: nothing leaves the process.

`FakeSmtp.open_session` is the SMTP adapter's seam (`adapters/smtp.deliver(open_session=...)`). Each session records what
the client said; `mode` decides how the server behaves:

- `ok`: every command answers 250 and the message is kept in `delivered`;
- `refuse_login`: AUTH fails with 535 (nothing can have been sent);
- `refuse_recipient`: RCPT answers 550;
- `refuse_message`: the end of DATA answers 554 (a definite refusal);
- `lost_after_data`: the message reaches the server (it is kept in `delivered`) and then the connection drops before the
  answer: the outcome is unknown to the client, and the email WAS sent;
- `connect_fails`: the connection cannot be opened.
"""
from __future__ import annotations

import smtplib
from dataclasses import dataclass, field
from email import message_from_bytes
from email.policy import default as _DEFAULT

__all__ = ["FakeSmtp"]


@dataclass
class FakeSmtp:
    mode: str = "ok"
    password: str | None = None              # when set, AUTH accepts only this password
    sessions: list[dict] = field(default_factory=list)
    delivered: list = field(default_factory=list)

    def open_session(self, account, timeout_s):
        if self.mode == "connect_fails":
            raise OSError("connection refused")
        record = {"host": account.host, "port": account.port, "security": account.security, "timeout_s": timeout_s,
                  "commands": [], "closed": False}
        self.sessions.append(record)
        return _Session(self, record)


class _Session:
    def __init__(self, server: FakeSmtp, record: dict):
        self._server, self._record = server, record

    def _say(self, *command):
        self._record["commands"].append(command)

    def ehlo(self, name=""):
        self._say("EHLO")
        return 250, b"ok"

    def login(self, user, password):
        self._say("AUTH", user)
        if self._server.mode == "refuse_login" or (self._server.password is not None and password != self._server.password):
            raise smtplib.SMTPAuthenticationError(535, b"5.7.8 authentication failed")
        return 235, b"ok"

    def mail(self, sender, options=()):
        self._say("MAIL", sender)
        return 250, b"ok"

    def rcpt(self, recipient, options=()):
        self._say("RCPT", recipient)
        return (550, b"no such user") if self._server.mode == "refuse_recipient" else (250, b"ok")

    def data(self, content):
        self._say("DATA", len(content))
        if self._server.mode == "refuse_message":
            raise smtplib.SMTPDataError(554, b"message refused")
        self._server.delivered.append(message_from_bytes(content, policy=_DEFAULT))
        if self._server.mode == "lost_after_data":
            raise smtplib.SMTPServerDisconnected("connection lost")
        return 250, b"queued"

    def quit(self):
        self._say("QUIT")
        self._record["closed"] = True
        return 221, b"bye"

    def close(self):
        self._record["closed"] = True
