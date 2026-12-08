"""Owned native release prerequisites (04.57, 04.07).

This module is test infrastructure, never a product resource manager.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import socket
import stat
import subprocess
import threading
import time
import tarfile
from xml.etree import ElementTree
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

MYSQL_IMAGE = 'mysql@sha256:1f8411cc085d2f2f92060fca926746cbf97f87b76c3008e9741ad62e604c4ffa'
LABEL = 'agentogami.test-owner'
INVOCATION_LABEL = 'agentogami.test-invocation'
HEX_ID = re.compile(r'[0-9a-f]{64}')
MYSQL_FIELDS = {'schema', 'owner', 'name', 'network', 'image', 'container_id', 'network_id',
    'image_id', 'ca_file', 'admin_options', 'port', 'phase', 'actual_handshake_client_ssl'}


def validate_mysql_resource(resource, actual, network):
    """Validate an explicit manifest against immutable Docker observations."""
    def require(condition):
        if not condition:
            raise ValueError('Owned MySQL manifest/observed identity refused')

    try:
        portable = 'schema' in resource
        if portable:
            require(set(resource) == MYSQL_FIELDS and type(resource['schema']) is int and resource['schema'] == 1)
            owner = resource['owner']
            require(re.fullmatch(r'native-release-[0-9a-f]{32}', owner))
            require(resource['name'] == 'agentogami-' + owner)
            require(resource['network'] == resource['name'] + '-net')
            require(resource['admin_options'] == '/tmp/agentogami-admin.cnf')
            require(resource['phase'] in {'tls-enabled', 'tls-disabled'})
            require(resource['actual_handshake_client_ssl'] is (resource['phase'] == 'tls-enabled'))
            require(actual['HostConfig']['PortBindings'] in ({}, None))
        else:
            # The explicitly approved lane9 fixture remains compatible; no generalized
            # legacy owner/name acceptance and no changes to its resource lifecycle.
            owner = 'lane9-0407-d190-20261015'
            require(resource['name'] == 'agentogami-test-mysql-0407')
            require(resource['network'] == 'agentogami-test-mysql-0407-net')
        require(resource['image'] == MYSQL_IMAGE)
        require(all(HEX_ID.fullmatch(resource[key]) for key in ('container_id', 'network_id')))
        require(re.fullmatch(r'sha256:[0-9a-f]{64}', resource['image_id']))
        require(type(resource['port']) is int and 0 < resource['port'] < 65536)
        require(isinstance(resource['ca_file'], str) and resource['ca_file'])
        require(actual['Id'] == resource['container_id'] and actual['Name'] == '/' + resource['name'])
        require(actual['State']['Running'] is True and actual['Image'] == resource['image_id'])
        require(actual['Config']['Image'] == MYSQL_IMAGE and actual['Config']['Labels'][LABEL] == owner)
        require(network['Id'] == resource['network_id'] and network['Name'] == resource['network'])
        require(network['Labels'][LABEL] == owner and network['Internal'] is True)
        networks = actual['NetworkSettings']['Networks']
        require(set(networks) == {resource['network']})
        require(networks[resource['network']]['NetworkID'] == resource['network_id'])
        require(actual['HostConfig']['Memory'] == 1073741824)
        require(actual['HostConfig']['NanoCpus'] == 1000000000)
        require('/var/lib/mysql' in actual['HostConfig']['Tmpfs'])
        require(not any(mount['Type'] == 'volume' for mount in actual['Mounts']))
    except (KeyError, TypeError):
        raise ValueError('Owned MySQL manifest/observed identity refused') from None
    return resource


def docker(*args, input=None, check=True, timeout=30, cwd=None):
    """No credentials in argv, no captured private daemon diagnostics in errors."""
    try:
        result = subprocess.run(['docker', *args], input=input, text=True, encoding='utf-8',
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError('Docker operation unavailable or timed out: ' + args[0]) from None
    if check and result.returncode:
        raise RuntimeError('Docker operation refused: ' + args[0])
    return result


def inspect_owned(kind, identifier, owner):
    if not HEX_ID.fullmatch(identifier):
        raise ValueError('Immutable resource ID required')
    item = json.loads(docker(kind, 'inspect', identifier).stdout)[0]
    labels = item['Labels'] if kind == 'network' else item['Config']['Labels']
    if item['Id'] != identifier or labels.get(LABEL) != owner:
        raise ValueError('Native resource ownership refused')
    return item


class ByteRelay:
    """Unchanged TCP bytes through docker exec; no TLS/auth decoding or logging.

    Adapted from our reviewed agentogami-mysql-0407-relay.py. Capture the created
    immutable ID, and join owned threads/processes before destroying its server.
    """
    def __init__(self, container_id):
        self.container_id = container_id
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(16)
        self.listener.settimeout(.2)
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.peers = set()
        self.processes = set()
        self.threads = []
        self.thread = threading.Thread(target=self.accept, daemon=True)
        self.thread.start()

    def accept(self):
        while not self.stop.is_set():
            try:
                peer, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self.lock:
                self.peers.add(peer)
            thread = threading.Thread(target=self.serve, args=(peer,), daemon=True)
            self.threads.append(thread)
            thread.start()

    def serve(self, peer):
        process = None
        sender = None
        try:
            process = subprocess.Popen(['docker', 'exec', '-i', self.container_id, 'bash', '-c',
                'exec 3<>/dev/tcp/127.0.0.1/3306; cat <&3 & response=$!; cat >&3; '
                'kill "$response" 2>/dev/null; exec 3>&-; exec 3<&-; wait "$response" 2>/dev/null'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            with self.lock:
                self.processes.add(process)

            def send():
                try:
                    while not self.stop.is_set():
                        data = peer.recv(65536)
                        if not data:
                            break
                        process.stdin.write(data)
                        process.stdin.flush()
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        process.stdin.close()
                    except (OSError, ValueError):
                        pass

            sender = threading.Thread(target=send, daemon=True)
            sender.start()
            while not self.stop.is_set():
                data = process.stdout.read1(65536)
                if not data:
                    break
                peer.sendall(data)
        except (OSError, ValueError):
            pass
        finally:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            peer.close()
            if sender:
                sender.join(3)
            if process:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
                process.stdout.close()
            with self.lock:
                self.peers.discard(peer)
                self.processes.discard(process)

    def close(self):
        self.stop.set()
        self.listener.close()
        self.thread.join(3)
        with self.lock:
            for peer in self.peers:
                try:
                    peer.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            for process in self.processes:
                process.kill()
        for thread in self.threads:
            thread.join(5)
        if self.thread.is_alive() or any(t.is_alive() for t in self.threads) or self.processes:
            raise RuntimeError('Owned byte relay did not drain')


def private_file(path, data):
    # Generate and write synthetic secrets directly; never read ambient credentials.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as output:
        output.write(data)


def mysql_certificates(root):
    """Reuse our inspected disposable MySQL provisioner's synthetic CA/server certificate recipe."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Agentogami disposable MySQL test CA')])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=2)).add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
        .sign(ca_key, hashes.SHA256()))
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'db.example.com')])
    server = (x509.CertificateBuilder().subject_name(server_name).issuer_name(ca_name).public_key(server_key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=2)).add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName('db.example.com')]), False)
        .add_extension(x509.KeyUsage(True, False, True, False, False, False, False, False, False), True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()), False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
        .sign(ca_key, hashes.SHA256()))
    cert = server.public_bytes(serialization.Encoding.PEM)
    private_file(root / 'ca.pem', ca.public_bytes(serialization.Encoding.PEM))
    private_file(root / 'server-cert.pem', cert)
    private_file(root / 'server-key.pem', server_key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    # mysqld drops to its mysql uid; only public certs and the synthetic server key
    # in this private parent need be readable through the read-only mount.
    os.chmod(root / 'server-key.pem', 0o644)
    os.chmod(root / 'ca.pem', 0o644)
    os.chmod(root / 'server-cert.pem', 0o644)
    return cert


class OwnedMySQL:
    def __init__(self, root, *, owner=None):
        self.root = Path(root).absolute()
        self.owner = owner or 'native-release-' + uuid4().hex
        if not re.fullmatch(r'native-release-[0-9a-f]{32}', self.owner):
            raise ValueError('Unique native owner token required')
        self.name = 'agentogami-' + self.owner
        self.network = self.name + '-net'
        self.network_id = self.container_id = None
        # Independent of a caller-supplied owner: another invocation is never ours.
        self.invocation = uuid4().hex
        self.creation_intents = {}
        self.pending_creates = set()
        self.reconciled_creates = set()
        self.relay = None
        self.created_root = False
        self.created_tls = False
        self.created_files = []
        self.events = []
        self.manifest = self.root.parent / 'mysql-resource.json'

    def __enter__(self):
        try:
            self.start()
            return self
        except BaseException:
            self.close()
            raise

    def __exit__(self, *exception):
        self.close()

    def start(self):
        # mkdir is exclusive across concurrent invocations; never reuse a directory.
        self.root.mkdir(mode=0o700)
        self.created_root = True
        self.created_files = ['root-password.txt', 'admin.cnf', 'tls/ca.pem', 'tls/server-cert.pem', 'tls/server-key.pem']
        image = json.loads(docker('image', 'inspect', MYSQL_IMAGE).stdout)[0]
        if image['Os'] != 'linux' or image['Architecture'] != 'amd64' or MYSQL_IMAGE not in image['RepoDigests']:
            raise ValueError('Pinned MySQL image unavailable')
        tls = self.root / 'tls'
        tls.mkdir(mode=0o755)
        self.created_tls = True
        self.certificate = mysql_certificates(tls)
        password = secrets.token_hex(32)
        private_file(self.root / 'root-password.txt', password.encode('ascii'))
        private_file(self.root / 'admin.cnf', ('[client]\nuser=root\npassword=' + password + '\nprotocol=socket\n').encode('ascii'))
        self.image_id = image['Id']
        self.creation_intents['network'] = dict(name=self.network)
        self.pending_creates.add('network')
        self.network_id = docker('network', 'create', '--internal', '--driver', 'bridge',
            '--label', LABEL + '=' + self.owner, '--label', INVOCATION_LABEL + '=' + self.invocation,
            self.network).stdout.strip()
        if not HEX_ID.fullmatch(self.network_id):
            self.network_id = None
            raise ValueError('Docker did not return an immutable network ID')
        self.pending_creates.remove('network')
        command = ('create', '--name', self.name, '--label', LABEL + '=' + self.owner,
            '--label', INVOCATION_LABEL + '=' + self.invocation,
            '--platform', 'linux/amd64', '--pull=never', '--memory', '1g', '--memory-swap', '1g', '--cpus', '1',
            '--network', self.network_id, '--tmpfs', '/var/lib/mysql:rw,nosuid,nodev,size=536870912',
            '--tmpfs', '/var/run/mysqld:rw,nosuid,nodev,size=16777216',
            '--tmpfs', '/tmp:rw,nosuid,nodev,size=67108864',
            '--mount', 'type=bind,source=' + str(self.root) + ',target=/run/agentogami-private,readonly',
            '--mount', 'type=bind,source=' + str(tls) + ',target=/run/agentogami-tls,readonly',
            '--env', 'MYSQL_ROOT_PASSWORD_FILE=/run/agentogami-private/root-password.txt', MYSQL_IMAGE,
            '--skip-name-resolve', '--ssl-ca=/run/agentogami-tls/ca.pem',
            '--ssl-cert=/run/agentogami-tls/server-cert.pem', '--ssl-key=/run/agentogami-tls/server-key.pem',
            '--require-secure-transport=ON', '--local-infile=OFF', '--max-connections=32',
            '--performance-schema=OFF', '--innodb-buffer-pool-size=64M', '--mysqlx=0')
        self.creation_intents['container'] = dict(name=self.name,
            command=list(command[command.index(MYSQL_IMAGE) + 1:]), network_id=self.network_id)
        self.pending_creates.add('container')
        self.container_id = docker(*command).stdout.strip()
        if not HEX_ID.fullmatch(self.container_id):
            self.container_id = None
            raise ValueError('Docker did not return an immutable container ID')
        self.pending_creates.remove('container')
        self.observe()
        docker('start', self.container_id)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            found = docker('exec', '-i', self.container_id, 'bash', '-c',
                'umask 077; cp /run/agentogami-private/admin.cnf /tmp/agentogami-admin.cnf; '
                'chmod 600 /tmp/agentogami-admin.cnf; exec mysql --defaults-extra-file=/tmp/agentogami-admin.cnf '
                '--batch --skip-column-names', input='SELECT VERSION();', check=False, timeout=10)
            if found.returncode == 0 and found.stdout.strip() == '8.4.11':
                break
            threading.Event().wait(.25)
        else:
            raise RuntimeError('Owned MySQL bounded readiness failed (private diagnostics suppressed)')
        self.relay = ByteRelay(self.container_id)
        self.resource = dict(schema=1, owner=self.owner, name=self.name, network=self.network,
            image=MYSQL_IMAGE, image_id=self.image_id, container_id=self.container_id, network_id=self.network_id,
            ca_file=str(tls / 'ca.pem'), admin_options='/tmp/agentogami-admin.cnf', port=self.relay.port,
            phase='tls-enabled', actual_handshake_client_ssl=True)
        self.phase(True)

    def observe(self):
        actual = inspect_owned('container', self.container_id, self.owner)
        network = inspect_owned('network', self.network_id, self.owner)
        if actual['Name'] != '/' + self.name or network['Name'] != self.network:
            raise ValueError('Owned resource name reuse refused')
        return actual, network

    def admin(self, statement, *, check=True):
        self.observe()
        return docker('exec', '-i', self.container_id, 'mysql',
            '--defaults-extra-file=/tmp/agentogami-admin.cnf', '--batch', '--raw', '--skip-column-names',
            input=statement, timeout=15, check=check)

    def phase(self, enabled):
        import pymysql
        from pymysql.constants import CLIENT

        self.observe()
        cert = self.root / 'tls/server-cert.pem'
        if cert.is_symlink():
            raise ValueError('Owned TLS certificate link refused')
        cert.write_bytes(self.certificate if enabled else b'Intentionally invalid disposable certificate\n')
        self.admin('ALTER INSTANCE RELOAD TLS' + ('' if enabled else ' NO ROLLBACK ON ERROR') + ';', check=enabled)
        observed = []

        class HandshakeOnly(pymysql.Connection):
            def _request_authentication(connection):
                observed.append(bool(connection.server_capabilities & CLIENT.SSL))
                raise RuntimeError('handshake-only stop before authentication')

        connection = HandshakeOnly(host='db.example.com', defer_connect=True, read_timeout=5, write_timeout=5)
        try:
            connection.connect(sock=socket.create_connection(('127.0.0.1', self.relay.port), timeout=5))
        except RuntimeError:
            pass
        finally:
            connection.close()
        if observed != [enabled]:
            raise RuntimeError('Actual MySQL CLIENT.SSL does not match requested phase')
        self.resource.update(phase='tls-enabled' if enabled else 'tls-disabled', actual_handshake_client_ssl=enabled)
        actual, network = self.observe()
        validate_mysql_resource(self.resource, actual, network)
        self.manifest.write_text(json.dumps(self.resource, indent=2) + '\n', encoding='utf-8')
        self.events.append(dict(phase=self.resource['phase'], actual_handshake_client_ssl=enabled,
            certificate_sha256=hashlib.sha256(cert.read_bytes()).hexdigest(), authentication_attempted=False))

    @property
    def cleanup_complete(self):
        return (not self.pending_creates and not self.container_id and not self.network_id
            and self.relay is None and not self.created_root)

    def validate_creation(self, kind, item):
        """A name locates an uncertain effect; it never grants deletion authority."""
        intent = self.creation_intents[kind]
        try:
            labels = item['Labels'] if kind == 'network' else item['Config']['Labels']
            valid = (HEX_ID.fullmatch(item['Id']) and labels.get(LABEL) == self.owner
                and labels.get(INVOCATION_LABEL) == self.invocation
                and item['Name'] == ('/' if kind == 'container' else '') + intent['name'])
            if kind == 'network':
                valid = valid and item['Internal'] is True and item['Driver'] == 'bridge'
            else:
                host = item['HostConfig']
                mounts = host['Mounts']
                expected_mounts = {(str(self.root), '/run/agentogami-private'),
                    (str(self.root / 'tls'), '/run/agentogami-tls')}
                valid = (valid and item['Image'] == self.image_id and item['Config']['Image'] == MYSQL_IMAGE
                    and item['Config']['Cmd'] == intent['command']
                    and [e for e in item['Config']['Env'] if e.split('=', 1)[0] == 'MYSQL_ROOT_PASSWORD_FILE']
                        == ['MYSQL_ROOT_PASSWORD_FILE=/run/agentogami-private/root-password.txt']
                    and host['Memory'] == 1073741824 and host['MemorySwap'] == 1073741824
                    and host['NanoCpus'] == 1000000000 and host['Privileged'] is False
                    and host['PortBindings'] in ({}, None) and host['NetworkMode'] == intent['network_id']
                    and host['Tmpfs'] == {'/var/lib/mysql': 'rw,nosuid,nodev,size=536870912',
                        '/var/run/mysqld': 'rw,nosuid,nodev,size=16777216', '/tmp': 'rw,nosuid,nodev,size=67108864'}
                    and len(mounts) == 2 and all(m['Type'] == 'bind' and m['ReadOnly'] is True for m in mounts)
                    and {(m['Source'], m['Target']) for m in mounts} == expected_mounts
                    and set(item['NetworkSettings']['Networks']) == {self.network}
                    # Docker has not attached a Created container yet. Its immutable
                    # requested NetworkMode still binds the intent to our network.
                    and (item['NetworkSettings']['Networks'][self.network]['NetworkID'] == intent['network_id']
                        or (item['NetworkSettings']['Networks'][self.network]['NetworkID'] == ''
                            and item['State']['Status'] == 'created' and item['State']['Running'] is False)))
        except (KeyError, TypeError, AttributeError):
            valid = False
        if not valid:
            raise ValueError('Native creation identity/configuration ownership refused')

    def reconcile_creation(self, kind):
        # Hermes docker.py:955-974 also handles create's lost reply. requires
        # stronger authority here: exact invocation/config, then immutable ID.
        result = docker(kind, 'inspect', self.creation_intents[kind]['name'])
        items = json.loads(result.stdout)
        if not isinstance(items, list) or len(items) != 1:
            raise ValueError('Native creation reconciliation identity refused')
        item = items[0]
        self.validate_creation(kind, item)
        setattr(self, kind + '_id', item['Id'])
        self.reconciled_creates.add(kind)
        self.pending_creates.remove(kind)

    def close(self):
        # No ambient listing/pruning. Remove only returned or reconciled exact IDs.
        # Hermes docker.py:1197-1236 captures IDs for bounded cleanup; our strict
        # compare-and-delete follows reference sandbox_service.py:319's owner-token lesson.
        failures = []
        if self.relay:
            try:
                self.relay.close()
                self.relay = None
            except Exception:
                failures.append('relay cleanup')
        for kind, attr in [('container', 'container_id'), ('network', 'network_id')]:
            if kind == 'network' and ('container' in self.pending_creates or self.container_id):
                failures.append('network cleanup blocked by unresolved container')
                continue
            if kind in self.pending_creates:
                try:
                    self.reconcile_creation(kind)
                except Exception:
                    failures.append(kind + ' creation reconciliation unknown')
                    continue
            identifier = getattr(self, attr)
            if identifier:
                try:
                    observed = inspect_owned(kind, identifier, self.owner)
                    if kind in self.reconciled_creates:
                        self.validate_creation(kind, observed)
                    args = ('rm', '--force', identifier) if kind == 'container' else ('network', 'rm', identifier)
                    docker(*args)
                    setattr(self, attr, None)
                except ValueError:
                    raise
                except Exception:
                    failures.append(kind + ' cleanup')
        if not self.container_id and 'container' not in self.pending_creates and self.created_root:
            for name in self.created_files:
                path = self.root / name
                if path.exists() and not path.is_symlink():
                    path.unlink()
            if self.created_tls:
                (self.root / 'tls').rmdir()
                self.created_tls = False
            if self.root.is_dir():
                self.root.rmdir()
            self.created_root = False
        if failures:
            raise RuntimeError('Owned cleanup failed: ' + ', '.join(failures))


def run_mysql_phases(owned, run):
    owned.phase(True)
    run('tls')
    try:
        owned.phase(False)
        run('plaintext')
    finally:
        owned.phase(True)


# Reused from our independently reviewed recipe-v5 preparer (45d632dc...),
# preserving exact membership, link/reparse/hardlink and read-race refusals.
def no_links(path):
    path = Path(path).absolute()
    for item in (path,) + tuple(path.parents):
        info = item.lstat()
        if (item.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400
                or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
            raise ValueError('Payload link/reparse point refused')
    return path.lstat()


def checked(path, expected):
    path = Path(path)
    before = no_links(path)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError('Not a regular payload file')
    raw = path.read_bytes()
    after = no_links(path)
    if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
        raise ValueError('Payload changed during read')
    if hashlib.sha256(raw).hexdigest() != expected['sha256'] or len(raw) != expected['bytes']:
        raise ValueError('Changed payload refused')
    return raw


def relative_path(value):
    if not isinstance(value, str):
        raise ValueError('Unsafe manifest path')
    path = PurePosixPath(value)
    if (not value or '\\' in value or ':' in value or path.is_absolute()
            or any(p in ('', '.', '..') for p in value.split('/'))):
        raise ValueError('Unsafe manifest path')
    return Path(*path.parts)


def verify_sandbox_context(root, lock):
    root = Path(root)
    no_links(root)
    names = {relative_path(name).as_posix() for name in lock['files']}
    directories = {p.as_posix() for name in names for p in PurePosixPath(name).parents if str(p) != '.'}
    files, folders = set(), set()

    def visit(folder):
        for child in folder.iterdir():
            info = no_links(child)
            name = child.relative_to(root).as_posix()
            if stat.S_ISDIR(info.st_mode):
                folders.add(name)
                visit(child)
            elif stat.S_ISREG(info.st_mode):
                files.add(name)
            else:
                raise ValueError('Nonregular payload refused')

    visit(root)
    if files != names or folders != directories:
        raise ValueError('Sandbox context membership refused')
    for name, identity in lock['files'].items():
        checked(root / relative_path(name), identity)


def base_files(lock):
    return {entry['destination']: entry for entry in lock['base']['blobs'] + lock['base']['generated']}


def download_bytes(url, size, headers=None):
    """Bounded explicit HTTPS acquisition, never execution of package code."""
    if urlparse(url).scheme != 'https':
        raise ValueError('HTTPS inputs required')
    with urlopen(Request(url, headers=headers or {}), timeout=60) as response:
        data = response.read(size + 1)
    if len(data) > size:
        raise ValueError('Download exceeded locked size')
    return data


def verified_bytes(data, identity):
    if len(data) != identity['bytes'] or hashlib.sha256(data).hexdigest() != identity['sha256']:
        raise ValueError('Downloaded payload identity refused')
    return data


def reviewed_wheel_url(metadata, destination, identity):
    # Earlier reviewed cached payloads used a py3 filename for some universal
    # wheels. Keep that exact staging name; select official bytes by package,
    # version, wheel type, size and SHA256, never by an invented download URL.
    prefix = destination.split('-')[:2]
    matches = [item for item in metadata['urls'] if item['filename'].split('-')[:2] == prefix
        and item['filename'].endswith('.whl') and item['packagetype'] == 'bdist_wheel'
        and item['digests']['sha256'] == identity['sha256'] and item['size'] == identity['bytes']]
    if len(matches) != 1:
        raise ValueError('Exact reviewed wheel unavailable from approved HTTPS index')
    url = matches[0]['url']
    parsed = urlparse(url)
    if parsed.scheme != 'https' or parsed.hostname != 'files.pythonhosted.org' or parsed.username or parsed.password:
        raise ValueError('Approved wheel HTTPS destination refused')
    return url


def prepare_sandbox_inputs(repository, output, lock):
    """Portable explicit download path; every wheel/base blob has reviewed bytes/hash.

    Notices and distribution metadata are committed. No package is installed or
    imported on the host; the existing Dockerfile installs offline in its owned
    build sandbox. Registry tokens remain in memory and never enter argv/logs.
    """
    context, base = output / 'context', output / 'base'
    context.mkdir()
    base.mkdir()
    inputs = repository / 'deploy/sandbox/native-inputs'
    for name, identity in lock['files'].items():
        destination = context / relative_path(name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if name.startswith('wheelhouse/'):
            filename = Path(name).name
            package, version = filename.split('-')[:2]
            metadata = json.loads(download_bytes('https://pypi.org/pypi/' + package + '/' + version + '/json', 2 * 1024 * 1024))
            url = reviewed_wheel_url(metadata, filename, identity)
            raw = verified_bytes(download_bytes(url, identity['bytes']), identity)
        else:
            source = inputs / relative_path(name)
            no_links(source)
            raw = source.read_bytes()
            if identity.get('trim_committed_final_newline'):
                if not raw.endswith(b'\n'):
                    raise ValueError('Committed notice normalization refused')
                raw = raw[:-1]
            raw = verified_bytes(raw, identity)
        with destination.open('xb') as stream:
            stream.write(raw)
        if 'context_mode' in identity:
            # Explicit per-path modes from the approved image, not a relaxed
            # verifier. Windows COPY used0755; portable Linux staging must match.
            os.chmod(destination, identity['context_mode'])
        for parent in destination.parents:
            if parent == output:
                break
            os.chmod(parent, 0o755)
    token_data = json.loads(download_bytes(
        'https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/python:pull', 32768))
    headers = {'Authorization': 'Bearer ' + token_data['token']}
    for entry in lock['base']['blobs']:
        is_manifest = entry['sha256'] == lock['base']['manifest'].split(':')[1]
        url = 'https://registry-1.docker.io/v2/library/python/' + ('manifests/' if is_manifest else 'blobs/') + 'sha256:' + entry['sha256']
        request_headers = dict(headers, Accept='application/vnd.oci.image.manifest.v1+json')
        raw = verified_bytes(download_bytes(url, entry['bytes'], request_headers), entry)
        destination = base / relative_path(entry['destination'])
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open('xb') as stream:
            stream.write(raw)
    for entry in lock['base']['generated']:
        raw = verified_bytes(entry['utf8'].encode('utf-8'), entry)
        with (base / relative_path(entry['destination'])).open('xb') as stream:
            stream.write(raw)
    verify_sandbox_context(context, lock)
    verify_sandbox_context(base, {'files': base_files(lock)})
    return context, base


def oci_manifest(archive):
    """Inspect only content-addressed OCI bytes; no archive paths are extracted."""
    no_links(archive)
    with tarfile.open(archive, 'r:*') as source:
        members = source.getmembers()
        if len({m.name for m in members}) != len(members) or any(
                not (m.isfile() or m.isdir()) or m.name.startswith('/') or '..' in PurePosixPath(m.name).parts
                for m in members):
            raise ValueError('Unsafe OCI archive membership')

        def read(name, limit=1024 * 1024):
            member = source.getmember(name)
            if not member.isfile() or member.size > limit:
                raise ValueError('OCI metadata size/type refused')
            return source.extractfile(member).read()

        def blob(descriptor):
            digest = descriptor['digest']
            if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
                raise ValueError('OCI digest refused')
            raw = read('blobs/sha256/' + digest.split(':')[1], 256 * 1024 * 1024)
            verified_bytes(raw, dict(sha256=digest.split(':')[1], bytes=descriptor['size']))
            return raw

        index = json.loads(read('index.json'))
        if len(index['manifests']) != 1:
            raise ValueError('Exactly one Linux/amd64 image manifest required')
        descriptor = index['manifests'][0]
        manifest = json.loads(blob(descriptor))
        config = json.loads(blob(manifest['config']))
        for layer in manifest['layers']:
            blob(layer)
        if config['os'] != 'linux' or config['architecture'] != 'amd64':
            raise ValueError('Linux/amd64 image required')
        return dict(manifest=descriptor['digest'], config=manifest['config']['digest'],
            layers=[layer['digest'] for layer in manifest['layers']], runtime=config['config'],
            diff_ids=config['rootfs']['diff_ids'])


def build_sandbox(context, base, lock, output, builder=None):
    verify_sandbox_context(context, lock)
    verify_sandbox_context(base, {'files': base_files(lock)})
    # Use an owned staging directory and a relative OCI URI (Windows drive colons
    # are parsed as OCI tags by Buildx). Never mutate any existing builder.
    import shutil
    shutil.copytree(base, output / 'reviewed-base-oci')
    archive = output / 'sandbox-image.oci.tar'
    args = ['buildx', 'build']
    if builder:
        args += ['--builder', builder]
    args += ['--platform', 'linux/amd64', '--network=none', '--pull=false', '--no-cache',
        '--provenance=false', '--sbom=false', '--build-context',
        'reviewed-base=oci-layout://./reviewed-base-oci@' + lock['base']['manifest'],
        '--metadata-file', str(output / 'build-result.json'), '--output', 'type=oci,dest=' + str(archive),
        '--file', str(context / 'Dockerfile'), str(context)]
    docker(*args, cwd=output, timeout=900)
    verify_sandbox_context(context, lock)
    verify_sandbox_context(base, {'files': base_files(lock)})
    return archive


def added_image_inventory(archive, facts, base_layer_count):
    """Final COPY-layer paths/bytes/modes/owners/types; omit only mtimes/order.

    The exact inherited OS layer digests are checked separately. This is the
    bounded final image inventory check, not another dependency/licence crawl.
    No archive member is extracted or executed on the host.
    """
    inventory = {}
    with tarfile.open(archive, 'r:*') as source:
        for digest in facts['layers'][base_layer_count:]:
            member = source.getmember('blobs/sha256/' + digest.split(':')[1])
            with tarfile.open(fileobj=source.extractfile(member), mode='r:*') as layer:
                for item in layer:
                    path = PurePosixPath(item.name)
                    if path.is_absolute() or '..' in path.parts or any(p.startswith('.wh.') for p in path.parts):
                        raise ValueError('Added image path/whiteout refused')
                    name = path.as_posix()
                    record = dict(mode=item.mode, uid=item.uid, gid=item.gid)
                    if item.mode & 0o7000:
                        raise ValueError('Privileged added image mode refused')
                    if item.isfile():
                        record.update(kind='file', bytes=item.size, sha256=hashlib.sha256(layer.extractfile(item).read()).hexdigest())
                    elif item.isdir():
                        record['kind'] = 'directory'
                    elif item.issym():
                        record.update(kind='symlink', target=item.linkname)
                    else:
                        raise ValueError('Added image entry type refused')
                    inventory[name] = record
    return inventory


def verify_image_inventory(archive, facts, lock):
    expected_base = ['sha256:' + entry['sha256'] for entry in lock['base']['blobs'][2:]]
    if facts['layers'][:len(expected_base)] != expected_base:
        raise ValueError('Reviewed base layer identity refused')
    if facts['runtime'] != lock['approved_image']['runtime_config']:
        raise ValueError('Reviewed image runtime config refused')
    inventory = added_image_inventory(archive, facts, len(expected_base))
    fingerprint = hashlib.sha256(json.dumps(inventory, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    if fingerprint != lock['added_inventory_sha256'] or len(inventory) != lock['added_inventory_paths']:
        raise ValueError('Reviewed final image content/mode/owner/type inventory refused')


def load_sandbox_archive(archive, expected_digest, lock, output, owner, *, accept_locked_inventory=False, rebuilt=False):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', expected_digest):
        raise ValueError('Explicit immutable expected image digest required')
    if not rebuilt and expected_digest == lock['approved_image']['manifest']:
        checked(archive, lock['approved_image']['archive'])
    facts = oci_manifest(archive)
    (output / 'sandbox-candidate.json').write_text(json.dumps(facts, indent=2) + '\n', encoding='utf-8')
    if accept_locked_inventory:
        verify_image_inventory(archive, facts, lock)
        expected_digest = facts['manifest']
        facts['approval'] = 'reviewed exact base/content/config/mode/owner/type inventory'
    elif facts['manifest'] != expected_digest:
        raise ValueError('Rebuilt image digest requires independent review; see sandbox-candidate.json')
    expected_base = ['sha256:' + entry['sha256'] for entry in lock['base']['blobs'][2:]]
    if facts['layers'][:len(expected_base)] != expected_base:
        raise ValueError('Reviewed base layer identity refused')
    if facts['runtime'].get('User') != '65534:65534' or facts['runtime'].get('WorkingDir') != '/workspace':
        raise ValueError('Image runtime configuration refused')
    repository = 'agentogami-' + owner
    tag = repository + ':native'
    if docker('image', 'inspect', tag, check=False).returncode == 0:
        raise ValueError('Owned image tag reuse refused')
    # Re-label only OCI index annotations into an owned archive. Never load the
    # historical developer tag or rewrite a manifest/layer/config digest.
    owned_archive = output / 'owned-image.oci.tar'
    with tarfile.open(archive, 'r:*') as source, tarfile.open(owned_archive, 'w') as target:
        for member in source.getmembers():
            if not member.isfile():
                continue
            raw = source.extractfile(member).read()
            if member.name == 'index.json':
                index = json.loads(raw)
                for descriptor in index['manifests']:
                    descriptor['annotations'] = {'org.opencontainers.image.ref.name': tag}
                raw = json.dumps(index, separators=(',', ':')).encode('utf-8')
            info = tarfile.TarInfo(member.name)
            info.size = len(raw)
            target.addfile(info, io.BytesIO(raw))
    pinned = repository + '@' + expected_digest
    try:
        docker('load', '--input', str(owned_archive), timeout=90)
        # Reuse runtime-tag.py's reviewed mechanism: load may leave RepoDigests
        # empty. First verify manifest+diff IDs, then explicitly tag that ID.
        actual = json.loads(docker('image', 'inspect', expected_digest).stdout)[0]
        if (actual.get('Descriptor', {}).get('digest') != expected_digest
                or actual['Id'] != expected_digest or actual['RootFS']['Layers'] != facts['diff_ids']):
            raise ValueError('Docker did not preserve the exact OCI manifest identity')
        loaded_tag = docker('image', 'inspect', tag, check=False)
        if loaded_tag.returncode == 0 and json.loads(loaded_tag.stdout)[0]['Id'] != actual['Id']:
            raise ValueError('Owned image tag changed during load')
        docker('tag', actual['Id'], tag)
        observed = json.loads(docker('image', 'inspect', pinned).stdout)[0]
        if pinned not in observed['RepoDigests'] or observed['Id'] != actual['Id']:
            raise ValueError('Explicit immutable image pin unavailable after tagging')
        facts.update(pinned=pinned, tag=tag, image_id=actual['Id'])
        return facts
    except BaseException:
        # A partial load can create our annotation's tag before returning. Never
        # leave it behind merely because final pin validation refused; never
        # delete a replacement tag pointing elsewhere.
        found = docker('image', 'inspect', tag, check=False)
        if found.returncode == 0:
            item = json.loads(found.stdout)[0]
            if item['Id'] == expected_digest and item.get('Descriptor', {}).get('digest') == expected_digest:
                docker('image', 'rm', tag)
        raise


def remove_owned_image(facts):
    actual = json.loads(docker('image', 'inspect', facts['tag']).stdout)[0]
    if actual['Id'] != facts['image_id'] or facts['pinned'] not in actual['RepoDigests']:
        raise ValueError('Owned image tag identity changed before cleanup')
    docker('image', 'rm', facts['tag'])


def verify_pytest_report(path, expected):
    cases = ElementTree.parse(path).findall('.//testcase')
    identities = {(case.get('classname'), case.get('name')) for case in cases}
    if (len(cases) != expected or len(identities) != expected
            or any(case.find(kind) is not None for case in cases for kind in ('skipped', 'failure', 'error'))):
        raise ValueError('Required native cases missing, duplicated, skipped or failed')
    return len(cases)
