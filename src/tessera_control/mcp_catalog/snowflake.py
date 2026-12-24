"""Snowflake catalog entry (§4.1). Tool names are proposals until a server's snapshot is reviewed.

The read-only tools take object names, columns and filters and no SQL text. A tool that takes a
statement is ``execute_sql``, whatever the statement: checking its type is never the control.
Every statement may spend warehouse credits, so every tool is ``metered_provider``.
"""

from __future__ import annotations

from functools import partial

from ._raw import DESTRUCTIVE, EXTERNAL, IDEMPOTENT, READ, oauth_connector, probe
from ._raw import tool as _tool

_TAGGED = probe(
    "list_query_history",
    "query tag",
    "A query with the tag finished successfully.",
    "The history covers the whole time since the intent was recorded, its reporting delay has "
    "passed, and no query has the tag.",
)

tool = partial(_tool, cost="metered_provider")
write = partial(tool, probe=_TAGGED)

ENTRY = oauth_connector(
    "snowflake",
    "Snowflake",
    (
        tool("select_rows", "SELECT columns of a table with filters and a limit.", READ),
        tool("show_objects", "SHOW databases, schemas, tables or warehouses.", READ),
        tool("describe_object", "DESCRIBE a table or view.", READ),
        tool("list_query_history", "List past queries, by query tag if given.", READ),
        write("upsert_scratch_rows", "Upsert keyed rows into a scratch schema.", IDEMPOTENT),
        write("insert_rows", "INSERT rows into a shared table.", EXTERNAL),
        write(
            "execute_sql",
            "Execute any SQL statement.",
            READ,
            IDEMPOTENT,
            EXTERNAL,
            DESTRUCTIVE,
            floor=READ,
            generic=True,
        ),
        write("create_object", "Run DDL that creates or replaces an object.", DESTRUCTIVE),
        write("alter_object", "Run DDL that alters an object.", DESTRUCTIVE),
        write("drop_object", "Run DDL that drops an object.", DESTRUCTIVE),
        write("delete_rows", "DELETE rows of a table.", DESTRUCTIVE),
        write("update_rows", "UPDATE rows of a table.", DESTRUCTIVE),
        write("merge_rows", "MERGE rows into a table.", DESTRUCTIVE),
        write("copy_into", "COPY INTO a table or stage.", DESTRUCTIVE),
        write("grant_privilege", "Grant a privilege to a role.", DESTRUCTIVE),
        write("revoke_privilege", "Revoke a privilege from a role.", DESTRUCTIVE),
        write("resize_warehouse", "Change the size of a warehouse.", DESTRUCTIVE),
    ),
)
