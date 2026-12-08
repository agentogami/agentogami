"""Pinned metadata discovery (04.23; design 10.1/10.2).

Only immutable name/description pairs from the verified loader enter search.
No body, source path, library resolver, script, resource or authority is needed.
"""

from __future__ import annotations

import json
import re

from pydantic import BaseModel, ConfigDict

from agentogami.contracts import (
    ApprovalNever, AuthorizedAction, EffectClass, ToolBinding, ToolContext, ToolOutcome, ToolSpec,
)


# _UNKNOWN, _escape, _STOPWORDS, _tokens, _token_score, _score, skill_search
# (L38-43, L59-71, L86-191, L227-342), with changes: immutable pinned metadata
# replaces the DB catalog; absent display_name/keywords/load_count are omitted.
# Native dispatch owns principal checks, audit, token redemption and result labels.
_UNKNOWN = 'unknown skill "{name}" — call skill_search to find the right name.'
_TOTAL_CAP = 40


def _escape(text: str | None, *, max_chars: int = 300) -> str:
    """Neutralize attacker-controlled text before it reaches the model."""
    if not text:
        return ""
    cleaned = " ".join(str(text).split())
    cleaned = cleaned.replace("<", "‹").replace(">", "›")
    return cleaned[:max_chars]


def _name_json(name: str) -> str:
    """Encode a verified identifier exactly, without literal markup delimiters.

    The loader already bounds names to 64 characters. Unlike display metadata,
    identifiers must survive whitespace and punctuation unchanged after decoding.
    """
    return json.dumps(name).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "the", "and", "or", "of", "for", "to", "in", "on", "with",
        "my", "me", "please", "how", "do", "i", "can", "you", "that", "this",
        "it", "is", "are", "be", "as", "at", "by", "from", "not", "your",
        "we", "they", "them", "their", "will", "would", "should", "when",
        "which", "who", "what", "some", "any", "all",
        "از", "به", "که", "را", "در", "با", "این", "آن", "و", "یا", "برای",
        "تا", "است", "های", "ها", "می", "هم", "بر", "یک",
    }
)
_MIN_PREFIX_LEN = 4
_MIN_QUERY_PREFIX_LEN = 3


def _tokens(text: str) -> list[str]:
    """Lowercase word tokens; pdf-documents and pdf documents tokenize alike."""
    return [t for t in re.split(r"[^0-9a-z\u0600-\u06FF]+", (text or "").lower()) if t]


def _token_score(token: str, name_tokens, desc_tokens) -> int:
    """Best single match for one query token, weighted by where it hit."""
    if token in name_tokens:
        return 60
    if len(token) >= _MIN_PREFIX_LEN:
        for candidate in name_tokens:
            if candidate.startswith(token) or token.startswith(candidate):
                return 40
    if token in desc_tokens:
        return 8
    return 0


def _score(name: str, description: str, query: str) -> int:
    """reference per-word relevance, using only the metadata our Skill declares."""
    if not query:
        return 1

    name = (name or "").lower()
    name_tokens = set(_tokens(name))
    desc_tokens = set(_tokens(description or ""))

    score = 0
    if name == query:
        score += 100
    elif len(query) >= _MIN_QUERY_PREFIX_LEN and name.startswith(query):
        score += 60
    elif len(query) >= _MIN_QUERY_PREFIX_LEN and query in name:
        score += 45

    query_tokens = [t for t in _tokens(query) if t not in _STOPWORDS]
    matched = 0
    for token in query_tokens:
        hit = _token_score(token, name_tokens, desc_tokens)
        if hit:
            matched += 1
            score += hit

    if matched > 1:
        score += 10 * (matched - 1)
    return score


class _Search(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    queries: list[str]
    limit_per_query: int = 8


SKILL_SEARCH = ToolSpec(name="skill_search", version="1", input_model=_Search,
                       effect=EffectClass.READ, scopes=frozenset(), approval=ApprovalNever(), untrusted=True)


def search_metadata(skills: tuple[tuple[str, str], ...], queries: list[str], limit_per_query: int = 8) -> str:
    """Search pinned names/descriptions; preserve reference's caps and deduplication."""
    if not queries:
        return "Pass at least one query, e.g. skill_search(['excel'])."

    limit_per_query = max(1, min(int(limit_per_query or 8), 25))
    seen: set[str] = set()
    terms: list[str] = []
    for raw in queries:
        q = (raw or "").lower().strip()
        if q in seen:
            continue
        seen.add(q)
        terms.append(q)

    sections: list[str] = []
    matched: list[str] = []
    emitted = 0
    misses = 0
    for q in terms:
        hits = sorted(
            ((name, description) for name, description in skills if _score(name, description, q) > 0),
            key=lambda s: (-_score(s[0], s[1], q), s[0]),
        )[:limit_per_query]
        label = _escape(q) if q else "<all>"
        if not hits:
            # puts no cap on the number of queries. Bound only the output:
            # later queries are still searched even after many misses.
            if misses < _TOTAL_CAP:
                sections.append(f"[query: {label}]\nNo matches.")
            misses += 1
            continue
        remaining = max(0, _TOTAL_CAP - emitted)
        if remaining == 0:
            sections.append(f"[query: {label}]\n(result cap reached — refine your queries)")
            break
        hits = hits[:remaining]
        lines = []
        for name, description in hits:
            lines.append(f"- {_name_json(name)} — {_escape(description, max_chars=200)}")
            matched.append(name)
        sections.append(f"[query: {label}]\n" + "\n".join(lines))
        emitted += len(hits)

    if matched:
        sections.append(f"Call invoke_skill(name={_name_json(matched[0])}) to load a skill's instructions.")
    if not matched and skills:
        sections.append(
            f"No skill matched, but this agent has {len(skills)} pinned skill(s). "
            'Call skill_search([""]) to list them all before concluding that something is impossible.'
        )
    return "\n\n".join(sections)


def make_search_tool(metadata: tuple[tuple[str, str], ...]) -> ToolBinding:
    async def skill_search(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
        """Search pinned skill names and descriptions, then load a match with invoke_skill.

        Use a few short queries before improvising a specialized task. An empty
        string lists all pinned skills, within the result caps. Search grants
        no tools or scopes and returns no bodies, scripts, references or assets.
        """
        return ToolOutcome.success(receipt=None, model_result=search_metadata(
            metadata, action.prepared.args["queries"], action.prepared.args.get("limit_per_query", 8)))

    return ToolBinding(spec=SKILL_SEARCH, fn=skill_search)



# SKILL_DISCOVERY_RULE (L236-246), with changes: pinned prose, invoke_skill,
# some metadata already listed; no scripts, files, uploads or workspace grants.
SKILL_DISCOVERY_RULE = (
    "Skills: this agent has a pinned library of skills — packaged expert "
    "procedures (instructions) for specialized jobs such as producing documents, "
    "following a company style guide, or running an internal workflow. Only "
    "selected skills are listed; discover others with skill_search. Before improvising a "
    "specialized or document-producing task, call skill_search with a few keywords, "
    "then invoke_skill on the best match and follow its instructions. Never tell "
    "the user a specialized format or internal procedure is impossible without "
    "searching skills first."
)
