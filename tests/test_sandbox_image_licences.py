"""T04.57 test_sandbox_image_has_no_gpl_package: pure licence audit of the locked image.

Reads only the committed deploy/sandbox locks and the retained notices they name.
allows exactly two GPL-family cases: the inventoried unmodified base OS
packages, and libgfortran (GPL-3.0-with-GCC-exception) inside the exact NumPy
2.2.6 wheel. Any other GPL/AGPL identifier or grant, any package outside the
reviewed set and any OS notice for an uninventoried package fails. LGPL is allowed.
"""
import copy
import hashlib
import json
from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parents[1] / 'deploy/sandbox'
NATIVE = json.loads((ROOT / 'native-lock.json').read_bytes())
MATERIALS = json.loads((ROOT / 'materials.lock.json').read_bytes())
NUMPY_WHEEL_SHA256 = 'ba10f8411898fc418a521833e014a77d3ca01c15b0c6cdcce6a0d2897e6dbbdf'
# recipe-v3 payload set (exact pins).
REVIEWED_WHEELS = {('pandas', '2.3.3'), ('numpy', '2.2.6'), ('python-dateutil', '2.9.0.post0'), ('pytz', '2025.2'),
    ('tzdata', '2025.2'), ('six', '1.17.0'), ('httpx', '0.28.1'), ('httpcore', '1.0.9'), ('h11', '0.16.0'),
    ('anyio', '4.15.1'), ('idna', '3.20'), ('certifi', '2026.10.18'), ('typing_extensions', '4.16.0')}
LICENCE_FIELD = re.compile(r'(?im)^(?:SPDX-License-Identifier|License):[ \t]*(\S[^\n]*)$')
FILES_FIELD = re.compile(r'(?im)^Files:[ \t]*(\S[^\n]*)$')
GRANT = re.compile(r'(?i)terms of the GNU (?:Affero )?General Public License|'
    r'GNU (?:Affero )?General Public License as published by')


def read_member(path):
    """Notice bytes named by materials.lock; the lock's hash must match the file."""
    data = (ROOT / MATERIALS['retained_notices']['source_root'] / path).read_bytes()
    identity = MATERIALS['retained_notices']['members'][path]
    if identity.get('trim_committed_final_newline'):  # as agentogami.testing.native_release.prepare_sandbox_inputs
        assert data.endswith(b'\n')
        data = data[:-1]
    assert hashlib.sha256(data).hexdigest() == identity['sha256'] and len(data) == identity['bytes'], path
    return data.decode('utf-8')


def gpl_family(identifier):
    """GPL/AGPL (not LGPL) tokens of an SPDX-ish expression such as 'GPL-3.0-with-GCC-exception or MIT'."""
    return [t for t in re.split(r'\s+(?:or|and|OR|AND)\s+|[,()]', identifier.strip())
        if re.match(r'(?i)\s*a?gpl', t)]


def declared(text):
    """(licence id, preceding Files: glob or None) for GPL-family fields, plus count of unattributed grants."""
    found = []
    for field in LICENCE_FIELD.finditer(text):
        files = FILES_FIELD.findall(text[:field.start()])
        for token in gpl_family(field.group(1)):
            found.append((token.strip(), files[-1].strip() if files else None))
    return found, len(GRANT.findall(text))


def audit(native, materials, notices):
    """Return every licence finding that does not allow."""
    problems = []
    numpy_exception = (materials['subject']['numpy_wheel_sha256'] == NUMPY_WHEEL_SHA256
        and ('numpy', '2.2.6') in {(w['name'], w['version']) for w in native['inventory']['added']})
    added = {(w['name'].replace('-', '_').lower(), w['version']) for w in native['inventory']['added']}
    reviewed = {(n.replace('-', '_').lower(), v) for n, v in REVIEWED_WHEELS}
    for name, version in sorted(added - reviewed):
        problems.append('unreviewed wheel in image: %s==%s' % (name, version))
    os_names = {p['package'] for p in native['inventory']['os']}
    for source in materials['debian_source_sets']:
        for binary in source['binaries']:
            if binary['package'] not in os_names:
                problems.append('OS binary not in the inventoried base: ' + binary['package'])
    for path in notices:
        parts = path.split('/')
        if parts[:2] == ['licenses', 'base-doc'] and parts[2] not in os_names:
            problems.append('OS notice for an uninventoried package: ' + parts[2])
        if parts[:2] in (['licenses', 'base-doc'], ['licenses', 'base-common']):
            continue  # inventoried unmodified OS packages and the common-licence texts: exception
        found, grants = declared(notices[path])
        is_numpy = parts[:3] == ['licenses', 'wheels', 'numpy'] or '#wheel: numpy/numpy-2.2.6.' in path
        for token, files in found:
            allowed = (is_numpy and numpy_exception and token == 'GPL-3.0-with-GCC-exception'
                and files == 'numpy.libs/libgfortran*.so')
            if not allowed:
                problems.append('GPL/AGPL identifier %s (Files: %s) in %s' % (token, files, path))
        # The only GPL grant text numpy may carry is the libgfortran stanza's, under its declared exception.
        if grants and not (is_numpy and numpy_exception and any(t == 'GPL-3.0-with-GCC-exception' for t, _ in found)):
            problems.append('GPL/AGPL grant text in ' + path)
    return problems


def notices():
    scanned = {path: read_member(path) for path in MATERIALS['retained_notices']['members'] if path.startswith('licenses/')}
    # The aggregate notice file is audited section by section, as the file itself is a concatenation.
    for section in re.split(r'(?m)^## ', read_member('THIRD_PARTY_NOTICES.md'))[1:]:
        scanned['THIRD_PARTY_NOTICES.md#' + section.split('\n', 1)[0]] = section
    return scanned


def test_sandbox_image_has_no_gpl_package():
    scanned = notices()
    assert audit(NATIVE, MATERIALS, scanned) == []
    # The audit must have looked at the real inventory, not an empty or renamed one.
    assert len(NATIVE['inventory']['os']) == 87 and len(NATIVE['inventory']['added']) == 13
    assert {(w['name'], w['version']) for w in NATIVE['inventory']['added']} == {
        (n.replace('-', '_') if n == 'typing-extensions' else n, v) for n, v in REVIEWED_WHEELS}
    assert any(p.startswith('licenses/wheels/numpy/') for p in scanned)
    found, grants = declared(scanned['licenses/wheels/numpy/numpy-2.2.6.dist-info/LICENSE.txt'])
    assert found == [('GPL-3.0-with-GCC-exception', 'numpy.libs/libgfortran*.so')] and grants
    # Every other retained wheel/base-python notice is free of GPL/AGPL ids and grants.
    for path, text in scanned.items():
        if path.startswith(('licenses/base-doc/', 'licenses/base-common/', 'licenses/wheels/numpy/')) or '#wheel: numpy/' in path:
            continue
        assert declared(text) == ([], 0), path


# Red plants: each unapproved GPL path must make the same audit fail.
def plant(mutate):
    native, materials, scanned = copy.deepcopy(NATIVE), copy.deepcopy(MATERIALS), notices()
    mutate(native, materials, scanned)
    return audit(native, materials, scanned)


NUMPY = 'licenses/wheels/numpy/numpy-2.2.6.dist-info/LICENSE.txt'


def test_gpl_audit_red_plant_unknown_gpl_wheel_and_notice():
    def add(native, materials, scanned):
        native['inventory']['added'].append(dict(path='usr/local/lib/python3.11/site-packages/gplpkg-1.0.dist-info/METADATA',
            name='gplpkg', version='1.0', sha256='0' * 64))
        scanned['licenses/wheels/gplpkg/gplpkg-1.0.dist-info/LICENSE'] = 'Name: gplpkg\nLicense: GPL-3.0-only\n'
    problems = plant(add)
    assert any('unreviewed wheel in image: gplpkg==1.0' in p for p in problems)
    assert any('GPL/AGPL identifier GPL-3.0-only' in p for p in problems)


@pytest.mark.parametrize('licence', ['AGPL-3.0-or-later', 'GPL-2.0-or-later', 'MIT or GPL-2.0-only', 'GPL-3.0-with-GCC-exception'])
def test_gpl_audit_red_plant_gpl_in_a_non_exception_notice(licence):
    key = 'licenses/wheels/pandas/pandas-2.3.3.dist-info/LICENSE'
    problems = plant(lambda n, m, s: s.__setitem__(key, s[key] + '\nFiles: pandas/_libs/x.so\nLicense: %s\n' % licence))
    assert any(key in p and 'GPL/AGPL identifier' in p for p in problems), problems


def test_gpl_audit_red_plant_gpl_grant_text_without_identifier():
    key = 'licenses/wheels/six/six-1.17.0.dist-info/LICENSE'
    problems = plant(lambda n, m, s: s.__setitem__(key, s[key] + '\nlicensed under the terms of the GNU Affero General Public License\n'))
    assert problems == ['GPL/AGPL grant text in ' + key]


def test_gpl_audit_red_plant_numpy_exception_is_exact():
    # Another GPL file, or the exception under any other wheel hash, is not the libgfortran case.
    other = plant(lambda n, m, s: s.__setitem__(NUMPY, s[NUMPY].replace('numpy.libs/libquadmath*.so\nDescription: dynamically linked to files compiled with gcc\nAvailability: https://gcc.gnu.org/git/?p=gcc.git;a=tree;f=libquadmath\nLicense: LGPL-2.1-or-later',
        'numpy.libs/libquadmath*.so\nDescription: x\nLicense: GPL-3.0-with-GCC-exception')))
    assert any('GPL-3.0-with-GCC-exception (Files: numpy.libs/libquadmath*.so)' in p for p in other), other
    moved = plant(lambda n, m, s: s.__setitem__(NUMPY, s[NUMPY].replace('Files: numpy.libs/libgfortran*.so', 'Files: numpy.libs/libother.so')))
    assert any('(Files: numpy.libs/libother.so)' in p for p in moved), moved
    assert plant(lambda n, m, s: m['subject'].__setitem__('numpy_wheel_sha256', '1' * 64)) != []
    assert plant(lambda n, m, s: n['inventory']['added'].__setitem__(
        [w['name'] for w in n['inventory']['added']].index('numpy'), dict(name='numpy', version='2.3.0', path='x', sha256='0' * 64))) != []


def test_gpl_audit_red_plant_uninventoried_os_package():
    def add(native, materials, scanned):
        scanned['licenses/base-doc/libreadline8/copyright'] = 'License: GPL-3+\n'
        materials['debian_source_sets'].append(dict(source='readline', version='8', artifacts=[],
            binaries=[dict(package='libreadline8', version='8', notice_path='x', notice_sha256='0' * 64)]))
    problems = plant(add)
    assert 'OS notice for an uninventoried package: libreadline8' in problems
    assert 'OS binary not in the inventoried base: libreadline8' in problems
    # An inventoried package keeps the exception, even though its Debian copyright names the GPL.
    assert plant(lambda n, m, s: s.__setitem__('licenses/base-doc/coreutils/copyright', 'License: GPL-3+\n')) == []
