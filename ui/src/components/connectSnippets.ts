/**  phase 1: the three examples the Connect panel shows. They carry the agent's real base URL and model name and read the key from
 * an environment variable: a key's secret is never written into an example, even right after it is made. Strings are quoted for their
 * language (JSON for Python and JavaScript, single quotes for the shell), so an agent name with a quote in it cannot break an example. */
export type SnippetLanguage = 'curl' | 'python' | 'javascript';
export const SNIPPET_USER = 'customer-1042';
export const KEY_VARIABLE = 'AGENTOGAMI_API_KEY';

const shell = (text: string) => `'${text.replace(/'/g, `'\\''`)}'`;

export function snippets(baseUrl: string, model: string): Record<SnippetLanguage, string> {
  const base = baseUrl.replace(/\/+$/, '');
  const body = JSON.stringify({ model, user: SNIPPET_USER, messages: [{ role: 'user', content: 'Where is my order 4417?' }] });
  return {
    curl: `curl ${JSON.stringify(`${base}/chat/completions`)} \\\n  -H "Authorization: Bearer $${KEY_VARIABLE}" \\\n  -H "Content-Type: application/json" \\\n  -d ${shell(body)}`,
    python: `import os\nfrom openai import OpenAI\n\nclient = OpenAI(\n    base_url=${JSON.stringify(base)},\n    api_key=os.environ["${KEY_VARIABLE}"],\n)\n\nanswer = client.chat.completions.create(\n`
      + `    model=${JSON.stringify(model)},\n    user="${SNIPPET_USER}",  # one id per customer\n    messages=[{"role": "user", "content": "Where is my order 4417?"}],\n)\nprint(answer.choices[0].message.content)`,
    javascript: `import OpenAI from "openai";\n\nconst client = new OpenAI({\n  baseURL: ${JSON.stringify(base)},\n  apiKey: process.env.${KEY_VARIABLE},\n});\n\nconst answer = await client.chat.completions.create({\n`
      + `  model: ${JSON.stringify(model)},\n  user: "${SNIPPET_USER}", // one id per customer\n  messages: [{ role: "user", content: "Where is my order 4417?" }],\n});\nconsole.log(answer.choices[0].message.content);`,
  };
}

/**  phase 2 (spec decision 8): the MCP configs the Connect panel shows, one per client. Each carries the agent's real MCP URL and
 * reads the key from an environment variable (or, where the client cannot, from the client's own prompt): a key's secret is never written
 * into an example. Formats were checked against each client's own docs on 2026-10-30; the sources are in
 * docs/refactor/handoff/2026-10-30-mcp-studio.md. */
export type McpClient = 'claude-code' | 'claude-desktop' | 'cursor' | 'vscode' | 'windsurf' | 'python' | 'generic';
export const MCP_CLIENTS: ReadonlyArray<McpClient> = ['claude-code', 'claude-desktop', 'cursor', 'vscode', 'windsurf', 'python', 'generic'];
/** The `mcp-remote` bridge Claude Desktop needs for a server that takes a header (its own connector screen is for OAuth). Pinned to an exact
 * version, not `@latest`, so a later release cannot change what a pasted config runs (0.15.2: the npm "latest" on 2026-10-30, MIT). */
export const MCP_REMOTE_VERSION = '0.15.2';
/** Claude Desktop's config cannot expand variables, so its example keeps the key's place in the `env` block, named so it is clearly not a key. */
export const MCP_PLACEHOLDER = 'PASTE_YOUR_KEY_HERE';

export function mcpSnippets(mcpUrl: string, slug: string): Record<McpClient, string> {
  const url = mcpUrl.trim();
  const name = slug.replace(/[^a-z0-9-]/gi, '-') || 'agent';
  const json = (value: unknown) => JSON.stringify(value, null, 2);
  const bearerEnv = `Bearer \${env:${KEY_VARIABLE}}`;
  return {
    // Single quotes: the shell must NOT expand the variable. Claude Code stores the text `${AGENTOGAMI_API_KEY}` in the project's .mcp.json and reads the
    // variable each time it starts (its docs: expansion works in `headers`). Double quotes would put the key itself in the file.
    'claude-code': `# Saves ${'$'}{${KEY_VARIABLE}} in .mcp.json, not the key: Claude Code reads the variable each time it starts.\nclaude mcp add --transport http --scope project ${name} ${shell(url)} \\\n  --header 'Authorization: Bearer ${'$'}{${KEY_VARIABLE}}'`,
    'claude-desktop': json({ mcpServers: { [name]: { command: 'npx',
      args: ['-y', `mcp-remote@${MCP_REMOTE_VERSION}`, url, '--transport', 'http-only', '--header', 'Authorization:${AGENTOGAMI_AUTH}'],
      env: { AGENTOGAMI_AUTH: `Bearer ${MCP_PLACEHOLDER}` } } } }),
    cursor: json({ mcpServers: { [name]: { url, headers: { Authorization: bearerEnv } } } }),
    vscode: json({ servers: { [name]: { type: 'http', url, headers: { Authorization: 'Bearer ${input:agentogami-api-key}' } } },
      inputs: [{ type: 'promptString', id: 'agentogami-api-key', description: 'agentogami API key', password: true }] }),
    windsurf: json({ mcpServers: { [name]: { serverUrl: url, headers: { Authorization: bearerEnv } } } }),
    python: `import asyncio\nimport os\n\nfrom fastmcp import Client\nfrom fastmcp.client.auth import BearerAuth\n\n\nasync def main():\n`
      + `    auth = BearerAuth(os.environ["${KEY_VARIABLE}"])\n    async with Client(${JSON.stringify(url)}, auth=auth) as client:\n`
      + `        result = await client.call_tool("ask", {"message": "Where is my order 4417?"})\n        print(result.content[0].text)\n\n\nasyncio.run(main())`,
    generic: `URL        ${url}\nTransport  Streamable HTTP\nHeader     Authorization: Bearer $${KEY_VARIABLE}\nTools      ask, get_run\nResource   agent://card`,
  };
}
