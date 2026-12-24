"""Linear catalog entry (§4.1). Tool names are proposals until a server's snapshot is reviewed."""

from __future__ import annotations

from functools import partial

from ._raw import DESTRUCTIVE, EXTERNAL, READ, oauth_connector, probe
from ._raw import tool as _tool

tool = partial(_tool, cost="free")


def _in_text(listing: str, field: str) -> dict[str, str]:
    return probe(
        listing,
        field,
        "An item carries the marker.",
        "Every item created since the intent was recorded, archived ones included, was listed to "
        "the end and none carries it.",
    )


ENTRY = oauth_connector(
    "linear",
    "Linear",
    (
        tool("list_teams", "List teams.", READ),
        tool("list_projects", "List projects.", READ),
        tool("list_issues", "List issues.", READ),
        tool("get_issue", "Read an issue.", READ),
        tool("list_comments", "List comments of an issue.", READ),
        tool(
            "create_issue",
            "Create an issue.",
            EXTERNAL,
            probe=_in_text("list_issues", "description text"),
        ),
        tool("update_issue", "Change an issue's fields.", EXTERNAL),
        tool(
            "create_comment",
            "Comment on an issue.",
            EXTERNAL,
            probe=_in_text("list_comments", "body text"),
        ),
        tool("delete_issue", "Delete an issue.", DESTRUCTIVE),
    ),
)
