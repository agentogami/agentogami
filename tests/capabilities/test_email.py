"""The email capability's rules and the SMTP adapter, offline (a fake SMTP server; no network).

Each guard is tested by its attack: the forbidden call is refused with a reason the model can act on, before anything is
asked or sent. The adapter's outcome rule: before the message's content, a failure is "not sent"; a definite refusal of the
message is "not sent"; a lost answer after the content is "unknown" (design section 8.3, email is WRITE_UNSAFE).
"""
import socket

import pytest

from agentogami.adapters import smtp
from agentogami.adapters.http.web import WebAddressRefused
from agentogami.capabilities.email.adapter import (EmailRefused, SendEmailArgs, TOOL, address_of, allowed, check_call,
                                                 make_parts, rule_of)
from agentogami.capabilities.email.descriptor import EmailConfig, descriptor
from agentogami.connector_recipes import ASKS_FIRST
from agentogami.contracts import EffectClass, GuardViolation
from agentogami.testing.db import run_async
from agentogami.testing.fakes.smtp import FakeSmtp

ACCOUNT = smtp.SmtpAccount(host="smtp.bakery.example", port=587, security="starttls", sender="orders@bakery.example",
                           username="orders@bakery.example")


def _config(**changes):
    return EmailConfig.model_validate({"account": "bakery_mail", "allowed_recipients": ["ana@client.example",
                                                                                      "@bakery.example"], **changes})


def _args(to="ana@client.example", subject="Your order", body="It is ready."):
    return SendEmailArgs(to=to, subject=subject, body=body)


# ---- recipients ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("attack", [
    "ana@client.example\r\nBcc: everyone@elsewhere.example",   # header injection through the recipient
    "ana@client.example\nBcc: x@elsewhere.example",
    "ana@client.example, boss@elsewhere.example",              # a second recipient smuggled in a list
    "ana@client.example;boss@elsewhere.example",
    "Ana <ana@client.example>",                                # a display name (and a second address inside it)
    "\"ana@client.example\"@elsewhere.example",
    "ana@client.example ",
    "ana@localhost",
])
def test_a_recipient_that_is_not_one_plain_address_is_refused_never_cleaned(attack):
    with pytest.raises(EmailRefused) as refused:
        address_of(attack)
    assert "nothing was sent" in refused.value.model_reason


def test_the_allowed_list_matches_an_exact_address_or_exactly_its_domain():
    rules = (rule_of("Ana@Client.example"), rule_of("@bakery.example"))
    assert rules == ("ana@client.example", "@bakery.example")
    assert allowed(rules, address_of("ANA@client.example"))
    assert allowed(rules, address_of("staff@bakery.example"))
    assert not allowed(rules, address_of("bob@client.example"))
    assert not allowed(rules, address_of("staff@mail.bakery.example")), "a subdomain is another domain"
    assert not allowed(rules, address_of("staff@bakery.example.evil.example"))
    # `*` is no wildcard: `*@bakery.example` is the one address with that local part, never every address there
    assert not allowed((rule_of("*@bakery.example"),), address_of("staff@bakery.example"))
    for bad in ("*", "@*", "@*.example", "bakery.example", "@", ""):
        with pytest.raises(ValueError):
            rule_of(bad)


def test_the_config_needs_a_list_of_recipients_and_refuses_a_wildcard():
    with pytest.raises(ValueError):
        EmailConfig.model_validate({"account": "bakery_mail", "allowed_recipients": []})
    with pytest.raises(ValueError):
        EmailConfig.model_validate({"account": "bakery_mail", "allowed_recipients": ["*"]})
    with pytest.raises(ValueError):
        EmailConfig.model_validate({"account": "bakery_mail"})
    config = _config()
    assert (config.max_per_run, config.max_subject_chars, config.max_body_chars) == (5, 200, 10_000)


def test_the_config_passes_composes_secret_and_deploy_detail_check():
    """The config names a card (its ref) and addresses, never a host, a port or a password: compose's check accepts it."""
    from agentogami.kernel.compose.capabilities import check_capabilities
    checked, failed = check_capabilities({"email": "agentogami.capabilities.email.descriptor:descriptor"},
                                         {"email": {"account": "bakery_mail", "allowed_recipients": ["@bakery.example"]}})
    assert not failed and checked["email"].problems == (), (failed, checked["email"].problems)


@pytest.mark.parametrize("args, why", [
    (dict(to="bob@elsewhere.example"), "not on the list of recipients the client set"),
    (dict(subject="Hello\r\nBcc: everyone@elsewhere.example"), "one line"),
    (dict(subject="Hello\nX-Header: 1"), "one line"),
    (dict(subject="x" * 201), "longer than 200 characters"),
    (dict(body="x" * 10_001), "longer than 10000 characters"),
])
def test_each_rule_of_a_call_refuses_its_attack_in_words_the_model_can_act_on(args, why):
    with pytest.raises(EmailRefused) as refused:
        check_call(_config(), _args(**args))
    assert why in refused.value.model_reason and "nothing was sent" in refused.value.model_reason


def test_the_tool_is_an_unsafe_write_asked_on_every_call_whose_card_shows_the_whole_message():
    parts = make_parts(object(), _config())
    [binding] = parts.tools
    spec = binding.spec
    assert spec.name == TOOL and spec.effect is EffectClass.WRITE_UNSAFE and spec.approval.kind == "when"
    assert set(spec.scopes) == {"connectors.write"} and binding.fn._agentogami_email is True
    assert binding.fixtures and binding.fixtures[0].callback is binding.fn
    assert ASKS_FIRST in binding.fn.__doc__ and "never send it again" in binding.fn.__doc__
    body = "Line one.\nLine two, the last."
    card = spec.describe(_args(to="Ana@client.example", body=body))
    assert "ana@client.example" in card and "Subject: Your order" in card and body in card
    assert spec.resolve_resource(_args(), None) == "email:recipient:ana@client.example"
    with pytest.raises(EmailRefused):
        spec.resolve_resource(_args(to="bob@elsewhere.example"), None)


def test_the_descriptor_is_inert_without_a_trusted_host():
    class Ctx:
        config = _config()
    with pytest.raises(GuardViolation):
        descriptor.build(Ctx())


# ---- the SMTP adapter -------------------------------------------------------------------------------------------------


def _deliver(server, password="app-password"):
    message = smtp.build_message(ACCOUNT, to="ana@client.example", subject="Your order", body="It is ready.")
    return run_async(smtp.deliver(ACCOUNT, password, message, open_session=server.open_session))


def test_a_delivered_message_is_sent_once_from_the_account_to_the_one_recipient():
    server = FakeSmtp(password="app-password")
    result = _deliver(server)
    assert isinstance(result, smtp.Sent) and result.message_id
    [message] = server.delivered
    assert (message["From"], message["To"], message["Subject"]) == ("orders@bakery.example", "ana@client.example",
                                                                    "Your order")
    assert message.get_content().strip() == "It is ready." and not message.is_multipart(), "plain text, no attachment"
    [session] = server.sessions
    commands = [command[0] for command in session["commands"]]
    assert commands == ["EHLO", "AUTH", "MAIL", "RCPT", "DATA", "QUIT"] and session["closed"]
    assert session["timeout_s"] == 30.0


@pytest.mark.parametrize("mode, expected", [("connect_fails", "connect_failed"), ("refuse_login", "login_refused"),
                                            ("refuse_recipient", "recipient_refused"),
                                            ("refuse_message", "message_refused")])
def test_a_failure_before_or_a_refusal_of_the_message_is_not_sent(mode, expected):
    server = FakeSmtp(mode=mode)
    result = _deliver(server)
    assert result == smtp.NotSent(expected)
    assert all(session["closed"] for session in server.sessions)


def test_a_lost_answer_after_the_message_is_unknown_not_a_failure():
    server = FakeSmtp(mode="lost_after_data")
    assert isinstance(_deliver(server), smtp.Unknown)
    assert len(server.delivered) == 1, "the server did get the message: retrying would send it twice"


def test_a_header_with_a_line_break_cannot_be_written_into_a_message():
    with pytest.raises(ValueError):
        smtp.build_message(ACCOUNT, to="ana@client.example", subject="Hi\r\nBcc: x@elsewhere.example", body="x").as_bytes()


def test_the_real_session_dials_only_a_public_address(monkeypatch):
    """The client types the mail server's name; a name that resolves to a private or loopback address is never dialled
    (the platform's egress rule), so a card cannot reach the platform's own network."""
    dialled = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                                                                  ("10.0.0.5", 587))])
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: dialled.append(a) or (_ for _ in ()).throw(OSError()))
    with pytest.raises(WebAddressRefused):
        smtp.public_session(ACCOUNT, 5.0)
    assert not dialled
    message = smtp.build_message(ACCOUNT, to="ana@client.example", subject="s", body="b")
    assert run_async(smtp.deliver(ACCOUNT, "pw", message, timeout_s=5.0)) == smtp.NotSent("connect_failed")
    for host in ("localhost", "metadata.google.internal"):
        with pytest.raises(ValueError):
            smtp.SmtpAccount(host=host, port=25, security="tls", sender="a@b.example", username="u") if host == "localhost" \
                else smtp.public_session(smtp.SmtpAccount(host=host, port=25, security="tls", sender="a@b.example",
                                                          username="u"), 5.0)


def test_an_account_refuses_plain_text_and_a_bad_port():
    for change in (dict(security="plain"), dict(port=0), dict(host="smtp.bakery.example/x"), dict(username="a b")):
        with pytest.raises(ValueError):
            smtp.SmtpAccount(**{**ACCOUNT.__dict__, **change})


# ---- the host's sender (hosts/email.py) --------------------------------------------------------------------------------


def _send(bound, args, *, run="run-1", inside=True, config=None):
    """`bound.send` as dispatch calls it: inside the call's own authority (namespace and authorized action)."""
    from types import SimpleNamespace
    from agentogami.contracts import Principal
    from agentogami.kernel.dispatch.capability import _authorized
    from agentogami.kernel.dispatch.namespaces import namespace_authority, namespace_call
    principal = Principal(client_id="c1", tenant_id="t1", subject_id="visitor", kind="user", scopes={"connectors.write"})
    identity = SimpleNamespace(principal=principal, run_id=run, generation=0)
    action = SimpleNamespace(prepared=SimpleNamespace(call_key=(run, "call-1"), args=args), generation=0)

    async def go():
        if not inside:
            return await bound.send(action, config or _config())
        with namespace_authority(("k",), SimpleNamespace(identity=identity), "email", EffectClass.WRITE_UNSAFE,
                                 cancelled=lambda: False), namespace_call(("k",)), _authorized(action):
            return await bound.send(action, config or _config())
    return run_async(go())


def test_a_self_test_email_reaches_only_the_stand_in_and_reads_no_password():
    from agentogami.hosts.email import EmailHost, STAND_IN_ANSWER

    class NoCustody:
        def _resolver(self, *args, **kwargs):
            raise AssertionError("a self-test email read a password")

    def no_server(*args):
        raise AssertionError("a self-test email opened a connection")
    host = EmailHost(NoCustody(), authority=None, client_id="c1", owner=("c1", "t1", "owner"), fake_writes=True,
                     open_session=no_server)
    outcome = _send(host.bind(object()), {"to": "ana@client.example", "subject": "Ready", "body": "Your order is ready."})
    assert outcome.kind.value == "success" and outcome.model_result["note"] == STAND_IN_ANSWER
    assert host.fake_effects == [{"to": "ana@client.example", "subject": "Ready", "body": "Your order is ready."}]


def test_the_sender_refuses_outside_dispatch_another_account_and_more_than_the_runs_limit():
    from agentogami.hosts.email import EmailHost
    args = {"to": "ana@client.example", "subject": "Ready", "body": "Ready."}
    host = EmailHost(None, authority=None, client_id="c1", owner=("c1", "t1", "owner"), fake_writes=True)
    with pytest.raises(GuardViolation):
        _send(host.bind(object()), args, inside=False)
    other = EmailHost(None, authority=None, client_id="c1", owner=("c1", "t2", "owner"), fake_writes=True)
    assert _send(other.bind(object()), args).model_result["error"] == "email_not_connected"
    unbound = EmailHost(None, authority=None, client_id="c1")   # a host that cannot say whose account it is
    assert _send(unbound.bind(object()), args).model_result["error"] == "email_not_connected"
    limited = _config(max_per_run=2)
    results = [_send(host.bind(object()), args, config=limited).kind.value for _ in range(3)]
    assert results == ["success", "success", "no_effect_failure"] and len(host.fake_effects) == 2
    assert _send(host.bind(object()), args, run="run-2", config=limited).kind.value == "success", "the count is per run"
    # the rules are checked again where the email is sent (a call that skipped preparation is still refused)
    refused = _send(host.bind(object()), {**args, "to": "boss@elsewhere.example"}, run="run-3")
    assert refused.model_result["error"] == "email_refused" and len(host.fake_effects) == 3
