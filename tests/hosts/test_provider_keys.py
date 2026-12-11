"""The appliance's sealed provider keys (`hosts/provider_keys.py`; Docker feature step 4, F8): a planted key is never in
the record in the clear, a changed or moved value does not open, each key is bound to the one address it is sent to, the
store comes before the environment, and a damaged store or a lost sealing key refuses the start in one line."""

from __future__ import annotations

import asyncio
import base64
import json
import logging

import pytest

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.contracts import SecretErrorKind, SecretRef, SecretUnavailable
from agentogami.hosts.provider_keys import ChainedSecrets, ProviderKeys, host_secrets
from agentogami.hosts.settings import SettingsError

PLANTED = "sk-ant-planted-key-0123456789abcdef"
ANTHROPIC = "https://api.anthropic.com"


def resolve(resolver, name):
    return asyncio.run(resolver.resolve(SecretRef(secret=name))).reveal()


def test_a_set_key_resolves_and_is_never_in_the_record_in_the_clear(tmp_path, caplog) -> None:
    path = tmp_path / "provider-keys.json"
    store = ProviderKeys.open(path)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(store.set("anthropic_key", f"  {PLANTED}\n", ANTHROPIC))
    assert resolve(store, "anthropic_key") == PLANTED
    text = path.read_text()
    assert PLANTED not in text and PLANTED[:-4] not in text and PLANTED not in caplog.text
    assert store.names() == [{"name": "anthropic_key", "hint": PLANTED[-4:], "address": ANTHROPIC,
                              "set_at": store.names()[0]["set_at"]}]
    assert store.address("anthropic_key") == ANTHROPIC and store.address("openai_key") is None
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.with_name(path.name + ".key").stat().st_mode & 0o777 == 0o600
    reopened = ProviderKeys.open(path)  # a restart reads it back
    assert resolve(reopened, "anthropic_key") == PLANTED


def test_a_changed_byte_or_a_moved_value_does_not_open(tmp_path, caplog) -> None:
    path = tmp_path / "provider-keys.json"
    store = ProviderKeys.open(path)
    asyncio.run(store.set("anthropic_key", PLANTED, ANTHROPIC))
    asyncio.run(store.set("openai_key", "sk-openai-other-0123456789", ANTHROPIC))
    raw = json.loads(path.read_text())
    sealed = bytearray(base64.b64decode(raw["keys"]["anthropic_key"]["sealed"]))
    sealed[0] ^= 1
    raw["keys"]["anthropic_key"]["sealed"] = base64.b64encode(bytes(sealed)).decode()
    raw["keys"]["openai_key"] = json.loads(path.read_text())["keys"]["anthropic_key"]  # a value moved under another name
    path.write_text(json.dumps(raw))
    tampered = ProviderKeys.open(path)
    for name in ("anthropic_key", "openai_key"):
        with pytest.raises(SecretUnavailable) as refused:
            resolve(tampered, name)
        assert refused.value.kind is SecretErrorKind.INTERNAL and PLANTED not in str(refused.value)
    assert PLANTED not in caplog.text


def test_the_store_comes_before_the_environment_and_nothing_else_resolves(tmp_path) -> None:
    store = ProviderKeys.open(tmp_path / "provider-keys.json")
    asyncio.run(store.set("anthropic_key", PLANTED, ANTHROPIC))
    environ = {"AGENTOGAMI_SECRET_ANTHROPIC_KEY": "sk-from-the-environment-000", "AGENTOGAMI_SECRET_OPENAI_KEY": "sk-env-openai-000"}
    chained = ChainedSecrets(store, EnvSecretResolver(environ))
    assert resolve(chained, "anthropic_key") == PLANTED  # the owner's key wins
    assert resolve(chained, "openai_key") == "sk-env-openai-000"  # the rest falls through
    with pytest.raises(SecretUnavailable):
        resolve(chained, "a_person_credential")  # a person's credential card (04.86) is another store entirely


def test_the_host_resolver_is_the_environment_unless_the_appliance_asks(tmp_path) -> None:
    assert isinstance(host_secrets({}), EnvSecretResolver)
    chained = host_secrets({"AGENTOGAMI_PROVIDER_KEYS": str(tmp_path / "provider-keys.json")})
    assert isinstance(chained, ChainedSecrets) and isinstance(chained._then, EnvSecretResolver)
    with pytest.raises(SettingsError, match="AGENTOGAMI_PROVIDER_KEYS must name a file in an existing folder"):
        host_secrets({"AGENTOGAMI_PROVIDER_KEYS": str(tmp_path / "missing" / "keys.json")})


@pytest.mark.parametrize("damage", ["{nope", '{"version": 1, "keys": {"a_key": {"nonce": "AA=="}}}', '{"version": 3}',
                                    '{"version": 1, "keys": {"bad name!": {}}}'])
def test_a_damaged_store_refuses_the_start_in_one_line_with_the_reset(tmp_path, damage) -> None:
    path = tmp_path / "provider-keys.json"
    path.write_text(damage)
    with pytest.raises(SettingsError) as refused:
        ProviderKeys.open(path)
    assert "enter the provider keys again" in str(refused.value) and "\n" not in str(refused.value)
    assert path.read_text() == damage


def test_a_wrong_sealing_key_file_refuses(tmp_path) -> None:
    path = tmp_path / "provider-keys.json"
    path.with_name(path.name + ".key").write_bytes(b"short")
    with pytest.raises(SettingsError):
        ProviderKeys.open(path)


def test_a_blank_key_is_refused_and_a_removed_key_no_longer_resolves(tmp_path) -> None:
    store = ProviderKeys.open(tmp_path / "provider-keys.json")
    with pytest.raises(ValueError):
        asyncio.run(store.set("anthropic_key", "   ", ANTHROPIC))
    asyncio.run(store.set("anthropic_key", PLANTED, ANTHROPIC))
    assert asyncio.run(store.delete("anthropic_key")) is True
    with pytest.raises(SecretUnavailable):
        resolve(store, "anthropic_key")
    assert asyncio.run(store.delete("anthropic_key")) is False


def test_a_key_moved_to_another_address_on_disk_does_not_open(tmp_path) -> None:
    """The address is sealed with the value (associated data): editing the record to send a key elsewhere breaks it."""
    path = tmp_path / "provider-keys.json"
    store = ProviderKeys.open(path)
    asyncio.run(store.set("compatible_key", PLANTED, "https://llm.example/v1"))
    raw = json.loads(path.read_text())
    raw["keys"]["compatible_key"]["address"] = "https://attacker.example/v1"
    path.write_text(json.dumps(raw))
    with pytest.raises(SecretUnavailable):
        resolve(ProviderKeys.open(path), "compatible_key")


def test_a_lost_sealing_key_refuses_the_start_instead_of_making_a_new_one(tmp_path) -> None:
    """A new sealing key would open none of the stored keys, and every one would fail at its first use: the start is
    refused with the reset instead. With nothing stored, a new sealing key is made."""
    path = tmp_path / "provider-keys.json"
    store = ProviderKeys.open(path)
    asyncio.run(store.set("anthropic_key", PLANTED, ANTHROPIC))
    path.with_name(path.name + ".key").unlink()
    with pytest.raises(SettingsError, match="enter the provider keys again"):
        ProviderKeys.open(path)
    assert not path.with_name(path.name + ".key").exists()
    empty = tmp_path / "empty.json"
    empty.write_text('{"version": 1, "keys": {}}')
    assert ProviderKeys.open(empty).names() == [] and empty.with_name("empty.json.key").exists()


# --- the Operator area's rotation: replace keeps the previous key, restore swaps them (Models and keys) --------------------

NEW = "sk-ant-planted-new-key-9876543210ZYXW"


def test_replace_keeps_the_previous_key_and_restore_swaps_them(tmp_path, caplog) -> None:
    path = tmp_path / "provider-keys.json"
    store = ProviderKeys.open(path)
    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(store.replace("anthropic_key", PLANTED, ANTHROPIC)) == PLANTED[-4:]
        assert store.previous("anthropic_key") is None, "the first key replaces nothing"
        assert asyncio.run(store.replace("anthropic_key", NEW, ANTHROPIC)) == NEW[-4:]
    assert resolve(store, "anthropic_key") == NEW
    assert store.entry("anthropic_key")["hint"] == NEW[-4:] and store.entry("anthropic_key")["address"] == ANTHROPIC
    assert store.previous("anthropic_key")["hint"] == PLANTED[-4:]
    text = path.read_text()
    for value in (PLANTED, NEW):
        assert value not in text and value[:-4] not in text and value not in caplog.text
    # the previous key is no reference of its own: nothing resolves it by name, and the listing does not show it
    with pytest.raises(SecretUnavailable):
        resolve(store, "anthropic_key#previous")
    assert not store.has("anthropic_key#previous")
    assert [row["name"] for row in store.names()] == ["anthropic_key"]
    assert asyncio.run(store.restore_previous("anthropic_key")) == PLANTED[-4:]
    assert resolve(store, "anthropic_key") == PLANTED and store.previous("anthropic_key")["hint"] == NEW[-4:]
    reopened = ProviderKeys.open(path)   # a restart reads both back; the file stays version 1
    assert resolve(reopened, "anthropic_key") == PLANTED and reopened.previous("anthropic_key")["hint"] == NEW[-4:]
    assert json.loads(text)["version"] == 1


def test_restore_without_a_previous_key_changes_nothing(tmp_path) -> None:
    store = ProviderKeys.open(tmp_path / "provider-keys.json")
    assert asyncio.run(store.restore_previous("anthropic_key")) is None
    asyncio.run(store.replace("anthropic_key", PLANTED, ANTHROPIC))
    assert asyncio.run(store.restore_previous("anthropic_key")) is None
    assert resolve(store, "anthropic_key") == PLANTED


def test_a_name_with_a_hash_is_refused_and_never_resolves(tmp_path) -> None:
    store = ProviderKeys.open(tmp_path / "provider-keys.json")
    for write in (store.set, store.replace):
        with pytest.raises(ValueError):
            asyncio.run(write("anthropic_key#previous", PLANTED, ANTHROPIC))
    assert store.names() == []
    chained = ChainedSecrets(store, EnvSecretResolver({}))
    with pytest.raises(SecretUnavailable):
        resolve(chained, "anthropic_key#previous")


def test_a_removed_key_keeps_its_previous_for_a_restore(tmp_path) -> None:
    store = ProviderKeys.open(tmp_path / "provider-keys.json")
    asyncio.run(store.replace("anthropic_key", PLANTED, ANTHROPIC))
    asyncio.run(store.replace("anthropic_key", NEW, ANTHROPIC))
    assert asyncio.run(store.delete("anthropic_key")) is True
    assert not store.has("anthropic_key") and store.previous("anthropic_key")["hint"] == PLANTED[-4:]
    assert asyncio.run(store.restore_previous("anthropic_key")) == PLANTED[-4:]
    assert resolve(store, "anthropic_key") == PLANTED and store.previous("anthropic_key") is None
