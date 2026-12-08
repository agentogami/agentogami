"""05.48: public offline findings reuse the canonical check report and renderer."""

import json

import pytest
from pydantic import ValidationError

from agentogami import api


def test_public_offline_report_boundary_preserves_findings_and_json_bytes():
    for name in ("SpecReport", "Refusal", "render_json"):
        assert hasattr(api, name), f"missing public offline report interface: {name}"

    from agentogami.hosts import check
    from agentogami.kernel.compose import validation

    assert api.SpecReport is check.SpecReport
    assert api.Refusal is check.Refusal is validation.Refusal
    assert api.render_json is check.render_json
    report = api.SpecReport(refusals=(api.Refusal(
        rule="parse", where="draft", message="invalid caf\u00e9 draft",
    ),), validation=None, composition=None)
    assert not report.ok
    assert api.render_json(report) == (
        '{\n  "catalog": [],\n  "composition": null,\n  "ok": false,\n  "refusals": [\n'
        '    {\n      "hint": null,\n      "message": "invalid caf\\u00e9 draft",\n'
        '      "rule": "parse",\n      "where": "draft"\n    }\n  ],\n  "validation": null\n}'
    )
    assert json.loads(api.render_json(report))["refusals"][0]["where"] == "draft"
    with pytest.raises(ValidationError):
        report.composition = None
    with pytest.raises(ValidationError):
        api.SpecReport(refusals=(), validation=None, composition=None, trusted=True)


def test_offline_report_compatibility_aliases_share_pure_record_owners():
    from agentogami import check_reports, profile_limits, validation_reports
    from agentogami.hosts import check
    from agentogami.kernel import compose
    from agentogami.kernel.compose import profiles, scan, validation

    for name in (*check_reports.__all__, "_Record"):
        assert getattr(check, name) is getattr(check_reports, name), name
    for name in ("_Count", "_Seconds", "_Record", "RunLimitNumbers"):
        assert getattr(profiles, name) is getattr(profile_limits, name), name
    for name in ("_ReportRecord", "Refusal", "CapabilityReport", "ValidationReport"):
        assert getattr(validation, name) is getattr(validation_reports, name), name
    for name in ("ClientCheck", "ScanProblem"):
        assert getattr(scan, name) is getattr(validation_reports, name), name
    for name in ("Refusal", "ValidationReport", "ClientCheck", "ScanProblem"):
        assert getattr(compose, name) is getattr(validation_reports, name), name
    assert compose.RunLimitNumbers is profile_limits.RunLimitNumbers
    assert api.SpecReport.__module__ == "agentogami.check_reports"
    assert api.Refusal.__module__ == "agentogami.validation_reports"
    assert api.render_json.__module__ == "agentogami.check_reports"
