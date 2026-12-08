"""04.40 / test-only physical translation of shipped capability schemas.

The validated pytest search_path pin travels in the URL, including subprocesses.
Core statements use SQLAlchemy's schema map. CREATE SCHEMA is DDL without that
translation in SQLAlchemy, so the same fixed names are translated explicitly.
Production URLs receive neither a map nor a statement listener.
"""
import re
from sqlalchemy import event
from sqlalchemy.engine import make_url

SCHEMAS = ("cap_tasks", "cap_exec", "cap_trg", "cap_ver", "cap_credentials", "cap_knowledge", "cap_quality", "cap_memory")
_TEST_PIN = re.compile(r"(?:^|\s)-csearch_path=(pytest_[a-f0-9]{16})(?:\s|$)")
_CREATE = re.compile(r'^(\s*CREATE\s+SCHEMA\s+(?:IF\s+NOT\s+EXISTS\s+)?)("?)(cap_[a-z0-9_]+)\2(\s*;?\s*)$', re.IGNORECASE)


def namespace_translation(url):
    parsed=make_url(url)
    pin=_TEST_PIN.search(str(parsed.query.get("options", "")))
    if not parsed.database or not parsed.database.endswith("_test") or pin is None:
        return {}
    return {name: pin.group(1)+"_"+name for name in SCHEMAS}


def configure_test_namespaces(engine, url):
    mapping=namespace_translation(url)
    if not mapping:
        return engine
    engine=engine.execution_options(schema_translate_map=mapping)

    def translate_create(conn,cursor,statement,parameters,context,executemany):
        match=_CREATE.fullmatch(statement)
        if match:
            logical=match.group(3).lower()
            if logical not in mapping:
                raise ValueError("unregistered capability schema in an isolated test")
            statement=match.group(1)+'"'+mapping[logical]+'"'+match.group(4)
        return statement,parameters

    event.listen(engine.sync_engine,"before_cursor_execute",translate_create,retval=True)
    return engine
