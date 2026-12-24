"""Owner command line for the static tokens of MCP connections, run on the broker's host.

    python -m tessera_control.mcp_secret_cli enroll --state-dir DIR \\
        --org-id ORG --connection-id CONNECTION --secret-version 1 --stdin < token-file

The token is read from standard input or from a private file, never from an argument, so it
does not appear in the process list or shell history. Output is JSON metadata only. KEKs come
from ``mcp-secret-custody.json`` in the state directory (see ``secret_envelope``) or from
``--kek`` options. Run it as the broker's user: sealed blobs must belong to the process that
reads them. It writes no database record; a sealed blob alone grants no connection or tool.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

from .os_secret_store import MAX_SECRET_BYTES, SecretStoreError, validate_value
from .secret_envelope import (
    SERVICE_OWNER,
    EnvelopeBlobStore,
    KekKeyring,
    KeychainKekProvider,
    SecretBinding,
    SecretCustodyError,
    kek_provider,
    load_keyring,
    read_private_file,
    wipe,
)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse would repeat the offending argument, which could be a mistyped token.
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: invalid arguments; secrets are never accepted as arguments\n")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="tessera_control.mcp_secret_cli", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    def add(name: str, text: str, *, binding: bool = True, keks: bool = True):
        command = commands.add_parser(name, help=text, description=text, allow_abbrev=False)
        command.add_argument("--state-dir", type=Path, required=True)
        if binding:
            command.add_argument("--org-id", required=True)
            command.add_argument("--connection-id", required=True)
            command.add_argument(
                "--owner-principal-id",
                default=SERVICE_OWNER,
                help='the person who owns the connection, or "service" (the default)',
            )
            command.add_argument("--secret-version", type=int, required=True)
        if keks:
            command.add_argument(
                "--kek",
                action="append",
                default=[],
                metavar="ID=SOURCE[:VALUE]",
                help="keychain, systemd:NAME or file:/PATH; repeat to load an old KEK. "
                "Replaces the configured keyring; requires --active-kek",
            )
            command.add_argument("--active-kek", metavar="ID")
            command.add_argument(
                "--credentials-dir",
                type=Path,
                help="systemd credentials directory (default: $CREDENTIALS_DIRECTORY)",
            )
        return command

    enroll = add("enroll", "Seal a static token as a new secret version.")
    source = enroll.add_mutually_exclusive_group(required=True)
    source.add_argument("--stdin", action="store_true", help="read the token from standard input")
    source.add_argument(
        "--secret-file",
        type=Path,
        help="read it from an absolute path: a regular file with no group or other access",
    )
    add("inspect", "Show one sealed version's metadata; needs no KEK.", keks=False)
    add("verify", "Check that one sealed version opens; the secret is not shown.")
    add("list", "Show the metadata of every sealed version.", binding=False, keks=False)
    add("rotate-kek", "Re-wrap every blob with the active KEK.", binding=False)
    add("destroy", "Remove one sealed version; needs no KEK.", keks=False)
    purge = add("purge-orphans", "Remove versions older than --secret-version.", keks=False)
    purge.add_argument(
        "--include-newer",
        action="store_true",
        help="also remove newer versions; only when no refresh is in progress",
    )
    create = commands.add_parser(
        "create-keychain-kek",
        help="Generate a KEK inside the macOS Keychain.",
        allow_abbrev=False,
    )
    create.add_argument("--kek-id", required=True)
    return parser


def _keyring(args: argparse.Namespace) -> KekKeyring:
    if not args.kek and args.active_kek is None:
        keyring = load_keyring(args.state_dir, credentials_dir=args.credentials_dir)
        if keyring is None:
            raise SecretCustodyError("custody_unavailable", "no KEK source is configured")
        return keyring
    providers = []
    for item in args.kek:
        kek_id, _, locator = item.partition("=")
        source, separator, value = locator.partition(":")
        spec = {"source": source}
        if separator:
            spec["path" if source == "file" else "name"] = value
        providers.append(kek_provider(kek_id, spec, credentials_dir=args.credentials_dir))
    return KekKeyring(providers, args.active_kek)


def _read_secret(args: argparse.Namespace) -> bytearray:
    """The token without one trailing newline, in a buffer the caller wipes."""
    limit = MAX_SECRET_BYTES + 2
    if args.stdin:
        if sys.stdin.isatty():
            raise SecretCustodyError(
                "secret_invalid", "pipe or redirect the token; a terminal would display it"
            )
        value = bytearray()
        while len(value) <= limit and (chunk := os.read(sys.stdin.fileno(), limit)):
            value += chunk
    else:
        try:
            value = read_private_file(args.secret_file, uids={0, os.geteuid()}, limit=limit)
        except (OSError, ValueError):
            raise SecretCustodyError(
                "secret_file_unsafe",
                "the secret file must be an absolute path to a private regular file owned by "
                "root or this user, without symlinks",
            ) from None
    for ending in (b"\n", b"\r"):
        if value.endswith(ending):
            del value[-1:]
    try:
        validate_value(value)
    except SecretStoreError:
        wipe(value)
        raise SecretCustodyError(
            "secret_invalid",
            f"a token is one line of 16 to {MAX_SECRET_BYTES} bytes of UTF-8 text",
        ) from None
    return value


def _run(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    if args.command == "create-keychain-kek":
        KeychainKekProvider(args.kek_id).provision()
        return 0, {"kek_id": args.kek_id, "source": "keychain", "created": True}
    keyring = _keyring(args) if hasattr(args, "kek") else None
    store = EnvelopeBlobStore(args.state_dir, keyring)
    if args.command == "list":
        return 0, {"secrets": store.list()}
    if args.command == "rotate-kek":
        report = store.rewrap_all()
        return (1 if report.failed else 0), report.metadata()
    binding = SecretBinding(
        args.org_id, args.connection_id, args.owner_principal_id, args.secret_version
    )
    if args.command == "enroll":
        value = _read_secret(args)
        try:
            return 0, store.put(value, binding)
        finally:
            wipe(value)
    if args.command == "verify":
        metadata = store.inspect(binding)
        with store.open(binding, expected_sha256=metadata["blob_sha256"]):
            return 0, {**metadata, "opens": True}
    if args.command == "destroy":
        return 0, store.destroy(binding)
    if args.command == "purge-orphans":
        return 0, {"destroyed": store.purge_orphans(binding, include_newer=args.include_newer)}
    return 0, store.inspect(binding)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        code, result = _run(args)
    except SecretCustodyError as error:
        print(json.dumps({"error": error.code, "detail": str(error)}), file=sys.stderr)
        return 2
    except SecretStoreError as error:
        print(json.dumps({"error": "custody_unavailable", "detail": str(error)}), file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - an unexpected error's text could quote its input
        print(
            json.dumps({"error": "custody_failed", "detail": "the command did not complete"}),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return code


def _without_core_dumps() -> int:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, OSError, ValueError):
        pass  # Best effort; the command still wipes the buffers it owns.
    return main()


if __name__ == "__main__":
    raise SystemExit(_without_core_dumps())
