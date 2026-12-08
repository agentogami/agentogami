"""The installed suite's persisted release-N proof (03.27; design 12.6/B7)."""

from agentogami.testing.conformance.migrations import check_release_n_work_resumes_on_n_plus_1


def test_client_persisted_release_migration(pg_schema):
    check_release_n_work_resumes_on_n_plus_1(pg_schema)
