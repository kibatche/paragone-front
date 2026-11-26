"""paragone -- Hermes plugin.

Three parts, all clients of the local ``paragone --serve`` API. ``agent_tool.py``
carries the agent's read-only ``paragone`` tool (nine reads) and ``verify_tool.py``
its ``paragone_verify`` tool (start, read and stop a live-test campaign); both go
through ``client.py``. ``dashboard/plugin_api.py`` carries the HTTP proxy the
desktop page talks to, and ``desktop/plugin.js`` the UI itself, built from
ui/hermes/plugin.tsx (see scripts/install-hermes-plugin.sh). The live-test engine
is paragone's own: this plugin launches no agent.
"""

from . import agent_tool, verify_tool


def register(ctx):
    agent_tool.register_tools(ctx)
    verify_tool.register_tools(ctx)
