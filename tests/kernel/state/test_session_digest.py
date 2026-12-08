"""S4a follow-up (review d272 finding 2): the stored session digest is frozen by a pinned vector.

Rows store `session_digest` (0030, S4a intents, later S9 erased runs). A change to the domain, the separators or
the array order would orphan those digests, and the owned-attachment tests compare the function only with itself.
"""

from agentogami.contracts import Scope
from agentogami.kernel.state.session_digest import session_digest


def test_session_digest_vector_is_frozen_for_a_tenant_scoped_brain_session():
    assert session_digest(Scope(client_id='c1', tenant_id='t1'), 'brain:ws_0123456789ab') == (
        '9dc766ed732e91712c0425dd148dcbecd3d1f517ab75578f9502461030ae4d7d')
