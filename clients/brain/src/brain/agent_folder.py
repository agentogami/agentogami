"""The agent as a folder of plain files, and its translation into today's typed operations.

The brain writes `work/agent/` on its workbench with the ordinary file tools and calls `load_agent`; the host reads the folder and
this module turns it into the SAME operations `propose_agent_ops` sends (`designer_ops.Operation`), which the destination applies
through the one batch path (`BrainDesignerDestination._land`: the client's-words checks, `apply_ops`, `compose.validate`, the
deployment ceiling, the write). Nothing here decides what an agent may be: it reads the files, says what is malformed in them,
and diffs the folder against the draft so that loading is total (a part removed from the folder is removed from the draft, by the
operation that removes it today) and idempotent (an unchanged folder gives no operation). Pure: no I/O, no host import.

The folder (`FORMAT` is what the prompt shows):

  agent.yaml        name, audience, model, capabilities, knowledge, assumed, self_test_rigour, quotes, why
  instructions.md   the agent's instructions, whole
  tools/<n>.py      a pure tool: one function <n> with a docstring (its purpose); tools/<n>_test.py its tests
  access.yaml       what the agent may read in the client's database: a connection and named queries or free-SQL tables
  plugins/<n>.yaml  a new connector (the client's web API, from its OpenAPI document or one curl command) or MCP server;
                    agent.yaml's `plugins:` names the library's staged connectors, listed MCP servers and tested tools

`tests/` and `exam.yaml` belong to try_agent and run_exam and are not read here.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

FOLDER = 'work/agent'
AGENT_FILE, INSTRUCTIONS_FILE, ACCESS_FILE = 'agent.yaml', 'instructions.md', 'access.yaml'
TOOL_FILE = re.compile(r'^tools/(?P<name>[a-z][a-z0-9_]{0,63})\.py$')
# A plugin file (`plugins/<name>.yaml`, the name a connector's own pattern, connector_drafts.ConnectorArgs.name) and the
# documents beside it it names (an OpenAPI file)
PLUGIN_NAME = re.compile(r'^[a-z][a-z0-9_]{0,63}$')
PLUGIN_FILE = re.compile(r'^plugins/(?P<name>[a-z][a-z0-9_]{0,63})\.yaml$')
PLUGIN_SOURCES = ('openapi', 'curl', 'mcp')
PLUGIN_KEYS = (*PLUGIN_SOURCES, 'source_url', 'operations', 'probe', 'auth', 'public', 'lookup', 'keep', 'runs', 'tools')
TEST_SUFFIX = '_test'

# What the prompt carries: a model that has never seen the format writes it from this.
EXAMPLE = """\
name: Harbourside weekly report  # what the client calls the agent
audience: internal  # customer (the default) or internal (staff only)
# model: provider:model  # leave out for the platform's default
capabilities: [memory]  # memory, web, handoff; leave out what it does not need
knowledge:
  pinned: [Reporting rules.md]  # short documents it always carries, by their names
  searched: [Product catalogue.pdf]  # documents and pages it searches
assumed:  # conditions you added that the client did not state
  - A week starts on Monday.
quotes:  # the client's own words, copied exactly, where a rule needs them
  audience: "Only our two managers will read the report."
"""

FORMAT = """\
work/agent/agent.yaml (example below), instructions.md (the agent's instructions), tools/<name>.py with tools/<name>_test.py
(a pure tool: one function <name> with a one-line docstring, standard library only; an argument `x: File` gets the text of the
file the agent names, or of the person's message (`message`) for pasted data, never retyped; `-> Reply` marks finished text the
agent places instead of retyping; a test reads a client file with input_file('<name>'); at least two tests, one with bad input),
access.yaml (only for database reads: `connection: <ref>`, then under `queries:` one named entry per read, holding `sql` and
`parameters`, or `tables` for free SQL). An empty file counts as no file.
Optional in agent.yaml: self_test_rigour: thorough (with quotes.self_test_rigour), knowledge.search_reason, why (one line, the
failure a change fixes, once the agent is built), quotes.knowledge (the client asking to drop a document), quotes.instructions
(the client approving the removal of a line an earlier fix added). Then call load_agent."""

# The plugin file's form, shown in every finding about it (find_plugins' cards carry the same lines)
PLUGIN_SHAPE = """\
work/agent/plugins/<name>.yaml, for the client's web API:
openapi: <name>.openapi.json        # its OpenAPI 3 document, a file beside this one; or curl: <one curl command>
operations: [list_orders]          # the operations that become tools; leave out for every read
probe: list_orders                 # a read that takes no argument, which tests the key
auth: {kind: header, header: X-Api-Key}   # only when the document does not say how the key is sent
public: [get_stock]                # reads website visitors may call: information anyone may have, never one person's records
lookup: {get_order: {param: number, field: order.number}}   # one person's record by the number they give; field: the answer's own
keep: {get_stock: [name, in_stock]}   # the only fields of the answer the agent gets; nested ones with dots
runs: {cancel_order: {at_once: true, said: "<their exact words>"}}   # an operation that changes data: at_once as the client answered; left out, it asks them each time
or, for an MCP server:
mcp: https://mcp.example.com/mcp
auth: {kind: none}                 # only for a server without a login; left out, the client enters its key on a card
tools: [search_tickets]            # the ones the agent needs; leave out for all
runs: {close_ticket: {at_once: false, said: "<their exact words>"}}   # as above
A plugin the library already holds (find_plugins) is named in agent.yaml instead: plugins: [<name>]."""

# Said in the load_agent reply when agent.yaml says internal with no quotes.audience (formerly a refusal)
AUDIENCE_NOTE = ('audience: internal was not applied, because quotes.audience holds no sentence of the client\'s saying so; the '
                 'agent serves customers, and the build card shows that and lets the client choose staff only.')

KEYS = ('name', 'audience', 'model', 'capabilities', 'knowledge', 'plugins', 'assumed', 'self_test_rigour', 'quotes', 'why')
QUOTE_KEYS = ('audience', 'self_test_rigour', 'knowledge', 'instructions')
KNOWLEDGE_KEYS = ('pinned', 'searched', 'search_reason')
QUERY_KEYS = ('sql', 'tables', 'parameters', 'tenant_column', 'row_cap', 'timeout_ms', 'visitor_parameter', 'public', 'lookup', 'connection')
# What the trial's folder does not express; these parts stay as the older tools left them, and a folder naming one is told so
NOT_IN_FOLDER = {'subagents': 'sub-agents', 'sub_agents': 'sub-agents', 'skills': 'skills', 'limits': 'limits and budgets',
                 'guardrails': 'limits and budgets'}
# The keys a connector or MCP server was looked for under; both are plugins now
PLUGIN_ALIASES = ('mcp', 'mcp_servers', 'connectors', 'connections')
OLDER_TOOLS = ('is not part of the agent folder in this trial: it stays as it is in the draft, and changing it goes through the '
               'older design tools (propose_agent_ops), which this conversation does not offer; tell the client if they need it')
# The modules a folder owns (designed tools and database reads); every other module of the draft (a connector, an MCP server,
# a reviewed module of the deployment) is left as it is
TOOL_PREFIX, QUERY_PREFIX = 'agentogami_tool_', 'agentogami_kept_'
CONNECTOR_PREFIX = 'agentogami_conn_'   # A connector the folder names under plugins (hosts/http_recipes)


# The batch path's refusals and notes name its typed operations and the older design tools, which p14 does not offer;
# in a load_agent reply they are said in the folder's words (`in_folder_words`). Phrases first, then single names.
FOLDER_PHRASES = (
    ('record_setting assumed', 'assumed: in agent.yaml'),
    ('send add_knowledge again with pinned [] and the reason in why',
     'write knowledge: pinned: [] in agent.yaml, with the reason as knowledge: search_reason:'),
    ('name them in pinned and give the reason in why', 'list them under knowledge: pinned: and give the reason as knowledge: '
     'search_reason:'),
    ('propose_agent_ops set_tool', 'load_agent'),
    ('propose_agent_ops add_capability', 'capabilities: in agent.yaml,'),
)
FOLDER_NAMES = {
    'add_knowledge': 'knowledge: in agent.yaml', 'set_purpose': 'instructions.md', 'edit_purpose': 'instructions.md',
    'add_capability': 'capabilities: in agent.yaml', 'remove_capability': 'capabilities: in agent.yaml',
    'set_tool': 'a tool file or access.yaml', 'record_setting': 'agent.yaml', 'set_audience': 'audience: in agent.yaml',
    'set_model': 'model: in agent.yaml', 'propose_named_query': 'a query in access.yaml',
    'propose_domain_tool': 'a tool file under tools/', 'propose_agent_ops': 'the agent folder and load_agent',
    'propose_connector': 'a plugin file under work/agent/plugins/', 'try_draft': 'try_agent',
    'try_named_query': 'try_agent', 'try_connector_read': 'try_agent', 'update_project': 'your notes under work/notes/',
    'propose_spec': 'the agent folder', 'check_spec': 'load_agent', 'eval_run': 'run_exam',
    'approved_by': 'quotes.instructions in agent.yaml',
}
_FOLDER_NAME = re.compile(r'\b(' + '|'.join(sorted(map(re.escape, FOLDER_NAMES), key=len, reverse=True)) + r')\b')


def in_folder_words(text):
    """`text` with each typed operation and older design tool it names said in the agent folder's words."""
    if not isinstance(text, str):
        return text
    for phrase, words in FOLDER_PHRASES:
        text = text.replace(phrase, words)
    return _FOLDER_NAME.sub(lambda match: FOLDER_NAMES[match.group(1)], text)


def is_folder_file(relative: str) -> bool:
    """Whether a path under the folder is one `load_agent` reads (tests/ and exam.yaml are try_agent's and run_exam's)."""
    return relative in (AGENT_FILE, INSTRUCTIONS_FILE, ACCESS_FILE) or (
        relative.startswith('tools/') and relative.endswith('.py') and relative.count('/') == 1) or (
        relative.startswith('plugins/') and relative.count('/') == 1)   # A plugin file and the document it names


def finding(file, problem, fix, line=None) -> dict:
    """One problem of the folder in the words `load_agent` returns: the file (under work/agent/), the line when known, the problem
    and the fix."""
    # A fix may carry a whole example of the file (ACCESS_SHAPE), so it is cut at the problem's own 1,000 characters
    found = {'file': f'{FOLDER}/{file}' if file else FOLDER, 'problem': str(problem)[:1000], 'fix': str(fix)[:1000]}
    if line is not None:
        found['line'] = line
    return found


@dataclass
class Folder:
    name: str | None = None
    audience: str = 'customer'
    model: str | None = None
    capabilities: dict = field(default_factory=dict)
    knowledge: dict | None = None          # {'pinned': [...] or None (left out), 'searched': [...], 'search_reason': str | None}
    assumed: tuple = ()
    rigour: str | None = None
    quotes: dict = field(default_factory=dict)
    why: str | None = None
    instructions: str = ''
    tools: dict = field(default_factory=dict)      # name -> {'code', 'tests', 'purpose'}
    access: dict | None = None                     # {'connection': ref, 'queries': {name: NamedQueryArgs-shaped dict}}
    plugins: dict = field(default_factory=dict)    # Name -> {'tools': [...] or None} named in agent.yaml or by a file
    plugin_files: dict = field(default_factory=dict)   # Name -> its propose_connector arguments (ConnectorArgs' JSON)
    lines: dict = field(default_factory=dict)      # agent.yaml top-level key -> its line
    notes: list = field(default_factory=list)      # Facts about the folder for the load_agent reply, never a refusal


def _yaml(text, file):
    """(the parsed mapping, {top-level key: line}) or (None, [finding])."""
    import yaml
    try:
        node = yaml.compose(text)
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        mark = getattr(error, 'problem_mark', None)
        return None, [finding(file, f'{file} is not valid YAML: {getattr(error, "problem", None) or "it cannot be read"}',
                              'Fix the YAML (indentation, a colon after each key, quotes around text with a colon or #).',
                              None if mark is None else mark.line + 1)]
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return None, [finding(file, f'{file} must be a mapping of keys to values', f'Write it like the example: one key per line.')]
    lines = {}
    if node is not None and hasattr(node, 'value') and isinstance(node.value, list):
        for key_node, _ in node.value:
            if hasattr(key_node, 'value'):
                lines[str(key_node.value)] = key_node.start_mark.line + 1
    return data, lines


def _names(value, file, where, found, line):
    """A list of names (a single name is one), or None with a finding."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        found.append(finding(file, f'{where} must be a list of names', f'Write {where}: [first name, second name].', line))
        return None
    return [item.strip() for item in value]


def _text(value, file, where, found, line, *, one_line=False):
    if value is None:
        return None
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        found.append(finding(file, f'{where} must be text', f'Write {where}: followed by the text.', line))
        return None
    text = str(value).strip()
    if one_line and '\n' in text:
        found.append(finding(file, f'{where} must be one line', f'Write {where} on one line.', line))
        return None
    return text or None


def purpose_of(code: str, name: str) -> str | None:
    """The first paragraph of the docstring of the function `name` in `code` (the tool's purpose on the build card), or None."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return None
    function = next((node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name),
                    None)
    doc = None if function is None else ast.get_docstring(function)
    return None if not doc else ' '.join(doc.strip().split('\n\n')[0].split())


def parse(files: dict[str, str]) -> tuple[Folder, list[dict]]:
    """The folder's files ({path under work/agent/: text}) as a `Folder`, and every problem of their form, all at once. a
    file that is empty (or only white space) is read as no file, so the designer takes a part out with ws_write alone."""
    files = {path: text for path, text in files.items() if isinstance(text, str) and text.strip()}
    folder, found = Folder(), []
    raw = files.get(AGENT_FILE)
    if raw is None:
        found.append(finding(AGENT_FILE, 'the folder has no agent.yaml', 'Write work/agent/agent.yaml like the example.'))
        data, lines = {}, {}
    else:
        data, lines = _yaml(raw, AGENT_FILE)
        if data is None:
            found.extend(lines)
            data, lines = {}, {}
    folder.lines = lines
    for key in data:
        if key in PLUGIN_ALIASES:
            found.append(finding(AGENT_FILE, f'{key}: a connector or an MCP server is a plugin of the agent', 'Name the ones the '
                                 'library holds under plugins: in agent.yaml, or describe a new one in its own file:\n'
                                 + PLUGIN_SHAPE, lines.get(key)))
        elif key in NOT_IN_FOLDER:
            found.append(finding(AGENT_FILE, f'{key}: {NOT_IN_FOLDER[key]} {OLDER_TOOLS}', f'Remove {key} from agent.yaml.',
                                 lines.get(key)))
        elif key not in KEYS:
            found.append(finding(AGENT_FILE, f'{key!s} is not a key of agent.yaml', f'Use only: {", ".join(KEYS)}.', lines.get(key)))
    line = lines.get
    folder.name = _text(data.get('name'), AGENT_FILE, 'name', found, line('name'), one_line=True)
    audience = data.get('audience', 'customer')
    if audience not in ('customer', 'internal'):
        found.append(finding(AGENT_FILE, 'audience is either customer or internal', 'Write audience: customer, or audience: '
                             'internal when only the client\'s staff will use it.', line('audience')))
    else:
        folder.audience = audience
    folder.model = _text(data.get('model'), AGENT_FILE, 'model', found, line('model'), one_line=True)
    caps = data.get('capabilities') or {}
    if isinstance(caps, (list, str)):
        names = _names(caps, AGENT_FILE, 'capabilities', found, line('capabilities'))
        caps = {} if names is None else {name: {} for name in names}
    if not isinstance(caps, dict) or not all(isinstance(config or {}, dict) for config in caps.values()):
        found.append(finding(AGENT_FILE, 'capabilities is a list of names, or a mapping of a name to its settings',
                             'Write capabilities: [memory, web], or capabilities: {email: {account: <ref>}}.', line('capabilities')))
        caps = {}
    for name in caps:
        if name in ('retrieval', 'knowledge'):
            found.append(finding(AGENT_FILE, f'{name} is not set as a capability: the agent reads documents through knowledge',
                                 'Remove it from capabilities and list the documents under knowledge: pinned or searched.',
                                 line('capabilities')))
    folder.capabilities = {str(name): dict(config or {}) for name, config in caps.items() if name not in ('retrieval', 'knowledge')}
    folder.knowledge = _knowledge(data.get('knowledge'), found, line('knowledge'))
    assumed = data.get('assumed')
    if isinstance(assumed, str):
        assumed = [part for part in assumed.splitlines()]
    if assumed is not None and not (isinstance(assumed, list) and all(isinstance(item, str) for item in assumed)):
        found.append(finding(AGENT_FILE, 'assumed is a list of lines', 'Write each condition on its own line starting with "- ".',
                             line('assumed')))
        assumed = None
    folder.assumed = tuple(text for text in (item.strip().lstrip('-*•').strip() for item in assumed or ()) if text)
    rigour = data.get('self_test_rigour')
    if rigour is not None and rigour not in ('thorough', 'standard'):
        found.append(finding(AGENT_FILE, 'self_test_rigour is thorough or standard', 'Leave it out (standard), or write '
                             'self_test_rigour: thorough when the client asked for very thorough testing.', line('self_test_rigour')))
    else:
        folder.rigour = rigour
    quotes = data.get('quotes') or {}
    if not isinstance(quotes, dict):
        found.append(finding(AGENT_FILE, 'quotes is a mapping of a setting to the client\'s words',
                             'Write quotes: then, indented, audience: "<their exact words>".', line('quotes')))
        quotes = {}
    for key, value in quotes.items():
        if key not in QUOTE_KEYS:
            found.append(finding(AGENT_FILE, f'quotes.{key} backs nothing', f'Quote only for: {", ".join(QUOTE_KEYS)}.', line('quotes')))
        elif (text := _text(value, AGENT_FILE, f'quotes.{key}', found, line('quotes'))) is not None:
            folder.quotes[key] = text[:500]
    folder.why = _text(data.get('why'), AGENT_FILE, 'why', found, line('why'))   # Any length; the history keeps one line
    if folder.audience == 'internal' and 'audience' not in folder.quotes:
        # No refusal. Staff only stands on the client's own words, so without them the agent stays for
        # customers, and the build card, where the client can choose staff only, shows it
        folder.audience = 'customer'
        folder.notes.append(AUDIENCE_NOTE)
    if folder.rigour is not None and 'self_test_rigour' not in folder.quotes:
        found.append(finding(AGENT_FILE, 'self_test_rigour is the client\'s choice and needs their own words',
                             'Add quotes: self_test_rigour: "<their words asking for it>", or leave self_test_rigour out.',
                             line('self_test_rigour')))
    instructions = files.get(INSTRUCTIONS_FILE)
    if instructions is None or not instructions.strip():
        found.append(finding(INSTRUCTIONS_FILE, 'the folder has no instructions', 'Write the agent\'s instructions in '
                             'work/agent/instructions.md.'))
    else:
        folder.instructions = instructions.strip()
    folder.tools = _tools(files, found)
    if ACCESS_FILE in files:
        folder.access = _access(files[ACCESS_FILE], found)
    folder.plugins = _plugin_names(data.get('plugins'), found, line('plugins'))
    for path in sorted(files):
        match = PLUGIN_FILE.match(path)
        if match is not None:
            raw = _plugin_file(match['name'], files[path], files, found)
            if raw is not None:
                folder.plugin_files[match['name']] = raw
                folder.plugins.setdefault(match['name'], {'tools': raw.pop('tools', None)})
        elif path.startswith('plugins/') and not any(path == f'plugins/{_document(text)}' for text in (
                files[other] for other in files if PLUGIN_FILE.match(other))):
            found.append(finding(path, 'a plugin is described in plugins/<name>.yaml (lower case letters, digits and _), and '
                                 'any other file under plugins/ is a document one of them names', PLUGIN_SHAPE))
    return folder, found


def _knowledge(value, found, line):
    if value is None:
        return None
    if not isinstance(value, dict):
        found.append(finding(AGENT_FILE, 'knowledge has pinned and searched lists', 'Write knowledge: then, indented, pinned: '
                             '[...] and searched: [...].', line))
        return None
    for key in value:
        if key not in KNOWLEDGE_KEYS:
            found.append(finding(AGENT_FILE, f'knowledge.{key} is not a key of knowledge', f'Use only: {", ".join(KNOWLEDGE_KEYS)}.',
                                 line))
    pinned = None if 'pinned' not in value else (_names(value['pinned'] or [], AGENT_FILE, 'knowledge.pinned', found, line) or [])
    searched = _names(value.get('searched') or [], AGENT_FILE, 'knowledge.searched', found, line) or []
    reason = _text(value.get('search_reason'), AGENT_FILE, 'knowledge.search_reason', found, line, one_line=True)
    if not (pinned or searched):
        return None if pinned is None else {'pinned': [], 'searched': [], 'search_reason': reason}
    return {'pinned': pinned, 'searched': [name for name in searched if name not in (pinned or ())], 'search_reason': reason}


def _plugin_names(value, found, line) -> dict:
    """Agent.yaml's `plugins:`, a list of names or a mapping of a name to {tools: [...]}, as {name: {'tools': ...}}."""
    if value is None:
        return {}
    if isinstance(value, str):
        value = [value]
    if isinstance(value, list):
        value = {item: None for item in value} if all(isinstance(item, str) for item in value) else None
    if not isinstance(value, dict):
        found.append(finding(AGENT_FILE, 'plugins is a list of names from find_plugins, or a mapping of a name to its tools',
                             'Write plugins: [orders_api], or plugins: {helpdesk: {tools: [search_tickets]}}.', line))
        return {}
    out = {}
    for name, settings in value.items():
        tools = (settings or {}).get('tools') if isinstance(settings, dict) else None
        if (not isinstance(name, str) or not PLUGIN_NAME.match(name) or settings is not None and not isinstance(settings, dict)
                or set(settings or {}) - {'tools'} or tools is not None and _plugin_tools(tools) is None):
            found.append(finding(AGENT_FILE, f'plugins.{name}: a plugin is its name from find_plugins, with at most its tools',
                                 'Write plugins: [<name>], or <name>: {tools: [<tool>, ...]} for an MCP server.', line))
            continue
        out[name] = {'tools': _plugin_tools(tools)}
    return out


def _plugin_tools(tools):
    if tools is None:
        return None
    return [str(tool) for tool in tools] if isinstance(tools, list) and all(isinstance(tool, str) for tool in tools) else None


def _document(text):
    """The document a plugin file names (`openapi: <file>`), or None."""
    import yaml
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    return data.get('openapi') if isinstance(data, dict) and isinstance(data.get('openapi'), str) else None


def _plugin_file(name, text, files, found):
    """One plugins/<name>.yaml as the arguments propose_connector takes ({name, source, text, ...}, plus `tools` for an MCP
    server), or None with findings. Only the form is checked here: the arguments themselves are ConnectorArgs' to judge."""
    file = f'plugins/{name}.yaml'
    data, lines = _yaml(text, file)
    if data is None:
        found.extend({**item, 'fix': f'{item["fix"]} The file is written like this:\n{PLUGIN_SHAPE}'} for item in lines)
        return None
    unknown = [str(key) for key in data if key not in PLUGIN_KEYS]
    sources = [key for key in PLUGIN_SOURCES if key in data]
    if unknown or len(sources) != 1:
        found.append(finding(file, f'{file} names {", ".join(unknown)}, not a key of a plugin' if unknown else
                             f'{file} names {"none" if not sources else " and ".join(sources)} of openapi, curl and mcp',
                             f'A plugin file holds exactly one of openapi, curl or mcp:\n{PLUGIN_SHAPE}'))
        return None
    source = sources[0]
    value = data[source]
    if not isinstance(value, str) or not value.strip():
        found.append(finding(file, f'{source} must be text', PLUGIN_SHAPE, lines.get(source)))
        return None
    if source == 'openapi':
        document = files.get(f'plugins/{value.strip()}')
        if document is None:
            found.append(finding(file, f'openapi names plugins/{value.strip()[:120]}, which is not in the folder (or was not read)',
                                 'Write the API\'s OpenAPI 3 document as that file beside this one, or name the file it is in.',
                                 lines.get(source)))
            return None
        value = document
    if 'tools' in data and source != 'mcp':
        found.append(finding(file, 'tools is for an MCP server; a web API\'s tools are its operations', PLUGIN_SHAPE,
                             lines.get('tools')))
        return None
    raw = {'name': name, 'source': source, 'text': value.strip() if source != 'openapi' else value}
    for key in ('source_url', 'operations', 'probe', 'auth', 'public', 'lookup', 'keep', 'runs'):
        if data.get(key) is not None:
            raw[key] = data[key]
    if data.get('tools') is not None:
        tools = _plugin_tools(data['tools'])
        if tools is None:
            found.append(finding(file, 'tools is a list of the server\'s tool names', PLUGIN_SHAPE, lines.get('tools')))
            return None
        raw['tools'] = tools
    return raw


def _sibling_imports(name, code, tests, stems):
    """Findings for an import of another file of the folder's tools/ (live run lean-uc09-p14-a-r1, seq 28). A tool is
    built from its ONE file: its module (`custom_tools.declaration_of` holds one code string, content-addressed, its sha256 on the
    build card), its tests (run in the same module, the tool's names already in scope) and the confined runner all carry that
    file alone, so a sibling is not there when it runs. Carrying several files would change the delivered tool's declaration, a
    versioned contract, so the finding says how to write it in one file."""
    found = []
    for file, text in ((f'tools/{name}.py', code), (f'tools/{name}{TEST_SUFFIX}.py', tests)):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            module = (node.names[0].name if isinstance(node, ast.Import) else node.module if isinstance(node, ast.ImportFrom)
                      and not node.level else None)
            top = (module or '').split('.')[0]
            if top not in stems:
                continue
            if file.endswith(f'{TEST_SUFFIX}.py') and top == name:
                if isinstance(node, ast.ImportFrom) and module == name:
                    continue   # `from <tool> import <its function>` runs in both test runners, which check it
                found.append(finding(file, f'{file} imports {name}, but the tests run in the same module as the tool, where '
                                     f'{name} is already defined (there is no module {name} to import)',
                                     f'Remove the line (line {node.lineno}) and call {name}(...) as it is.', node.lineno))
            else:
                found.append(finding(file, f'{file} imports {top}, another file of the folder: a tool is one file (its module, '
                                     'its tests and the runner carry only that file), so the import fails when it runs',
                                     f'Copy the functions it needs from tools/{top}.py into tools/{name}.py (a name starting '
                                     'with one _ keeps a helper private) and remove the import.', node.lineno))
    return found


def _tools(files, found):
    tools = {}
    stems = {path[len('tools/'):-len('.py')] for path in files if path.startswith('tools/') and path.endswith('.py')}
    for path in sorted(files):
        if not path.startswith('tools/') or path.endswith(f'{TEST_SUFFIX}.py'):
            continue
        match = TOOL_FILE.match(path)
        if match is None:
            found.append(finding(path, 'a tool file is tools/<name>.py, the name in lower case letters, digits and _',
                                 'Rename it, for example tools/weekly_figures.py.'))
            continue
        name = match['name']
        code, tests = files[path], files.get(f'tools/{name}{TEST_SUFFIX}.py')
        if tests is None:
            found.append(finding(f'tools/{name}{TEST_SUFFIX}.py', f'the tool {name} has no tests',
                                 f'Write tools/{name}{TEST_SUFFIX}.py: at least two test_ functions, one of them a refusal '
                                 '(its name says refuses, rejects or invalid).'))
            continue
        siblings = _sibling_imports(name, code, tests, stems)
        if siblings:
            found.extend(siblings)
            continue
        purpose = purpose_of(code, name)
        if purpose is None:
            found.append(finding(path, f'there is no function {name} with a docstring in it',
                                 f'Define def {name}(...) -> dict: with a one-line docstring that says what it does (the build '
                                 'card shows it).'))
            continue
        tools[name] = {'code': code, 'tests': tests, 'purpose': purpose[:300]}
    return tools


# The two valid shapes of access.yaml, shown in every finding about its form, so the fix is the whole answer
ACCESS_SHAPE = """\
connection: <the ref the database card returned>
queries:
  weekly_sales:                  # a fixed query: one SELECT, its named binds declared under parameters
    sql: SELECT week, revenue FROM sales WHERE week = %(week)s
    parameters: {week: str}
  team_sql:                      # free SQL for a team agent: the tables and the columns it may read
    tables:
      public.orders: [order_id, total_gbp]

An agent that reads no database needs no access.yaml: leave it empty or remove it."""


def _access(text, found):
    """An access.yaml with no connection and no queries (empty, comments only, `queries: {}` or `queries: []`) is an
    agent that reads no database, the same as no file; every other form error is a finding that shows `ACCESS_SHAPE`."""
    data, lines = _yaml(text, ACCESS_FILE)
    if data is None:
        found.extend({**item, 'fix': f'{item["fix"]} The file is written like this:\n{ACCESS_SHAPE}'} for item in lines)
        return None
    for key in data:
        if key not in ('connection', 'queries'):
            found.append(finding(ACCESS_FILE, f'{key} is not a key of access.yaml: its top level holds only connection and queries',
                                 f'Put each read under queries, by its name; tables belong inside one query:\n{ACCESS_SHAPE}',
                                 lines.get(key)))
    connection = data.get('connection')
    queries = data.get('queries')
    if queries is not None and not isinstance(queries, (dict, list)):
        found.append(finding(ACCESS_FILE, 'queries in access.yaml must be a mapping of a query name to its sql or tables',
                             f'Write it like this:\n{ACCESS_SHAPE}', lines.get('queries')))
        return None
    if not queries:
        if connection is not None:
            found.append(finding(ACCESS_FILE, f'access.yaml names a connection but no queries, so the agent would read nothing',
                                 f'Name what the agent reads under queries, or, for an agent that reads no database, leave '
                                 f'access.yaml empty:\n{ACCESS_SHAPE}', lines.get('connection')))
        return None
    if not isinstance(queries, dict):
        found.append(finding(ACCESS_FILE, 'queries in access.yaml is a mapping of a query name to its sql or tables, not a list',
                             f'Write it like this:\n{ACCESS_SHAPE}', lines.get('queries')))
        return None
    out = {}
    for name, entry in queries.items():
        if not isinstance(entry, dict):
            found.append(finding(ACCESS_FILE, f'queries.{name} must be a mapping with sql and parameters, or tables',
                                 f'Write queries.{name} like one of these:\n{ACCESS_SHAPE}', lines.get('queries')))
            continue
        unknown = [key for key in entry if key not in QUERY_KEYS]
        if unknown:
            found.append(finding(ACCESS_FILE, f'queries.{name}: {", ".join(map(str, unknown))} is not a key of a query',
                                 f'A query takes only: {", ".join(QUERY_KEYS)}. For example:\n{ACCESS_SHAPE}', lines.get('queries')))
            continue
        ref = entry.get('connection', connection)
        if not isinstance(ref, str) or not ref.strip():
            found.append(finding(ACCESS_FILE, f'queries.{name} names no connection', 'Write connection: <the ref the database '
                                 'card returned> at the top of access.yaml (record_connection_need opens the card). An agent '
                                 'that reads no database needs no queries: leave access.yaml empty.', lines.get('connection')))
            continue
        args = {key: value for key, value in entry.items() if key != 'connection' and value is not None}
        out[str(name)] = {'credential': ref.strip(), 'name': str(name), **args}
    return {'connection': connection, 'queries': out}


def tool_manifest(name: str, version: int, purpose: str) -> dict:
    """A folder tool's scaffold manifest: always pure, so it declares nothing it may reach."""
    return {'name': name, 'version': version, 'purpose': purpose, 'side_effects': False, 'secret_refs': [], 'egress': [],
            'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}


def _evidence(file, quote=None):
    return {'kind': 'client_words', 'text': quote} if quote else {'kind': 'page', 'text': f'{FOLDER}/{file}'}


def plan(folder: Folder, state, *, base_model: str, sources, ready: dict, waiting: set, tool_names: dict,
         queries: dict, purpose_hash, plugins: dict | None = None, servers: dict | None = None,
         ) -> tuple[list[tuple[dict, str, str]], list[dict]]:
    """The operations that make the draft `state` say what `folder` says, each with the file and key it came from, and the
    problems only the draft can show (a choice of the client's the folder drops). `sources` are the workspace's knowledge rows
    (index, id, name, ...); `ready` {tool name: module} the folder tools whose module passed its tests; `waiting` the tools still
    waiting for their test; `tool_names` {module: tool name} of the registered tool modules; `queries` {name: staged module};
    `plugins` {name: module} of the connectors and tested tools the folder names under plugins (a connector the folder
    no longer names is switched off, as a tool file removed is); `servers` {name: {'tools', 'module', 'entries'}} the listed MCP
    servers it names, each switched on by add_mcp_server with its tools (all when it names none)."""
    from brain import designer_ops as ops
    spec = state.spec
    out, found = [], []

    def add(op, file, key):
        out.append((op, file, key))

    current = spec.get('audience', 'customer')
    if folder.audience != current:
        add({'op': 'set_audience', 'audience': folder.audience,
             'evidence': _evidence(AGENT_FILE, folder.quotes.get('audience') if folder.audience == 'internal' else None)},
            AGENT_FILE, 'audience')
    if folder.instructions and folder.instructions != spec.get('instructions'):
        op = {'op': 'set_purpose', 'text': folder.instructions, 'evidence': _evidence(INSTRUCTIONS_FILE),
              # The folder's instructions.md is the one copy the brain edits (ws_edit refuses a file it has not read whole),
              # so the replacement names the draft's instructions it replaces
              'base': purpose_hash(spec.get('instructions') or '')}
        if folder.why:
            op['why'] = folder.why
        if 'instructions' in folder.quotes:
            op['approved_by'] = {'kind': 'client_words', 'text': folder.quotes['instructions']}
        add(op, INSTRUCTIONS_FILE, 'instructions')
    main = (spec.get('models') or {}).get('main') or {}
    wanted = folder.model or base_model
    if wanted and wanted != main.get('model'):
        op = {'op': 'set_model', 'role': 'main', 'model': wanted, 'max_output_tokens': int(main.get('max_output_tokens') or 1),
              'evidence': _evidence(AGENT_FILE)}
        if folder.why:
            op['why'] = folder.why
        add(op, AGENT_FILE, 'model')
    held = spec.get('capabilities') or {}
    for name in sorted(held):
        if name not in folder.capabilities and name not in ('retrieval', 'delegation'):
            add({'op': 'remove_capability', 'capability': name, 'evidence': _evidence(AGENT_FILE)}, AGENT_FILE, 'capabilities')
    for name, config in folder.capabilities.items():
        if held.get(name) != config:
            add({'op': 'add_capability', 'capability': name, 'config': config, 'evidence': _evidence(AGENT_FILE)}, AGENT_FILE,
                'capabilities')
    _knowledge_ops(folder, spec, sources, add, found)
    modules = list((spec.get('tools') or {}).get('modules') or ())
    keep = {module for module, name in tool_names.items() if name in waiting}   # an untested new version: the old one stays
    plugins = dict(plugins or {})
    wanted_modules = set(ready.values()) | set(queries.values()) | set(plugins.values())
    for module in modules:
        if (module.startswith((TOOL_PREFIX, QUERY_PREFIX, CONNECTOR_PREFIX)) and module not in wanted_modules
                and module not in keep):
            file = (ACCESS_FILE if module.startswith(QUERY_PREFIX) else AGENT_FILE if module.startswith(CONNECTOR_PREFIX)
                    else f'tools/{tool_names.get(module, "?")}.py')
            add({'op': 'set_tool', 'module': module, 'present': False, 'evidence': _evidence(file)}, file, 'tools')
    for name, module in sorted(ready.items()):
        if module not in modules:
            add({'op': 'set_tool', 'module': module, 'evidence': _evidence(f'tools/{name}.py')}, f'tools/{name}.py', name)
    for name, module in sorted(queries.items()):
        if module not in modules:
            add({'op': 'set_tool', 'module': module, 'evidence': _evidence(ACCESS_FILE)}, ACCESS_FILE, f'queries.{name}')
    for name, module in sorted(plugins.items()):
        if module not in modules and module not in ready.values():
            file = f'plugins/{name}.yaml' if name in folder.plugin_files else AGENT_FILE
            add({'op': 'set_tool', 'module': module, 'evidence': _evidence(file)}, file, f'plugins.{name}')
    for name, server in sorted((servers or {}).items()):
        wanted = set(server['tools']) if server.get('tools') is not None else set(server['entries'])
        held = ((spec.get('mcp') or {}).get(name) or {}).get('allow')
        if held is None or set(held) != wanted or server['module'] not in modules:
            file = f'plugins/{name}.yaml' if name in folder.plugin_files else AGENT_FILE
            op = {'op': 'add_mcp_server', 'name': name, 'evidence': _evidence(file)}
            if server.get('tools') is not None:
                op['tools'] = list(server['tools'])
            add(op, file, f'plugins.{name}')
    name = ops.design_name(state)
    if (folder.name or None) != name and (folder.name or name):
        add({'op': 'record_setting', 'setting': ops.NAME_SETTING, 'value': folder.name or '', 'evidence': _evidence(AGENT_FILE)},
            AGENT_FILE, 'name')
    if folder.assumed != ops.design_assumptions(state):
        add({'op': 'record_setting', 'setting': ops.ASSUMED_SETTING, 'value': '\n'.join(folder.assumed),
             'evidence': _evidence(AGENT_FILE)}, AGENT_FILE, 'assumed')
    rigour = ops.design_rigour(state)
    if folder.rigour == 'thorough' and rigour is None or folder.rigour == 'standard' and rigour is not None:
        add({'op': 'record_setting', 'setting': ops.RIGOUR_SETTING, 'value': folder.rigour,
             'evidence': _evidence(AGENT_FILE, folder.quotes.get('self_test_rigour'))}, AGENT_FILE, 'self_test_rigour')
    elif folder.rigour is None and rigour is not None:
        found.append(finding(AGENT_FILE, f'the client asked for thorough testing ("{rigour[1][:200]}"), and only their words change '
                             'that', 'Keep self_test_rigour: thorough in agent.yaml, with that quote under quotes.', folder.lines.get(
                             'self_test_rigour')))
    return out, found


def _knowledge_ops(folder, spec, sources, add, found):
    held = (spec.get('capabilities') or {}).get('retrieval')
    quote = folder.quotes.get('knowledge')
    if folder.knowledge is None or not (folder.knowledge['pinned'] or folder.knowledge['searched']):
        if held:
            add({'op': 'remove_capability', 'capability': 'retrieval', 'evidence': _evidence(AGENT_FILE, quote)}, AGENT_FILE,
                'knowledge')
        return
    pinned, searched = folder.knowledge['pinned'], folder.knowledge['searched']
    names = [*(pinned or ()), *searched]
    rows = [(str(row[0]), str(row[1]), str(row[2])) for row in sources or ()]
    index = next((row[0] for wanted in names for row in rows if wanted in (row[1], row[2])), None)
    index = index or (held or {}).get('index') or next((row[0] for row in rows), None)
    if index is None:
        found.append(finding(AGENT_FILE, 'no document or page has been read into this workspace yet, so the agent has nothing to '
                             'read', 'Read the client\'s documents in first (ingest_document, or the client adds them), then load '
                             'the folder again.', folder.lines.get('knowledge')))
        return
    ids = lambda wanted: {row[1] for row in rows if row[0] == index and any(name in (row[1], row[2]) for name in wanted)}
    held_pins = sorted(item['source'] for item in (held or {}).get('pinned') or ())
    # A folder that names some pins of a set the platform carried whole (no search_reason) says what the draft says
    carried = not folder.knowledge.get('search_reason') and (held or {}).get('search') is False
    same = (held and held.get('index') == index and ids(names) == set(held.get('sources') or ())
            and len(ids(names)) >= len(set(names))
            and (pinned is None or sorted(ids(pinned)) == held_pins or (carried and ids(pinned) <= set(held_pins))))
    if same:
        return
    op = {'op': 'add_knowledge', 'index': index, 'sources': names, 'evidence': _evidence(AGENT_FILE, quote)}
    if pinned is not None:
        op['pinned'] = pinned
    if folder.knowledge.get('search_reason'):
        op['why'] = folder.knowledge['search_reason']
    add(op, AGENT_FILE, 'knowledge')


def folder_files(state, *, tools=None, queries=None, plugins=()) -> dict[str, str]:
    """The folder that loads into this draft, {path under work/agent/: text}, so an existing draft is continued
    in the lean profile. `tools` {name: (code, tests)} of the draft's designed tools; `queries` {name: access entry} of its staged
    database reads. A part the folder does not express (MCP, sub-agents, skills, connectors, limits) is left out and stays."""
    import yaml
    from brain import designer_ops as ops
    spec = state.spec
    data: dict = {}
    name = ops.design_name(state)
    if name:
        data['name'] = name
    data['audience'] = spec.get('audience', 'customer')
    main = ((spec.get('models') or {}).get('main') or {}).get('model')
    if main:
        data['model'] = main
    caps = {key: value for key, value in (spec.get('capabilities') or {}).items() if key not in ('retrieval', 'delegation')}
    if caps:
        data['capabilities'] = sorted(caps) if not any(caps.values()) else caps
    retrieval = (spec.get('capabilities') or {}).get('retrieval')
    if retrieval:
        names = state.knowledge_names or {}
        pins = {item['source'] for item in retrieval.get('pinned') or ()}
        data['knowledge'] = {'pinned': sorted(names.get(source, source) for source in retrieval.get('sources') or () if source in pins),
                             'searched': sorted(names.get(source, source) for source in retrieval.get('sources') or ()
                                                if source not in pins)}
    assumed = ops.design_assumptions(state)
    if assumed:
        data['assumed'] = list(assumed)
    quotes = {}
    audience = ops.design_audience(state)
    if audience and audience[0] == 'internal':
        quotes['audience'] = audience[1]
    rigour = ops.design_rigour(state)
    if rigour:
        data['self_test_rigour'] = 'thorough'
        quotes['self_test_rigour'] = rigour[1]
    if plugins:   # The connectors and MCP servers the draft switches on, by their library names
        plugins = dict.fromkeys(plugins) if not isinstance(plugins, dict) else plugins
        data['plugins'] = (sorted(plugins) if not any(plugins.values()) else
                           {name: plugins[name] for name in sorted(plugins)})
    if quotes:
        data['quotes'] = quotes
    files = {AGENT_FILE: yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
             INSTRUCTIONS_FILE: spec.get('instructions') or ''}
    for tool, (code, tests) in sorted((tools or {}).items()):
        files[f'tools/{tool}.py'], files[f'tools/{tool}{TEST_SUFFIX}.py'] = code, tests
    if queries:
        refs = {entry.get('credential') for entry in queries.values()}
        connection = next(iter(refs)) if len(refs) == 1 else None
        files[ACCESS_FILE] = yaml.safe_dump({**({'connection': connection} if connection else {}), 'queries': {
            query: {key: value for key, value in entry.items() if key not in ('name',) and not (key == 'credential' and connection)}
            for query, entry in sorted(queries.items())}}, sort_keys=False, allow_unicode=True)
    return files
