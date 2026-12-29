"""Command line: build the index, run the MCP server, search, or check log privacy."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

from .index import build_index
from .records import validate_records
from .search import search

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
# Any port: an SSH tunnel to the private service may listen on another local port.
LOOPBACK_HOST_PATTERNS = ("127.0.0.1:*", "localhost:*", "[::1]:*")
LOOPBACK_ORIGIN_PATTERNS = ("http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*")


def local_transport_security(environ=None):
    """Host and Origin checks for `serve --transport http` without --auth or --gateway.

    The SDK turns them on only when the bind address is loopback; here they are on for any
    bind address. Hosts: BRAIN_MCP_ALLOWED_HOSTS when set (comma-separated, as in gateway
    mode), otherwise loopback on any port. Origins: loopback only. Raises ValueError on a
    host list that is set but empty.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    from .gateway import ALLOWED_HOSTS_VAR

    environ = os.environ if environ is None else environ
    raw = environ.get(ALLOWED_HOSTS_VAR)
    if raw is None:
        hosts = list(LOOPBACK_HOST_PATTERNS)
    else:
        hosts = [item.strip() for item in raw.split(",") if item.strip()]
        if not hosts:
            raise ValueError(f"{ALLOWED_HOSTS_VAR} is empty: every request would be refused")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=list(LOOPBACK_ORIGIN_PATTERNS),
    )


def public_transport_security(public_url: str):
    """Host and Origin checks for `serve --auth`: only the host and origin of --public-url."""
    from urllib.parse import urlsplit

    from mcp.server.transport_security import TransportSecuritySettings

    parts = urlsplit(public_url)
    if not parts.hostname:
        raise ValueError("--public-url has no host")
    host = parts.netloc.lower()
    hosts = [host] if parts.port is not None else [host, f"{host}:*"]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=[f"{parts.scheme}://{host}"],
    )


def _report(records: Path, show_paths: bool) -> int:
    """Print a validation summary. Returns the number of invalid records.

    By default only fixed error codes and counts are printed: file names can be
    sensitive and this output may end up in server logs (ADR 007). Non-fatal codes
    (`invalid_attachment`, ADR 018) are listed but do not count as invalid records.
    """
    valid, errors = validate_records(records)
    fatal = [error for error in errors if error.fatal]
    print(f"valid: {len(valid)}  invalid: {len(fatal)}", file=sys.stderr)
    for code, count in sorted(Counter(e.code for e in errors).items()):
        print(f"  {code}: {count}", file=sys.stderr)
    if show_paths:
        for error in errors:
            print(f"  - {_printable(str(error))}", file=sys.stderr)
    return len(fatal)


def _printable(text: str) -> str:
    """`text` on one line of valid UTF-8. A byte that is not UTF-8 in a name becomes `\\xe9`."""

    def escaped(char: str) -> str:
        if char.isprintable():
            return char
        if "\udc80" <= char <= "\udcff":  # how Python keeps a byte it cannot decode
            return f"\\x{ord(char) - 0xDC00:02x}"
        return char.encode("unicode_escape").decode("ascii")

    return "".join(map(escaped, text))


def _build(records: Path, db: Path, show_paths: bool = False, semantic=None) -> int:
    if _report(records, show_paths):
        print("BUILD_FAILED: index not changed", file=sys.stderr)
        return 1
    if semantic is None:
        count = build_index(records, db)
    else:
        from .refresh import report_embedding

        try:
            count = build_index(records, db, semantic, on_embed=report_embedding)
        except Exception as error:  # noqa: BLE001 - the model runtime; class name only
            print(f"BUILD_FAILED: semantic {type(error).__name__}, index not changed", file=sys.stderr)
            return 1
    print(f"indexed {count} records", file=sys.stderr)
    return 0


def _add_semantic_options(parser: argparse.ArgumentParser) -> None:
    """--semantic off|on and its settings (docs/adr/024-hybrid-search-and-answer-evaluation.md)."""
    from .semantic import DEFAULT_FLOOR, DEFAULT_FUSION, FUSION_MODES, MODEL_DIR_ENV

    parser.add_argument(
        "--semantic",
        choices=["off", "on"],
        default="off",
        help="hybrid search with a local embedding model; off (default) is keyword search only",
    )
    parser.add_argument(
        "--semantic-floor",
        type=float,
        default=DEFAULT_FLOOR,
        help=f"minimum cosine similarity of a vector-only result (default {DEFAULT_FLOOR})",
    )
    parser.add_argument(
        "--semantic-fusion",
        choices=FUSION_MODES,
        default=DEFAULT_FUSION,
        help=f"how the keyword and vector lists are merged (default {DEFAULT_FUSION})",
    )
    parser.add_argument(
        "--model-dir",
        type=Path,
        help=f"local model directory (default: ${MODEL_DIR_ENV} or the image's copy)",
    )


def _semantic_or_none(args: argparse.Namespace):
    """The semantic config, None with --semantic off, or False after printing a fixed error."""
    from .semantic import SemanticError

    try:
        return _semantic(args)
    except (SemanticError, ValueError) as error:
        print(f"error: semantic: {error}", file=sys.stderr)
        return False


def _semantic(args: argparse.Namespace):
    """None with --semantic off. Raises SemanticError with a fixed message."""
    if args.semantic != "on":
        return None
    from .semantic import load_default

    config = load_default(args.model_dir, floor=args.semantic_floor, fusion=args.semantic_fusion)
    print(
        f"semantic: on, model {config.embedder.model_id}, fusion {config.fusion}, "
        f"floor {config.floor}",
        file=sys.stderr,
    )
    return config


def _parse_domains(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    from .records import DOMAINS

    domains = [d.strip() for d in raw.split(",") if d.strip()]
    unknown = sorted(set(domains) - DOMAINS)
    if unknown:
        raise ValueError(f"unknown domain(s): {', '.join(unknown)}")
    return domains


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="personal-brain")
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build", help="rebuild the index from a records directory")
    build.add_argument("--records", type=Path, required=True)
    build.add_argument("--db", type=Path, required=True)
    build.add_argument("--show-paths", action="store_true", help="name invalid files (local use only)")
    _add_semantic_options(build)

    check_records = sub.add_parser("validate", help="validate records without building")
    check_records.add_argument("--records", type=Path, required=True)
    check_records.add_argument("--show-paths", action="store_true", help="name invalid files (local use only)")

    serve = sub.add_parser("serve", help="run the MCP server")
    serve.add_argument("--db", type=Path, required=True)
    serve.add_argument("--records", type=Path, help="rebuild the index from here before serving")
    serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument(
        "--domains",
        help="comma-separated scope, e.g. 'training'; default: all domains",
    )
    serve.add_argument(
        "--auth",
        action="store_true",
        help="enable the public authorization server (refuses to start if settings are missing)",
    )
    serve.add_argument(
        "--gateway",
        action="store_true",
        help=(
            "serve behind mcp-gateway on internal HTTP; every MCP request needs the gateway's "
            "signed assertion (ADR 021). Not with --auth. With --writable, --uploads and "
            "--public-url it also serves the file routes /upload/ and /download/ (ADR 022)"
        ),
    )
    serve.add_argument("--auth-db", type=Path, help="SQLite file for tokens and clients")
    serve.add_argument("--public-url", help="public issuer and resource base URL, no trailing slash")
    serve.add_argument(
        "--writable",
        action="store_true",
        help="register the write tools; --records must be a writable Git repository (ADR 017)",
    )
    serve.add_argument(
        "--uploads",
        type=Path,
        help="staging folder for originals, outside the repository; required with --writable --auth",
    )
    _add_semantic_options(serve)

    migrate = sub.add_parser(
        "migrate-attachments", help="fill 'attachments' from the Obsidian links (one commit)"
    )
    migrate.add_argument("--records", type=Path, required=True)
    migrate.add_argument("--dry-run", action="store_true", help="print counts only, change nothing")

    find = sub.add_parser("search", help="search the index and print JSON")
    find.add_argument("--db", type=Path, required=True)
    find.add_argument("query")
    find.add_argument("--limit", type=int, default=5)
    find.add_argument("--domain")

    run_eval = sub.add_parser("eval", help="run the retrieval evaluation")
    run_eval.add_argument("--cases", type=Path, required=True)
    run_eval.add_argument("--records", type=Path, required=True)
    run_eval.add_argument("--markdown", type=Path, help="write the summary table here")
    run_eval.add_argument("--json", type=Path, help="write the full report here")
    _add_semantic_options(run_eval)
    run_eval.add_argument("--min-mrr", type=float, help="also fail when the MRR is lower")
    run_eval.add_argument(
        "--min-paraphrases",
        help="also fail when fewer paraphrase cases pass, as a share of them, e.g. 2/3",
    )

    answers = sub.add_parser("answer-eval", help="run the answer evaluation, level 1 (ADR 024)")
    answers.add_argument("--answers", type=Path, required=True)
    answers.add_argument("--records", type=Path, required=True)
    answers.add_argument("--json", type=Path, help="write the full report here")
    _add_semantic_options(answers)

    check = sub.add_parser("check-logs", help="verify that query terms never reach the logs")
    check.add_argument("--url", required=True, help="MCP endpoint, e.g. http://127.0.0.1:8000/mcp")
    source = check.add_mutually_exclusive_group(required=True)
    source.add_argument("--log-file", type=Path)
    source.add_argument("--logs-command", help='e.g. "docker logs personal-brain"')

    from .auth.cli import add_auth_parser

    add_auth_parser(sub)

    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to a legacy code page

    semantic = None
    if args.command in ("build", "eval", "answer-eval"):
        semantic = _semantic_or_none(args)
        if semantic is False:
            return 1

    if args.command == "build":
        return _build(args.records, args.db, args.show_paths, semantic)

    if args.command == "validate":
        return 1 if _report(args.records, args.show_paths) else 0

    if args.command == "auth":
        from .auth.cli import run_auth_command

        return run_auth_command(args)

    if args.command == "migrate-attachments":
        return _migrate(args.records, args.dry_run)

    if args.command == "serve":
        gateway_config = None
        if args.gateway:
            # Refused before the index build or any server object exists (ADR 021).
            try:
                gateway_config = _gateway_config(args)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
        if args.writable and args.records is None:
            print("error: --writable requires --records", file=sys.stderr)
            return 1
        if args.writable and args.auth and args.uploads is None:
            print("error: --writable with --auth requires --uploads", file=sys.stderr)
            return 1
        if (
            args.writable
            and args.transport == "http"
            and not args.auth
            and not args.gateway
            and args.host not in LOOPBACK_HOSTS
        ):
            print(
                "error: --writable over HTTP without --auth only listens on 127.0.0.1 or localhost",
                file=sys.stderr,
            )
            return 1
        local_security = None
        if args.transport == "http" and not args.auth and not args.gateway:
            try:
                local_security = local_transport_security()
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
        semantic = _semantic_or_none(args)  # after the flag checks, before the index build
        if semantic is False:
            return 1
        refresher = None
        if args.records is not None:
            refresher = _first_index(args.records, args.db, semantic)
            if refresher is None:
                return 1
        try:
            domains = _parse_domains(args.domains)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

        writer = _writer(args, refresher)
        if gateway_config is not None:
            return _serve_gateway(args, domains, refresher, writer, *gateway_config, semantic=semantic)
        if args.auth:
            return _serve_public(args, domains, refresher, writer, semantic=semantic)
        from .server import create_server

        server = create_server(args.db, domains, refresher=refresher, writer=writer, semantic=semantic)
        if args.transport == "http":
            server.run(
                "streamable-http", host=args.host, port=args.port, transport_security=local_security
            )
        else:
            server.run()
        return 0

    if args.command == "eval":
        import tempfile

        from .evaluation import (
            apply_write_cases,
            evaluate,
            gate_failures,
            is_passing,
            load_cases,
            to_markdown,
        )

        cases = load_cases(args.cases)
        with tempfile.TemporaryDirectory() as tmp:
            records = args.records
            if any(
                key in case for case in cases for key in ("add_entry", "attach_to", "track")
            ):
                # Write cases run on a temporary copy, never on the given folder (ADR 017).
                records = apply_write_cases(args.records, cases, Path(tmp))
            db = Path(tmp) / "eval.db"
            if _build(records, db, semantic=semantic) != 0:
                return 1
            report = evaluate(db, cases, semantic=semantic)
        summary = to_markdown(report)
        print(summary)
        # Failures list case ids and reason codes only, never queries or record content.
        for failure in report["failures"]:
            tag = "FAIL" if failure["gating"] else "info"
            print(f"{tag} {failure['id']}: {', '.join(failure['reasons'])}")
        if args.markdown:
            args.markdown.write_text(summary, encoding="utf-8")
        if args.json:
            args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")
        try:
            gates = gate_failures(report, args.min_mrr, args.min_paraphrases)
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        for gate in gates:
            print(f"GATE {gate}")
        return 0 if is_passing(report) and not gates else 1

    if args.command == "answer-eval":
        import tempfile

        from .answer_eval import evaluate_answers, load_answers
        from .answer_eval import is_passing as answers_pass
        from .answer_eval import to_markdown as answers_markdown

        questions = load_answers(args.answers)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "answers.db"
            if _build(args.records, db, semantic=semantic) != 0:
                return 1
            report = evaluate_answers(db, questions, semantic=semantic)
        print(answers_markdown(report))
        # Question ids and reason codes only, never a question or record content.
        for failure in report["failures"]:
            tag = "FAIL" if failure["gating"] else "info"
            print(f"{tag} {failure['id']}: {', '.join(failure['reasons'])}")
        if args.json:
            args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return 0 if answers_pass(report) else 1

    if args.command == "check-logs":
        from .logcheck import run_check

        def read_logs() -> str:
            if args.log_file is not None:
                return args.log_file.read_text(encoding="utf-8", errors="replace")
            done = subprocess.run(
                args.logs_command, shell=True, capture_output=True, text=True, check=True
            )
            return done.stdout + done.stderr

        leaks = run_check(args.url, read_logs)
        if leaks:
            print(f"FAIL: {len(leaks)} query term(s) found in the logs", file=sys.stderr)
            return 1
        print("PASS: no query terms found in the logs")
        return 0

    domains = [args.domain] if args.domain else None
    results = search(args.db, args.query, args.limit, domains)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


def _migrate(records: Path, dry_run: bool) -> int:
    """Counts only: names are never printed (ADR 012, ADR 018)."""
    from .gitrepo import GitError
    from .migrate import plan_migration, run_migration

    if dry_run:
        counts = plan_migration(records).counts()
    else:
        try:
            counts = run_migration(records)
        except (GitError, OSError, ValueError):
            print("MIGRATION_FAILED: nothing changed", file=sys.stderr)
            return 1
    for name, value in counts.items():
        print(f"{name}: {value}")
    return 0


def _first_index(records: Path, db: Path, semantic=None):
    """Index the valid records at start (ADR 027). Returns the refresher, or None without any index.

    When the rebuild fails, the last good index keeps serving rather than going down (ADR 012).
    The refresher then knows that it is out of date, says so and tries again.
    """
    from .refresh import IndexRefresher

    try:
        _report(records, show_paths=False)
    except Exception as error:  # noqa: BLE001 - only a summary: it never stops the start
        print(f"SUMMARY_FAILED: {type(error).__name__}", file=sys.stderr)
    refresher = IndexRefresher(records, db, semantic=semantic)
    if refresher.rebuild():
        print(f"indexed {refresher.indexed_count} records", file=sys.stderr)
        return refresher
    print("BUILD_FAILED: index not changed", file=sys.stderr)
    if not db.exists():
        return None
    print("SERVING_PREVIOUS_INDEX", file=sys.stderr)
    return refresher


def _writer(args: argparse.Namespace, refresher):
    """The writer, only with --writable."""
    if not args.writable:
        return None
    from .events import configure_event_logging
    from .writes import Writer

    configure_event_logging()
    return Writer(args.records, refresher)


def _gateway_config(
    args: argparse.Namespace,
) -> tuple[list[bytes], list[str], str, str | None]:
    """Check the flags, then read keys, allowed hosts, audience and, with --uploads, the
    uploads pepper from the environment.

    Raises ValueError with a fixed message that never carries a key or the pepper.
    """
    from .gateway import (
        KeyConfigError,
        http_settings,
        keys_from_env,
        uploads_pepper_from_env,
    )

    if args.auth:
        raise ValueError("--gateway and --auth are mutually exclusive")
    if args.transport != "http":
        raise ValueError("--gateway requires --transport http")
    if (args.uploads is None) != (not args.public_url):
        raise ValueError(
            "--gateway takes --uploads and --public-url together: the file links point at "
            "the public URL and the files wait in the uploads folder (ADR 022)"
        )
    if args.uploads is not None and not args.writable:
        raise ValueError("--gateway with --uploads requires --writable")
    if args.public_url and not args.public_url.startswith("https://"):
        raise ValueError("--public-url must start with https://")
    try:
        keys = keys_from_env(os.environ)
        pepper = uploads_pepper_from_env(os.environ) if args.uploads is not None else None
    except KeyConfigError as exc:
        raise ValueError(f"refusing to start the gateway mode: {exc}") from None
    allowed, audience = http_settings(args.port, os.environ)
    return keys, allowed, audience, pepper


def _serve_gateway(
    args: argparse.Namespace,
    domains: list[str] | None,
    refresher,
    writer,
    keys: list[bytes],
    allowed_hosts: list[str],
    audience: str,
    pepper: str | None,
    semantic=None,
) -> int:
    """Stateless internal HTTP behind mcp-gateway (ADR 021).

    With --uploads, also the file routes, the only public paths of this service (ADR 022).
    """
    from .gateway import build_files_app, build_gateway_app
    from .server import create_server

    uploads = files_app = None
    options: dict = {}
    if pepper is not None:
        try:
            options = proxy_options(os.environ)  # the rate limit must see the client
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        from .events import set_ref_key
        from .uploads import PurgeScheduler, UploadStore

        set_ref_key(pepper)  # log refs are an HMAC of the id, as on brain-public (ADR 017)
        uploads = UploadStore(args.uploads, pepper)
        writer.uploads = uploads
        PurgeScheduler(uploads).start()  # hourly clean-up of unclaimed originals
        files_app = build_files_app(uploads, writer.root)
    server = create_server(
        args.db,
        domains,
        refresher=refresher,
        writer=writer,
        uploads=uploads,
        public_url=args.public_url if uploads is not None else None,
        gateway=True,
        semantic=semantic,
    )
    app = build_gateway_app(server, keys, allowed_hosts, audience, files_app=files_app)
    print(
        f"personal-brain: gateway mode, port {args.port}, {len(allowed_hosts)} allowed hosts, "
        f"{'writable' if writer is not None else 'read-only'}, gateway assertion required"
        f"{', file routes on' if files_app is not None else ''}",
        file=sys.stderr,
    )
    import uvicorn

    # One worker: the jti cache lives in memory. No access log: no URL reaches the logs.
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        access_log=False,
        log_level="warning",
        workers=1,
        **options,
    )
    return 0


def _serve_public(
    args: argparse.Namespace, domains: list[str] | None, refresher=None, writer=None, semantic=None
) -> int:
    from .auth.app import build_authenticated_server, wrap_app
    from .auth.config import load_auth_config, missing_auth_settings
    from .auth.logging import configure_auth_logging

    if args.transport != "http":
        print("error: --auth requires --transport http", file=sys.stderr)
        return 1
    missing = missing_auth_settings(public_url=args.public_url, auth_db=args.auth_db)
    if missing:
        print("error: --auth is missing: " + ", ".join(missing), file=sys.stderr)
        return 1
    try:
        options = proxy_options(os.environ)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    try:
        security = public_transport_security(args.public_url)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    config = load_auth_config(public_url=args.public_url, auth_db=args.auth_db)
    uploads = None
    if writer is not None:
        from .events import set_ref_key
        from .uploads import PurgeScheduler, UploadStore

        set_ref_key(config.token_pepper)  # log refs are an HMAC of the id (ADR 017, pedido 032)
        uploads = UploadStore(args.uploads, config.token_pepper)
        writer.uploads = uploads
        PurgeScheduler(uploads).start()  # hourly clean-up of unclaimed originals
    server, provider = build_authenticated_server(
        args.db, config, domains, refresher=refresher, writer=writer, uploads=uploads, semantic=semantic
    )
    app = wrap_app(
        server.streamable_http_app(host=args.host, transport_security=security),
        config.token_pepper,
        provider.store,
    )
    import uvicorn

    configure_auth_logging()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", **options)
    return 0


def proxy_options(environ) -> dict:
    """uvicorn options for the proxy in front of the public service.

    Without FORWARDED_ALLOW_IPS nothing changes. With it, X-Forwarded-For is trusted from
    those addresses only, so the rate limit sees the client and not the proxy. Never `*`.
    """
    value = (environ.get("FORWARDED_ALLOW_IPS") or "").strip()
    if not value:
        return {}
    if "*" in value:
        raise ValueError("FORWARDED_ALLOW_IPS must list the proxy address, never '*'")
    return {"proxy_headers": True, "forwarded_allow_ips": value}


if __name__ == "__main__":
    raise SystemExit(main())
