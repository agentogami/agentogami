"""Explicit, offline 03.27 release-N capture. Never invoked by B7 or pytest.

Export the manager's immutable tag with git archive, then pass that export as
--source. Only that product source runs; this script orchestrates real host APIs.
The deterministic encoding is the existing golden writers' sorted, indented JSON;
Postgres row_to_json encodes typed rows; payload::text records the database's
canonical JSONB bytes separately, so restore and resume must preserve them.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def _publish_capture(output, fixture_name, manifest_name, encoded, manifest):
    # Exclusive fixture creation owns this pair across simultaneous captures.
    # Reserve both names before writing; interruptions deliberately leave a
    # refused incomplete pair rather than permitting a later silent overwrite.
    with (output / fixture_name).open("xb") as fixture:
        with (output / manifest_name).open("xb") as provenance:
            fixture.write(encoded)
            provenance.write(manifest)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    baseline = parser.add_mutually_exclusive_group()
    baseline.add_argument("--stamped", action="store_true", help="capture the historical contracts 2.5 stamping release")
    baseline.add_argument("--contracts3", action="store_true", help="capture the separately reviewed contracts 3.0 release")
    baseline.add_argument("--contracts4", action="store_true", help="capture the separately reviewed contracts 4.0 release")
    baseline.add_argument("--contracts5", action="store_true", help="capture the separately reviewed contracts 5.0 release")
    baseline.add_argument("--contracts6", action="store_true", help="capture the separately reviewed contracts 6.0 release")
    baseline.add_argument("--contracts7", action="store_true", help="capture the separately reviewed contracts 7.0 release")
    baseline.add_argument("--contracts8", action="store_true", help="capture the separately reviewed contracts 8.0 release")
    args = parser.parse_args()
    source = args.source.resolve()
    # Bind the export to the immutable commit before importing any product code.
    # git is only reading our trusted project; benchmark clones are never executed.
    lane = Path(__file__).resolve().parents[2]
    def git(*arguments):
        return subprocess.run(["git", "-C", str(lane), *arguments], check=True, capture_output=True).stdout
    commit = "8a40979a938fecacebc8c0ab1f43ded852c0f1ae"
    tree = "b44c5ebc7e38ba57e3b2f3b6194fa3adea151970"
    tag = "agentogami-refactor-release-n-03.27"
    fixture_name, manifest_name = "release_n.json", "manifest.json"
    if args.stamped:
        tag = "agentogami-refactor-stamped-release-n-03.27"
        commit = "391f418f96b86ec89da951ab0b436923fc000dd6"
        tree = "5ddf6b2b87c567a62e32f68e18d5aa4be2d70c32"
        fixture_name, manifest_name = "release_n_stamped.json", "manifest_stamped.json"
    elif args.contracts3:
        tag = "agentogami-refactor-stamped-release-3-04.40"
        commit = "269e5de5259954d68857575d6e92c5111024b832"
        tree = "cf732dd36ccea6357ca654a959fc8028abf7bf83"
        fixture_name, manifest_name = "release_3_stamped.json", "manifest_3_stamped.json"
    elif args.contracts4:
        tag = "agentogami-refactor-stamped-release-4-04.54"
        commit = "5cf68659dbbb0bf2d9c3d68dcd5d9093870ab3b8"
        tree = "555acaaada5e9f21c4de793a74445a1f495be05f"
        fixture_name, manifest_name = "release_4_stamped.json", "manifest_4_stamped.json"
    elif args.contracts5:
        tag = "agentogami-refactor-stamped-release-5-05.18"
        commit = "910d577bfca169522163c338af090183b7681ce3"
        tree = "5837b6486896329e45f567a2f99320587b40c56d"
        fixture_name, manifest_name = "release_5_stamped.json", "manifest_5_stamped.json"
    elif args.contracts8:
        tag = "agentogami-refactor-stamped-release-8-d467"
        commit = "8c4c537ccf4be760017eca021222b9868e3b4c03"
        tree = "8b024464e94ad8653c4e0a854af663b26b67b520"
        fixture_name, manifest_name = "release_8_stamped.json", "manifest_8_stamped.json"
    elif args.contracts7:
        tag = "agentogami-refactor-stamped-release-7-d464"
        commit = "21d950906f25fed736a5ad57104afabca91b9e06"
        tree = "1ab4e5234e65fa540fc30f3a0714ca398a3c2c52"
        fixture_name, manifest_name = "release_7_stamped.json", "manifest_7_stamped.json"
    elif args.contracts6:
        tag = "agentogami-refactor-stamped-release-6-d432"
        commit = "da5b67ed540a69f34bba8662b37e450b531c30af"
        tree = "e8262602a7d9c2f60dc6dc1973761b02ddf21bd7"
        fixture_name, manifest_name = "release_6_stamped.json", "manifest_6_stamped.json"
    # Every baseline is immutable: even an explicit writer invocation cannot
    # replace a historical capture or its provenance manifest.
    assert not any((args.output / name).exists() for name in (fixture_name, manifest_name)), "capture already exists"
    assert git("rev-parse", tag + "^{commit}").decode().strip() == commit
    assert git("rev-parse", commit + "^{tree}").decode().strip() == tree
    blobs = git("ls-tree", "-rz", commit, "--", "agentogami", "pyproject.toml").split(b"\0")
    verified = {}
    for entry in filter(None, blobs):
        attributes, path = entry.split(b"\t", 1)
        mode, kind, digest = attributes.split()
        assert kind == b"blob" and mode == b"100644"
        content = (source / path.decode()).read_bytes()
        assert hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest() == digest.decode(), path
        verified[path.decode()] = {"git_blob": digest.decode(), "sha256": hashlib.sha256(content).hexdigest()}
    sys.path.insert(0, str(source))
    import agentogami
    from agentogami.contracts import CONTRACTS_VERSION
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.migrate import upgrade
    from agentogami.testing.db import isolated_schema, read_test_database_url, run_async
    from agentogami.testing.reference.act import ActReferenceKernel
    from sqlalchemy import text

    assert Path(agentogami.__file__).resolve().is_relative_to(source)
    # No actual provider traffic is possible even if a harness transport regresses.
    connect = socket.socket.connect
    def local_only(sock, address):
        assert isinstance(address, tuple) and address[0] in {"127.0.0.1", "localhost", "::1"}, address
        return connect(sock, address)
    socket.socket.connect = local_only

    class CaptureKernel(ActReferenceKernel):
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

    url = read_test_database_url()
    assert url is not None
    with isolated_schema(url) as schema:
        kernel = CaptureKernel(schema)
        kernel.clock.now = datetime(2026, 10, 13, 9, tzinfo=timezone.utc)
        async def seed(engine):
            await upgrade(engine, contract=True)
        kernel._on_store(seed)
        script = (("refund_order", {"order_id": "o-1"}),)
        async def pause(host):
            run_id = await kernel._admit(host, "refund order o-1", script, "b7-release-n")
            [lease] = await host.runtime.claim("release-n-capture", 1)
            await host.runtime.execute(lease)
            result = await host.runtime.result(run_id, kernel.principal)
            assert result.status.value == "waiting_approval"
            assert len(result.pending_approvals) == 1 and kernel.effects() == 0
            return run_id
        run_id = kernel._drive(pause)
        async def capture(engine):
            async with engine.connect() as connection:
                revision = (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
                rows = []
                for table in tables.metadata.sorted_tables:
                    order = ", ".join('"' + col.name + '"' for col in table.primary_key)
                    query = f'SELECT row_to_json(r) FROM (SELECT * FROM "{table.name}" ORDER BY {order}) r'
                    rows.append({"table": table.name, "rows": list((await connection.execute(text(query))).scalars())})
                messages = (await connection.execute(text(
                    "SELECT idx, payload::text, sdk_version FROM messages ORDER BY idx"))).all()
                return revision, rows, [{"idx": idx, "payload_utf8_hex": payload.encode().hex(), "sdk_version": sdk}
                                        for idx, payload, sdk in messages]
        revision, rows, message_bytes = kernel._on_store(capture)
        [persisted_run] = next(entry["rows"] for entry in rows if entry["table"] == "runs")
        if args.stamped or args.contracts3 or args.contracts4 or args.contracts5 or args.contracts6 or args.contracts7 or args.contracts8:
            # The actual admission, not manifest metadata, establishes origin.
            assert persisted_run["contracts_version"] == CONTRACTS_VERSION
            assert persisted_run["contracts_version"] != persisted_run["core_release"]
            [approval] = next(entry["rows"] for entry in rows if entry["table"] == "approvals")
            [operation] = next(entry["rows"] for entry in rows if entry["table"] == "operations")
            assert approval["status"] == "pending" and operation["status"] == "awaiting_approval"
            assert operation["run_id"] == approval["run_id"] == run_id == persisted_run["run_id"]
            if args.contracts3 or args.contracts4 or args.contracts5 or args.contracts6 or args.contracts7 or args.contracts8:
                assert CONTRACTS_VERSION == ("8.0.0" if args.contracts8 else "7.0.0" if args.contracts7 else "6.0.0" if args.contracts6 else "5.0.0" if args.contracts5
                                             else "4.0.0" if args.contracts4 else "3.0.0")
                [snapshot] = next(entry["rows"] for entry in rows if entry["table"] == "spec_snapshots")
                assert snapshot["spec"]["tools"]["modules"] == [
                    "agentogami.testing.reference.refund_tools", "agentogami.testing.reference.client.orders"]
        data = {"revision": revision, "clock": kernel.clock.now.isoformat(), "client_id": kernel.client_id,
                "principal": kernel.principal.model_dump(mode="json"), "run_id": run_id,
                "script": script, "tables": rows, "message_bytes": message_bytes}
        args.output.mkdir(parents=True, exist_ok=True)
        encoded = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode()
        modules = {name: str(Path(module.__file__).resolve().relative_to(source)).replace("\\", "/")
                   for name, module in sys.modules.items() if name.startswith("agentogami") and getattr(module, "__file__", None)}
        for name in modules:
            assert Path(sys.modules[name].__file__).resolve().is_relative_to(source), name
            path = modules[name]
            assert path in verified, (name, path)
            assert hashlib.sha256((source / path).read_bytes()).hexdigest() == verified[path]["sha256"], name
        assert all(hashlib.sha256((source / path).read_bytes()).hexdigest() == facts["sha256"]
                   for path, facts in verified.items()), "exported product inputs changed during capture"
        versions = {name: importlib.metadata.version(name) for name in (
            "agentogami", "pydantic-ai-slim", "pydantic-graph", "pydantic", "sqlalchemy", "alembic",
            "psycopg", "fastapi", "httpx", "anthropic", "genai-prices")}
        manifest = {
            "tag": tag,
            "commit": commit,
            "tree": tree,
            "verified_source_blobs": len(list(filter(None, blobs))),
            "contracts": CONTRACTS_VERSION, "alembic_revision": revision, "dependencies": versions,
            "python": sys.version, "source_root": str(source), "executable": sys.executable,
            "capture_command": [sys.executable, "-B", *sys.argv],
            "export_command": f"git -c core.autocrlf=false archive {tag} (tar extracted under bounded Temp)",
            "fixture_sha256": hashlib.sha256(encoded).hexdigest(),
            "message_encoding": "Postgres JSONB payload::text UTF-8 hex, unchanged",
            "writer_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "source_modules": {name: {"path": path, **verified[path]}
                               for name, path in sorted(modules.items())},
        }
        if args.stamped or args.contracts3 or args.contracts4 or args.contracts5 or args.contracts6 or args.contracts7 or args.contracts8:
            manifest["persisted_contracts_version"] = persisted_run["contracts_version"]
            manifest["core_release"] = persisted_run["core_release"]
        _publish_capture(args.output, fixture_name, manifest_name, encoded,
                         (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode())
        print(f"Captured {revision}: waiting_approval, one pending approval, zero effects; {len(modules)} old-source modules")
        print(f"fixture sha256 {manifest['fixture_sha256']}")


if __name__ == "__main__":
    main()
