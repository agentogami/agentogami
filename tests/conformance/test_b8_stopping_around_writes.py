"""B8: actual host/runtime stopping and durable cross-run resource exclusion."""
from agentogami.testing.conformance.stopping import check_keyless_write, check_resource_contention, check_write_stop
from agentogami.testing.red_board import reference_kernel


def test_b8_stopping_around_writes(pg_schema):
    for mode in ("unknown", "active_time"):
        check_write_stop(reference_kernel(pg_schema, profile="act"), mode)
    for mode in ("released", "busy", "unknown", "different_key"):
        check_resource_contention(reference_kernel(pg_schema, profile="act"), mode)
    check_keyless_write(reference_kernel(pg_schema, profile="act"))


def test_no_summary_while_operation_unknown(pg_schema):
    check_write_stop(reference_kernel(pg_schema, profile="act"), "summary")
