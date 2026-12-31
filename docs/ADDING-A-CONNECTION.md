# Adding a ready connection

Who this is for: contributors who add a system the Brain can connect to · 13 minutes to read, longer to test

A person building an agent says "it should book into my Calendly". If Agentogami already knows that system, the Brain
looks it up, opens one card with a **Sign in** button (or a field for one key), and the person never types an address or
reads an API document. That knowledge is a **ready connection**: one small YAML file per system in
`agentogami/data/connections/`. You add a system with a pull request that holds that file and nothing else. There is no
engine code per system, and every entry is written the same way.

This guide covers the format field by field, the rules every entry follows, the offline checks, the live check, and what to
put in your pull request.

## What a ready connection does today

- The Brain's `find_connection` tool finds the entry by its name or other names, and tells the Brain what it gives,
  how the person connects it and which tools read and which change data.
- `record_connection_need` with `catalog: <slug>` opens the card. The platform takes the address, the sign-in method and the
  scopes from your entry, never from the model.
- When the tools are listed, the tools your entry marks as reads run without asking, as long as the server still serves
  them exactly as you reviewed them (see "The reviewed digest"). Every other tool is a write, and each write asks the
  person first.

Two kinds are opened from the catalog and checked live: `kind: mcp` (a vendor's own remote MCP server, with a sign-in or a
key) and `kind: http` with `tools.requests` (a vendor's web API, with a key or with a client ID and secret; see "A web API"). An entry of another
kind, or an `http` entry without `requests`, is accepted by the format and shown by the lookup, so the Brain can tell the person what to do,
and it connects as it would without the catalog.

## The format, field by field

The JSON Schema is `agentogami/schemas/connection-entry.schema.json`. A complete entry:

```yaml
# A made-up entry for the connector kit's tests. "Example Bookings" does not exist, and its addresses are under example.com
# (reserved for examples). It is not part of the shipped catalog (agentogami/data/connections/).
# Its reviewed_digest is what the stand-in server in test_reviewed_digest.py serves; docs/ADDING-A-CONNECTION.md walks
# through it.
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
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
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
| `reach.url` | The vendor's own server address. For `mcp`, the remote MCP endpoint. https, a public host name, no query string. For `http`, one part may be the person's own; see "An address of its own per account". |
| `reach.asks` | Only with such an address: what to ask the person for, in plain words, with an example. |
| `auth.type` | `oauth`: the person signs in on the card; the server must let clients register themselves. `key`: the person pastes one key on the card. `client_credentials` (for `http`): the person pastes a client ID and a client secret, each on its own card; see "A client ID and secret". `oauth_registered`: the server needs an app registered by hand; not available yet. |
| `auth.header` | For `key` only: the header the key goes in (for example `X-Api-Key`). Leave it out to send the key as a bearer token. |
| `auth.token_url`, `auth.token_header` | For `client_credentials` only: the vendor's token address, and the header its API reads the token from when that is not a bearer token. |
| `scopes.read`, `scopes.write` | The sign-in scopes. Today the card asks for the read scopes only; ask for the smallest that work. |
| `tools.reviewed_digest` | The digest the live check prints. Required for `mcp`. |
| `tools.read` | The tools that only read. Each one must really only read: you are vouching for it. |
| `tools.write` | The tools that change something. |
| `tools.personal_data` | The tools that show or touch other people's data (each also listed in `read` or `write`). |
| `tools.requests` | For `http`: what each tool sends, one request for every tool in `read` and `write`. See "A web API". |
| `steps` | For `key` and `client_credentials`: at most five plain steps telling the person where to find the key. |
| `probe` | One harmless read that needs no argument and proves the connection works. It must be in `tools.read`. |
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

## A web API

Many vendors have a web API and no MCP server. Such an entry names each request it makes, in the same fields a connector has that
the Brain makes from an API's document in conversation, and the same code runs it. A complete entry
(`tests/connections/example_orders.yaml`, made up as well):

```yaml
# A made-up entry for the connector kit's tests. "Example Orders" does not exist, and its addresses are under example.com
# (reserved for examples). It is not part of the shipped catalog (agentogami/data/connections/).
# docs/ADDING-A-CONNECTION.md walks through it as the example of a plain web API.
catalog_version: 1
slug: example_orders
name: Example Orders
also_called: [exampleorders.com, "order system"]
what_it_gives: Products, orders and their delivery status.
kind: http
reach:
  url: https://api.orders.example.com/v2
auth:
  type: key
tools:
  read: [list_products, get_order]
  write: [add_order_note]
  personal_data: [get_order, add_order_note]
  requests:
    list_products:
      method: GET
      path: /products
      query: {limit: "{limit}", active: true}
      params:
        - {name: limit, type: integer}
      description: The products on sale with their price. limit is how many, at most 100.
    get_order:
      method: GET
      path: /orders/{order_number}
      params:
        - {name: order_number, type: string, required: true}
      description: One order by its number, with its status and delivery address.
    add_order_note:
      method: POST
      path: /orders/{order_number}/notes
      params:
        - {name: order_number, type: string, required: true}
        - {name: text, type: string, required: true}
      body: {note: {text: "{text}"}}
      description: Adds a note for the shop's team to one order.
steps:
  - Sign in to Example Orders as the owner.
  - Open Settings, then API keys, and press Create key.
  - Give it the permissions to read products and orders, and copy the key.
probe: list_products
note: >-
  An order system. list_products gives what is on sale; get_order gives one order by the number the customer has;
  add_order_note writes to the shop's team and asks the client first.
source: https://docs.orders.example.com/api
reviewed: 2026-12-30
```

Each request under `tools.requests` has the tool's name (lowercase letters, digits and `_`) and:

| Field | What it holds |
|---|---|
| `method` | `GET` for a tool in `read`; `POST`, `PUT`, `PATCH` or `DELETE` for a tool in `write`. A GraphQL query is a `POST` in `read`; see "A GraphQL API". |
| `path` | The path after `reach.url`, starting with `/`, with `{name}` where an input goes. |
| `query` | The query string: a fixed value, or exactly `{name}`. An input that is not given is left out. |
| `headers` | Fixed headers the API asks for, such as a version. Never the key. |
| `params` | The inputs: `name`, `type` (`string`, `integer`, `number` or `boolean`) and `required` (left out: `false`). One that stands in the path is always required. |
| `body` | For a write: the JSON object it sends. A value that is exactly `{name}` is that input. |
| `graphql`, `variables` | For a GraphQL API, instead of `body`; see "A GraphQL API". |
| `description` | What the agent reads about the tool, in your own words: what it gives or changes and what each input means. At most 300 characters. |

What the platform does with it:

- **What is sent decides.** A `GET` runs without asking, and every other request is a write that asks the person. The file has to say
  the same: a `POST` listed under `read`, or a `GET` listed under `write`, fails the checks. The one `POST` that is a read is a GraphQL
  query (below), because its text proves it. An API that searches with any other `POST` cannot offer that search as a read; list it
  under `write` or leave it out.
- **The key stays out of the file.** The platform adds it to each call, as a bearer token or in the header `auth.header` names. A
  request that sends `Authorization` or a cookie of its own fails the checks.
- **The card opens with the reads.** A write joins the agent only when the Brain names it, because the agent needs it.
- **Other people's data stays with the team.** On an agent for website visitors the Brain may make a read public, but never one
  listed under `personal_data`. It can let a visitor see one such record by the identifier that person has, such as an order
  number.

There is no `reviewed_digest`: the requests are in the file you reviewed, so a server cannot change them. Ask only for the fields
the agent needs when the API lets you choose them in the query.

### A GraphQL API

A GraphQL API answers every request at one address, by `POST`, so the method does not say whether a request changes something. Its
text does. Write that text in `graphql`, and give the inputs in `variables` (from `tests/connections/example_graph.yaml`):

```yaml
    find_orders:
      method: POST
      path: /graphql.json
      graphql: |
        query Orders($query: String!, $first: Int!) {
          orders(first: $first, query: $query) { nodes { name status } }
        }
      variables: {query: "{text}", first: 5}
      params:
        - {name: text, type: string, required: true}
      description: At most five orders that match a text, such as an order number, with their status.
```

The platform reads the text with a GraphQL parser, each time it loads the entry or the connector made of it:

- **One query is a read.** A `mutation` is a write and asks the person first. So does a query with a directive (`@...`), or with the
  word `mutation` or `subscription` as a name anywhere in it (capitals too), because the platform cannot vouch for it.
- **Exactly one operation**, with its fragments if it has any. Two operations, a subscription, a comment, a character outside plain
  ASCII or a text the parser cannot read are refused. Write a comment beside the text, in the YAML.
- **An input goes into `variables` and nowhere else.** `{text}` stands there as a whole value; a `{name}` inside `graphql` is
  GraphQL's own and is never filled in. Name only variables the text declares, and give each one it requires.
- **Nothing else says what runs.** Such a request has a fixed path, no `query`, no `body`, and no `Content-Type` header of its own.

Ask in the text only for the fields the agent needs, and for a small number of records. An API that answers `200` with `errors` and no
data has not answered: the platform treats it as a failed call.

### An address of its own per account

Some vendors give each account a host of its own, such as `blue-lamp.shops.example.com`. Write the part that differs as a name in
braces, and say in `reach.asks` what to ask for:

```yaml
reach:
  url: https://{shop}.shops.example.com/api/2026-10
  asks: The first part of the shop's own address, for example blue-lamp from blue-lamp.shops.example.com.
```

The Brain asks the person and gives the answer as `address` when it opens the card. The part stands once, as the whole first label of
the vendor's own host, and the value is one label: lowercase letters, digits and hyphens. A dot, a slash, an `@` or a port is
refused, so a value can only name another account at the same vendor, never another server. Before you send the entry, check that
the vendor alone hands out names under the rest of the host. An address that differs in any other place cannot be written yet.

### A client ID and secret

Some APIs take no permanent key. An app has a client ID and a client secret, and exchanges them for a token that ends after some
hours (OAuth 2.0's client credentials grant):

```yaml
auth:
  type: client_credentials
  token_url: https://{shop}.shops.example.com/oauth/token
  token_header: X-Shop-Access-Token
```

The person pastes the two values on two cards. The platform sends them only to `token_url`, keeps the token in memory, gets a new one
before it ends, and sends it as a bearer token, or as the bare value of `token_header` when the API reads it from a header of its
own. `token_url` uses the same `{name}` as `reach.url`, or none. The scopes in `scopes.read` are asked for there; leave them out when the
vendor sets them on the app. A whole entry with both is `tests/connections/example_shops.yaml`.

## The reviewed digest

This section is for `mcp` entries.

A server can change a tool after you reviewed it: a new parameter, a new description, a different behaviour behind the same
name. So your `read` list holds only for the tools as you saw them. The live check hashes each read tool's name, description
and input schema exactly as the server serves them, and prints one digest for them all. You paste it into
`tools.reviewed_digest`.

Each time a person's agent lists the server's tools, the platform hashes the read tools again. If the digest is still yours,
your reads are reads. If any read tool changed or disappeared, every tool of the entry counts as a write again (unless the
server itself marks it read-only), so each call asks the person, and the Brain is told the server changed since its
review. A new tool that is not in your entry is always a write. Adding write tools on the server does not undo your review.
A tool that the server itself calls destructive, or not a read, is never a read, also when your entry lists it as one.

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

# a client ID and secret, and an address with {name} in it
CONNECTION_CLIENT_ID='<...>' CONNECTION_CLIENT_SECRET='<...>' .venv/bin/python scripts/check_connection_entry.py \
  agentogami/data/connections/<slug>.yaml --address '<your test account's part>'

# a sign-in entry: your browser opens the vendor's sign-in page
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

It runs the offline checks, signs in with the platform's own sign-in code (or your key), lists the server's tools, calls
the probe, and prints:

- every tool the server lists, the class your entry gives it, and whether the server marks it read-only;
- whether the probe answered;
- for an `mcp` entry, the `reviewed_digest` of your read tools. On a first run, check that each read tool only reads, paste the digest into
  the entry, and run the check again. It passes when every listed tool is served, the probe answered and the digest matches.

An `http` entry has no list to ask a server for. The check calls the probe with your key, prints what each of the entry's tools
sends, and passes when the probe answers. It calls no other tool, so try the other reads yourself before you send the entry. For
the entry in "A web API" it prints:

```text
The entry has 3 tool(s) at https://api.orders.example.com/v2:
  list_products                    read               GET    /products
  get_order                        read               GET    /orders/{order_number}
  add_order_note                   write, asks first  POST   /orders/{order_number}/notes
OK: the probe list_products answered.
PASSED: paste this output into your pull request.
```

For a sign-in, the browser comes back to a one-time address on your machine (127.0.0.1, on a port the system picks). The
token stays in the script's memory and is never written or printed. Use a test account with no real customer data.

## What to put in your pull request

- Only the entry file `agentogami/data/connections/<slug>.yaml`.
- The output of the live check (it shows no key or token), and the date you ran it.
- One line per read tool saying why it only reads, and one line per `personal_data` tool saying whose data it touches.
- The vendor's documentation page for the server (the same as `source`).

A maintainer runs the live check again before merging.

The worked example below ends with this text filled in.

## A worked example

This walks through one entry from start to finish. "Example Bookings" is made up: it does not exist, its addresses are
under `example.com` (reserved for examples), and its file lives with the tests, at
`tests/connections/example_bookings.yaml`, never in `agentogami/data/connections/`. The test suite serves its three tools
from a small stand-in server on your own machine, so the output below is what the checks really print for it. Your own
entry goes in `agentogami/data/connections/<slug>.yaml` and is checked against the vendor's real server.

### What can be added today

Today an entry can describe a remote MCP server that a person signs in to (`auth.type: oauth`) or that takes a key the
person pastes (`auth.type: key`), or a plain web API that takes a key or a client ID and secret. The Brain can
find those entries and open their connection card, and the live check runs against them. Other kinds of connection (a server
that needs a client registered with the vendor first, a search by `POST` that is not GraphQL, and more) are tracked in the project's public issues. An entry of another
kind is accepted by the format and shown by the Brain's lookup, but its card is not opened from the catalog and the live check
does not run on it. This example is a remote MCP server; for a web API, write the entry as in "A web API" and leave out the
digest in step 4.

### 1. Write the entry

Read the vendor's documentation page for its MCP server: its address, how a person signs in, and the scopes it asks for.
Then write the file. Leave `reviewed_digest` for now (the live check gives it to you in step 4); the full file, as it is
after step 4, is:

```yaml
# A made-up entry for the connector kit's tests. "Example Bookings" does not exist, and its addresses are under example.com
# (reserved for examples). It is not part of the shipped catalog (agentogami/data/connections/).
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
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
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

### 2. Decide read or write for each tool

Read each tool's description and parameters as the server serves them (the live check lists them). A tool is a read only
if calling it can change nothing anywhere: it does not create, change, send, book, pay or delete, and it does not start
something that does. If you are not sure, it is a write; a write only asks the person before each call, so the mistake
costs a click, while a wrong read costs a change nobody approved.

For Example Bookings:

- `list_event_types` is a read: it returns the kinds of meeting that can be booked and takes no parameters.
- `get_availability` is a read: it returns the free slots of one kind of meeting; its one parameter only chooses which.
- `create_booking` is a write: it books a slot, which changes the calendar and tells the person booked. It takes a name
  and an email address, so it is also in `personal_data`.

The probe is a read that needs no parameters, so the check can call it with nothing: here `list_event_types`.

### 3. Run the offline checks

```bash
.venv/bin/python -m pytest tests/connections -q
```

They pass when every entry, yours included, follows the format and the rules:

```text
............................................                            [100%]
44 passed in 4.71s
```

(The count grows as entries and checks are added.) A failure names the entry and the problem, for example
`reach.url is not an https address`.

### 4. Run the live check and paste the digest

```bash
.venv/bin/python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml
```

On the first run there is no digest that matches yet, so the check prints the one to paste and does not pass:

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
The read tools as served now hash to the digest below. If you reviewed them (each one only reads), paste it into the entry as tools.reviewed_digest and run the check again:
  reviewed_digest: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
NOT PASSED: see above.
```

Check that the list matches your entry and that each tool marked `read` really only reads (step 2). Then copy the value
on the `reviewed_digest:` line, `sha256:` and all, into `tools.reviewed_digest`, and run the check again:

```text
The server lists 3 tool(s):
  create_booking                           write                        no read-only mark
  get_availability                         read                         no read-only mark
  list_event_types                         read                         no read-only mark
OK: the probe list_event_types answered.
OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
PASSED: paste this output into your pull request.
```

The digest is the same on every machine for the same tools, so a maintainer who runs the check gets the same line. If the
vendor later changes a read tool, the digest stops matching and those tools ask the person again until someone reviews
them and sends the new digest.

### 5. Open the pull request

The pull request holds only the entry file. Its text, filled in for Example Bookings:

```markdown
Adds the ready connection `example_bookings` (Example Bookings).

Vendor documentation: https://docs.bookings.example.com/mcp

Live check, run on 2026-12-11 with a test account:

    The server lists 3 tool(s):
      create_booking                           write                        no read-only mark
      get_availability                         read                         no read-only mark
      list_event_types                         read                         no read-only mark
    OK: the probe list_event_types answered.
    OK: reviewed_digest matches: sha256:18633a38f209bb483e058778dab0529e2c58bb0b5c59a9d93319b46919efb19c
    PASSED: paste this output into your pull request.

Read tools, and why each only reads:
- list_event_types: returns the kinds of meeting; no parameters, changes nothing.
- get_availability: returns free slots of one kind of meeting; its parameter only picks the kind.

Personal data:
- create_booking: takes the booked person's name and email address.
```

## Next

- Ready to send it? Read [CONTRIBUTING.md](../CONTRIBUTING.md) for the pull request steps.
- See how an agent uses its tools: [Governed tools and MCP](MCP-AND-TOOLS.md).
