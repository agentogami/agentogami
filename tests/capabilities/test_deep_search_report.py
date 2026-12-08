"""04.64: typed reports fail closed; external citations remain bounded data."""
import importlib
import importlib.util

import pytest


def test_deep_search_report_rejects_unvalidated_or_unobserved_sources():
    assert importlib.util.find_spec("agentogami.capabilities.deep_search"), "deep-search typed report is missing"
    reports = importlib.import_module("agentogami.capabilities.deep_search.report")
    raw = '{"summary":"Finding","sources":[{"url":"https://public.example/page","title":"Source"}]}'
    report = reports.validate_report(raw, {"https://public.example/page"})
    assert report.model_dump(mode="json") == {
        "summary": "Finding", "sources": [{"url": "https://public.example/page", "title": "Source"}]}
    for value, observed in ((raw, set()), ("plain unvalidated answer", set()),
                            (raw.replace("https://public.example/page", "javascript:alert(1)"), {"javascript:alert(1)"}),
                            (raw.replace("Finding", "x" * 10_001), {"https://public.example/page"}),
                            (raw.replace('"summary":', '"unexpected":true,"summary":'), {"https://public.example/page"})):
        with pytest.raises(ValueError):
            reports.validate_report(value, observed)


def test_deep_search_child_receives_the_exact_report_schema_contract():
    reports = importlib.import_module("agentogami.capabilities.deep_search.report")
    instructions = getattr(reports, "report_instructions", None)
    assert callable(instructions), "deep-search child has no output-contract instructions"
    import json
    contract = instructions()
    assert "ONLY the JSON value" in contract and "observed" in contract
    assert json.dumps(reports.SourcedReport.model_json_schema(), ensure_ascii=False) in contract
