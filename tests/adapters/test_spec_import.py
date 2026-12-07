"""T04.09: supplied specs produce bounded, inert drafts containing refs only."""
from __future__ import annotations

import importlib
import importlib.util
import json
import re

import pytest


def importer():
    assert importlib.util.find_spec("agentogami.adapters.http.spec_import") is not None, "inert spec import is not implemented"
    return importlib.import_module("agentogami.adapters.http.spec_import")


@pytest.mark.parametrize("source", ["curl", "openapi"])
def test_spec_import_drafts_refs_never_values(source):
    api = importer()
    secrets = ["plantedBearer42", "plantedPass43", "plantedKey44", "plantedCookie45", "plantedNested46"]
    if source == "curl":
        command = ('curl https://plantedUser:plantedPass43@api.test/v1/orders/123?api_key=plantedKey44 '
                   '-H "Authorization: Bearer plantedBearer42" -b "sid=plantedCookie45" '
                   '--json \'{"profile":{"password":"plantedNested46","active":true},"count":0,"clear":null}\' '
                   '--ignored=plantedBearer42 --proxy plantedKey44 --output plantedNested46')
        draft = api.from_curl(command)
    else:
        doc = {"openapi": "3.1.0", "servers": [{"url": "https://api.test/v1"}],
               "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"},
                     "oauth-plantedBearer42": {"type": "oauth2"}}},
               "paths": {"/orders/{id}": {"post": {"operationId": "createOrder", "parameters": [
                   {"name": "id", "in": "path", "schema": {"type": "string"}},
                   {"name": "api_key", "in": "query", "schema": {"type": "string", "default": secrets[2]}},
                   {"name": "Cookie", "in": "header", "example": secrets[3]},
                   {"name": "Authorization", "in": "header", "example": secrets[0]}],
                   "requestBody": {"content": {"application/json": {"schema": {"type": "object", "properties": {
                       "profile": {"type": "object", "default": {"password": secrets[1]}, "properties": {
                           "password": {"type": "string", "examples": [secrets[4]]}, "active": {"type": "boolean"}}},
                       "count": {"type": "integer", "default": 0}, "clear": {"type": ["string", "null"], "default": None}
                   }}}}}}}}}
        draft = api.from_openapi(api.parse_document(json.dumps(doc)))
    shown = json.dumps(draft)
    assert all(secret not in shown for secret in secrets + ["plantedUser"])
    assert "prefill" not in draft and draft["secret_refs"]
    assert all(set(ref) == {"secret"} and re.fullmatch("[a-z][a-z0-9_]{0,63}", ref["secret"]) for ref in draft["secret_refs"])
    spec = draft["spec"]
    assert spec["base_url"] == "https://api.test" + ("/v1" if source == "openapi" else "")
    tool = spec["tools"][0]
    assert tool["permission"] == "write" and tool["requires_approval"] is True
    assert isinstance(tool["query"]["api_key"], dict) and "secret" in tool["query"]["api_key"]
    assert "secret" in tool["body"]["profile"]["password"]
    clear = next(param for param in tool["params"] if param["name"] == "clear")
    assert clear["nullable"] is True and clear["default"] is None
    count = next(param for param in tool["params"] if param["name"] == "count")
    assert count["type"] == "integer" and count["default"] == 0
    active = next(param for param in tool["params"] if param["name"] == "profile_active")
    if source == "openapi":
        assert "default" not in active
    else:
        assert active["default"] is True


def test_spec_import_operation_draft_and_name_caps_are_enforced():
    api = importer()
    doc = {"openapi": "3.0.3", "paths": {f"/r{i}": {"get": {"operationId": "9Bad name" * 20}} for i in range(350)}}
    draft = api.from_openapi(doc, max_tools=999)
    assert len(draft["operations"]) == 300 and len(draft["spec"]["tools"]) == 40
    names = [op["name"] for op in draft["operations"]]
    assert len(set(names)) == 300 and all(re.fullmatch("[a-z][a-z0-9_]{0,63}", name) for name in names)
    assert sum(op["selected"] for op in draft["operations"]) == 40
    assert draft["spec"]["base_url"] == "" and any("base URL" in w for w in draft["warnings"])
    assert len(api.from_openapi(doc, max_tools=2)["spec"]["tools"]) == 2
    with pytest.raises(api.SpecImportError):
        api.from_openapi({"swagger": "2.0", "paths": {}})


def test_spec_import_local_refs_safe_yaml_depth_and_errors_are_bounded():
    api = importer()
    doc = api.parse_document('openapi: 3.1.0\npaths:\n  /x:\n    post:\n      requestBody:\n        $ref: "#/components/requestBodies/body"\ncomponents:\n  requestBodies:\n    body:\n      content:\n        application/json:\n          schema:\n            type: object\n            properties:\n              ok: {type: string}\n              remote: {$ref: "https://secret.test/plantedExternal"}\n              cycle: {$ref: "#/components/schemas/loop"}\n  schemas:\n    loop: {$ref: "#/components/schemas/loop"}\n')
    draft = api.from_openapi(doc)
    assert draft["spec"]["tools"][0]["body"]["ok"] == "{ok}"
    assert "plantedExternal" not in json.dumps(draft) and any("reference" in w for w in draft["warnings"])
    for text in ["!!python/object/apply:os.system ['echo plantedParser']", "{broken: plantedParser", "[1]", "x" * 2_000_001,
                 "[" * 1500 + "]" * 1500, "x: &cycle [*cycle]"]:
        with pytest.raises(api.SpecImportError) as error:
            api.parse_document(text)
        assert "plantedParser" not in str(error.value) and len(str(error.value)) < 200


@pytest.mark.parametrize("command", [
    "curl https://api.test -X TRACE", "curl https://api.test; echo plantedShell",
    "curl https://api.test && echo plantedShell", "curl $(cat plantedShell)",
    "curl https://api.test --next https://other.test", "curl https://api.test --config @plantedFile",
])
def test_spec_import_curl_never_interprets_shell_or_unsafe_options(command):
    api = importer()
    with pytest.raises(api.SpecImportError) as error:
        api.from_curl(command)
    assert "planted" not in str(error.value)


def test_spec_import_curl_file_body_ignored_flags_and_oauth_stay_inert(tmp_path):
    api = importer()
    draft = api.from_curl('curl -Lk --retry 9 --cert @plantedFile https://api.test/x -d @plantedFile --unknown=plantedValue -H "X-Trace: okay"')
    assert "planted" not in json.dumps(draft) and "body" not in draft["spec"]["tools"][0]
    assert draft["spec"]["headers"]["X-Trace"] == "okay" and draft["warnings"]
    oauth = api.from_openapi({"openapi": "3.0.0", "components": {"securitySchemes": {"plantedOAuth": {"type": "oauth2"}}}, "paths": {"/x": {"get": {}}}})
    assert not oauth["secret_refs"] and any("OAuth" in w for w in oauth["warnings"])
    assert "plantedOAuth" not in json.dumps(oauth)


def test_spec_import_secrets_in_array_defaults_and_short_values_preserve_draft_shape():
    api = importer()
    draft = api.from_curl('curl https://api.test/x -H "X-Api-Key: q" --json \'{"items":[{"password":"plantedArray"}],"note":"plantedArray"}\'')
    assert "plantedArray" not in json.dumps(draft)
    assert "required" in draft["spec"]["tools"][0]["params"][0]
    assert all(re.fullmatch("[a-z][a-z0-9_]{0,63}", ref["secret"]) for ref in draft["secret_refs"])
    assert any(ref["secret"].endswith("password") for ref in draft["secret_refs"])


def test_spec_import_openapi_security_selection_and_parameter_fidelity():
    api = importer()
    doc = {"openapi": "3.0.3", "info": {"title": "Parcel API"},
           "servers": [{"url": "/v2"}], "components": {"securitySchemes": {
               "unused": {"type": "apiKey", "in": "header", "name": "X-Unused"},
               "used": {"type": "apiKey", "in": "query", "name": "api_key"}}},
           "paths": {"/parcels/{parcelId}": {"get": {"security": [{"used": []}], "parameters": [
               {"name": "parcelId", "in": "path", "schema": {"type": "string"}},
               {"name": "count", "in": "query", "schema": {"type": "integer", "default": 0}},
               {"name": "clear", "in": "query", "schema": {"type": ["string", "null"]}}]}}}}
    draft = api.from_openapi(doc, source_url="https://api.test/docs/openapi.json")
    assert draft["name"] == "Parcel API" and draft["spec"]["base_url"] == "https://api.test/v2"
    assert "X-Unused" not in draft["spec"]["headers"]
    tool = draft["spec"]["tools"][0]
    assert tool["path"] == "/parcels/{parcel_id}" and tool["query"]["count"] == "{count}"
    assert "default" not in next(p for p in tool["params"] if p["name"] == "clear")
    assert "secret" in tool["query"]["api_key"]


@pytest.mark.parametrize("command", ['curl https://api.test -X ";plantedMethod"', 'curl https://api.test -H "bad\\nheader: plantedValue"', 'curl https://api.test -H "Authorization: Bearer x" --json \'[1, {"password":"plantedArray"}]\''])
def test_spec_import_malformed_values_never_echo_or_broaden(command):
    api = importer()
    try:
        draft = api.from_curl(command)
    except api.SpecImportError as error:
        assert "planted" not in str(error)
    else:
        assert "planted" not in json.dumps(draft)


def test_spec_import_schema_depth_cutoff_omits_instead_of_inventing_null():
    api = importer()
    doc = {"openapi": "3.1.0", "components": {"schemas": {"Node": {"type": "object", "properties": {
        "child": {"$ref": "#/components/schemas/Node"}}}}}, "paths": {"/x": {"post": {
            "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Node"}}}}}}}}
    draft = api.from_openapi(doc)
    assert any("deep" in warning for warning in draft["warnings"])
    assert "null" not in json.dumps(draft["spec"]["tools"][0]["body"])


@pytest.mark.parametrize("where,declared,wire", [
    ("header", "X-Access", "X-Access"),
    ("header", "X-Access", "x-aCcEsS"),
    ("query", "passcode", "passcode"),
])
def test_spec_import_declared_auth_slots_override_name_hints_and_parameter_defaults(where, declared, wire):
    values = ["plantedDeclaredDefault", "plantedDeclaredExample", "plantedDeclaredNested", "plantedDeclaredEnum"]
    other = "query" if where == "header" else "header"
    doc = {"openapi": "3.0.3", "servers": [{"url": "https://api.test"}],
        "info": {"description": " ".join(values)}, "security": [{"account": []}],
        "components": {"securitySchemes": {"account": {"type": "apiKey", "in": where, "name": declared}}},
        "paths": {"/x": {"get": {"parameters": [
            {"in": where, "name": wire, "example": values[1], "examples": {"case": {"value": values[2]}},
             "schema": {"type": "string", "default": values[0], "enum": [values[3]]}},
            {"in": other, "name": wire, "schema": {"type": "string", "default": "ordinary-location-control"}},
        ]}}}}
    draft = importer().from_openapi(doc)
    shown = json.dumps(draft)
    assert all(value not in shown for value in values), "declared authentication examples/defaults escaped into the draft"
    tool = draft["spec"]["tools"][0]
    [ref] = draft["secret_refs"]
    assert tool["headers" if where == "header" else "query"][wire] == ref
    if where == "header":
        assert draft["spec"]["headers"][declared] == ref
    [ordinary] = tool["params"]
    assert ordinary["default"] == "ordinary-location-control", "auth slot matching must retain its location boundary"
    assert tool["headers" if other == "header" else "query"][wire] == "{" + ordinary["name"] + "}"
