"""brain.ext — Group-3 optional add-ons (ARCHITECTURE §2, group 3).

Modules here are OFF by default and imported ONLY when a BuildSpec (or the
caller) toggles them — nothing in the core package imports ``ext``. Each module
implements exactly one pattern card and registers through the SAME seams as the
builtins (ToolRegistry / dispatch / ApprovalGate / Sandbox), never a bypass.

Shipped: ``mcp`` (card ``mcp_auth``). Scheduled: skills, subagents,
external_memory, rag_quality, code_mode, perception_grounding, planning_tools,
proactive_triggers, inwindow_memory.
"""
