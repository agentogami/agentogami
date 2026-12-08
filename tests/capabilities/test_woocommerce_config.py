"""P84 (golden shop G6 run 2): `add_capability woocommerce` was refused with "invalid config for the capability's config_model"
and no field named, because WooCommerceConfig required `idempotency_window_s`, a field nothing told the brain about. The brain
guessed `base_url` (a deploy-file value, refused again) and spent two of its three correction cycles. A bare
`add_capability woocommerce` now works on the window's default, and every refusal of a config_model names the field and what
it expects, never a value.
"""
import math

import pytest
from pydantic import ValidationError

from agentogami.capabilities.catalog import CATALOG
from agentogami.capabilities.woocommerce.descriptor import WooCommerceConfig
from agentogami.kernel.compose.capabilities import check_capabilities


def test_a_bare_woocommerce_config_gets_the_default_write_window():
    assert WooCommerceConfig.model_validate({}).idempotency_window_s == 600.0
    assert WooCommerceConfig.model_validate({"idempotency_window_s": 60.0}).idempotency_window_s == 60.0, 'an explicit window wins'


@pytest.mark.parametrize("window", [0, -5.0, math.inf, math.nan, "600", None, True])
def test_a_bad_window_is_still_refused(window):
    with pytest.raises(ValidationError):
        WooCommerceConfig.model_validate({"idempotency_window_s": window})


def test_the_composition_check_accepts_a_bare_add_capability_woocommerce():
    checked, failed = check_capabilities(CATALOG, {"woocommerce": {}})
    assert failed == {} and checked["woocommerce"].problems == ()
    assert checked["woocommerce"].config.idempotency_window_s == 600.0


def test_a_refusal_of_the_woocommerce_config_names_the_field_and_its_type():
    checked, _ = check_capabilities(CATALOG, {"woocommerce": {"idempotency_window_s": "soon"}})
    [problem] = checked["woocommerce"].problems
    assert problem == ("invalid config for the capability's config_model: idempotency_window_s must be a number above 0"), problem
    assert "soon" not in problem


def test_compose_validate_has_no_capability_refusal_for_a_bare_woocommerce_and_names_a_bad_window():
    """The designer's `add_capability woocommerce` with no config is checked by exactly this call (`compose.validate`)."""
    from pathlib import Path
    import yaml
    from agentogami.contracts import AgentSpec
    from agentogami.kernel.compose import DeploySpec, validate
    example = Path(__file__).resolve().parents[2] / "examples" / "assist_minimal"
    deploy = DeploySpec.model_validate(yaml.safe_load((example / "deploy" / "dev.yaml").read_text(encoding="utf-8")))

    def refusals(config):
        raw = yaml.safe_load((example / "agent.yaml").read_text(encoding="utf-8"))
        raw.update(instructions="Shop assistant.", tools={"modules": []}, capabilities={"woocommerce": config})
        report = validate(AgentSpec.model_validate(raw), deploy, catalog=CATALOG)
        return [r.message for r in report.refusals if r.rule == "capabilities"]
    assert refusals({}) == [], "a bare add_capability woocommerce is not refused"
    assert refusals({"idempotency_window_s": 0}) == [
        "invalid config for the capability's config_model: idempotency_window_s must be a number above 0"]
    assert refusals({"idempotency_window_s": 120.0}) == []
