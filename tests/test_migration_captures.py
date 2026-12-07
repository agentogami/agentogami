"""B7 capture fixtures and publication regressions; acceptance stays on the red board."""

from __future__ import annotations

import runpy
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from agentogami.testing.conformance import migrations


def test_b7_eight_captures_keep_distinct_contract_and_spec_origins():
    original = migrations._fixture()
    stamped = migrations._fixture(stamped=True)
    previous = migrations._fixture(contracts3=True)
    fourth = migrations._fixture(contracts4=True)
    fifth = migrations._fixture(contracts5=True)
    sixth = migrations._fixture(contracts6=True)
    seventh = migrations._fixture(contracts7=True)
    current = migrations._fixture(contracts8=True)
    for data, stamp, module in (
        (original, None, "agentogami.testing.reference.client.refunds"),
        (stamped, "2.5.0", "agentogami.testing.reference.client.refunds"),
        (previous, "3.0.0", "agentogami.testing.reference.refund_tools"),
        (fourth, "4.0.0", "agentogami.testing.reference.refund_tools"),
        (fifth, "5.0.0", "agentogami.testing.reference.refund_tools"),
        (sixth, "6.0.0", "agentogami.testing.reference.refund_tools"),
        (seventh, "7.0.0", "agentogami.testing.reference.refund_tools"),
        (current, "8.0.0", "agentogami.testing.reference.refund_tools"),
    ):
        [run] = next(entry["rows"] for entry in data["tables"] if entry["table"] == "runs")
        assert run.get("contracts_version") == stamp
        assert migrations._captured_spec(data).tools.modules == (
            module, "agentogami.testing.reference.client.orders")
    assert len({data["run_id"] for data in (original, stamped, previous, fourth, fifth, sixth, seventh, current)}) == 8
    for selectors in ({"stamped": True, "contracts3": True},
                      {"stamped": True, "contracts4": True},
                      {"contracts3": True, "contracts4": True},
                      {"contracts4": True, "contracts5": True},
                      {"contracts5": True, "contracts6": True},
                      {"contracts6": True, "contracts7": True},
                      {"contracts7": True, "contracts8": True}):
        with pytest.raises(ValueError, match="one baseline"):
            migrations._fixture(**selectors)


@pytest.mark.parametrize("baseline", [{}, {"stamped": True}, {"contracts3": True}, {"contracts4": True},
                                      {"contracts5": True}],
                         ids=["unknown-origin", "contracts-2.5", "contracts-3.0", "contracts-4.0", "contracts-5.0"])
def test_b7_historical_captures_refuse_without_claim_model_effect_or_mutation(pg_schema, baseline):
    from agentogami.contracts import CONTRACTS_VERSION, IncompatibleContract

    with migrations.restored_release(pg_schema, **baseline) as (driver, data):
        async def refuse(host):
            await migrations._drain_relay(host)
            before = await migrations._database_rows(host.host.engine, data)
            with pytest.raises(IncompatibleContract) as error:
                await host.runtime.resume(data["run_id"], driver.principal)
            assert error.value.found == ("incompatible contracts" if baseline else "unknown contracts")
            assert error.value.expected == f"contracts {CONTRACTS_VERSION}"
            assert await host.runtime.claim("historical-release-must-not-claim", 1) == []
            assert await migrations._database_rows(host.host.engine, data) == before
            assert await migrations._message_bytes(host.host.engine) == data["message_bytes"]
        driver._drive(refuse)
        assert driver._transports == {} and driver.effects() == 0


@pytest.mark.parametrize("baseline", ["contracts6", "contracts7"])
def test_b7_older_major_captures_of_the_same_stored_format_resume_on_this_release(pg_schema, baseline):
    """RF-03 (K2): the genuine 6.0 and 7.0 captures, a pending approval each, resume and finish here as 8.0's does.
    Their majors changed only host settings and deploy-file records: stored format 1. A stamp of
    another stored format (the `major` variant, 999.0.0) is still refused before any write."""
    migrations.check_release_n_work_resumes_on_n_plus_1(pg_schema, baseline=baseline, variants=("compatible", "major"))


def test_b7_current_capture_never_attaches_legacy_refund_fixture(pg_schema, monkeypatch):
    def reject_legacy_attachment():
        raise AssertionError("current capture must use its own reviewed fixture topology")

    monkeypatch.setattr(migrations, "_captured_refund_fixture", reject_legacy_attachment)
    with migrations.restored_release(pg_schema, contracts8=True) as (driver, data):
        assert driver._captured_spec.tools.modules[0] == "agentogami.testing.reference.refund_tools"
        assert driver._on_store(migrations._message_bytes) == data["message_bytes"]
        assert driver._transports == {} and driver.effects() == 0


@pytest.mark.parametrize("mode,names", [
    ([], ("release_n.json", "manifest.json")),
    (["--stamped"], ("release_n_stamped.json", "manifest_stamped.json")),
    (["--contracts3"], ("release_3_stamped.json", "manifest_3_stamped.json")),
    (["--contracts4"], ("release_4_stamped.json", "manifest_4_stamped.json")),
    (["--contracts5"], ("release_5_stamped.json", "manifest_5_stamped.json")),
    (["--contracts6"], ("release_6_stamped.json", "manifest_6_stamped.json")),
    (["--contracts7"], ("release_7_stamped.json", "manifest_7_stamped.json")),
    (["--contracts8"], ("release_8_stamped.json", "manifest_8_stamped.json")),
])
@pytest.mark.parametrize("existing", [0, 1], ids=["capture", "manifest"])
def test_b7_capture_writer_never_replaces_existing_baseline(tmp_path, mode, names, existing):
    protected = tmp_path / names[existing]
    protected.write_bytes(b"immutable prior capture\n")
    writer = Path(__file__).parent / "fixture_writers/migration_fixture_writer.py"
    result = subprocess.run([
        sys.executable, "-B", str(writer), *mode, "--source", str(tmp_path / "unused-source"),
        "--output", str(tmp_path),
    ], capture_output=True, text=True)
    assert result.returncode != 0
    assert "capture already exists" in result.stderr
    assert protected.read_bytes() == b"immutable prior capture\n"
    assert not (tmp_path / names[1 - existing]).exists()


def test_b7_capture_writer_overlapping_publications_keep_one_coherent_pair(tmp_path, monkeypatch):
    writer = Path(__file__).parent / "fixture_writers/migration_fixture_writer.py"
    publish = runpy.run_path(str(writer))["_publish_capture"]
    fixture = tmp_path / "capture.json"
    manifest = tmp_path / "manifest.json"
    claimed, rival_finished = Event(), Event()
    original_open = Path.open

    def pause_first_open(path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        if path == fixture and not claimed.is_set():
            claimed.set()
            if not rival_finished.wait(10):
                stream.close()
                raise AssertionError("competing publication did not finish")
        return stream

    monkeypatch.setattr(Path, "open", pause_first_open)
    with ThreadPoolExecutor(max_workers=1) as pool:
        winner = pool.submit(publish, tmp_path, fixture.name, manifest.name,
                             b'{"capture": "winner"}\n', b'{"source": "winner"}\n')
        try:
            assert claimed.wait(10), "first publication did not open its fixture"
            with pytest.raises(FileExistsError):
                publish(tmp_path, fixture.name, manifest.name,
                        b'{"capture": "longer losing capture"}\n', b'{"source": "loser"}\n')
        finally:
            rival_finished.set()
            winner.result(timeout=10)
    assert fixture.read_bytes() == b'{"capture": "winner"}\n'
    assert manifest.read_bytes() == b'{"source": "winner"}\n'


def test_b7_capture_writer_interrupted_publication_refuses_incomplete_pair(tmp_path, monkeypatch):
    writer = Path(__file__).parent / "fixture_writers/migration_fixture_writer.py"
    publish = runpy.run_path(str(writer))["_publish_capture"]
    fixture = tmp_path / "capture.json"
    manifest = tmp_path / "manifest.json"
    original_open = Path.open

    def interrupt_manifest_open(path, *args, **kwargs):
        if path == manifest:
            raise OSError("interrupted before manifest creation")
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as interruption:
        interruption.setattr(Path, "open", interrupt_manifest_open)
        with pytest.raises(OSError, match="interrupted before manifest creation"):
            publish(tmp_path, fixture.name, manifest.name, b"original capture", b"original manifest")
    incomplete = fixture.read_bytes()
    assert not manifest.exists()
    with pytest.raises(FileExistsError):
        publish(tmp_path, fixture.name, manifest.name, b"replacement capture", b"replacement manifest")
    assert fixture.read_bytes() == incomplete
    assert not manifest.exists()
