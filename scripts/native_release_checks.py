"""Explicit 04.57/04.07 native prerequisites; no default discovery or success by mocks.

Use an existing OCI-capable Buildx builder. --download-inputs explicitly permits
only the reviewed wheel/base acquisitions; installations run offline in Docker.
A rebuilt manifest is recorded. --accept-locked-inventory permits exactly the
reviewed base/content/config/mode/owner/type inventory with new timestamps; any
deviation refuses. This is test provisioning, not the complete release gate.
"""
import argparse
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

# -I must load this checkout's helper, even when a lane's venv is an editable
# junction to another checkout. The root comes from this script, never cwd/env.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentogami.testing.native_release import (MYSQL_IMAGE, OwnedMySQL, build_sandbox,
    docker, load_sandbox_archive, no_links, prepare_sandbox_inputs,
    remove_owned_image, run_mysql_phases, verify_sandbox_context, base_files, verify_pytest_report)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--sandbox-inputs', type=Path)
    parser.add_argument('--sandbox-base', type=Path)
    parser.add_argument('--sandbox-archive', type=Path)
    parser.add_argument('--download-inputs', action='store_true')
    approval = parser.add_mutually_exclusive_group()
    approval.add_argument('--expected-sandbox-digest')
    approval.add_argument('--accept-locked-inventory', action='store_true')
    parser.add_argument('--builder')
    args = parser.parse_args(argv)
    if not args.download_inputs and not (args.sandbox_inputs and args.sandbox_base):
        print('Explicit sandbox inputs or --download-inputs required', file=sys.stderr)
        return 1
    # --download-inputs may name the exact reviewed archive: inputs are still
    # acquired and verified, but the locked archive is used instead of a rebuild.
    if args.download_inputs and any((args.sandbox_inputs, args.sandbox_base)):
        print('Select one explicit sandbox acquisition path', file=sys.stderr)
        return 1
    output = args.output_dir.absolute()
    repository = Path(__file__).resolve().parents[1]
    receipt = dict(schema=1, scope=['sandbox-image', 'owned-mysql'], status='failed', checks=[], cleanup={})
    facts = None
    owned = None
    created = False
    source_paths = [Path(__file__), repository / 'agentogami/testing/native_release.py',
        repository / 'tests/adapters/mysql_server_acceptance.py', repository / 'tests/adapters/sandbox_image_acceptance.py',
        repository / 'deploy/sandbox/native-lock.json']
    before = {str(p.relative_to(repository)): hashlib.sha256(p.read_bytes()).hexdigest() for p in source_paths}
    receipt['source_sha256'] = before

    def interrupted(signum, frame):
        raise KeyboardInterrupt('Native prerequisite invocation interrupted')

    previous_signal = signal.signal(signal.SIGTERM, interrupted)
    try:
        no_links(output.parent)
        output.mkdir(mode=0o700)
        created = True
        lock = json.loads((repository / 'deploy/sandbox/native-lock.json').read_bytes())
        if os.environ.get('AGENTOGAMI_REQUIRE_POSTGRES') != '1' or not os.environ.get('AGENTOGAMI_TEST_DATABASE_URL'):
            raise ValueError('Explicit required test Postgres environment missing')
        if metadata.version('PyMySQL') != '1.2.3':
            raise ValueError('Exact optional PyMySQL1.2.3 required')
        import cryptography
        import pymysql
        receipt['dependencies'] = {name: dict(version=metadata.version(name), path=module.__file__)
            for name, module in [('PyMySQL', pymysql), ('cryptography', cryptography)]}
        docker('version')
        if args.download_inputs:
            context, base = prepare_sandbox_inputs(repository, output, lock)
            docker('pull', '--platform', 'linux/amd64', MYSQL_IMAGE, timeout=300)
            archive = args.sandbox_archive.absolute() if args.sandbox_archive else build_sandbox(context, base, lock, output, args.builder)
        else:
            context, base = args.sandbox_inputs.absolute(), args.sandbox_base.absolute()
            verify_sandbox_context(context, lock)
            verify_sandbox_context(base, {'files': base_files(lock)})
            archive = args.sandbox_archive.absolute() if args.sandbox_archive else build_sandbox(context, base, lock, output, args.builder)
        from uuid import uuid4
        owner = 'native-release-' + uuid4().hex
        facts = load_sandbox_archive(archive, args.expected_sandbox_digest or lock['approved_image']['manifest'], lock, output, owner,
            accept_locked_inventory=args.accept_locked_inventory, rebuilt=args.sandbox_archive is None)
        receipt['sandbox'] = facts
        environment = dict(os.environ, AGENTOGAMI_REQUIRE_DOCKER='1', AGENTOGAMI_TEST_SANDBOX_IMAGE=facts['pinned'], PYTHONUTF8='1')

        def pytest_run(name, selection, extra=None):
            report = output / (name + '.xml')
            command = [sys.executable, '-B', '-m', 'pytest', *selection, '-q', '-p', 'no:cacheprovider', '--strict-markers',
                '--junitxml=' + str(report)]
            log = output / (name + '.log')
            with log.open('x', encoding='utf-8', newline='') as stream:
                result = subprocess.run(command, cwd=repository, env=dict(environment, **(extra or {})),
                    stdout=stream, stderr=subprocess.STDOUT, timeout=300)
            record = dict(name=name, command=command, exit_code=result.returncode, log=log.name,
                log_sha256=hashlib.sha256(log.read_bytes()).hexdigest())
            receipt['checks'].append(record)
            if result.returncode:
                raise RuntimeError('Explicit native check failed: ' + name)
            record['passed_cases'] = verify_pytest_report(report, {'sandbox-image': 2, 'mysql-tls': 16, 'mysql-plaintext': 1}[name])
            record['report_sha256'] = hashlib.sha256(report.read_bytes()).hexdigest()

        pytest_run('sandbox-image', ['tests/adapters/sandbox_image_acceptance.py'])
        owned = OwnedMySQL(output / 'mysql-private', owner=owner)
        with owned:
            receipt['mysql'] = dict(owned.resource)
            run_mysql_phases(owned, lambda phase: pytest_run('mysql-' + phase,
                ['tests/adapters/mysql_server_acceptance.py', '-k', 'not plaintext'] if phase == 'tls' else
                ['tests/adapters/mysql_server_acceptance.py::test_mysql_real_server_plaintext_handshake_is_refused'],
                {'AGENTOGAMI_MYSQL_TEST_RESOURCE': str(owned.manifest)}))
        receipt['mysql_phases'] = owned.events
        receipt['cleanup']['mysql'] = owned.cleanup_complete
        after = {str(p.relative_to(repository)): hashlib.sha256(p.read_bytes()).hexdigest() for p in source_paths}
        if before != after:
            raise RuntimeError('Native source inputs changed during execution')
        receipt['status'] = 'passed'
    except (Exception, KeyboardInterrupt) as error:
        receipt['error_type'] = type(error).__name__
        # Never print private Docker/SQL diagnostics, credentials or key contents.
        print('Native prerequisite failed; inspect the public receipt and focused test logs (' + type(error).__name__ + ')', file=sys.stderr)
    finally:
        signal.signal(signal.SIGTERM, previous_signal)
        if owned:
            receipt['mysql_phases'] = owned.events
            receipt['cleanup']['mysql'] = owned.cleanup_complete
        if facts:
            try:
                remove_owned_image(facts)
                receipt['cleanup']['sandbox_tag'] = True
            except Exception as error:
                receipt['cleanup']['sandbox_tag'] = False
                receipt['cleanup_error_type'] = type(error).__name__
                receipt['status'] = 'failed'
        if created:
            with (output / 'receipt.json').open('x', encoding='utf-8', newline='') as stream:
                stream.write(json.dumps(receipt, indent=2) + '\n')
    if receipt['status'] == 'passed':
        print('NATIVE PREREQUISITES PASSED: sandbox image2; MySQL TLS16/plaintext1; owned cleanup verified')
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
