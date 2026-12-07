"""T05.12: generated current-host wire artifacts must match their source."""
from pathlib import Path
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile

import jsonschema
import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def wire_gen():
    spec = importlib.util.spec_from_file_location("gen_wire_types", ROOT / "scripts/gen_wire_types.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generated_types_match_exported_schema():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/gen_wire_types.py"), "--check"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_session_mode_response_is_generated_from_the_host_route(wire_gen):
    """05.30: the selector consumes the actual host response contract."""
    schema = wire_gen.exported_schema()
    assert "SessionMode" in schema["models"], "mode reads need a generated response contract"
    model = schema["$defs"]["SessionMode"]
    assert set(model["required"]) == {"session_id", "selected_mode", "updated_at"}
    assert model["properties"]["selected_mode"]["enum"] == ["chat", "work"]
    assert model["additionalProperties"] is False


@pytest.mark.parametrize("schema", [
    {"allOf": [{"type": "string"}]},
    {"type": "object", "patternProperties": {".*": {"type": "number"}}},
    {"type": "string", "not": {"const": "forbidden"}},
    {"anyOf": [{"type": "string"}, {"type": "null"}], "type": "object"},
])
def test_wire_renderer_refuses_unsupported_composition(wire_gen, schema):
    with pytest.raises(ValueError, match="unsupported"):
        wire_gen.Renderer({}).type_of(schema)


def test_wire_renderer_preserves_aliases_discriminators_required_null_and_readonly(wire_gen):
    # Independent expected TS syntax exercises constructs current models use.
    renderer = wire_gen.Renderer({})
    assert renderer.type_of({"type": "object", "properties": {
        "wire-name": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "choices": {"type": "array", "items": {"enum": ["approve", "deny"]}},
        "payload": {},
    }, "required": ["wire-name", "payload"], "additionalProperties": False}) == (
        '{\n  readonly "wire-name": string | null\n'
        '  readonly choices?: ReadonlyArray<"approve" | "deny">\n  readonly payload: unknown\n}'
    )
    assert renderer.type_of({"oneOf": [{"const": "text"}, {"const": "tool_args"}],
                             "discriminator": {"propertyName": "kind"}}) == '"text" | "tool_args"'


def test_wire_serialized_goldens_validate_real_host_payloads(wire_gen):
    schema = json.loads(wire_gen.SCHEMA_OUT.read_text(encoding="utf-8"))
    goldens = json.loads(wire_gen.GOLDEN_OUT.read_text(encoding="utf-8"))
    assert goldens == wire_gen.serialized_examples()
    for name in ("StartBody", "RunResult", "AdminWorkspaceDetail", "AttachmentCatalog"):
        jsonschema.Draft202012Validator({**schema, **schema["models"][name]}).validate(goldens[name])
    assert goldens["AdminWorkspaceDetail"]["schema"] == 1
    assert "schema_version" not in goldens["AdminWorkspaceDetail"]
    assert set(schema["liveFrames"]) == {"delta", "delta.gap", "tool.started", "tool.completed"}
    for frame in goldens["liveFrames"]:
        assert "\nid:" not in "\n" + frame
        event, data, _, _ = frame.split("\n")
        event = event.removeprefix("event: ")
        payload = json.loads(data.removeprefix("data: "))
        jsonschema.Draft202012Validator({**schema, **schema["liveFrames"][event]}).validate(payload)
        if event == "delta":
            if payload["kind"] == "text":
                assert set(payload) == {"kind", "index", "text"}
            else:
                assert payload["tool_call_id"] == "call-1"
                assert payload["tool_name"] == "lookup"
        elif event == "tool.completed":
            assert payload["duration"] == 1.235
    assert not {"SecretBody", "RotateBody", "Authenticator", "TokenEntry", "HostSettings"} & schema["$defs"].keys()


@pytest.mark.parametrize('source_file, field, count', [
    ('api.py', '    request_key: _Key', 2),
    ('attachments.py', '    tokens: int', 1),
])
def test_wire_model_change_without_regeneration_fails_check_in_temp(wire_gen, source_file, field, count):
    base = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "Temp" / "b0512"
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base) as folder:
        copy = Path(folder)
        shutil.copytree(ROOT / "agentogami", copy / "agentogami", ignore=shutil.ignore_patterns("__pycache__"))
        # 05.49: the host imports the brain package, which the script finds beside the checkout (clients/brain/src)
        shutil.copytree(ROOT / "clients/brain/src", copy / "clients/brain/src", ignore=shutil.ignore_patterns("__pycache__"))
        for original in (ROOT / "scripts/gen_wire_types.py", *wire_gen.render_all()):
            target = copy / original.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
        source = copy / "agentogami/hosts" / source_file
        content = source.read_bytes().decode("utf-8")
        assert content.count(field) == count
        content = content.replace(field, '    drift_probe: str = "changed"\n' + field, 1)
        with source.open("w", encoding="utf-8", newline="") as output:
            output.write(content)
        env = {**os.environ, "PYTHONPATH": str(copy), "PYTHONDONTWRITEBYTECODE": "1"}
        identity = subprocess.run([sys.executable, "-c", "import agentogami; print(agentogami.__file__)"],
                                  cwd=copy, env=env, capture_output=True, text=True, check=True)
        assert Path(identity.stdout.strip()).is_relative_to(copy)
        artifacts = {copy / path.relative_to(ROOT): path.read_bytes() for path in wire_gen.render_all()}
        result = subprocess.run([sys.executable, "scripts/gen_wire_types.py", "--check"],
                                cwd=copy, env=env, capture_output=True, text=True)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "stale: ui" in result.stderr and "generated.ts" in result.stderr
        assert "schema.json" in result.stderr
        assert all(path.read_bytes() == before for path, before in artifacts.items())
