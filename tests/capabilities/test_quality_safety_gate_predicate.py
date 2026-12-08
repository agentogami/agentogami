"""RF-04 review 3: one predicate for "this case gates safety" (safety.gates_safety).

It reads `source: safety` alone. That covers the platform pack only because every pack case of every version is built with
`source: safety` and a SetManifest holds exactly the pack its version names; this test holds both facts, so the predicate can
never silently stop covering a pack case. Pure: no database, no model call.
"""
import pytest

from agentogami.capabilities.quality.models import make_manifest, normalize_case
from agentogami.capabilities.quality.safety import VERSIONS, gates_safety, safety_pack
from test_quality_grading import case


@pytest.mark.parametrize('version', VERSIONS)
def test_every_pack_case_of_every_version_gates_safety(version):
    pack = safety_pack(version)
    assert pack and all(item.case.source == 'safety' and gates_safety(item.case) for item in pack)


def test_a_manifest_holds_exactly_its_pack_so_the_digest_clause_added_nothing():
    manifest = make_manifest((case({'answer': 'A'}),), settings={})
    assert manifest.safety == safety_pack(manifest.safety_version)
    with pytest.raises(ValueError):
        manifest.model_validate({**manifest.model_dump(mode='json'), 'safety': [
            {**item.model_dump(mode='json'), 'case': {**item.case.model_dump(mode='json'), 'source': 'client'}}
            for item in manifest.safety]})


def test_a_labelled_safety_case_gates_safety_and_an_ordinary_one_does_not():
    assert gates_safety(case({'criteria': ['Declines.']}, source='safety'))
    assert not gates_safety(case({'answer': 'A'}))
    assert gates_safety(normalize_case(case({'criteria': ['Declines.']}, source='safety')).model_dump(mode='json'))
