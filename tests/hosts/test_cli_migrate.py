"""03.27: the deploy migration command needs only the database, never composition."""

import json
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef
from agentogami.hosts.cli import main
from agentogami.testing.db import isolated_schema
from check_golden_writer import copy_example


@pytest.mark.postgres
@pytest.mark.parametrize("source", ["url", "secret", "deploy"])
def test_cli_migrate_selects_environment_and_database_without_composition(
    pg_schema, tmp_path: Path, monkeypatch, capsys, source: str,
) -> None:
    # Read the packaged revision graph independently of the CLI's result.
    config = Config()
    config.set_main_option("script_location", "agentogami.kernel.state:migrations")
    scripts = ScriptDirectory.from_config(config)
    heads = scripts.get_heads()
    assert len(heads) == 1, heads
    assert scripts.get_current_head() == heads[0]
    # The routine (expand) migrate stops before the first contract revision (05.46; 0030).
    ordered = list(reversed(list(scripts.walk_revisions("base", "head"))))
    kinds = [getattr(revision.module, "migration_kind", "expand") for revision in ordered]
    expected_head = ordered[kinds.index("contract") - 1].revision if "contract" in kinds else heads[0]
    root = copy_example(tmp_path / "client")
    # Invalid tool imports and absent model credentials cannot prevent schema expansion.
    agent = root / "agent.yaml"
    agent.write_bytes(agent.read_bytes().replace(b"modules: [tools]", b"modules: [missing_migration_tool]"))
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", "migration-client")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ROOT", str(root))
    monkeypatch.setenv("AGENTOGAMI_ENV", "missing")
    monkeypatch.delenv("AGENTOGAMI_DATABASE_URL", raising=False)
    monkeypatch.delenv("AGENTOGAMI_DATABASE_URL_SECRET", raising=False)
    with isolated_schema(pg_schema.url) as schema:
        url = schema.url.render_as_string(hide_password=False)
        deploy_ref = variable_for(SecretRef(secret="assist-minimal/dev/postgres-dsn"))
        monkeypatch.setenv(deploy_ref, url if source == "deploy" else "invalid-deploy-dsn")
        if source == "url":
            monkeypatch.setenv("AGENTOGAMI_DATABASE_URL", url)
        elif source == "secret":
            monkeypatch.setenv("AGENTOGAMI_DATABASE_URL_SECRET", "migration-dsn")
            monkeypatch.setenv(variable_for(SecretRef(secret="migration-dsn")), url)
        # `--plan` says what waits, oldest first, and changes nothing
        assert main(["migrate", "--plan", "--env", "dev"]) == 0
        assert json.loads(capsys.readouterr().out) == {"pending": kinds}
        assert main(["migrate", "--env", "dev"]) == 0
        out, err = capsys.readouterr()
        hint = ("" if expected_head == heads[0] else
                f"A contract migration is pending (head {heads[0]}). After stopping older deployments, "
                "run: agentogami migrate --env dev --contract\n")
        assert out == f"Migrated dev to {expected_head}\n{hint}" and err == ""
        assert url not in out + err
        engine = create_engine(schema.url, poolclass=NullPool)
        try:
            with engine.connect() as connection:
                assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == expected_head
                assert connection.execute(text("SELECT count(*) FROM spec_snapshots")).scalar_one() == 0
                assert connection.execute(text("SELECT count(*) FROM runs")).scalar_one() == 0
        finally:
            engine.dispose()
        assert main(["migrate", "--plan", "--env", "dev"]) == 0
        waits = kinds[kinds.index("contract"):] if "contract" in kinds else []
        assert json.loads(capsys.readouterr().out) == {"pending": waits}, "it left the rest waiting, and still does"


def test_cli_migrate_refuses_invalid_environment_and_sanitizes_database_errors(tmp_path, monkeypatch, capsys) -> None:
    root = copy_example(tmp_path / "client")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", "migration-client")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ROOT", str(root))
    hidden = "postgresql://operator:never-print-migration-password@localhost/private"
    monkeypatch.setenv("AGENTOGAMI_DATABASE_URL", hidden)
    assert main(["migrate", "--env", "../prod"]) == 2
    assert main(["migrate", "--env", "dev"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "not an environment name" in err and "AGENTOGAMI_DATABASE_URL" in err
    assert hidden not in err and "never-print-migration-password" not in err and "Traceback" not in err


@pytest.mark.postgres
def test_cli_migrate_unknown_revision_refuses_without_leaking_database_content(pg_schema, tmp_path, monkeypatch, capsys):
    root = copy_example(tmp_path / "client")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", "migration-client")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ROOT", str(root))
    monkeypatch.delenv("AGENTOGAMI_DATABASE_URL_SECRET", raising=False)
    with isolated_schema(pg_schema.url) as schema:
        monkeypatch.setenv("AGENTOGAMI_DATABASE_URL", schema.url.render_as_string(hide_password=False))
        assert main(["migrate"]) == 0
        capsys.readouterr()
        engine = create_engine(schema.url, poolclass=NullPool)
        try:
            with engine.begin() as connection:
                connection.execute(text("UPDATE alembic_version SET version_num='private-database-marker'"))
            assert main(["migrate"]) == 2
            out, err = capsys.readouterr()
            assert out == "" and err == "agentogami migrate: database migration history is incompatible; check its revision\n"
            assert "private-database-marker" not in err
        finally:
            engine.dispose()


@pytest.mark.postgres
def test_cli_migrate_hints_the_pending_contract_step_until_it_is_applied(pg_schema, tmp_path, monkeypatch, capsys):
    """`agentogami migrate` stops before a contract step (05.46). It says so and names the command to run once the
    older deployments are stopped; `--contract` reaches the head and prints no hint."""
    from agentogami.kernel.state.migrate import head_revision

    root = copy_example(tmp_path / "client")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", "migration-client")
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ROOT", str(root))
    monkeypatch.delenv("AGENTOGAMI_DATABASE_URL_SECRET", raising=False)
    with isolated_schema(pg_schema.url) as schema:
        monkeypatch.setenv("AGENTOGAMI_DATABASE_URL", schema.url.render_as_string(hide_password=False))
        assert main(["migrate"]) == 0
        out, err = capsys.readouterr()
        assert err == ""
        assert out.splitlines()[0].startswith("Migrated dev to ") and head_revision() not in out.splitlines()[0]
        assert "agentogami migrate --env dev --contract" in out and "stopping older deployments" in out
        assert main(["migrate", "--contract"]) == 0
        out, err = capsys.readouterr()
        assert out == f"Migrated dev to {head_revision()}\n" and err == ""
        assert main(["migrate"]) == 0  # at the head already: nothing is pending, nothing is said
        out, err = capsys.readouterr()
        assert out == f"Migrated dev to {head_revision()}\n" and err == ""
