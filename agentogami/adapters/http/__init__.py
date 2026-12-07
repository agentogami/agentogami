"""The HTTP connector kit (work item 04.06; spec 04 README "Connector kit"; design section 4.4 L330, section 12.7).

- `agentogami.adapters.http.connector`: `HttpConnector`, `DestinationContract`, `DeclaredResponse`, `HttpResult`.
- `agentogami.adapters.http.sanitize`: `sanitize_error`, the one error sanitizer (moved out of `agentogami/ext/mcp.py`).

This file imports nothing on purpose. `agentogami.ext.mcp` is the optional, stdlib-only Group 3 and imports the
sanitizer, so importing the package must not load `httpx` or `pydantic`: the kit's names are imported from
their modules, not from here.
"""
