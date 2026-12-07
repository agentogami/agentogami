"""brain.buildspec: the BuildSpec names the brain package uses (05.49).

Before the move this module was `agentogami/buildspec.py`, a re-export of `agentogami.buildspec_schema` (05.48). The
brain package imports only `agentogami.api` (release.md row 05.48), so the same objects now come through the api under
the names below, and this facade keeps the names the product's code has always used. Only what the product uses is
listed; the rest of the authoring module stays core (`agentogami.buildspec_schema`, which the compiler and the hosts import).
"""

from __future__ import annotations

__all__ = ["BuildSpecError", "OPTIONAL_CARDS", "resolve", "spec_diff", "resolved_defaults", "built_status",
           "auto_enabled_reasons", "not_built_cards", "list_archetypes"]

from agentogami.api import BUILDSPEC_DIAL_DEFAULTS as _DIAL_DEFAULTS  # noqa: F401  (used as `_DIAL_DEFAULTS`)
from agentogami.api import BUILDSPEC_OPTIONAL_CARDS as OPTIONAL_CARDS
from agentogami.api import BuildSpecError
from agentogami.api import buildspec_archetypes as list_archetypes
from agentogami.api import buildspec_auto_enabled_reasons as auto_enabled_reasons
from agentogami.api import buildspec_built_status as built_status
from agentogami.api import buildspec_defaults as resolved_defaults
from agentogami.api import buildspec_diff as spec_diff
from agentogami.api import buildspec_not_built_cards as not_built_cards
from agentogami.api import check_buildspec_limit as _check_limit  # noqa: F401  (used as `_check_limit`)
from agentogami.api import resolve_buildspec as resolve
