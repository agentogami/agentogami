"""04.80: existing interval/one-time cadence; typed closed input vocabulary."""
import pytest
from agentogami.capabilities.trg.tools import CreateSchedule


BASE = {'schedule_id':'input-proof','cadence':{'interval_s':60.0},'timezone':'UTC',
    'prompt':'Check report.','scope':[],'missed_policy':'skip','expires_at':'2035-01-01T00:00:00+00:00'}


@pytest.mark.parametrize('patch',[
    {'cadence':{}}, {'cadence':{'interval_s':60.0,'at_ts':1_900_000_000.0}},
    {'cadence':{'interval_s':0.0}}, {'cadence':{'interval_s':float('inf')}},
    {'cadence':{'at_ts':float('nan')}}, {'cadence':{'cron':'*/5 * * * *'}},
    {'expires_at':'2035-01-01'}, {'missed_policy':'run_all'}, {'task':'also-a-task'},
    {'creator':{'subject_id':'admin'}}, {'scopes':['admin.delete']},
])
def test_trg_inputs_refuse_unsupported_cadence_and_actor_privileges(patch):
    with pytest.raises(ValueError):
        CreateSchedule.model_validate(dict(BASE,**patch))


def test_trg_one_time_form_preserves_explicit_missed_policy():
    value = CreateSchedule.model_validate(dict(BASE,cadence={'at_ts':1_900_000_000.0},missed_policy='run_once'))
    assert value.cadence.model_dump() == {'interval_s':None,'at_ts':1_900_000_000.0,'anchor_ts':0.0}
    assert value.missed_policy == 'run_once' and value.timezone == 'UTC'
