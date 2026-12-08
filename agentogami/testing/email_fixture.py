"""The offline checker's harness for the email capability's `EmailLostResponseFixture`."""
from contextlib import contextmanager

from agentogami.capabilities.email.fixture import EmailLostResponseFixture

__all__ = ["EmailLostResponseFixture", "setup"]


@contextmanager
def setup(fixture: EmailLostResponseFixture):
    """The bound mail sender the declaration's callback closes over (hosts/email._Bound)."""
    from agentogami.hosts.email import EmailHost
    assert fixture.spec.name == "send_email" and type(fixture.host._host) is EmailHost
    assert any(cell.cell_contents is fixture.host for cell in fixture.callback.__closure__ or ())
    yield fixture.host
