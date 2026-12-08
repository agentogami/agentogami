"""The attachment counts, in the lowest layer that bounds them (events), so the run-admitted payload, the policy check, the
renderer and the host all read ONE number. 4 is 's value (the owner's); 8 is the owner's decision of 2026-11-03 for an admin or a
paid account (docs/REFERENCE-PARAMETERS.md "Attachments"). The kernel only knows the CEILING; which of the two a caller gets is the
host's call (`hosts/attachments.py:attachment_limit`), made before the run is admitted."""

MAX_ATTACHMENTS = 4
MAX_ATTACHMENTS_ELEVATED = 8

__all__ = ["MAX_ATTACHMENTS", "MAX_ATTACHMENTS_ELEVATED"]
