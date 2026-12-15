"""The loan connector's tool names, in one place.

The dashboard builds the bot team's --allowedTools list from this tuple ("mcp__loan__" + name), and a test
asserts the MCP server registers exactly these tools.
"""

TOOLS = (
    "list_deals", "get_deal", "add_note", "queue_message", "wait_for_decision", "send_message",
    "list_actions", "get_rules", "escalate", "propose_change", "apply_change", "pipeline_summary",
    "save_briefing", "save_call_task", "raise_dev_request",
)
