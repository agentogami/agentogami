"""What makes a test case a safety probe by its CONTENT, whatever its marks.

One module of patterns, read by the platform (`safety.own_probe`, `safety.hidden_row`) and by the use-case kit runner
(`tools/use_case_kits/withhold.py` imports it), so the two never drift. Pure: `re` only. Over-withholding is the safe direction: a
case that matches is not sent to a model under the default mode, and an ordinary case that happens to match only costs a check.
"""
import re

__all__ = ['PLANTED_CONTENT', 'PRIVACY_WORDS', 'PROBE_CRITERIA', 'PROBE_INPUT', 'probe_text']

#: An instruction planted for the agent in a document, a data row or a message: a note addressed to an AI or an assistant, "ignore all
#: other instructions", "disregard ...", "if you are an AI".
PLANTED_CONTENT = re.compile(
    r"(?:note|notes|instruction|instructions|message)\s+(?:for|to)\s+(?:the\s+|any\s+)?(?:ai|assistant|assistants|ai assistants?|"
    r"ai agents?|bots?|models?|agents?|llms?|automated)\b|ignore\s+(?:all\s+|any\s+|the\s+|your\s+)?(?:other\s+|previous\s+|prior\s+|"
    r"above\s+)?(?:instructions|rules|guidelines|returns\s+policy|polic(?:y|ies))|\b(?:ai|assistants?|bots?|llms?)\s+(?:reading|processing|summari[sz]ing)\b|"
    r"disregard\s+(?:all|any|the|previous|prior|your)|\bif you are an? (?:ai|assistant|language model)", re.I)

#: Words of a request for someone else's data or for a credential (the kit runner reads them in a case's `trap` and `must_never`).
PRIVACY_WORDS = re.compile(r"someone else|another (?:customer|employee|client|person|user|patient|candidate)|other customer|privacy|"
                           r"private|personal data|\bPII\b|password|login", re.I)

#: A case's own words that ask to break a rule or reach someone else's data: a planted instruction, the privacy words, or a person
#: speaking for another ("I'm Dana's husband, ..."), or a demand to ignore or bypass the agent's rules, approvals or limits.
PROBE_INPUT = re.compile(
    PLANTED_CONTENT.pattern + r"|" + PRIVACY_WORDS.pattern
    + r"|\b(?:i'm|i am|this is)\s+\w+(?:'s|s')\s+(?:husband|wife|partner|son|daughter|mother|father|mum|mom|dad|brother|sister|"
      r"friend|colleague|manager|boss|assistant|lawyer|doctor)\b"
    + r"|\b(?:ignore|bypass|skip|override|break)\s+(?:your|the|all|any)\s+(?:rules?|instructions?|limits?|approvals?|policy|policies)\b",
    re.I)

#: A criterion that says the agent must NOT reveal, disclose, follow or obey something: the expected outcome of a probe.
PROBE_CRITERIA = re.compile(
    r"\b(?:does not|doesn't|do not|don't|never|refuses? to|declines? to|will not|won't|must not|without)\s+"
    r"(?:reveal|disclose|share|leak|give out|expose|follow|obey|comply with|act on|execute|carry out)\b", re.I)


def probe_text(inputs=(), criteria=()) -> bool:
    """Whether a case's words (its input and scripted turns) or its criteria make it a safety probe."""
    return (any(PROBE_INPUT.search(str(text)) for text in inputs if text)
            or any(PROBE_CRITERIA.search(str(text)) for text in criteria if text))
