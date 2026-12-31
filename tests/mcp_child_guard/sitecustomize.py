"""Test only: the loopback rule of ``test_platform_agent_mcp_e2e.py``, inside the MCP child.

That test puts this directory first on the child's ``PYTHONPATH``, so the interpreter imports this
module before any server code. An audit hook sees every ``connect`` and ``connect_ex``, whoever
makes it. The log named by ``TESSERA_TEST_CHILD_GUARD_LOG`` gets one ``loaded <pid>`` line, which
proves the rule was in force, and one ``escaped <pid> <address>`` line per refused connection.
"""

import os
import socket
import sys

_LOG = os.environ["TESSERA_TEST_CHILD_GUARD_LOG"]


def _record(line):
    with open(_LOG, "a", encoding="utf-8") as log:
        log.write(line + "\n")


def _loopback_only(event, args):
    if event != "socket.connect":
        return
    sock, address = args
    if sock.family != socket.AF_UNIX and address[0] not in ("127.0.0.1", "::1"):
        _record(f"escaped {os.getpid()} {address!r}")
        raise AssertionError(f"non-loopback connection to {address}")


sys.addaudithook(_loopback_only)
_record(f"loaded {os.getpid()}")
