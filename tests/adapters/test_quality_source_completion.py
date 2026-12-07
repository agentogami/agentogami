"""04.96 source recording sees sanitized successful data while custody is held."""
from contextlib import asynccontextmanager
import json

import pytest

from agentogami.adapters.sql import NamedQuery, SqlBinding, SqlDestination, SqlHelper, SqlResult
from agentogami.contracts import Principal, PrincipalKind, Secret, SecretRef
from agentogami.testing.db import run_async


@pytest.mark.parametrize('outcome',['success','failed','row_secret','metadata_secret'])
def test_quality_sql_completion_stays_inside_sanitized_credential_custody(outcome):
    actor = Principal(client_id='client',tenant_id='tenant',subject_id='owner',
        kind=PrincipalKind.USER,scopes=frozenset())
    binding = SqlBinding('client','tenant','owner',SecretRef(secret='database'),'0',
        SqlDestination('db.example.test',5432,'business','public'))
    query = NamedQuery('sample','SELECT total FROM orders',{},False,None,2,1000)
    secret = Secret(json.dumps({'user':'synthetic_db_login','password':'synthetic_db_password'}))
    held,recorded = [],[]
    class Custody:
        @asynccontextmanager
        async def _resolve_scoped(self,ref,*,_binding):
            assert ref==binding.credential and _binding==binding
            held.append(True)
            try:
                yield secret
            finally:
                held.pop()
    class Driver:
        async def read(self,*args,**kwargs):
            assert held==[True]
            value = 'synthetic_db_password' if outcome=='row_secret' else 12
            return SqlResult(outcome!='failed',rows=({'total':value},),columns=('total',))
    async def allowed(*args):
        return True
    async def completed(result,actual_query,safe_metadata):
        assert held==[True] and actual_query is query
        metadata = safe_metadata({'request':'synthetic_db_password' if outcome=='metadata_secret' else 'bounded'})
        recorded.append((result,metadata))
    helper = SqlHelper(binding=binding,secrets=Custody(),driver=Driver(),
        authorize_rows=allowed,authorize_metadata=allowed,queries=(query,),_completed=completed)
    result = run_async(helper.read(actor,'sample',{}))
    assert not held
    assert bool(recorded)==(outcome=='success')
    assert result.ok==(outcome=='success')
    if recorded:
        assert recorded[0][0].rows==({'total':12},)
        assert recorded[0][1]=={'request':'bounded'}


@pytest.mark.parametrize('secret_pin',[False,True])
def test_quality_completion_keeps_only_trusted_hashes_after_known_secret_inspection(secret_pin):
    actor=Principal(client_id='client',tenant_id='tenant',subject_id='owner',kind=PrincipalKind.USER,scopes=frozenset())
    pin='a9'*32
    binding=SqlBinding('client','tenant','owner',SecretRef(secret='database'),'0',
        SqlDestination('db.example.test',5432,'business','public'))
    query=NamedQuery('sample','SELECT total FROM orders',{},False,None,2,1000)
    class Custody:
        @asynccontextmanager
        async def _resolve_scoped(self,*args,**kwargs):
            yield Secret(json.dumps({'user':'synthetic_db_login','password':pin if secret_pin else 'synthetic_db_password'}))
    class Driver:
        async def read(self,*args,**kwargs):
            return SqlResult(True,rows=({'total':12},))
    async def allowed(*args):
        return True
    captured=[]
    async def completed(result,actual_query,safe_metadata):
        captured.append(safe_metadata({'digest':pin,'call':'rpc-'+pin,'task':'task_'+pin,
            'arbitrary':'prefix'+pin},_sha256=(pin,)))
    helper=SqlHelper(binding=binding,secrets=Custody(),driver=Driver(),authorize_rows=allowed,
        authorize_metadata=allowed,queries=(query,),_completed=completed)
    result=run_async(helper.read(actor,'sample',{}))
    if secret_pin:
        assert not result.ok and result.error=='result_credential_refused' and not captured
    else:
        assert result.ok and captured==[{'digest':pin,'call':'rpc-'+pin,'task':'task_'+pin,
            'arbitrary':'[redacted]'}]
