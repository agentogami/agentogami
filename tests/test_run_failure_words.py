"""Owner bug 2026-11-02: Studio names a failed turn's cause from the class name in `run.failed` (ui/src/components/runWords.ts).
Its two lists are exact names, so they must follow the host's own: every provider/transport class the gateway and the quality
evidence treat as the model service's is a service failure there, and the agent-caused classes are exactly the "stuck" ones.
Offline: reads the TypeScript source, imports the host's tables."""
import re
from pathlib import Path

import httpx
import openai

from agentogami.contracts import SecretUnavailable
from agentogami.hosts.quality_evidence import AGENT_CAUSED, TRANSPORT_ERRORS
from agentogami.kernel.gateway import errors

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "ui" / "src" / "components" / "runWords.ts").read_text(encoding="utf-8")


def _set(name: str) -> set[str]:
    body = re.search(rf"export const {name}: ReadonlySet<string> = new Set\(\[(.*?)\]\);", SOURCE, re.S)
    assert body, f"{name} not found in runWords.ts"
    return set(re.findall(r"'(\w+)'", body.group(1)))


def test_every_service_class_of_the_host_says_the_service():
    service = _set("SERVICE_FAILURES")
    gateway = {cls.__name__ for cls in (errors.GatewayError, errors.Transient, errors.Fatal)}
    transport = {name for name in dir(httpx) if isinstance(getattr(httpx, name), type)
                 and issubclass(getattr(httpx, name), httpx.TransportError)} - {"LocalProtocolError", "UnsupportedProtocol"}
    in_band = {openai.APIError.__name__}      # gateway/errors.py classify: the openai client's in-band stream error
    missing = (gateway | set(errors._TRANSPORT_ERROR_TYPES) | set(TRANSPORT_ERRORS) | transport | in_band) - service
    assert not missing, sorted(missing)


def test_the_agent_caused_classes_are_exactly_the_stuck_ones_and_never_the_service():
    stuck = _set("STUCK_FAILURES")
    assert stuck == set(AGENT_CAUSED)
    assert not stuck & _set("SERVICE_FAILURES")
    assert "UnexpectedModelBehavior" in stuck


def test_no_substring_match_is_left():
    """The earlier `/...|model/i` pattern blamed the service for `UnexpectedModelBehavior`; the cause is chosen by set lookup."""
    cause = SOURCE[SOURCE.index("export function failureKind"):]
    assert ".test(failure)" not in cause and "SERVICE_FAILURES.has(failure)" in cause


def test_a_missing_service_key_is_a_setup_failure_and_the_three_lists_are_disjoint():
    """gateway/model.py resolves the key before each attempt and raises `SecretUnavailable` unclassified and unretried."""
    setup, service, stuck = _set("SETUP_FAILURES"), _set("SERVICE_FAILURES"), _set("STUCK_FAILURES")
    assert setup == {SecretUnavailable.__name__}
    assert not (setup & service) and not (setup & stuck) and not (service & stuck)


def test_the_quality_tabs_run_failure_lines_are_the_hosts_templates():
    """Owner bug 2026-11-04: the Quality tab says a failed case's run in words (runWords.ts `qualityRunReason`), matching the
    host's evidence lines by their exact template; a host line that changes must change there too, or the class name shows."""
    from agentogami.hosts import quality_evidence as host
    body = re.search(r"export const QUALITY_RUN_LINES[^=]*= \{(.*?)\n\};", SOURCE, re.S)
    assert body, "QUALITY_RUN_LINES not found in runWords.ts"
    found = re.findall(r"(\w+): (?:'([^']*)'|\"([^\"]*)\")", body.group(1))
    lines = {key: single or double for key, single, double in found}
    assert lines == {'agent': host.RUN_AGENT, 'agentEarlier': host.RUN_AGENT_BEFORE_D507, 'twice': host.RUN_INCOMPLETE, 'retry': host.RUN_RETRY,
                     'transportTwice': host.TRANSPORT_INCOMPLETE, 'transportRetry': host.TRANSPORT_RETRY}
