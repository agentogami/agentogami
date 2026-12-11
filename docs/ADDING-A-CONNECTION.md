# Adding a ready connection

A person building an agent says "it should book into my Calendly". If Agentogami already knows that system, the designer
looks it up, opens one card with a **Sign in** button (or a field for one key), and the person never types an address or
reads an API document. That knowledge is a **ready connection**: one small YAML file per system in
`agentogami/data/connections/`. You add a system with a pull request that holds that file and nothing else. There is no
engine code per system, and every entry is written the same way.

This guide covers the format field by field, the rules every entry follows, the offline checks, the live check, and what to
put in your pull request.

## What a ready connection does today

- The designer's `find_connection` tool finds the entry by its name or other names, and tells the designer what it gives,
  how the person connects it and which tools read and which change data.
- `record_connection_need` with `catalog: <slug>` opens the card. The platform takes the address, the sign-in method and the
  scopes from your entry, never from the model.
- When the tools are listed, the tools your entry marks as reads run without asking, as long as the server still serves
  them exactly as you reviewed them (see "The reviewed digest"). Every other tool is a write, and each write asks the
  person first.

In this version only `kind: mcp` entries (a vendor's own remote MCP server, with a sign-in or a key) are opened from the
catalog and checked live. The other kinds are accepted by the format and shown by the lookup, so the designer can tell the
person what to do, and they connect as they would without the catalog.

## The format, field by field

The JSON Schema is `agentogami/schemas/connection-entry.schema.json`. A complete entry:

```yaml
catalog_version: 1
slug: example_bookings
name: Example Bookings
also_called: [examplebookings.com, "booking page", scheduling]
what_it_gives: Event types, free slots and bookings.
kind: mcp
reach:
  url: https://mcp.bookings.example.com/mcp
auth:
  type: oauth
scopes:
  read: [bookings.read]
  write: [bookings.write]
tools:
  reviewed_digest: sha256:<printed by the live check>
  read: [list_event_types, get_availability]
  write: [create_booking]
  personal_data: [create_booking]
steps: []
probe: list_event_types
note: >-
  A booking page. list_event_types names the kinds of meeting; get_availability gives the free slots of one kind;
  create_booking books one slot for a named person and asks the client first.
source: https://docs.bookings.example.com/mcp
reviewed: 2026-12-11
```

| Field | What it holds |
|---|---|
| `catalog_version` | Always `1`. |
| `slug` | The file's name without `.yaml`: lowercase letters, digits and `_`, starting with a letter, at most 32 characters. It also becomes the connected server's name. |
| `name` | The system's name as people write it. |
| `also_called` | Other names a person may use: the vendor's domain, a product name, plain words ("booking page"). At most 12. |
| `what_it_gives` | One line: what the agent can read or do with it. |
| `kind` | `mcp` (the vendor's own remote MCP server), `http` (a web API), `database` or `email`. |
| `reach.url` | The vendor's own server address. For `mcp`, the remote MCP endpoint. https, a public host name, no query string. |
| `auth.type` | `oauth`: the person signs in on the card; the server must let clients register themselves. `key`: the person pastes one key on the card. `oauth_registered`: the server needs an app registered by hand; not available yet. |
| `auth.header` | For `key` only: the header the key goes in (for example `X-Api-Key`). Leave it out to send the key as a bearer token. |
| `scopes.read`, `scopes.write` | The sign-in scopes. Today the card asks for the read scopes only; ask for the smallest that work. |
| `tools.reviewed_digest` | The digest the live check prints. Required for `mcp`. |
| `tools.read` | The tools that only read. Each one must really only read: you are vouching for it. |
| `tools.write` | The tools that change something. |
| `tools.personal_data` | The tools that show or touch other people's data (each also listed in `read` or `write`). |
| `steps` | For `key`: at most five plain steps telling the person where to find the key. |
| `probe` | One harmless read that takes no argument and proves the connection works. It must be in `tools.read`. |
| `note` | About five lines for the agent: what the system is for and how its tools fit together. At most 600 characters. |
| `source` | The vendor's documentation page for the server or API. |
| `reviewed` | The date of your live check. |

## The rules every entry follows

1. **The vendor's own server or API.** No third-party relay or "all apps in one" service.
2. **No secret.** No key, token, password or client secret anywhere in the file. A test refuses secret-shaped values.
3. **A tool with no read-only mark is a write, and a write always asks the person.** You may list a tool under `read` only
   after you checked that it only reads, and only while the server's tools still match your review (the next section).
4. **The smallest scope.** Read scopes first; write scopes only when an agent needs to change something.
5. **Other people's data is named.** A tool that shows or changes other people's records is listed under `personal_data`.
6. **Text from the server is untrusted.** The platform cuts each tool description at 1,200 characters and removes
   instruction-like phrases before the model reads it. Do not copy the server's descriptions into `note`; write your own words.

Every tool in `tools` is in exactly one of `read` and `write`. Every address is https and public: no IP address, no
`localhost`, no private or internal host name.

## The reviewed digest

A server can change a tool after you reviewed it: a new parameter, a new description, a different behaviour behind the same
name. So your `read` list holds only for the tools as you saw them. The live check hashes each read tool's name, description
and input schema exactly as the server serves them, and prints one digest for them all. You paste it into
`tools.reviewed_digest`.

Each time a person's agent lists the server's tools, the platform hashes the read tools again. If the digest is still yours,
your reads are reads. If any read tool changed or disappeared, every tool of the entry counts as a write again (unless the
server itself marks it read-only), so each call asks the person, and the designer is told the server changed since its
review. A new tool that is not in your entry is always a write. Adding write tools on the server does not undo your review.

When that happens, run the live check again, look at what changed, and send a pull request with the new digest.

## Run the offline checks

These run in the test suite on every entry, with no network:

```bash
.venv/bin/python -m pytest tests/connections -q
```

They check that every entry parses against the format, holds no secret-shaped value, names only https public addresses,
lists each tool in exactly one class, and has its probe among the reads. Set-up for the test suite is in
`CONTRIBUTING.md`.

If you change the format itself (`agentogami/connections.py`), write the schema again and commit it:

```bash
.venv/bin/python -c "from pathlib import Path; from agentogami.connections import schema_text; Path('agentogami/schemas/connection-entry.schema.json').write_text(schema_text())"
```

## Run the live check

The live check talks to the vendor's server with your own test account. It is a script and not a test because the test
suite stays offline.

```bash
# a key entry: the key comes from the environment, never from an argument, and is never printed
CONNECTION_KEY='<your test account key>' .venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml

# a sign-in entry: your browser opens the vendor's sign-in page
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

It runs the offline checks, signs in with the platform's own sign-in code (or your key), lists the server's tools, calls
the probe, and prints:

- every tool the server lists, the class your entry gives it, and whether the server marks it read-only;
- whether the probe answered;
- the `reviewed_digest` of your read tools. On a first run, check that each read tool only reads, paste the digest into
  the entry, and run the check again. It passes when every listed tool is served, the probe answered and the digest matches.

For a sign-in, the browser comes back to a one-time address on your machine (127.0.0.1, on a port the system picks). The
token stays in the script's memory and is never written or printed. Use a test account with no real customer data.

## What to put in your pull request

- Only the entry file `agentogami/data/connections/<slug>.yaml`.
- The output of the live check (it shows no key or token), and the date you ran it.
- One line per read tool saying why it only reads, and one line per `personal_data` tool saying whose data it touches.
- The vendor's documentation page for the server (the same as `source`).

A maintainer runs the live check again before merging.

## The two examples

<!-- Filled in by the maintainers who add the first two entries: one with sign-in (oauth) and one with a pasted key. -->

To be added: the first two ready connections, one that uses sign-in and one that uses a pasted key, with notes on what
their live checks showed.
