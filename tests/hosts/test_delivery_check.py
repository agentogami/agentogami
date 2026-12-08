"""F4: `agentogami check` reads the delivery file with the other two (hosts/check.py:_delivery_finding)."""

from __future__ import annotations

from pathlib import Path

from delivery_harness import delivery_client
from wiring_harness import edit_yaml

from agentogami.hosts.check import check_client, render_text


def refusals(root: Path):
    report = check_client(root, "dev")
    return report, [item for item in report.file_refusals if item.rule == "delivery"]


def test_check_reports_a_good_delivery_file_as_clean(tmp_path: Path) -> None:
    report, found = refusals(delivery_client(tmp_path))
    assert found == [] and "deploy/dev.delivery.yaml" not in render_text(report)  # (secrets of the fixture are unresolved: ok is not asked)


def test_check_rejects_the_public_widget_on_an_internal_agent(tmp_path: Path) -> None:
    """The delivery file attaches the widget; the agent says internal and the deploy file declares only private channels."""
    root = delivery_client(tmp_path, audience="internal", channels=("authenticated_api",))
    report, found = refusals(root)
    assert report.ok is False and len(found) == 1
    assert found[0].where == "deploy/dev.delivery.yaml" and "internal agent cannot be attached" in found[0].message
    assert "deploy/dev.delivery.yaml" in render_text(report) and "check failed" in render_text(report)


def test_check_rejects_a_widget_the_deploy_file_does_not_declare(tmp_path: Path) -> None:
    root = delivery_client(tmp_path, channels=("authenticated_api",))
    report, found = refusals(root)
    assert report.ok is False and "public_widget" in found[0].message


def test_check_names_a_bad_delivery_key_not_its_value(tmp_path: Path) -> None:
    root = delivery_client(tmp_path)
    edit_yaml(root / "deploy" / "dev.delivery.yaml", lambda data: data["widget"].update(session_secret="literal-must-not-be-echoed-0123456789"))
    report, found = refusals(root)
    assert report.ok is False and "session_secret" in found[0].message
    assert "literal-must-not-be-echoed" not in render_text(report)


def test_check_without_a_delivery_file_is_unchanged(tmp_path: Path) -> None:
    report, found = refusals(delivery_client(tmp_path, file=False))
    assert found == []
