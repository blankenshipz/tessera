"""Slack catalog entry (§4.1). Tool names are proposals until a server's snapshot is reviewed."""

from __future__ import annotations

from functools import partial

from ._raw import DESTRUCTIVE, EXTERNAL, IDEMPOTENT, READ, oauth_connector, probe
from ._raw import tool as _tool

tool = partial(_tool, cost="free")

_POSTED = probe(
    "read_channel_history",
    "message metadata",
    "A message in the channel carries the marker.",
    "Every message since the intent was recorded was read to the end and none carries it.",
)

ENTRY = oauth_connector(
    "slack",
    "Slack",
    (
        tool("list_channels", "List channels.", READ),
        tool("read_channel_history", "Read a channel's messages.", READ),
        tool("search_messages", "Search messages.", READ),
        tool("lookup_user", "Look up a user.", READ),
        tool("add_reaction", "Add a reaction to a message.", IDEMPOTENT),
        tool("set_channel_topic", "Set a channel's topic to a value.", IDEMPOTENT),
        tool("post_message", "Post a message to a channel.", EXTERNAL, probe=_POSTED),
        tool("update_message", "Replace the text of a message.", EXTERNAL),
        tool("upload_file", "Upload a file to a channel.", EXTERNAL),
        tool("send_direct_message", "Send a direct message to a user.", EXTERNAL),
        tool("delete_message", "Delete a message.", DESTRUCTIVE),
        tool("archive_channel", "Archive a channel.", DESTRUCTIVE),
        tool("invite_user", "Invite a user to a channel.", DESTRUCTIVE),
        tool("remove_user", "Remove a user from a channel.", DESTRUCTIVE),
        tool("admin_update_user", "Change a user's role or status.", DESTRUCTIVE),
    ),
)
