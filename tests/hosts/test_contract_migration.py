"""05.46: real PostgreSQL expand/contract boundaries and old-code rollback."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from agentogami.hosts.cli import main
from agentogami.kernel.state import migrate
from agentogami.testing.db import isolated_schema, run_async
from check_golden_writer import copy_example


# Capture the committed source baseline before the fixture adds synthetic steps.
# The expected rollback stamp must not come from the database under test.
_SOURCE_HEADS = ScriptDirectory(str(Path(migrate.__file__).with_name("migrations"))).get_heads()
assert len(_SOURCE_HEADS) == 1, "contract fixture requires one shipped migration head"
_SOURCE_HEAD = _SOURCE_HEADS[0]


@pytest.fixture
def contract_deployment(pg_schema, tmp_path, monkeypatch):
    root = copy_example(tmp_path / "client")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", "migration-client")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ROOT", str(root))
    monkeypatch.delenv("AGENTOGAMI_DATABASE_URL_SECRET", raising=False)
    with isolated_schema(pg_schema.url) as schema:
        monkeypatch.setenv("AGENTOGAMI_DATABASE_URL", schema.url.render_as_string(hide_password=False))
        async def initialize():
            engine = schema.engine()
            try:
                await migrate.upgrade(engine, contract=True)
            finally:
                await engine.dispose()
        run_async(initialize())
        source = Path(migrate.__file__).with_name("migrations")
        scripts = tmp_path / "migrations"
        shutil.copytree(source, scripts, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for revision, parent, kind, sql in (
            ("t0546_expand", _SOURCE_HEAD, "expand", "CREATE TABLE rollback_marker (value text)"),
            ("t0546_contract", "t0546_expand", "contract", "DROP TABLE rollback_marker"),
            ("t0546_after", "t0546_contract", "expand", "CREATE TABLE after_contract (value text)"),
        ):
            (scripts / "versions" / f"{revision}.py").write_text(
                f"from alembic import op\nrevision = {revision!r}\ndown_revision = {parent!r}\n"
                f"migration_kind = {kind!r}\nbranch_labels = None\ndepends_on = None\n"
                f"def upgrade():\n    op.execute({sql!r})\n", encoding="utf-8")
        monkeypatch.setattr(migrate, "SCRIPT_LOCATION", str(scripts))
        engine = create_engine(schema.url, poolclass=NullPool)
        try:
            yield schema, engine, scripts
        finally:
            engine.dispose()


def _revision(engine):
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


@pytest.mark.postgres
def test_contract_migration_refused_while_older_release_runs(contract_deployment, capsys):
    _, engine, _ = contract_deployment
    _restore_work(engine)
    assert main(["migrate"]) == 0
    assert _revision(engine) == "t0546_expand"
    capsys.readouterr()
    assert main(["migrate", "--contract"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "older release" in err and "nonterminal run" in err
    assert _revision(engine) == "t0546_expand"
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM rollback_marker")).scalar_one() == 0


def _restore_work(engine):
    # The immutable stamped baseline supplies a genuine admitted older run and
    # its pending approval. Restore original records; no metadata.create_all.
    fixture = Path(__file__).parents[2] / "agentogami/testing/conformance/fixtures/migrations/release_n_stamped.json"
    data = json.loads(fixture.read_bytes())
    with engine.begin() as connection:
        for entry in sorted(data["tables"], key=lambda row: row["table"] == "approvals"):
            if entry["rows"]:
                connection.execute(text(
                    f'INSERT INTO "{entry["table"]}" SELECT * FROM '
                    f'json_populate_recordset(NULL::"{entry["table"]}", CAST(:rows AS json))'),
                    {"rows": json.dumps(entry["rows"])})
        connection.execute(text("UPDATE runs SET core_release='0.0.1'"))


@pytest.mark.postgres
@pytest.mark.parametrize("case,label", [
    ("lease", "live worker lease"), ("approval", "pending approval"),
    ("foreign-approval", "pending approval"), ("orphan-approval", "pending approval"),
    ("unknown", "nonterminal run"), ("malformed", "nonterminal run"),
])
def test_contract_guard_checks_independent_blockers(contract_deployment, capsys, case, label):
    _, engine, _ = contract_deployment
    _restore_work(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runs SET status='completed', lease_owner=NULL, lease_expires_at=NULL"))
        if case in {"lease", "unknown", "malformed"}:
            connection.execute(text("DELETE FROM approvals"))
        if case == "lease":
            connection.execute(text("UPDATE runs SET lease_owner='old-worker', lease_expires_at=now()+interval '1 hour'"))
        elif case == "foreign-approval":
            connection.execute(text("UPDATE runs SET core_release=:release"), {"release": version("agentogami")})
            connection.execute(text("UPDATE approvals SET tenant_id='another-tenant'"))
        elif case == "orphan-approval":
            connection.execute(text("UPDATE approvals SET run_id='missing-run'"))
        elif case in {"unknown", "malformed"}:
            connection.execute(text("UPDATE runs SET status='admitted', core_release=:release"),
                               {"release": "" if case == "unknown" else "private-release-marker"})
    # Refusal must roll back even the expand that precedes the blocked contract.
    assert main(["migrate", "--contract"]) == 2
    out, err = capsys.readouterr()
    assert out == "" and label in err and "private-release-marker" not in err
    assert _revision(engine) == _SOURCE_HEAD
    with engine.connect() as connection:
        assert connection.execute(text("SELECT to_regclass('rollback_marker')")).scalar_one() is None


@pytest.mark.postgres
def test_contract_guard_refuses_unconvertible_numeric_origin(contract_deployment, capsys):
    _, engine, _ = contract_deployment
    _restore_work(engine)
    release = "9" * 4301 + ".0.0"
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM approvals"))
        connection.execute(text("UPDATE runs SET status='admitted', core_release=:release"), {"release": release})
    assert main(["migrate", "--contract"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "unknown origin: 1 nonterminal run(s)" in err
    assert release not in err and "Traceback" not in err
    assert _revision(engine) == _SOURCE_HEAD
    with engine.connect() as connection:
        assert connection.execute(text("SELECT to_regclass('rollback_marker')")).scalar_one() is None


@pytest.mark.postgres
@pytest.mark.parametrize("case", ["expired-lease", "current"])
def test_contract_guard_allows_current_work_and_finished_old_work(contract_deployment, case):
    _, engine, _ = contract_deployment
    _restore_work(engine)
    with engine.begin() as connection:
        if case == "current":
            connection.execute(text("UPDATE runs SET core_release=:release, lease_owner='current-worker', "
                                    "lease_expires_at=now()+interval '1 hour'"), {"release": version("agentogami")})
        else:
            connection.execute(text("UPDATE runs SET status='completed', lease_owner='old-worker', "
                                    "lease_expires_at=now()-interval '1 hour'"))
            connection.execute(text("UPDATE approvals SET status='denied'"))
    assert main(["migrate", "--contract"]) == 0
    assert _revision(engine) == "t0546_after"
    with engine.connect() as connection:
        assert connection.execute(text("SELECT to_regclass('rollback_marker')")).scalar_one() is None


@pytest.mark.postgres
@pytest.mark.parametrize("writer", ["admission", "lease", "approval"])
def test_contract_guard_serializes_inflight_writers(contract_deployment, capsys, writer):
    _, engine, _ = contract_deployment
    _restore_work(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runs SET status='completed', lease_owner=NULL, lease_expires_at=NULL"))
        connection.execute(text("UPDATE approvals SET status='denied'"))
    with engine.begin() as writer_connection:
        statement = {
            "admission": "INSERT INTO runs SELECT (jsonb_populate_record(NULL::runs, to_jsonb(r) || "
                         "jsonb_build_object('run_id','new-run','session_id','new-session','status','admitted'))).* FROM runs r",
            "lease": "UPDATE runs SET lease_owner='old', lease_expires_at=now()+interval '1 hour'",
            "approval": "UPDATE approvals SET status='pending'",
        }[writer]
        writer_connection.execute(text(statement))
        assert main(["migrate", "--contract"]) == 2
        assert "work is in flight" in capsys.readouterr().err
        assert _revision(engine) == _SOURCE_HEAD
    # Once the writer commits, the same work is found by the guarded read.
    assert main(["migrate", "--contract"]) == 2
    assert "older release" in capsys.readouterr().err
    assert _revision(engine) == _SOURCE_HEAD


def _contract_in_thread(schema):
    async def apply():
        engine = schema.engine()
        try:
            await migrate.upgrade(engine, contract=True)
        finally:
            await engine.dispose()
    run_async(apply())


@pytest.mark.postgres
@pytest.mark.parametrize("blocked", ["alembic_version", "runs", "approvals"])
def test_contract_lock_refusal_releases_acquired_prefix(contract_deployment, blocked):
    _, engine, _ = contract_deployment
    ordered = ("alembic_version", "runs", "approvals")
    with engine.begin() as holder:
        holder.execute(text(f"LOCK TABLE {blocked} IN ROW EXCLUSIVE MODE NOWAIT"))
        with engine.connect() as migrating:
            with pytest.raises(migrate.MigrationRefused, match="work is in flight"):
                migrate._upgrade(migrating, migrate.alembic_config(), contract=True)
            assert not migrating.in_transaction(), "refusal must roll back the entire lock transaction"
            # Keep both the blocker and migration connection alive: an unrelated
            # connection must acquire every earlier lock without waiting.
            with engine.begin() as contender:
                for table in ordered[:ordered.index(blocked)]:
                    contender.execute(text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
        assert _revision(engine) == _SOURCE_HEAD
        with engine.connect() as observer:
            assert observer.execute(text("SELECT to_regclass('rollback_marker')")).scalar_one() is None
            assert observer.execute(text("SELECT to_regclass('after_contract')")).scalar_one() is None
    with engine.begin() as contender:
        for table in ordered:
            contender.execute(text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))


def _wait_for_contract_pause(connection, key):
    # NET-NEW test watchdog: bounded database polling, no timing-based ordering.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        rows = connection.execute(text(
            "SELECT pid FROM pg_locks WHERE locktype='advisory' AND objid=:key AND NOT granted"),
            {"key": key}).scalars().all()
        if rows:
            assert len(rows) == 1
            return rows[0]
    raise AssertionError("contract never reached the DDL pause")


def _pause_contract(scripts, key):
    path = scripts / "versions/t0546_contract.py"
    with path.open("a", encoding="utf-8", newline="") as stream:
        stream.write(f"    op.execute('SELECT pg_advisory_xact_lock({key})')\n")


@pytest.mark.postgres
def test_contract_lock_holds_through_revision_commit(contract_deployment):
    schema, engine, scripts = contract_deployment
    assert main(["migrate"]) == 0
    with engine.connect() as observer:
        key = observer.execute(text("SELECT pg_backend_pid()")).scalar_one()
        observer.execute(text("SELECT pg_advisory_lock(:key)"), {"key": key})
        _pause_contract(scripts, key)
        with ThreadPoolExecutor(max_workers=1) as workers:
            migration = workers.submit(_contract_in_thread, schema)
            try:
                pid = _wait_for_contract_pause(observer, key)
                # The contraction has run but neither its DDL nor revision is
                # committed. A new admission/lease/approval writer cannot enter.
                for table in ("runs", "approvals", "alembic_version"):
                    assert observer.execute(text(
                        "SELECT count(*) FROM pg_locks WHERE pid=:pid AND relation=to_regclass(:table) "
                        "AND mode='AccessExclusiveLock' AND granted"), {"pid": pid, "table": table}).scalar_one() == 1
                    with engine.connect() as contender:
                        from sqlalchemy.exc import DBAPIError
                        with pytest.raises(DBAPIError) as refused:
                            contender.execute(text(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE NOWAIT"))
                        assert refused.value.orig.sqlstate == "55P03"
            finally:
                observer.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
            migration.result(timeout=15)
    assert _revision(engine) == "t0546_after"


@pytest.mark.postgres
@pytest.mark.parametrize("failure", ["sql-error", "backend-loss"])
def test_contract_failure_rolls_back_all_schema_effects(contract_deployment, failure):
    schema, engine, scripts = contract_deployment
    # The pending expand, destructive DDL, and version stamps share one outcome.
    if failure == "sql-error":
        with (scripts / "versions/t0546_contract.py").open("a", encoding="utf-8", newline="") as stream:
            stream.write("    op.execute('SELECT 1 / 0')\n")
        from sqlalchemy.exc import DBAPIError
        with pytest.raises(DBAPIError):
            _contract_in_thread(schema)
    else:
        with engine.connect() as observer:
            key = observer.execute(text("SELECT pg_backend_pid()")).scalar_one()
            observer.execute(text("SELECT pg_advisory_lock(:key)"), {"key": key})
            _pause_contract(scripts, key)
            with ThreadPoolExecutor(max_workers=1) as workers:
                migration = workers.submit(_contract_in_thread, schema)
                try:
                    pid = _wait_for_contract_pause(observer, key)
                    # Kill only the backend proved to be this isolated schema's
                    # paused migration; no shared container lifecycle operation.
                    assert observer.execute(text(
                        "SELECT count(*) FROM pg_locks WHERE pid=:pid AND relation=to_regclass('runs') "
                        "AND granted"), {"pid": pid}).scalar_one() > 0
                    assert observer.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}).scalar_one()
                finally:
                    observer.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                from sqlalchemy.exc import DBAPIError
                with pytest.raises(DBAPIError):
                    migration.result(timeout=15)
    assert _revision(engine) == _SOURCE_HEAD
    with engine.connect() as connection:
        assert connection.execute(text("SELECT to_regclass('rollback_marker')")).scalar_one() is None
        assert connection.execute(text("SELECT to_regclass('after_contract')")).scalar_one() is None


@pytest.mark.postgres
@pytest.mark.parametrize("declaration", ["", "migration_kind = 'typo'\n"])
def test_contract_migration_requires_explicit_classification(contract_deployment, capsys, declaration):
    _, engine, scripts = contract_deployment
    path = scripts / "versions/t0546_expand.py"
    path.write_text(path.read_text(encoding="utf-8").replace("migration_kind = 'expand'\n", declaration),
                    encoding="utf-8", newline="")
    assert main(["migrate"]) == 2
    assert "must declare expand or contract" in capsys.readouterr().err
    assert _revision(engine) == _SOURCE_HEAD


# Codex@a956835d codex-rs/state/src/migrations.rs:runtime_migrator (14-27)
# keeps old code usable on newer schema without rewriting known revisions.
# Genuine reviewed stamping release; this is a source rollback, not a new
# instance of today's runtime relabelled as N. Original B7 fixtures stay intact.
_ROLLBACK_COMMIT = "391f418f96b86ec89da951ab0b436923fc000dd6"
_ROLLBACK_TREE = "5ddf6b2b87c567a62e32f68e18d5aa4be2d70c32"
_OLD_CODE = r'''
import json, socket, sys
from pathlib import Path
source = Path.cwd().resolve()
sys.path.insert(0, str(source))
import agentogami
assert Path(agentogami.__file__).resolve().is_relative_to(source)
connect = socket.socket.connect
def local_only(sock, address):
    assert isinstance(address, tuple) and address[0] in {'127.0.0.1', 'localhost', '::1'}
    return connect(sock, address)
socket.socket.connect = local_only
from sqlalchemy.engine import make_url
from agentogami.testing.db import PgSchema, run_async
from agentogami.testing.reference.harness import ReferenceKernel
from sqlalchemy import text
class OldKernel(ReferenceKernel):
    def _drive(self, step):
        async def go():
            async with self._kernel(self._schema) as kernel:
                return await step(kernel)
        return run_async(go())
    def _on_store(self, step):
        async def go():
            engine = self._schema.engine()
            try:
                return await step(engine)
            finally:
                await engine.dispose()
        return run_async(go())
url = make_url(sys.stdin.read())
kernel = OldKernel(PgSchema(name=url.query['options'].split('=')[-1], url=url))
result = kernel.run('read order o-1')
assert result.status.value == 'completed', result
assert sum(len(t.requests) for t in kernel._transports.values()) == 2
print(json.dumps({'origin': str(Path(agentogami.__file__).resolve()), 'status': 'completed', 'model_requests': 2}))
'''


@pytest.fixture
def pre_contract_deployment(pg_schema, tmp_path, monkeypatch):
    """A fresh deployment of the shipped revisions only, migrated by the routine (expand) path."""
    root = copy_example(tmp_path / "client")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", "migration-client")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ROOT", str(root))
    monkeypatch.delenv("AGENTOGAMI_DATABASE_URL_SECRET", raising=False)
    with isolated_schema(pg_schema.url) as schema:
        monkeypatch.setenv("AGENTOGAMI_DATABASE_URL", schema.url.render_as_string(hide_password=False))
        engine = create_engine(schema.url, poolclass=NullPool)
        try:
            yield schema, engine
        finally:
            engine.dispose()


@pytest.mark.postgres
def test_d272_routine_migrate_stops_before_0030_and_contract_reaches_head(pre_contract_deployment, capsys):
    """0030 (digest request keys) is a contract step: `agentogami migrate` stops at 0029 with 0030 pending,
    and only `--contract` converts and then also applies the expands 0031 (quality journal), 0032 (erased message purge), 0033 (build-task marker), 0034 (feedback), 0035 (erased-run lookup indexes), 0036 (credential invites) and 0037 (knowledge source workspace) behind it.
    A fresh database has no older-release work, so it passes the guard."""
    scripts = ScriptDirectory.from_config(migrate.alembic_config())
    assert _SOURCE_HEAD == "0071" and scripts.get_revision("0030").module.migration_kind == "contract"
    assert scripts.get_revision("0033").down_revision == "0032"
    assert scripts.get_revision("0033").module.migration_kind == "expand"
    assert scripts.get_revision("0034").down_revision == "0033"
    assert scripts.get_revision("0034").module.migration_kind == "expand"  # 05.55 feedback
    assert scripts.get_revision("0035").down_revision == "0034" and scripts.get_revision("0035").module.migration_kind == "expand"
    assert scripts.get_revision("0036").down_revision == "0035" and scripts.get_revision("0036").module.migration_kind == "expand"
    assert scripts.get_revision("0038").module.migration_kind == "contract"  # 05.49
    assert scripts.get_revision("0037").down_revision == "0036" and scripts.get_revision("0037").module.migration_kind == "expand"
    assert scripts.get_revision("0031").down_revision == "0030"
    assert scripts.get_revision("0031").module.migration_kind == "expand"
    assert scripts.get_revision("0032").down_revision == "0031"
    assert scripts.get_revision("0032").module.migration_kind == "expand"
    _, engine = pre_contract_deployment
    assert main(["migrate"]) == 0
    assert _revision(engine) == "0029"
    with engine.connect() as connection:
        assert connection.execute(text("SELECT to_regclass('erased_runs')")).scalar_one() is None
    assert main(["migrate"]) == 0 and _revision(engine) == "0029", "the routine path never crosses the boundary"
    capsys.readouterr()
    assert main(["migrate", "--contract"]) == 0
    assert _revision(engine) == "0071"
    with engine.connect() as connection:
        assert connection.execute(text("SELECT to_regclass('erased_runs')")).scalar_one() is not None
    assert main(["migrate"]) == 0 and _revision(engine) == "0071", "from 0030 the routine path reaches the later expands"


@pytest.mark.postgres
def test_d272_0030_contract_refuses_cleanly_while_a_start_holds_run_requests(pre_contract_deployment, capsys):
    """F2/F3: 0030 takes run_requests NOWAIT; an in-flight start refuses the contract with the operator
    message, no traceback, and nothing converted."""
    _, engine = pre_contract_deployment
    assert main(["migrate"]) == 0
    capsys.readouterr()
    with engine.begin() as holder:
        holder.execute(text("LOCK TABLE run_requests IN ROW EXCLUSIVE MODE NOWAIT"))
        assert main(["migrate", "--contract"]) == 2
    out, err = capsys.readouterr()
    assert out == "" and "work is in flight" in err and "Traceback" not in err
    assert _revision(engine) == "0029"


if subprocess.run(["git", "-C", str(Path(__file__).parents[2]), "cat-file", "-e", _ROLLBACK_COMMIT + "^{commit}"], capture_output=True).returncode == 0:
    @pytest.mark.postgres
    def test_rollback_to_previous_release_before_contract(pre_contract_deployment):
        # Re-anchored before 0030: release N reads and writes raw request keys, so its rollback target
        # is the expanded 0029 schema the routine migrate leaves. Below 0030 there is no rollback.
        schema, engine = pre_contract_deployment
        assert main(["migrate"]) == 0
        assert _revision(engine) == "0029"
        assert ScriptDirectory.from_config(migrate.alembic_config()).get_revision("0030").module.migration_kind == "contract"
        lane = Path(__file__).parents[2]
        def git(*arguments):
            return subprocess.check_output(["git", "-C", str(lane), "-c", "core.autocrlf=false", *arguments])
        assert git("rev-parse", "agentogami-refactor-stamped-release-n-03.27^{commit}").decode().strip() == _ROLLBACK_COMMIT
        assert git("rev-parse", _ROLLBACK_COMMIT + "^{tree}").decode().strip() == _ROLLBACK_TREE
        with tempfile.TemporaryDirectory(prefix="b0546-") as folder:
            source = Path(folder)
            archive = git("archive", _ROLLBACK_COMMIT, "agentogami", "pyproject.toml")
            with tarfile.open(fileobj=io.BytesIO(archive)) as exported:
                for member in exported.getmembers():
                    target = source / member.name
                    assert target.resolve().is_relative_to(source.resolve())
                    if member.isfile():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(exported.extractfile(member).read())
            # Verify every exported source blob against the immutable git tree,
            # independently of archive serialization and before executing N.
            for entry in filter(None, git("ls-tree", "-rz", _ROLLBACK_COMMIT, "--", "agentogami", "pyproject.toml").split(b"\0")):
                attributes, path = entry.split(b"\t", 1)
                mode, kind, digest = attributes.split()
                assert mode == b"100644" and kind == b"blob"
                content = (source / path.decode()).read_bytes()
                assert hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest() == digest.decode(), path
            environment = dict(os.environ)
            environment.pop("PYTHONPATH", None)
            environment.pop("PYTHONSAFEPATH", None)
            old = subprocess.run([sys.executable, "-B", "-c", _OLD_CODE], cwd=source, env=environment,
                                 input=schema.url.render_as_string(hide_password=False), text=True,
                                 capture_output=True, timeout=45)
            assert old.returncode == 0, old.stdout + old.stderr
            observation = json.loads(old.stdout.strip().splitlines()[-1])
            assert Path(observation["origin"]).is_relative_to(source)
            assert observation["status"] == "completed" and observation["model_requests"] == 2
        with engine.connect() as connection:
            assert connection.execute(text("SELECT status FROM runs")).scalar_one() == "completed"
            assert connection.execute(text("SELECT count(*) FROM reservations WHERE model IS NOT NULL")).scalar_one() == 2
            assert connection.execute(text("SELECT to_regclass('erased_runs')")).scalar_one() is None
        assert _revision(engine) == "0029"
