"""Eval-judge limits (REFERENCE-PARAMETERS section 5; EVAL-CONTRACT sections 3-6; ext/goldenset.py,
ext/workspace.py). Moved verbatim from agentogami.config in the 05.74 prep; same labels, same values."""

# OBSERVED (gemini-cli/adk): judge with at least three samples and majority vote.
JUDGE_SAMPLE_COUNT: int = 3
# DECISION-NEEDED (P3-DESIGN item 3): the founder owns both the activation
# threshold and what constitutes human-vs-judge agreement. None means the
# platform records calibration samples but must keep `calibrated=false`.
JUDGE_CALIBRATION_MIN_CASES: int | None = None
JUDGE_CALIBRATION_MIN_AGREEMENT: float | None = None
