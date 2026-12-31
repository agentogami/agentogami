"""04.20 / exact local/released skill sources, stable pins and assembly refusal."""

import json
import os
import shutil
import stat
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from compose_harness import EXAMPLE, composer, dev_secrets

from agentogami.hosts.cli import main
from agentogami.contracts import AgentSpec, SpecRejected
from agentogami.kernel.compose import load_agent_spec
from agentogami.kernel.state import SqlUnitOfWorkFactory

ZERO = "sha256:" + "0" * 64
FILES = {"SKILL.md": b"---\nname: demo\ndescription: Pin fixture guide\n---\nGuide\n", "a.md": b"alpha", "Z.md": b"omega"}
PIN = "sha256:3cdbad28771b2853729dfaa4a2e4f780640ddcc5bb16f2f6220b9f6fbf840002"


def skill_client(folder, *, order=None):
    root = Path(shutil.copytree(EXAMPLE, folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".env", ".env.*")))
    skill = root / "skills" / "demo"
    skill.mkdir(parents=True)
    for name in order or FILES:
        (skill / name).write_bytes(FILES[name])
    raw = yaml.safe_load((root / "agent.yaml").read_bytes())
    raw["skills"] = [{"path": "skills/demo", "hash": ZERO, "listed": True}]
    (root / "agent.yaml").write_bytes(yaml.safe_dump(raw, sort_keys=False).encode())
    return root


def cli_pins(root, monkeypatch, capsys):
    # The check imports the client's tools.py, and Python would leave its own __pycache__ beside it: not a file the check writes.
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.chdir(root)
    monkeypatch.setenv("AGENTOGAMI_SECRET_ASSIST_MINIMAL_DEV_POSTGRES_DSN", "offline-test-dsn")
    monkeypatch.setenv("AGENTOGAMI_SECRET_ASSIST_MINIMAL_DEV_ANTHROPIC", "offline-test-key")
    main(["check", "--update-pins", "--json"])
    return json.loads(capsys.readouterr().out)


def test_skill_pin_independent_of_os_path_order(tmp_path, monkeypatch, capsys):
    """Plain POSIX string order differs from Windows case-insensitive Path order."""
    results = []
    for number, order in enumerate((list(FILES), list(reversed(FILES)))):
        root = skill_client(tmp_path / str(number), order=order)
        before = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
        report = cli_pins(root, monkeypatch, capsys)
        assert "skill_pins" in report, "check --update-pins did not propose skill pins"
        review = report["skill_pins"]["0"]
        assert review["status"] == "reviewed"
        assert review["source"] == {"path": "skills/demo"}
        assert review["pinned"] == ZERO and review["changed"] is True
        results.append(review["proposed_hash"])
        assert {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    # Literal independently worked manifest: SKILL.md, Z.md, a.md.
    assert results == [PIN, PIN]


def pinned_agent(root, source=None):
    raw = yaml.safe_load((root / "agent.yaml").read_bytes())
    raw["skills"] = [{**(source or {"path": "skills/demo"}), "hash": PIN, "listed": True}]
    (root / "agent.yaml").write_bytes(yaml.safe_dump(raw, sort_keys=False).encode())
    return load_agent_spec(root / "agent.yaml")


@pytest.mark.parametrize("source", ["local", "released"])
@pytest.mark.parametrize("component", ["ancestor", "intermediate", "leaf"])
@pytest.mark.parametrize("kind", ["link", "reparse", "non-directory"])
def test_skill_source_checks_original_components_before_resolver(tmp_path, monkeypatch, source, component, kind):
    """Mock metadata only: canonicalization must not erase original path policy."""
    from agentogami.kernel.compose import skill_pins
    root = skill_client(tmp_path / "client")
    library = tmp_path / "released" / "skills"
    released = library / "testlib" / "demo" / "1.2.3"
    released.mkdir(parents=True)
    monkeypatch.setattr(skill_pins, "_LIBRARY_ROOT", library)
    agent = pinned_agent(root, None if source == "local" else {"ref": "testlib/demo@1.2.3"})
    base, relative = (root, "skills/demo") if source == "local" else (library, "testlib/demo/1.2.3")
    target = {"ancestor": base.parent, "intermediate": base / relative.split("/")[0],
              "leaf": base / relative}[component]
    lstat = Path.lstat

    def metadata(path, *args, **kwargs):
        info = lstat(path, *args, **kwargs)
        if path == target:
            values = {field: getattr(info, field) for field in ("st_mode", "st_file_attributes") if hasattr(info, field)}
            if kind == "reparse":
                values["st_file_attributes"] = values.get("st_file_attributes", 0) | 0x400
            else:
                values["st_mode"] = stat.S_IFLNK if kind == "link" else stat.S_IFREG
            return SimpleNamespace(**values)
        return info

    resolved = []
    resolver = skill_pins.CapabilityBuildContext.resolve_path

    def resolve(ctx, relative):
        resolved.append(relative)
        return resolver(ctx, relative)

    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(skill_pins.CapabilityBuildContext, "resolve_path", resolve)
    with pytest.raises(skill_pins.SkillPinRefused):
        skill_pins._source(agent.skills[0], root=root, env="dev", secrets=dev_secrets())
    assert resolved == [], "canonical resolver ran before original component policy"


def test_skill_source_keeps_host_ancestor_names_out_of_portable_policy(tmp_path):
    from agentogami.kernel.compose import skill_pins
    # A host/user directory may use decomposed Unicode; bundle names may not.
    root = skill_client(tmp_path / "cafe\u0301")
    agent = pinned_agent(root)
    assert skill_pins.review_skill_pins(agent, root=root, env="dev", secrets=dev_secrets())["0"]["changed"] is False


def test_skill_pin_requests_nonblocking_safe_open_for_regular_files(tmp_path, monkeypatch):
    from agentogami.kernel.compose import skill_pins
    root = skill_client(tmp_path / "client") / "skills/demo"
    original = os.open
    native_nonblock = getattr(os, "O_NONBLOCK", 0)
    nonblock = native_nonblock or 0x40000000
    monkeypatch.setattr(os, "O_NONBLOCK", nonblock, raising=False)
    opened = []

    def checked_open(path, flags, *args, **kwargs):
        assert flags & nonblock, "skill read did not request nonblocking open"
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        assert flags & nofollow == nofollow
        opened.append(Path(path).name)
        # Windows lacks this flag: inspect the mocked boundary, then open only
        # the normal fixture with flags supported by the actual host.
        return original(path, flags if native_nonblock else flags & ~nonblock, *args, **kwargs)

    # Undone before the test ends: pytest removes `tmp_path` through `os.open` and `os.scandir` too (with
    # `tmp_path_retention_policy=failed` while the test's own patches are still in place).
    with monkeypatch.context() as patched:
        patched.setattr(os, "open", checked_open)
        assert skill_pins.skill_tree_pin(root) == PIN
    assert opened == ["SKILL.md", "Z.md", "a.md"]


@pytest.mark.parametrize("kind", ["non-regular", "multiple-links", "reparse"])
def test_skill_pin_refuses_invalid_opened_metadata_before_regular_fixture_read(tmp_path, monkeypatch, kind):
    from agentogami.kernel.compose import skill_pins
    root = skill_client(tmp_path / "client") / "skills/demo"
    fstat, fdopen = os.fstat, os.fdopen
    read = []

    def metadata(fd):
        info = fstat(fd)
        fields = ("st_dev", "st_ino", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
        values = {field: getattr(info, field) for field in fields}
        values["st_file_attributes"] = getattr(info, "st_file_attributes", 0)
        if kind == "non-regular":
            values["st_mode"] = stat.S_IFDIR
        elif kind == "multiple-links":
            values["st_nlink"] = 2
        else:
            values["st_file_attributes"] |= 0x400
        return SimpleNamespace(**values)

    class GuardedStream:
        def __init__(self, stream): self.stream = stream
        def __enter__(self): return self
        def __exit__(self, *args): self.stream.close()
        def fileno(self): return self.stream.fileno()
        def read(self, *args):
            read.append(True)
            raise AssertionError("invalid opened metadata reached a byte read")

    monkeypatch.setattr(os, "fstat", metadata)
    monkeypatch.setattr(os, "fdopen", lambda *args, **kwargs: GuardedStream(fdopen(*args, **kwargs)))
    with pytest.raises(skill_pins.SkillPinRefused, match="changed"):
        skill_pins.skill_tree_pin(root)
    assert read == []


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["alter", "add", "remove"])
def test_skill_hash_mismatch_fails_closed(compose_db, example_tools, tmp_path, change):
    root = skill_client(tmp_path / "client")
    agent = pinned_agent(root)
    resolver = dev_secrets()

    async def go(engine):
        made = composer(SqlUnitOfWorkFactory(engine), client_root=root, secrets=resolver)
        reference = await made.register(agent)
        built = await made.assemble(reference)
        made.check(built.engine)
        report = await made.composition_report(reference)
        assert report.skill_pins == ({"path": "skills/demo", "hash": PIN},)
        before = list(resolver.resolved)
        file = root / "skills/demo/a.md"
        if change == "alter":
            file.write_bytes(b"changed")
        elif change == "add":
            (file.parent / "new.md").write_bytes(b"added")
        else:
            file.unlink()
        with pytest.raises(SpecRejected) as refused:
            await made.assemble(reference)
        assert "pin" in str(refused.value).lower()
        assert resolver.resolved == before, "pin mismatch resolved a provider secret before refusing"

    compose_db.run(go)


@pytest.mark.postgres
def test_skill_unknown_source_rejected(compose_db, example_tools, tmp_path, monkeypatch):
    from agentogami.kernel.compose import skill_pins
    root = skill_client(tmp_path / "client")
    library = tmp_path / "released" / "skills"
    released = library / "testlib" / "demo" / "1.2.3"
    shutil.copytree(root / "skills/demo", released)
    monkeypatch.setattr(skill_pins, "_LIBRARY_ROOT", library)
    agent = pinned_agent(root, {"ref": "testlib/demo@1.2.3"})

    async def go(engine):
        made = composer(SqlUnitOfWorkFactory(engine), client_root=root)
        reference = await made.register(agent)
        report = await made.composition_report(reference)
        assert report.skill_pins == ({"ref": "testlib/demo@1.2.3", "hash": PIN},)
        # A matching cwd decoy must never replace the missing trusted version.
        shutil.copytree(released, root / "skills/testlib/demo/1.2.3")
        released.rename(released.parent / "not-the-release")
        monkeypatch.chdir(root)
        with pytest.raises(SpecRejected):
            await made.assemble(reference)

    compose_db.run(go)
    raw = agent.model_dump(mode="json")
    from pydantic import ValidationError
    for source in ({"url": "https://example.invalid/skill"}, {"git": "untrusted"},
                   {"path": "../outside"}, {"path": "skills/demo", "ref": "testlib/demo@1.2.3"}):
        raw["skills"] = [{**source, "hash": PIN, "listed": True}]
        with pytest.raises(ValidationError):
            AgentSpec.model_validate(raw)


def test_skill_check_reports_verified_pins_without_rewriting_config(tmp_path, monkeypatch, capsys):
    root = skill_client(tmp_path / "client")
    pinned_agent(root)
    before = (root / "agent.yaml").read_bytes()
    report = cli_pins(root, monkeypatch, capsys)
    assert report["ok"] is True
    assert report["composition"]["skill_pins"] == [{"path": "skills/demo", "hash": PIN}]
    assert report["skill_pins"]["0"]["changed"] is False
    assert (root / "agent.yaml").read_bytes() == before
    assert main(["check", "--update-pins"]) == 0
    text = capsys.readouterr().out
    assert "Skill pin 0: reviewed" in text and PIN in text
    assert (root / "agent.yaml").read_bytes() == before


@pytest.mark.parametrize("failure", ["directory-body", "env-case"])
def test_skill_bundle_requires_a_file_body_and_refuses_secret_names_before_read(tmp_path, monkeypatch, failure):
    from agentogami.kernel.compose import skill_pins
    root = skill_client(tmp_path / "client") / "skills/demo"
    if failure == "directory-body":
        (root / "SKILL.md").unlink()
        (root / "SKILL.md").mkdir()
    else:
        (root / ".ENV").write_bytes(b"not a real secret")
        original = skill_pins.os.open

        def checked_open(path, *args, **kwargs):
            assert Path(path).name.casefold() != ".env", "forbidden environment content was opened"
            return original(path, *args, **kwargs)

        monkeypatch.setattr(skill_pins.os, "open", checked_open)
    with pytest.raises(skill_pins.SkillPinRefused):
        skill_pins.skill_tree_pin(root)


def test_skill_tree_rejects_case_colliding_directory_components(tmp_path, monkeypatch):
    """Simulate the Linux enumeration Windows cannot create, before any byte read."""
    from agentogami.kernel.compose import skill_pins
    (tmp_path / "left").mkdir()
    (tmp_path / "right").mkdir()
    original = skill_pins.os.scandir

    def linux_case_entries(path):
        if Path(path) == tmp_path:
            # Only the OS enumeration is simulated; lstat and all other paths are real.
            return nullcontext(iter([SimpleNamespace(name="Foo", path=str(tmp_path / "left")),
                                     SimpleNamespace(name="foo", path=str(tmp_path / "right"))]))
        return original(path)

    with monkeypatch.context() as patched:   # undone before pytest removes `tmp_path`, which calls `os.scandir`
        patched.setattr(skill_pins.os, "scandir", linux_case_entries)
        with pytest.raises(skill_pins.SkillPinRefused):
            skill_pins._listing(tmp_path)


@pytest.mark.parametrize("boundary", ["hardlink", "file-size", "file-count", "total-size"])
def test_skill_pin_inherits_bounded_tree_and_hardlink_refusals(tmp_path, monkeypatch, boundary):
    from agentogami.kernel.compose import skill_pins
    root = skill_client(tmp_path / "client") / "skills/demo"
    if boundary == "hardlink":
        os.link(root / "a.md", root / "alias.md")
    elif boundary == "file-size":
        (root / "a.md").write_bytes(b"x" * (1024 * 1024 + 1))
    elif boundary == "file-count":
        for index in range(254):  # existing three plus these exceeds the declared 256.
            (root / f"item-{index}.md").write_bytes(b"x")
    else:
        # Exercise the same total-byte check with a small deterministic fixture.
        assert skill_pins._MAX_BUNDLE_BYTES == 8 * 1024 * 1024
        monkeypatch.setattr(skill_pins, "_MAX_BUNDLE_BYTES", 8)
    with pytest.raises(skill_pins.SkillPinRefused):
        skill_pins.skill_tree_pin(root)


def test_skill_pin_retargeted_file_is_refused_before_reading_replacement(tmp_path, monkeypatch):
    from agentogami.kernel.compose import skill_pins
    root = skill_client(tmp_path / "client") / "skills/demo"
    target = root / "SKILL.md"
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"different bytes")
    open_file, fdopen = skill_pins.os.open, skill_pins.os.fdopen
    changed = []

    def retarget(path, *args, **kwargs):
        if Path(path) == target and not changed:
            os.replace(replacement, target)
            fd = open_file(path, *args, **kwargs)
            changed.append(fd)
            return fd
        return open_file(path, *args, **kwargs)

    class NoReplacementRead:
        def __init__(self, stream): self.stream = stream
        def __enter__(self): return self
        def __exit__(self, *args): self.stream.close()
        def fileno(self): return self.stream.fileno()
        def read(self, *args): raise AssertionError("retargeted bytes were read")

    def guarded_fdopen(fd, *args, **kwargs):
        stream = fdopen(fd, *args, **kwargs)
        return NoReplacementRead(stream) if fd in changed else stream

    monkeypatch.setattr(skill_pins.os, "open", retarget)
    monkeypatch.setattr(skill_pins.os, "fdopen", guarded_fdopen)
    with pytest.raises(skill_pins.SkillPinRefused, match="changed"):
        skill_pins.skill_tree_pin(root)
    assert len(changed) == 1


@pytest.mark.parametrize("location", ["source", "child"])
def test_skill_pin_refuses_real_directory_links_without_opening_outside_bytes(tmp_path, monkeypatch, location):
    from agentogami.kernel.compose import skill_pins
    root = skill_client(tmp_path / "client")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SKILL.md").write_bytes(b"outside")
    link = root / ("skills/alias" if location == "source" else "skills/demo/linked")
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        # Windows junctions need no symlink privilege and are reparse points.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                       check=True, capture_output=True)
    raw = pinned_agent(root).model_dump(mode="json")
    raw["skills"][0]["path"] = "skills/alias" if location == "source" else "skills/demo"
    agent = AgentSpec.model_validate(raw)
    opened = []
    original = skill_pins.os.open

    def count(path, *args, **kwargs):
        opened.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(skill_pins.os, "open", count)
    review = skill_pins.review_skill_pins(agent, root=root, env="dev", secrets=dev_secrets())
    assert review["0"]["status"] == "unverified"
    assert opened == [], "unsafe link source bytes were opened before verification"


@pytest.mark.parametrize("failure", ["missing-pin", "missing-source", "unreadable", "environment"])
def test_skill_pin_unverified_sources_propose_nothing_and_keep_config(tmp_path, monkeypatch, capsys, failure):
    from agentogami.kernel.compose import skill_pins
    root = skill_client(tmp_path / "client")
    raw = yaml.safe_load((root / "agent.yaml").read_bytes())
    if failure == "missing-pin":
        del raw["skills"][0]["hash"]
    elif failure == "missing-source":
        raw["skills"][0]["path"] = "skills/unavailable"
    elif failure == "environment":
        deploy = root / "deploy/dev.yaml"
        binding = yaml.safe_load(deploy.read_bytes())
        binding["environment"] = "prod"
        deploy.write_bytes(yaml.safe_dump(binding, sort_keys=False).encode())
    (root / "agent.yaml").write_bytes(yaml.safe_dump(raw, sort_keys=False).encode())
    before = (root / "agent.yaml").read_bytes()
    opened = []
    original = skill_pins.os.open

    def failed_read(path, *args, **kwargs):
        opened.append(path)
        if failure == "unreadable":
            raise PermissionError("private-file-error-0420")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(skill_pins.os, "open", failed_read)
    report = cli_pins(root, monkeypatch, capsys)
    assert report["ok"] is False
    for review in report.get("skill_pins", {}).values():
        assert review["status"] == "unverified" and "proposed_hash" not in review
    assert "private-file-error-0420" not in json.dumps(report)
    assert (root / "agent.yaml").read_bytes() == before
    if failure != "unreadable":
        assert opened == [], "unavailable source/environment opened content"


def test_skill_pin_parent_retarget_during_enumeration_never_reads_outside_bytes(tmp_path, monkeypatch):
    from agentogami.kernel.compose import skill_pins
    root = skill_client(tmp_path / "client") / "skills/demo"
    outside = tmp_path / "outside"
    shutil.copytree(root, outside / "demo")
    outside_ids = {p.stat().st_ino for p in (outside / "demo").iterdir()}
    scandir, fdopen = skill_pins.os.scandir, skill_pins.os.fdopen
    changed = []

    def retarget_parent(path):
        if Path(path) == root and not changed:
            root.parent.rename(root.parent.with_name("skills-original"))
            try:
                root.parent.symlink_to(outside, target_is_directory=True)
            except OSError:
                if os.name != "nt": raise
                subprocess.run(["cmd", "/c", "mklink", "/J", str(root.parent), str(outside)],
                               check=True, capture_output=True)
            changed.append(True)
        return scandir(path)

    class NoOutsideRead:
        def __init__(self, stream): self.stream = stream
        def __enter__(self): return self
        def __exit__(self, *args): self.stream.close()
        def fileno(self): return self.stream.fileno()
        def read(self, *args): raise AssertionError("outside bundle bytes were read")

    def guarded_fdopen(fd, *args, **kwargs):
        stream = fdopen(fd, *args, **kwargs)
        return NoOutsideRead(stream) if os.fstat(fd).st_ino in outside_ids else stream

    with monkeypatch.context() as patched:   # undone before pytest removes `tmp_path`, which calls `os.scandir`
        patched.setattr(skill_pins.os, "scandir", retarget_parent)
        patched.setattr(skill_pins.os, "fdopen", guarded_fdopen)
        with pytest.raises(skill_pins.SkillPinRefused):
            skill_pins.skill_tree_pin(root)
    assert changed == [True]
