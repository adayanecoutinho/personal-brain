#!/usr/bin/env python3
"""Fail if the Brain deploy layout is wrong for the chosen stage.

Stages:
  private-only  Stage A. No Brain service (brain-*) may have proxy labels.
  public        Default. brain-public needs proxy labels and --auth; brain-private
                must not have proxy labels.

In both stages, brain-private must not run with --writable, and every mount except
its index (/data/index) must be read-only (docs/adr/017-writes-from-chat.md). Only
brain-public writes, and brain-gateway when it runs with --writable.

brain-gateway is optional (docs/adr/021-gateway-backend-mode.md). When present it must
run with --gateway, never with --auth or --uploads, and have no proxy labels and no
published ports. Its records are read-only unless it runs with --writable.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    print("error: PyYAML is required", file=sys.stderr)
    sys.exit(2)

PROXY_HINTS = ("traefik.", "caddy.", "coolify.proxy")
PRIVATE_SERVICE = "brain-private"
PUBLIC_SERVICE = "brain-public"
GATEWAY_SERVICE = "brain-gateway"
BRAIN_PREFIX = "brain-"
STAGES = ("private-only", "public")


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]


def _command(service: dict) -> str:
    parts = _as_list(service.get("command")) + _as_list(service.get("entrypoint"))
    # docker compose may use a string or a list
    raw = service.get("command")
    if isinstance(raw, list):
        return " ".join(str(p) for p in raw)
    if isinstance(raw, str):
        return raw
    return " ".join(parts)


def _labels(service: dict) -> list[str]:
    labels = service.get("labels") or []
    if isinstance(labels, dict):
        return [f"{k}={v}" for k, v in labels.items()]
    return [str(item) for item in labels]


def _has_proxy_labels(service: dict) -> bool:
    text = " ".join(_labels(service)).lower()
    return any(hint in text for hint in PROXY_HINTS)


# The only path brain-private may write: its own index, which is derived data.
PRIVATE_WRITABLE_TARGETS = ("/data/index",)


def _writable_mounts(service: dict) -> list[str]:
    """Targets mounted read-write, other than the private index."""
    found: list[str] = []
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            target = str(volume.get("target") or "")
            read_only = bool(volume.get("read_only"))
        else:
            parts = str(volume).split(":")
            if len(parts) == 1:
                target, read_only = parts[0], False  # anonymous volume
            else:
                target = parts[1]
                read_only = len(parts) >= 3 and "ro" in parts[2].split(",")
        if not read_only and target not in PRIVATE_WRITABLE_TARGETS:
            found.append(target)
    return found


def check_private_stays_read_only(compose: dict) -> list[str]:
    service = (compose.get("services") or {}).get(PRIVATE_SERVICE) or {}
    errors: list[str] = []
    if "--writable" in _command(service):
        errors.append(f"{PRIVATE_SERVICE} must not run with --writable")
    for target in _writable_mounts(service):
        errors.append(f"{PRIVATE_SERVICE} must mount {target} read-only (:ro)")
    return errors


def _records_writable(service: dict) -> bool:
    return "/data/records" in _writable_mounts(service)


def check_gateway(compose: dict) -> list[str]:
    """brain-gateway, when present: internal only, signed identity, no public route."""
    service = (compose.get("services") or {}).get(GATEWAY_SERVICE)
    if service is None:
        return []
    command = _command(service).split()
    errors: list[str] = []
    if "--gateway" not in command:
        errors.append(f"{GATEWAY_SERVICE} must run with --gateway")
    for flag in ("--auth", "--uploads", "--public-url"):
        if flag in command:
            errors.append(f"{GATEWAY_SERVICE} must not run with {flag}")
    if _has_proxy_labels(service):
        errors.append(f"{GATEWAY_SERVICE} must not have proxy labels")
    if service.get("ports"):
        errors.append(f"{GATEWAY_SERVICE} must not publish ports")
    if _records_writable(service) and "--writable" not in command:
        errors.append(f"{GATEWAY_SERVICE} must mount /data/records read-only without --writable")
    return errors


def check_private_only(compose: dict) -> list[str]:
    services = compose.get("services") or {}
    errors: list[str] = []
    if PRIVATE_SERVICE not in services:
        errors.append(f"missing service: {PRIVATE_SERVICE}")
    for name, service in services.items():
        if name.startswith(BRAIN_PREFIX) and _has_proxy_labels(service or {}):
            errors.append(f"{name} must not have proxy labels in stage private-only")
    return errors + check_private_stays_read_only(compose) + check_gateway(compose)


def _environment(service: dict) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, dict):
        return {str(k): "" if v is None else str(v) for k, v in env.items()}
    pairs = (str(item).split("=", 1) for item in env)
    return {pair[0]: pair[1] if len(pair) > 1 else "" for pair in pairs}


def warnings(compose: dict, stage: str = "public") -> list[str]:
    """Problems that do not fail the check but weaken the deploy."""
    if stage != "public":
        return []
    public = (compose.get("services") or {}).get(PUBLIC_SERVICE)
    if public is None:
        return []
    if not _environment(public).get("FORWARDED_ALLOW_IPS", "").strip():
        message = (
            f"{PUBLIC_SERVICE} does not set FORWARDED_ALLOW_IPS: behind the proxy every client "
            "shares one rate limit bucket (docs/deploy-oauth.md, section 3)"
        )
        return [message]
    return []


def check(compose: dict, stage: str = "public") -> list[str]:
    if stage == "private-only":
        return check_private_only(compose)
    if stage != "public":
        raise ValueError(f"unknown stage: {stage}")
    services = compose.get("services") or {}
    errors: list[str] = []
    if PRIVATE_SERVICE not in services:
        errors.append(f"missing service: {PRIVATE_SERVICE}")
    else:
        if _has_proxy_labels(services[PRIVATE_SERVICE]):
            errors.append(f"{PRIVATE_SERVICE} must not have proxy labels")
    if PUBLIC_SERVICE not in services:
        errors.append(f"missing service: {PUBLIC_SERVICE}")
    else:
        public = services[PUBLIC_SERVICE]
        if "--auth" not in _command(public):
            errors.append(f"{PUBLIC_SERVICE} must run with --auth")
        if not _has_proxy_labels(public):
            errors.append(f"{PUBLIC_SERVICE} must have proxy labels")
    return errors + check_private_stays_read_only(compose) + check_gateway(compose)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="check-deploy")
    parser.add_argument(
        "compose_file",
        nargs="?",
        type=Path,
        default=Path("docker-compose.example.yml"),
    )
    parser.add_argument(
        "--stage",
        choices=STAGES,
        default="public",
        help="private-only: no Brain service on the proxy; public: brain-public on the proxy with --auth",
    )
    args = parser.parse_args(argv)
    compose = yaml.safe_load(args.compose_file.read_text(encoding="utf-8"))
    errors = check(compose, args.stage)
    for item in warnings(compose, args.stage):
        print(f"WARN: {item}", file=sys.stderr)
    if errors:
        for item in errors:
            print(f"FAIL: {item}", file=sys.stderr)
        return 1
    print(f"PASS: deploy layout looks correct (stage {args.stage})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
