"""GitHub catalog entry (§4.1). Tool names are proposals until a server's snapshot is reviewed."""

from __future__ import annotations

from functools import partial

from ._raw import DESTRUCTIVE, EXTERNAL, IDEMPOTENT, READ, oauth_connector, probe
from ._raw import tool as _tool

tool = partial(_tool, cost="free")


def _in_body(listing: str) -> dict[str, str]:
    return probe(
        listing,
        "body text",
        "An item's body carries the marker.",
        "Every item created since the intent was recorded, open or closed, was listed to the end "
        "and none carries it. A search index does not prove absence.",
    )


ENTRY = oauth_connector(
    "github",
    "GitHub",
    (
        tool("get_repository", "Read a repository's description and settings.", READ),
        tool("get_file_contents", "Read a file or directory.", READ),
        tool("search_code", "Search code.", READ),
        tool("list_issues", "List issues.", READ),
        tool("list_issue_comments", "List comments of an issue or pull request.", READ),
        tool("list_pull_requests", "List pull requests.", READ),
        tool("get_pull_request", "Read a pull request and its changes.", READ),
        tool("add_labels", "Add labels to an issue or pull request.", IDEMPOTENT),
        tool("create_issue", "Open an issue.", EXTERNAL, probe=_in_body("list_issues")),
        tool(
            "create_pull_request",
            "Open a pull request.",
            EXTERNAL,
            probe=_in_body("list_pull_requests"),
        ),
        tool(
            "add_issue_comment",
            "Comment on an issue or pull request.",
            EXTERNAL,
            probe=_in_body("list_issue_comments"),
        ),
        tool("merge_pull_request", "Merge a pull request.", DESTRUCTIVE),
        tool("delete_branch", "Delete a branch.", DESTRUCTIVE),
        tool("update_repository_settings", "Change a repository's settings.", DESTRUCTIVE),
    ),
)
