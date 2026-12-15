"""The describe examples never show moving a ticket to Closed.

Agents copy these examples. A Closed ticket can no longer be edited (fix
versions, links, comments); Lustre resolves tickets instead (Andreas
Dilger, 2026-12-15, after Patch Watcher closed LU-21571).
"""

from jira_tool.describe import get_tool_description


def test_no_example_transitions_to_closed():
    for command in get_tool_description().commands:
        for example in command.examples or ():
            if "transition" in example:
                assert "Closed" not in example, example
