"""`agentogami appliance build` (`hosts/appliance_build.py`; Docker feature step 7): one exported agent
into the one file a client loads. Docker is a stand-in here (the real build runs in `deploy/appliance/check.sh`), so
these tests are about what the command refuses, what it writes and what it writes it from.

Each refusal of the step's "proves" column is an attack case: an image that failed its smoke is never saved, a receipt
is never written from anything but what was read back, a folder with files in it is never overwritten, and no secret of
the smoke run reaches the files the client gets.
"""

from __future__ import annotations

import gzip
import json
import re
import zipfile
from pathlib import Path

import pytest
import yaml

from agentogami.hosts import appliance_build
from agentogami.hosts.appliance_build import BuildError, build, plain, read_agent

SPEC_HASH = "a1e9afaaf43108b206e0acbec9bcd15149295c70b6cd1bf2e20e4ee3963c17f1"
VERSION = "7785214c54affa0418ca513dbeafba91000270481add785f4313977672a6f4a0"
DIGEST = "sha256:" + "b" * 64


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """An agentogami tree, as far as the build cares: the Dockerfile it names."""
    tree = tmp_path / "agentogami-tree"
    (tree / "deploy" / "appliance").mkdir(parents=True)
    (tree / "deploy" / "appliance" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    return tree


@pytest.fixture
def ui_dist(tmp_path: Path) -> Path:
    built = tmp_path / "ui-dist"
    built.mkdir()
    for page in ("index.html", "chat.html", "console.html"):
        (built / page).write_text("<!doctype html>", encoding="utf-8")
    return built


@pytest.fixture
def agent(tmp_path: Path) -> Path:
    folder = tmp_path / "bakery-agent"
    folder.mkdir()
    (folder / "agent.yaml").write_text(yaml.safe_dump(
        {"name": "answer-bakery-customers-questions", "version": VERSION, "spec_version": 1}), encoding="utf-8")
    (folder / "export-report.json").write_text(json.dumps(
        {"audience": "customer", "inventory": {"agent_display_name": "Nan-e Khoneh Bakery"},
         "spec_ref": {"client_id": "c1", "name": "ws_1", "spec_hash": SPEC_HASH, "version": VERSION}}), encoding="utf-8")
    return folder


class Docker:
    """A stand-in Docker: it records every call and answers what the test told it to."""

    def __init__(self, **answers: tuple[int, str]) -> None:
        self.calls: list[list[str]] = []
        self.answers = answers

    def __call__(self, args, *, timeout: float = 0) -> tuple[int, str]:
        args = list(args)
        self.calls.append(args)
        for key, answer in self.answers.items():
            if key in " ".join(args):
                return answer
        if args[:1] == ["inspect"] and "{{.State.Health.Status}}" in args:
            return 0, "healthy"
        if args[:1] == ["inspect"] and "{{.Image}}" in args:
            return 0, DIGEST
        if args[:2] == ["image", "inspect"]:
            return 0, DIGEST
        return 0, ""

    def ran(self, *words: str) -> list[list[str]]:
        """Every call whose arguments hold each of `words`, each as a whole argument."""
        return [call for call in self.calls if all(word in call for word in words)]


def saver(content: bytes = b"a tiny tar", code: int = 0, problem: str = ""):
    def save(tag: str, archive: Path, **_: object) -> tuple[int, str]:
        with gzip.open(archive, "wb") as out:      # a failed save leaves what it had written: the build removes it
            out.write(content + tag.encode())
        return code, problem
    return save


def ok_smoke(*_args, **_kwargs) -> tuple[bool, str]:
    return True, "run run_1 completed through the chat page"


def make(agent: Path, out: Path, source: Path, ui_dist: Path, docker: Docker, **extra):
    return build(agent, out, source=source, ui_dist=ui_dist, docker=docker, save=extra.pop("save", saver()),
                 smoke=extra.pop("smoke", ok_smoke), sleep=lambda _s: None, **extra)


def test_the_folder_a_client_gets_is_written_only_from_what_was_read_back(agent, source, ui_dist, tmp_path) -> None:
    docker = Docker()
    made = make(agent, tmp_path / "out", source, ui_dist, docker)

    # Two builds: the runtime first, then the agent image on it, with the agent's own labels.
    runtime = docker.ran("build", "--target", "runtime")
    image = [call for call in docker.ran("build") if any(a.startswith("agent=") for a in call)]
    assert len(runtime) == 1 and len(image) == 1
    assert f"--build-context ui={ui_dist}" in " ".join(runtime[0])
    assert f"com.agentogami.spec-hash={SPEC_HASH}" in " ".join(image[0])
    assert "com.agentogami.agent=Nan-e Khoneh Bakery" in " ".join(image[0])

    # The archive is named for the product, the agent and its version, and the sums file is in `sha256sum -c` form.
    assert made.archive.name == "agentogami-answer-bakery-customers-questions-a1e9afaaf431.tar.gz"
    assert made.archive.exists() and made.archive_bytes == made.archive.stat().st_size
    sums = (made.out / "SHA256SUMS").read_text(encoding="utf-8")
    assert sums == f"{made.archive_sha256}  {made.archive.name}\n"

    receipt = json.loads((made.out / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "smoke_passed" and receipt["provider"] == "offline-smoke"
    assert receipt["image"]["digest"] == DIGEST          # read back from the container that answered
    assert receipt["archive"] == {"name": made.archive.name, "bytes": made.archive_bytes, "sha256": made.archive_sha256}
    assert receipt["agent"]["spec_hash"] == SPEC_HASH and receipt["agent"]["export_sha256"] is None
    assert receipt["smoke"] == "run run_1 completed through the chat page"

    runbook = (made.out / "RUNBOOK.md").read_text(encoding="utf-8")
    compose = (made.out / "compose.yaml").read_text(encoding="utf-8")
    assert made.archive.name in runbook and made.archive_sha256 in runbook
    assert "APPLIANCE_DAY_BUDGET" in runbook and "APPLIANCE_DAY_BUDGET" in compose
    assert made.tag in runbook and made.tag in compose
    # The smoke run's own token and port are the build machine's, and never the client's business.
    token = next(word for call in docker.ran("run", "-d") for word in call if word.startswith("AGENTOGAMI_SECRET_SMOKE_TOKEN="))
    assert token.split("=", 1)[1] not in runbook + compose + sums


def test_an_image_that_fails_its_smoke_is_never_saved(agent, source, ui_dist, tmp_path) -> None:
    docker = Docker()
    with pytest.raises(BuildError) as refused:
        make(agent, tmp_path / "out", source, ui_dist, docker, smoke=lambda *a, **k: (False, "run ended failed"))
    assert "did not pass the smoke" in refused.value.message
    out = tmp_path / "out"
    assert list(out.iterdir()) == [] if out.exists() else True
    assert docker.ran("save") == []                       # nothing was saved
    assert docker.ran("rm", "-f")                         # the smoke container was removed anyway


def test_an_agent_that_never_becomes_healthy_is_refused_with_its_log(agent, source, ui_dist, tmp_path) -> None:
    docker = Docker(**{"{{.State.Health.Status}}": (0, "unhealthy"),
                       "logs": (0, "appliance: safe mode: no day budget")})
    with pytest.raises(BuildError) as refused:
        make(agent, tmp_path / "out", source, ui_dist, docker)
    assert "did not become healthy" in refused.value.message and "safe mode" in refused.value.message
    assert docker.ran("save") == []


def test_a_build_that_fails_says_which_one_and_writes_nothing(agent, source, ui_dist, tmp_path) -> None:
    docker = Docker(**{"--target runtime": (1, "E: Unable to locate package postgresql-16")})
    with pytest.raises(BuildError) as refused:
        make(agent, tmp_path / "out", source, ui_dist, docker)
    assert "the runtime image did not build" in refused.value.message
    assert "postgresql-16" in refused.value.message
    assert not (tmp_path / "out" / "SHA256SUMS").exists()


def test_a_save_that_fails_leaves_no_half_archive(agent, source, ui_dist, tmp_path) -> None:
    docker = Docker()
    with pytest.raises(BuildError) as refused:
        make(agent, tmp_path / "out", source, ui_dist, docker, save=saver(code=1, problem="no space left on device"))
    assert "could not be saved" in refused.value.message
    assert list((tmp_path / "out").glob("*.tar.gz")) == []
    assert not (tmp_path / "out" / "receipt.json").exists()


def test_without_the_smoke_there_is_no_receipt(agent, source, ui_dist, tmp_path) -> None:
    docker = Docker()
    made = make(agent, tmp_path / "out", source, ui_dist, docker, run_smoke=False)
    assert made.receipt is None and not (made.out / "receipt.json").exists()
    assert made.digest == DIGEST and docker.ran("run", "-d") == []    # the image was never started
    assert made.archive.exists() and (made.out / "RUNBOOK.md").exists()


def test_an_export_zip_is_unpacked_safely_and_its_sha256_recorded(agent, source, ui_dist, tmp_path) -> None:
    export = tmp_path / "ws_1.zip"
    with zipfile.ZipFile(export, "w") as bundle:
        for file in sorted(agent.iterdir()):
            bundle.write(file, file.name)
    docker = Docker()
    made = make(export, tmp_path / "out", source, ui_dist, docker)
    receipt = json.loads((made.out / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["agent"]["export_sha256"] == appliance_build._sha256(export)
    assert receipt["agent"]["display"] == "Nan-e Khoneh Bakery"
    assert not list(tmp_path.glob(".export-*"))            # the unpacked copy is gone


def test_an_export_with_a_path_outside_itself_is_refused(source, ui_dist, tmp_path) -> None:
    export = tmp_path / "evil.zip"
    with zipfile.ZipFile(export, "w") as bundle:
        bundle.writestr("../agent.yaml", "name: escaped\nversion: v\n")
    with pytest.raises(BuildError) as refused:
        make(export, tmp_path / "out", source, ui_dist, Docker())
    assert "the export was refused" in refused.value.message


def test_nothing_in_a_folder_that_has_files_is_overwritten(agent, source, ui_dist, tmp_path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "receipt.json").write_text("an older build", encoding="utf-8")
    with pytest.raises(BuildError) as refused:
        make(agent, out, source, ui_dist, Docker())
    assert "is not empty" in refused.value.message
    assert (out / "receipt.json").read_text(encoding="utf-8") == "an older build"


def test_a_tree_without_the_dockerfile_or_a_ui_without_the_console_is_refused(agent, source, ui_dist, tmp_path) -> None:
    with pytest.raises(BuildError) as no_tree:
        make(agent, tmp_path / "a", tmp_path / "not-agentogami", ui_dist, Docker())
    assert "no deploy/appliance/Dockerfile" in no_tree.value.message
    (ui_dist / "console.html").unlink()
    with pytest.raises(BuildError) as no_console:
        make(agent, tmp_path / "b", source, ui_dist, Docker())
    assert "console.html" in no_console.value.message


def test_a_folder_that_is_not_an_export_is_refused(source, ui_dist, tmp_path) -> None:
    empty = tmp_path / "not-an-agent"
    empty.mkdir()
    with pytest.raises(BuildError) as refused:
        make(empty, tmp_path / "out", source, ui_dist, Docker())
    assert "no agent.yaml at its root" in refused.value.message


def test_the_agent_is_read_from_its_own_files(agent) -> None:
    facts = read_agent(agent)
    assert facts.name == "answer-bakery-customers-questions"     # the slug, for file names
    assert facts.display == "Nan-e Khoneh Bakery"                 # what a person reads
    assert facts.spec_hash == SPEC_HASH and facts.version == VERSION and facts.audience == "customer"
    # Without an export report, the agent's own name stands for both, and its version is its hash.
    (agent / "export-report.json").unlink()
    plain = read_agent(agent)
    assert plain.display == "answer-bakery-customers-questions" and plain.spec_hash == VERSION


def test_an_image_that_changed_while_it_was_proved_is_never_saved(agent, source, ui_dist, tmp_path) -> None:
    """The smoke proves one image; `docker save` writes a tag. A tag that points somewhere else by then would make the
    receipt describe a different image than the archive holds (05.52's digest check)."""
    docker = Docker(**{"image inspect": (0, "sha256:" + "c" * 64)})   # the tag moved after the container answered
    with pytest.raises(BuildError) as refused:
        make(agent, tmp_path / "out", source, ui_dist, docker)
    assert "changed while it was being proved" in refused.value.message
    assert docker.ran("save") == [] and not (tmp_path / "out" / "receipt.json").exists()


def test_a_smoke_container_that_never_starts_is_removed_anyway(agent, source, ui_dist, tmp_path) -> None:
    docker = Docker(**{"run -d": (125, "docker: Error response from daemon: port is already allocated")})
    with pytest.raises(BuildError) as refused:
        make(agent, tmp_path / "out", source, ui_dist, docker)
    assert "did not start" in refused.value.message
    assert docker.ran("rm", "-f", "-v"), "the named container and its volume are this build's own"


def test_nothing_of_this_server_reaches_the_person_who_reads_the_reason(agent, source, ui_dist, tmp_path) -> None:
    """A Studio client is not this server's operator (P58): a refusal is one line, with no value and no path."""
    docker = Docker(**{"{{.State.Health.Status}}": (0, "unhealthy"), "logs": (0, (
        "appliance: starting\n"
        "AGENTOGAMI_SECRET_SMOKE_TOKEN=smoke-0123456789 at /srv/agentogami/deploy/appliance/Dockerfile\n"
        "owner setup code: ABCD-EFGH-JKMN (open this agent's address)"))})
    with pytest.raises(BuildError) as refused:
        make(agent, tmp_path / "out", source, ui_dist, docker)
    said = refused.value.message
    assert "did not become healthy" in said
    assert "ABCD-EFGH-JKMN" not in said                      # the last line, which is what a reason keeps
    # The lines above it, each on its own, and an ordinary error that must stay readable.
    assert "smoke-0123456789" not in plain("AGENTOGAMI_SECRET_SMOKE_TOKEN=smoke-0123456789 at /srv/x")
    assert "/srv/agentogami" not in plain("failed to read /srv/agentogami/deploy/appliance/Dockerfile")
    assert plain("E: Unable to locate package postgresql-16") == "E: Unable to locate package postgresql-16"


def test_a_refusal_about_this_server_names_the_setting_not_the_folder(agent, source, ui_dist, tmp_path) -> None:
    """A misconfigured server must not show every client its filesystem (P58): these say what is wrong, not where."""
    with pytest.raises(BuildError) as no_tree:
        make(agent, tmp_path / "a", tmp_path / "not-agentogami", ui_dist, Docker())
    with pytest.raises(BuildError) as no_console:
        (ui_dist / "console.html").unlink()
        make(agent, tmp_path / "b", source, ui_dist, Docker())
    for said in (no_tree.value.message, no_console.value.message):
        assert str(tmp_path) not in said and "/home" not in said


def test_a_version_the_export_made_up_never_becomes_a_path(source, ui_dist, tmp_path) -> None:
    """The export writes its own report; its spec hash ends up in a file name and an image tag, so only a hash is one."""
    folder = tmp_path / "evil-agent"
    folder.mkdir()
    (folder / "agent.yaml").write_text(yaml.safe_dump({"name": "bakery", "version": "../../../../etc"}), encoding="utf-8")
    (folder / "export-report.json").write_text(json.dumps(
        {"inventory": {"agent_display_name": "Bakery"}, "spec_ref": {"spec_hash": "../../../../etc/passwd"}}), encoding="utf-8")
    facts = read_agent(folder)
    assert facts.spec_hash == "" and facts.version == ""
    made = make(folder, tmp_path / "out", source, ui_dist, Docker())
    assert made.archive.parent == (tmp_path / "out")
    assert made.archive.name == "agentogami-bakery-nohash.tar.gz" and made.tag.endswith(":latest")


def test_the_archive_really_is_a_gzip_of_what_docker_save_wrote(agent, source, ui_dist, tmp_path) -> None:
    made = make(agent, tmp_path / "out", source, ui_dist, Docker(), save=saver(b"TAR:"))
    with gzip.open(made.archive, "rb") as stream:
        assert stream.read() == b"TAR:" + made.tag.encode()


def test_the_runbook_tells_the_owner_how_to_back_up_restore_and_undo_an_update(agent, source, ui_dist, tmp_path) -> None:
    """Step 8 gave the owner backups, a restore and a way back from an update; the file a client reads has to say so,
    and has to be honest about what a backup holds (the review's major 6) — it is the only instruction they get."""
    made = make(agent, tmp_path / "out", source, ui_dist, Docker())
    runbook = (made.out / "RUNBOOK.md").read_text(encoding="utf-8")

    for words in ("Back up now", "Put back", "Download link",          # the console, where the owner lives
                  "appliance backup", "appliance restore",             # and the command line, container stopped
                  "Undo an update", "does not hold your passphrase"):  # the rollback, and what the file is not
        assert words in runbook, words
    # The move is the volume, not a backup: a backup alone cannot stand the agent up elsewhere.
    move = runbook.split("**Move it to another server:**", 1)[1]
    assert "volume.tar.gz" in move and "keys and settings included" in move


def test_the_compose_file_carries_an_optional_https_proxy_that_changes_nothing_when_off(agent, source, ui_dist,
                                                                                         tmp_path) -> None:
    """The client's compose file has a Caddy under the `https` profile, pinned by digest, and the agent's address
    and proxy trust follow `AGENT_DOMAIN`. With nothing set, the file is the one-service file it was (the real
    interpolation is checked against Docker Compose itself in `deploy/appliance/check.sh`, case https)."""
    from agentogami.hosts.appliance_build import CADDY_IMAGE

    made = make(agent, tmp_path / "out", source, ui_dist, Docker())
    compose = yaml.safe_load((made.out / "compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    agent_service = next(name for name in services if name != "https")
    proxy = services["https"]

    # Off unless asked for, and the bytes every client pulls are these.
    assert proxy["profiles"] == ["https"] and "profiles" not in services[agent_service]
    assert proxy["image"] == CADDY_IMAGE and re.fullmatch(r"caddy:[0-9.]+@sha256:[0-9a-f]{64}", CADDY_IMAGE)
    # Nothing in the file requires a variable: Compose reads all of it before profiles, so a `${X:?}` here would break
    # the plain `docker compose up -d` of a client who never wants HTTPS.
    assert ":?" not in (made.out / "compose.yaml").read_text(encoding="utf-8")
    # The agent's address and its trust in a forwarded address both follow the one variable.
    environment = services[agent_service]["environment"]
    assert environment["APPLIANCE_PUBLIC_URL"] == "${AGENT_DOMAIN:+https://}${AGENT_DOMAIN:-http://127.0.0.1:8080}"
    assert environment["AGENTOGAMI_TRUST_PROXY"] == "${AGENT_DOMAIN:+1}"
    # The agent stays on this machine's port; only the proxy is open to the network, with one capability.
    assert services[agent_service]["ports"] == ["127.0.0.1:8080:8080"]
    assert proxy["ports"] == ["80:80", "443:443", "443:443/udp"] and proxy["cap_add"] == ["NET_BIND_SERVICE"]
    assert proxy["cap_drop"] == ["ALL"] and "no-new-privileges:true" in proxy["security_opt"]
    assert proxy["read_only"] is True and proxy["tmpfs"] == ["/tmp"]
    # An empty domain is refused by the proxy itself, instead of Caddy quietly serving plain HTTP on port 80; and HSTS is
    # set where TLS ends, since the agent speaks plain HTTP and never sends it.
    command = " ".join(proxy["command"])
    assert 'test -n "$$AGENT_DOMAIN"' in command and f"--to {agent_service}:8080" in command
    assert '--header-down "Strict-Transport-Security: max-age=31536000"' in command
    assert {"data", "caddy-data", "caddy-config"} <= set(compose["volumes"])

    runbook = (made.out / "RUNBOOK.md").read_text(encoding="utf-8")
    assert "printf 'AGENT_DOMAIN=chat.example.com\\nCOMPOSE_PROFILES=https\\n' > .env && docker compose up -d" in runbook
    # Behind a proxy of the owner's own, the name alone is the setting (the review's M1): Compose ignores a .env entry
    # for the two settings the name drives, so the runbook must not send an owner there; `docker run` passes both.
    assert "echo AGENT_DOMAIN=chat.example.com > .env" in runbook and "Compose ignores a `.env` entry for them" in runbook
    assert "-e APPLIANCE_PUBLIC_URL=https://chat.example.com -e AGENTOGAMI_TRUST_PROXY=1" in runbook
    assert "not\n  proxied by a CDN" in runbook or "not proxied by a CDN" in " ".join(runbook.split())


def test_w_an_agent_with_web_gets_an_optional_key_line_for_the_clients_own_watercrawl_key(agent, source, ui_dist,
                                                                                          tmp_path, monkeypatch) -> None:
    """The client's own WaterCrawl key is optional. The compose file passes `WATERCRAWL_API_KEY` from the client's `.env`
    (empty is fine: pages are still read, search says it is not set up); an agent without web asks for nothing; and no price
    or platform value is in either file."""
    monkeypatch.setenv("AGENTOGAMI_SECRET_WATERCRAWL_API_KEY", "PLANTED-PLATFORM-WATERCRAWL-KEY")   # the build machine's own
    monkeypatch.setenv("AGENTOGAMI_WEB_SEARCH_COST_MICRO", "10000")
    plain = make(agent, tmp_path / "plain", source, ui_dist, Docker())
    assert "WATERCRAWL" not in (plain.out / "compose.yaml").read_text(encoding="utf-8")
    assert read_agent(agent).web is False

    loaded = yaml.safe_load((agent / "agent.yaml").read_text(encoding="utf-8"))
    (agent / "agent.yaml").write_text(yaml.safe_dump({**loaded, "capabilities": {"web": {}}}), encoding="utf-8")
    assert read_agent(agent).web is True
    made = make(agent, tmp_path / "web", source, ui_dist, Docker())
    compose = yaml.safe_load((made.out / "compose.yaml").read_text(encoding="utf-8"))
    service = next(name for name in compose["services"] if name != "https")
    assert compose["services"][service]["environment"]["AGENTOGAMI_SECRET_WATERCRAWL_API_KEY"] == "${WATERCRAWL_API_KEY:-}"
    assert ":?" not in (made.out / "compose.yaml").read_text(encoding="utf-8"), "optional means the plain `up -d` still works"
    runbook = (made.out / "RUNBOOK.md").read_text(encoding="utf-8")
    assert "WATERCRAWL_API_KEY" in runbook and "optional" in runbook.lower()
    assert "WEB_SEARCH_COST" not in runbook + (made.out / "compose.yaml").read_text(encoding="utf-8")
    for out in (plain.out, made.out):    # the bundle holds no value of the build machine's, in any file
        for path in out.rglob("*"):
            if path.is_file() and path.stat().st_size < 1 << 20:
                assert b"PLANTED-PLATFORM" not in path.read_bytes(), path.name


def test_the_runbook_names_each_connection_key_and_how_the_owner_enters_it(agent, source, ui_dist, tmp_path) -> None:
    """A shop agent needs its key pair entered on the container, and the runbook, the only
    instruction a client gets, said nothing of it. It names each key the export names by reference, what it is for and how the
    owner enters it on the agent; an agent without a connection gets no such section."""
    plain = make(agent, tmp_path / "plain", source, ui_dist, Docker())
    assert "Connection keys" not in (plain.out / "RUNBOOK.md").read_text(encoding="utf-8")

    report = json.loads((agent / "export-report.json").read_text(encoding="utf-8"))
    report["inventory"].update(woocommerce={"shop": "https://shop.example", "credential_refs": ["woo-key", "woo-secret"]},
                               credential_refs=["woo-key", "woo-secret"])
    (agent / "export-report.json").write_text(json.dumps(report), encoding="utf-8")
    loaded = yaml.safe_load((agent / "agent.yaml").read_text(encoding="utf-8"))
    (agent / "agent.yaml").write_text(yaml.safe_dump({**loaded, "capabilities": {"email": {"account": "shop_mail"}}}),
                                      encoding="utf-8")
    made = make(agent, tmp_path / "keys", source, ui_dist, Docker())
    section = (made.out / "RUNBOOK.md").read_text(encoding="utf-8").split("## Connection keys", 1)[1].split("\n## ", 1)[0]
    for words in ("`woo-key`", "`woo-secret`", "`shop_mail`", "the shop", "mail account", "/api/owner/login",
                  "/api/credentials/<ref>", '"kind": "http"', '"kind": "smtp"', "Tools screen"):
        assert words in section, words
