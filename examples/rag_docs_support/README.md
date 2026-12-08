# RAG Policy & Docs Support Agent (`examples/rag_docs_support`)

A citation-grounded customer documentation and policy support agent running on the `assist` profile:

- Searches official policy documents via `kb.search_articles` (`EffectClass.READ`, `approval=NEVER`).
- Requires `[DOC-...]` citations on factual answers.
- Escalates billing disputes and policy-exception requests via `kb.prepare_handoff` rather than improvising unauthorized promises.

Validate offline:

```bash
.venv/bin/agentogami check --client-root examples/rag_docs_support --env dev
```
