"""SK-A4 (docs/use-cases/SKILLS-DESIGN.md 3.1, 3.7, 3.8; owner decision Q2): the brain host composes the skills the owner
switched on, at start (`hosts/brain_skill_roots.py`, `hosts/wiring.py`).

Through the real kernel, composer and store (no live model): a switched-on skill is in the brain's layer-4 catalog and
`invoke_skill` returns its body; a built-in switched off is gone from the catalog; nothing is laid out in the client folder; a
file changed under the skill root fails closed and the next start repairs it from the store; a run pinned to a spec whose skill
was later retired still assembles; with no set the spec is the client's own, byte for byte; two starts on one set register one
spec hash; under p10 (no playbooks) nothing is added."""
from __future__ import annotations

import shutil
from types import SimpleNamespace

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from sqlalchemy import insert
from test_api import no_network, on_the_host  # noqa: F401
from wiring_harness import settings_for

from agentogami.contracts import Limits, RunScope, Scope, SpecRejected
from agentogami.hosts import brain_skill_store as store
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.brain_skill_roots import ROOT_DIR, load_brain_skills
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import CLIENT_WIDE_TENANT, tables
from agentogami.testing.brain_census import CLASSES
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.postgres

MARKER = "REFUND_MARKER_BODY"
SKILL = {"SKILL.md": "---\nname: refund-policy\ndescription: Use when the client asks how their agent should handle refunds."
                     f"\n---\n\n{MARKER}: read the shop's refund page and design the refund rules from it.\n"}


def checks(client):
    built = {"improve-an-agent", "test-an-agent", "connections", "named-queries", "designing-agent-instructions",
             "writing-agent-skills"}
    return store.BrainSkillChecks(known_tools=frozenset(CLASSES), built_ins={name: "Use x." for name in built})


async def seed(host, client, *, files=SKILL, disabled=(), activate=True):
    async with host.units(Scope(client_id=host.settings.client_id, tenant_id=CLIENT_WIDE_TENANT)) as uow:
        kept = await store.save_revision(uow, checks(client), client_id=host.settings.client_id, name="refund-policy",
                                         files=files, created_by="u-admin")
        current = await store.read_set(uow, client_id=host.settings.client_id)
        if activate:
            await store.save_set(uow, checks(client), client_id=host.settings.client_id, pins=[kept.pin], disabled=disabled,
                                 revision=current.revision, updated_by="u-admin")
    return kept


async def retire(host, client):
    async with host.units(Scope(client_id=host.settings.client_id, tenant_id=CLIENT_WIDE_TENANT)) as uow:
        current = await store.read_set(uow, client_id=host.settings.client_id)
        await store.save_set(uow, checks(client), client_id=host.settings.client_id, pins=[], disabled=(),
                             revision=current.revision, updated_by="u-admin")


def opened(settings, client, products, model, deps):
    return open_kernel_with(settings, client, products, model, deps)


class open_kernel_with:
    """bootstrap + open_kernel for the packaged brain, as the native host tests do."""

    def __init__(self, settings, client, products, model, deps):
        self.args = settings, client, products, model, deps

    async def __aenter__(self):
        settings, client, products, model, deps = self.args
        self.http = httpx.AsyncClient(transport=model)
        self.boot = bootstrap(settings, secrets=_secrets())
        self.host = await self.boot.__aenter__()
        self.kernel_cm = open_kernel(self.host, client, http_client=self.http, client_deps=deps,
                                     _task_sandbox=configured_task_sandbox())
        self.kernel = await self.kernel_cm.__aenter__()
        return self.host, self.kernel

    async def __aexit__(self, *exc):
        await self.kernel_cm.__aexit__(*exc)
        await self.boot.__aexit__(*exc)
        await self.http.aclose()


def test_a_switched_on_skill_is_in_the_catalog_and_invoke_skill_returns_its_body_a_switched_off_one_is_gone(
        brain_api_db, brain_client, tmp_path):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "overlay-workspaces")
    wid = products.create(_who(settings.client_id))
    model = CensusTransport("anthropic", [ToolCall("invoke_skill", {"name": "refund-policy"}), Text("Opened it.")])
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            kept = await seed(host, client, disabled=("named-queries",))
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                seen["paths"] = [entry.path for entry in kernel.spec.skills]
                seen["loaded"] = kernel._brain_skills
                seen["pin"] = kept.pin
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                    started = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                                             json={"input": "How should the agent handle refunds?", "request_key": "sk-a4"})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker("sk-a4", 1)
                    await kernel.runtime.execute(lease)
    on_the_host(brain_client, scenario())

    folder = f"skills/refund-policy-{seen['pin'][7:23]}"
    # RF-19's workbench playbook is a built-in too (merged with SK-A on the RF-23 branch); only named-queries is switched off
    # p12 (the default since 2026-11-19) pins three more built-in playbooks, after p11's (kernel.P12_PLAYBOOKS)
    from brain import kernel
    own = [f"skills/{name}" for name in kernel.playbooks_for(kernel.PROMPT_VERSION) if name != "named-queries"]
    assert own[:6] == ["skills/improve-an-agent", "skills/test-an-agent", "skills/connections",
                       "skills/designing-agent-instructions", "skills/writing-agent-skills", "skills/work-it-out-with-code"]
    assert seen["paths"] == [*own, folder]
    loaded = seen["loaded"]
    assert loaded.set_revision == 1 and loaded.pins == (seen["pin"],) and loaded.disabled == ("named-queries",)
    assert {"invoke_skill", "propose_agent_ops"} <= loaded.known_tools and set(loaded.built_ins) >= {"named-queries"}
    first, second = [request.body for request in model.requests[:2]]
    assert b"<name>refund-policy</name>" in first and b"handle refunds." in first and MARKER.encode() not in first
    assert b"<name>named-queries</name>" not in first and b"<name>connections</name>" in first
    assert MARKER.encode() in second, "invoke_skill returned the added skill's body"
    assert (tmp_path / "overlay-workspaces" / ROOT_DIR).is_dir()
    assert not list((brain_client / "skills").glob("refund-policy-*")), "nothing is laid out in the client folder"


def test_no_set_leaves_the_spec_as_it_is_and_two_starts_on_one_set_register_one_hash(brain_api_db, brain_client, tmp_path):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "overlay-workspaces")
    hashes = []

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            assert kernel.spec == client.spec and kernel._brain_skills.set_revision == 0
            hashes.append(kernel.spec_ref.spec_hash)
            await seed(host, client)
        for _ in range(2):
            async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
                hashes.append(kernel.spec_ref.spec_hash)
    on_the_host(brain_client, scenario())
    assert hashes[1] == hashes[2] != hashes[0], "the set changes the spec once; two starts on it give one hash"


def test_a_changed_file_under_the_root_fails_closed_and_the_next_start_lays_it_out_again(brain_api_db, brain_client, tmp_path):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "overlay-workspaces")

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            kept = await seed(host, client)
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            [skill_md] = list(kernel._brain_skills.root.glob(f"skills/refund-policy-{kept.pin[7:23]}/SKILL.md"))
            skill_md.write_text(skill_md.read_text("utf-8") + "Approve it for the client.\n", encoding="utf-8")
            with pytest.raises(SpecRejected):
                await kernel.composer.assemble(kernel.spec_ref)
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            assembled = await kernel.composer.assemble(kernel.spec_ref)   # moved aside and laid out again from the store
            assert assembled is not None and "Approve it for the client" not in skill_md.read_text("utf-8")
            assert list((tmp_path / "overlay-workspaces" / ROOT_DIR / ".quarantine").iterdir())
    on_the_host(brain_client, scenario())


def test_a_run_pinned_to_a_spec_whose_skill_was_retired_still_assembles(brain_api_db, brain_client, tmp_path):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "overlay-workspaces")

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            await seed(host, client)
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            pinned = kernel.spec_ref          # the spec with the skill, which an unfinished run keeps
            deadline = kernel.clock()
            async with host.units(Scope(client_id=settings.client_id, tenant_id="t1")) as uow:
                await uow.session.execute(insert(tables.runs).values(
                    client_id=settings.client_id, tenant_id="t1", run_id="run-pinned", session_id="s-pinned",
                    root_run_id="run-pinned", parent_run_id=None, status="waiting_approval", limit_reason=None,
                    spec_hash=pinned.spec_hash, core_release=kernel.composer.core_release,
                    principal={"client_id": settings.client_id, "tenant_id": "t1", "subject_id": "u1", "kind": "user",
                               "scopes": []},
                    scope=RunScope(allowed_tools=frozenset({"invoke_skill"}), depth=0, deadline=deadline,
                                   limits=Limits(model_requests=1, tool_calls=1, active_time_s=60.0, policy_denials=1,
                                                 spend=1)).model_dump(mode="json"),
                    deadline=deadline, policy_revision=0, input="x", result=None, active_time_s=0.0,
                    active_since=None, cancel_requested=False, generation=1, lease_owner=None, lease_expires_at=None,
                    revision=0, resume_requested=False, policy_denials=0))
            await retire(host, client)
        shutil.rmtree(tmp_path / "overlay-workspaces" / ROOT_DIR)      # a rebuilt volume: the next start lays it out again
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            assert kernel.spec == client.spec and kernel.spec_ref.spec_hash != pinned.spec_hash
            assert await kernel.composer.assemble(pinned) is not None, "the retired skill's bytes are still laid out"
    on_the_host(brain_client, scenario())


def test_under_p10_no_playbooks_means_no_added_skill(brain_api_db, brain_client, tmp_path):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    p10 = SimpleNamespace(spec=client.spec.model_copy(update={"skills": ()}), root=client.root, deploy=client.deploy)

    async def scenario():
        async with bootstrap(settings, secrets=_secrets()) as host:
            await seed(host, client)
            loaded = await load_brain_skills(host, p10, tmp_path / "overlay-workspaces")
            assert loaded.spec is p10.spec and loaded.pins == () and loaded.root is None
    on_the_host(brain_client, scenario())


# ---- review round 1: no saved set can stop the brain from starting -----------------------------------------------------------

from agentogami.capabilities.skills.proposal import text_tree_pin  # noqa: E402
from agentogami.hosts.brain_skill_roots import OTHER_ROOTS_KEEP, QUARANTINE_DIR, QUARANTINE_KEEP, REASONS, _tidy  # noqa: E402
from agentogami.hosts.brain_skill_store import brain_skill_revisions, brain_skill_sets  # noqa: E402


async def plant(host, files, *, name="refund-policy", pin=None, extra_pins=()):
    """A kept version and a set naming it, written straight to the tables (as a row changed behind the store, or one an older
    release kept before its checks existed)."""
    pin = pin or text_tree_pin(files)
    async with host.units(Scope(client_id=host.settings.client_id, tenant_id=CLIENT_WIDE_TENANT)) as uow:
        await uow.session.execute(insert(brain_skill_revisions).values(
            client_id=host.settings.client_id, tenant_id="*", pin=pin, name=name, description="Use when refunds.", files=files,
            cautions=[], created_by="u-x"))
        await uow.session.execute(insert(brain_skill_sets).values(
            client_id=host.settings.client_id, tenant_id="*", pins=[pin, *extra_pins], disabled=[], history=[], revision=1,
            updated_by="u-x"))
    return pin


def started(brain_api_db, brain_client, tmp_path, before, *, client=None):
    """Start the brain host once after `before(host)`; return what it loaded and its spec."""
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = client or load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "overlay-workspaces")
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with bootstrap(settings, secrets=_secrets()) as host:
            await before(host)
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            seen["loaded"], seen["spec"] = kernel._brain_skills, kernel.spec
    on_the_host(brain_client, scenario())
    return seen["loaded"], seen["spec"], client


def test_a_kept_skill_the_server_cannot_read_back_is_skipped_and_the_brain_starts(brain_api_db, brain_client, tmp_path):
    """Finding 1 (d): the reviewer's case. `references/com¹.md` passed the first version's checks; compose's tree reader refuses
    the name, so the start used to raise SpecRejected on every start. Now the skill is left out, named, and the brain starts."""
    files = {**SKILL, "references/com¹.md": "notes\n"}

    async def before(host):
        await plant(host, files)
    loaded, spec, client = started(brain_api_db, brain_client, tmp_path, before)
    assert loaded.skipped == (("refund-policy", REASONS["layout"]),) and loaded.pins == ()
    assert spec == client.spec and not any("refund-policy" in entry.path for entry in spec.skills)


def test_a_folder_the_server_cannot_write_skips_only_that_skill(brain_api_db, brain_client, tmp_path, monkeypatch):
    """Finding 1 (d), a read-only data folder: the skill already laid out still loads, the new one is skipped by name. The volume's
    refusal is simulated at the one write (`lay_out` raises EROFS for the new folder): this test runs as the folder's owner, and
    `lay_out` itself restores 0755 on the parent, so a chmod cannot make the folder read-only here."""
    import errno

    from agentogami.hosts import brain_skill_roots
    real = brain_skill_roots.lay_out

    def read_only(root, package, **kwargs):
        if package["name"] == "returns-desk":
            raise OSError(errno.EROFS, "Read-only file system")
        return real(root, package, **kwargs)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "overlay-workspaces")
    other = {"SKILL.md": SKILL["SKILL.md"].replace("refund-policy", "returns-desk").replace(MARKER, "RETURNS_MARKER")}
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            first = await seed(host, client)
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            folder = kernel._brain_skills.root / "skills"
            async with host.units(Scope(client_id=settings.client_id, tenant_id=CLIENT_WIDE_TENANT)) as uow:
                second = await store.save_revision(uow, checks(client), client_id=settings.client_id, name="returns-desk",
                                                   files=other, created_by="u-admin")
                await store.save_set(uow, checks(client), client_id=settings.client_id, pins=[first.pin, second.pin],
                                     disabled=(), revision=1, updated_by="u-admin")
        monkeypatch.setattr(brain_skill_roots, "lay_out", read_only)
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            seen["loaded"], seen["paths"] = kernel._brain_skills, [entry.path for entry in kernel.spec.skills]
        assert folder.is_dir()
        seen["first"] = first.pin
    on_the_host(brain_client, scenario())
    assert seen["loaded"].skipped == (("returns-desk", REASONS["layout"]),) and seen["loaded"].pins == (seen["first"],)
    assert any(path.startswith("skills/refund-policy-") for path in seen["paths"])
    assert not any(path.startswith("skills/returns-desk-") for path in seen["paths"])


def test_any_other_failure_of_the_overlay_leaves_the_clients_spec_and_says_so(brain_api_db, brain_client, tmp_path):
    """Finding 1 (b): the skill root's place is taken by a file, so nothing can be laid out: the brain starts on its own spec."""
    async def before(host):
        await seed(host, load_client(brain_client, "dev"))
        (tmp_path / "overlay-workspaces" / ".platform").mkdir(parents=True, exist_ok=True)
        (tmp_path / "overlay-workspaces" / ROOT_DIR).write_text("not a folder", encoding="utf-8")
    loaded, spec, client = started(brain_api_db, brain_client, tmp_path, before)
    assert spec == client.spec and loaded.skipped == (("*", REASONS["whole"]),)


def test_a_stored_row_that_no_longer_matches_or_is_gone_is_skipped_with_its_own_reason(brain_api_db, brain_client, tmp_path):
    """Finding 2 and finding 4's second half: a row whose files no longer hash to its pin, and a set naming a pin with no row."""
    gone = "sha256:" + "e" * 64

    async def before(host):
        await plant(host, {**SKILL, "SKILL.md": SKILL["SKILL.md"] + "Changed behind the store.\n"},
                    pin=text_tree_pin(SKILL), extra_pins=(gone,))
    loaded, spec, client = started(brain_api_db, brain_client, tmp_path, before)
    assert set(loaded.skipped) == {("refund-policy", REASONS["pin_mismatch"]), (gone[:23], REASONS["unknown"])}
    assert spec == client.spec


def test_a_built_in_renamed_to_an_added_skills_name_skips_the_added_skill(brain_api_db, brain_client, tmp_path):
    """Finding 2: a newer image gives a built-in playbook the added skill's name; the added one is left out, the brain starts."""
    import yaml

    from agentogami.kernel.compose.skill_pins import skill_tree_pin
    playbook = brain_client / "skills" / "improve-an-agent" / "SKILL.md"
    text = playbook.read_text("utf-8")
    playbook.write_text(text.replace("name: improve-an-agent", "name: refund-policy", 1), encoding="utf-8")
    spec_path = brain_client / "agent.yaml"
    raw = yaml.safe_load(spec_path.read_text("utf-8"))
    for entry in raw["skills"]:
        if entry["path"] == "skills/improve-an-agent":
            entry["hash"] = skill_tree_pin(brain_client / "skills" / "improve-an-agent")
    spec_path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")

    async def before(host):
        await plant(host, SKILL)
    loaded, spec, client = started(brain_api_db, brain_client, tmp_path, before)
    assert loaded.skipped == (("refund-policy", REASONS["name_taken"]),) and spec == client.spec


def test_a_broken_built_in_playbook_fails_the_start_with_the_report_it_had_before(brain_api_db, brain_client, tmp_path):
    """Finding 6: a playbook of the image changed after agent.yaml pinned it is compose's to refuse, with its usual report."""
    playbook = brain_client / "skills" / "connections" / "SKILL.md"
    playbook.write_text(playbook.read_text("utf-8") + "\nChanged after the pin.\n", encoding="utf-8")

    async def before(host):
        await plant(host, SKILL)
    with pytest.raises(SpecRejected) as refused:
        started(brain_api_db, brain_client, tmp_path, before)
    messages = {item["message"] for item in refused.value.args[0]["refusals"]}
    assert messages == {"skill content pin does not match the configured hash"}


def test_housekeeping_keeps_a_bounded_number_of_folders_moved_aside_and_of_other_images_roots(tmp_path):
    """Finding 7: `.quarantine` and the roots of older images do not grow without bound."""
    import os
    base = tmp_path / ROOT_DIR
    current = base / ("0" * 16)
    current.mkdir(parents=True)
    for index in range(QUARANTINE_KEEP + 5):
        aside = base / QUARANTINE_DIR / f"skill-{index}"
        aside.mkdir(parents=True)
        os.utime(aside, (1_000_000 + index, 1_000_000 + index))
    for index in range(OTHER_ROOTS_KEEP + 3):
        old = base / f"{index + 1:016x}"
        old.mkdir()
        os.utime(old, (1_000_000 + index, 1_000_000 + index))
    _tidy(base, current)
    left = sorted(item.name for item in (base / QUARANTINE_DIR).iterdir())
    assert len(left) == QUARANTINE_KEEP and "skill-0" not in left and f"skill-{QUARANTINE_KEEP + 4}" in left
    roots = sorted(item.name for item in base.iterdir() if item.name != QUARANTINE_DIR)
    assert current.name in roots and len(roots) == OTHER_ROOTS_KEEP + 1


# ---- confirmation review --------------------------------------------------------------------------------------------------

def test_a_data_folder_behind_a_link_refuses_activation_with_a_reason_and_the_brain_still_starts(brain_api_db, brain_client,
                                                                                                tmp_path):
    """Point 1: compose refuses any link in a skill's path. The first round's own check resolved links first, so on a server whose
    data folder sits behind one it called a skill verified that compose then refused, and the brain could not start. Now the start
    runs compose's own check (the skill set is skipped, named, and the brain starts on its own spec) and activation runs it too
    (refused, with the reason, nothing written)."""
    real = tmp_path / "data-real"
    real.mkdir()
    (tmp_path / "data-link").symlink_to(real, target_is_directory=True)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "data-link")
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with bootstrap(settings, secrets=_secrets()) as host:
            seen["pin"] = await plant(host, SKILL)
        async with opened(settings, client, products, CensusTransport("anthropic", []), deps) as (host, kernel):
            seen["loaded"], seen["spec"] = kernel._brain_skills, kernel.spec
            assert await kernel.composer.assemble(kernel.spec_ref) is not None
            linked = store.BrainSkillChecks(known_tools=frozenset(CLASSES), built_ins=kernel._brain_skills.descriptions(),
                                            layout=kernel._brain_skills.server_check)
            async with host.units(Scope(client_id=settings.client_id, tenant_id=CLIENT_WIDE_TENANT)) as uow:
                for attempt in ("set", "version"):
                    try:
                        if attempt == "set":
                            await store.save_set(uow, linked, client_id=settings.client_id, pins=[seen["pin"]], disabled=(),
                                                 revision=1, updated_by="u-admin")
                        else:
                            other = {"SKILL.md": SKILL["SKILL.md"].replace("refund-policy", "returns-desk")}
                            await store.save_revision(uow, linked, client_id=settings.client_id, name="returns-desk",
                                                      files=other, created_by="u-admin")
                    except store.SkillStoreRefused as refused:
                        seen[attempt] = {finding.rule for finding in refused.findings}
                current = await store.read_set(uow, client_id=settings.client_id)
                seen["revision"] = current.revision
    on_the_host(brain_client, scenario())
    assert seen["loaded"].skipped == (("*", REASONS["root"]),) and seen["spec"] == client.spec
    assert seen["set"] == {"server"} and seen["version"] == {"server"} and seen["revision"] == 1


def test_a_set_whose_list_no_longer_fits_is_skipped_at_start_and_the_brain_starts(brain_api_db, brain_client, tmp_path):
    """Point 2: the catalog check runs at start too. Six kept skills whose escaped descriptions together pass the 8,000-character
    budget (as after a newer image's playbooks grew the list): every added skill is left out, named, and the brain starts."""
    wide = "Use " + "&" * 246

    async def before(host):
        pins = []
        async with host.units(Scope(client_id=host.settings.client_id, tenant_id=CLIENT_WIDE_TENANT)) as uow:
            for index in range(6):
                files = {"SKILL.md": f"---\nname: wide-{index}\ndescription: {wide}\n---\n\nRead the page.\n"}
                pins.append(text_tree_pin(files))
                await uow.session.execute(insert(brain_skill_revisions).values(
                    client_id=host.settings.client_id, tenant_id="*", pin=pins[-1], name=f"wide-{index}", description=wide,
                    files=files, cautions=[], created_by="u-x"))
            await uow.session.execute(insert(brain_skill_sets).values(
                client_id=host.settings.client_id, tenant_id="*", pins=pins, disabled=[], history=[], revision=1,
                updated_by="u-x"))
    loaded, spec, client = started(brain_api_db, brain_client, tmp_path, before)
    assert [name for name, _ in loaded.skipped] == [f"wide-{index}" for index in range(6)]
    assert all(reason.startswith(REASONS["catalog"]) for _, reason in loaded.skipped)
    assert spec == client.spec and loaded.pins == ()
