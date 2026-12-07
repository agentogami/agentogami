"""Brain prompt code and design rules retained until the 05.48/05.49 API migration.

02.02f: clients/brain runs through the existing authenticated ASGI kernel host; conversation notes and history come from
canonical messages. There is no legacy resident brain engine, and (05.74) no legacy tool factory: the brain's tools are the
native declarations in `kernel.py`.
"""
from brain.prompt import PROMPT_VERSION, render_system_prompt

__all__ = ["PROMPT_VERSION", "render_system_prompt"]
