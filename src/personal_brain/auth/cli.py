"""CLI: create a pre-registered client, change its scopes, and the panic-button revocation."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .scopes import ALL_SCOPES, READ_SCOPES, write_scope_without_read
from .security import digest, new_token
from .store import AuthStore

DEFAULT_UPLOADS = Path("/data/uploads")


def add_auth_parser(sub: argparse._SubParsersAction) -> None:
    auth = sub.add_parser("auth", help="manage the authorization server (public mode)")
    auth_sub = auth.add_subparsers(dest="auth_command", required=True)

    create = auth_sub.add_parser("create-client", help="register a confidential client and show its secret once")
    create.add_argument("--auth-db", type=Path, required=True)
    create.add_argument("--redirect-uri", required=True)
    create.add_argument(
        "--max-scopes",
        default=",".join(READ_SCOPES),
        help="comma-separated scopes this client may request (default: read scopes only)",
    )

    set_scopes = auth_sub.add_parser(
        "set-scopes", help="change the maximum scopes of an existing client (no new secret)"
    )
    set_scopes.add_argument("--auth-db", type=Path, required=True)
    set_scopes.add_argument("--client-id", required=True)
    set_scopes.add_argument("--max-scopes", required=True, help="comma-separated scopes")

    revoke = auth_sub.add_parser(
        "revoke-all", help="sign out every client and invalidate every upload and download link"
    )
    revoke.add_argument("--auth-db", type=Path, required=True)
    revoke.add_argument(
        "--uploads",
        type=Path,
        help=f"uploads folder (default: {DEFAULT_UPLOADS} when it holds uploads.db)",
    )


def _parse_scopes(raw: str) -> tuple[list[str], str | None]:
    scopes = list(dict.fromkeys(s.strip() for s in raw.split(",") if s.strip()))
    unknown = [s for s in scopes if s not in ALL_SCOPES]
    if unknown:
        return scopes, f"unknown scope(s): {', '.join(unknown)}"
    orphan = write_scope_without_read(scopes)
    if orphan:
        return scopes, f"write scope(s) need the matching read scope: {', '.join(orphan)}"
    if not scopes:
        return scopes, "at least one scope is required"
    return scopes, None


def _set_scopes(args: argparse.Namespace) -> int:
    """Prints only "ok": nothing about the client, and no secret is created."""
    scopes, error = _parse_scopes(args.max_scopes)
    if error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    if not AuthStore(args.auth_db).set_client_scopes(args.client_id, scopes):
        print("error: client not found", file=sys.stderr)
        return 1
    print("ok")
    return 0


def run_auth_command(args: argparse.Namespace, environ: dict[str, str] | None = None) -> int:
    import os

    if args.auth_command == "set-scopes":
        return _set_scopes(args)

    env = os.environ if environ is None else environ
    pepper = (env.get("TOKEN_PEPPER") or "").strip()
    if not pepper:
        print("error: TOKEN_PEPPER is required", file=sys.stderr)
        return 1

    store = AuthStore(args.auth_db)
    if args.auth_command == "create-client":
        scopes, error = _parse_scopes(args.max_scopes)
        if error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        client_id = new_token()
        secret = new_token()
        store.add_client(client_id, digest(pepper, secret), [args.redirect_uri], scopes)
        print(f"client_id: {client_id}")
        print(f"client_secret: {secret}")
        print("Store the secret now; it will not be shown again.", file=sys.stderr)
        return 0

    if args.auth_command == "revoke-all":
        store.revoke_all_tokens()
        print("revoked all tokens, codes and pending logins", file=sys.stderr)
        uploads_dir = args.uploads
        if uploads_dir is None and (DEFAULT_UPLOADS / "uploads.db").is_file():
            uploads_dir = DEFAULT_UPLOADS
        if uploads_dir is not None:
            from personal_brain.uploads import UploadStore

            UploadStore(uploads_dir, pepper).revoke_all()
            print("revoked all upload and download links", file=sys.stderr)
        return 0

    return 1
