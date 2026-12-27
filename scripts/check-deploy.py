#!/usr/bin/env python3
"""Fail if the Brain deploy layout is wrong for the chosen stage.

Stages:
  gateway       Default, the layout in production (docs/adr/026-retire-brain-public-and-brain-private.md).
                Needs brain-gateway. Refuses brain-public, any Brain service with --auth,
                and proxy labels on any other brain-* service.
  public        The mode with its own login. brain-public needs proxy labels and --auth.
  private-only  No route is open yet. Needs a Brain service without a login, or
                brain-public with --auth. No brain-* service may have proxy labels.

In every stage, a service without a login has no proxy labels, no --writable, no shared
network namespace, no port published outside the loopback address, and every mount
except its index (/data/index) is read-only (docs/adr/017-writes-from-chat.md). These
rules apply to brain-private and to any service, whatever its name, that runs
`personal-brain serve` over HTTP without --gateway or --auth, or the image's default
command.

A Brain service (brain-*, or any whose command names personal-brain and `serve`) runs a
plain command: no shell, no script, no option from a variable. Anything else fails first,
alone, because the other rules cannot read it.

Not detected: a script file or an image that hides the command; `extends`; a renamed image
or a `build` without a command and without both Brain volumes; the image, the
program or the word `serve` taken from a variable. Run the script on the output of
`docker compose config`, which resolves `extends` and the variables.

brain-gateway, when present, must run with --gateway, never with --auth, publish no ports
and share no network namespace (docs/adr/021-gateway-backend-mode.md). Its records are
read-only unless it runs with --writable. With --uploads
(docs/adr/022-attachments-through-the-gateway.md) it also needs --writable and
--public-url, its own uploads volume, and it may have Traefik labels whose router rules
cover only the file routes, PathPrefix(`/upload/`) and PathPrefix(`/download/`), never
/mcp. Without --uploads it has no proxy labels.
"""

from __future__ import annotations

import argparse
import ipaddress
import re
import sys
from itertools import pairwise
from pathlib import Path

try:
    import yaml
except ImportError:
    print("error: PyYAML is required", file=sys.stderr)
    sys.exit(2)

PROXY_HINTS = ("traefik.", "caddy.", "coolify.proxy")
# caddy-docker-proxy: `caddy`, `caddy_0`, `caddy_0.reverse_proxy`.
_CADDY_KEY = re.compile(r"^caddy(_\d+)?(\.|$)")
PRIVATE_SERVICE = "brain-private"
PUBLIC_SERVICE = "brain-public"
GATEWAY_SERVICE = "brain-gateway"
BRAIN_PREFIX = "brain-"
DEFAULT_STAGE = "gateway"
STAGES = (DEFAULT_STAGE, "public", "private-only")


def _services(compose: dict) -> dict[str, dict]:
    return {str(name): service or {} for name, service in (compose.get("services") or {}).items()}


def _items(value) -> list:
    if value is None:
        return []
    return list(value) if isinstance(value, list | tuple) else [value]


# --- commands -------------------------------------------------------------------------------------

BRAIN_PROGRAMS = ("personal-brain", "personal_brain.cli")
# Every option of `personal-brain serve` (tests/test_check_deploy.py compares it with the CLI).
SERVE_OPTIONS = frozenset({
    "--auth", "--auth-db", "--db", "--domains", "--gateway", "--help", "--host", "--model-dir",
    "--port", "--public-url", "--records", "--semantic", "--semantic-floor", "--semantic-fusion",
    "--transport", "--uploads", "--writable",
})
# They take no value: argparse refuses `--auth=x`, so it never counts as `--auth`.
SERVE_FLAGS = ("--auth", "--gateway", "--writable")
VALUE_OPTIONS = SERVE_OPTIONS - {*SERVE_FLAGS, "--help"}
VARIABLE_VALUES = VALUE_OPTIONS - {"--transport"}
_SHELLS = frozenset({"sh", "bash", "dash", "ash"})
_BRAIN = re.compile(r"personal[-_]brain")
_SCRIPT = re.compile(r"[\s;&|<>()#`'\"\\]")
# In text form, only the plain `${NAME}` of Compose is accepted; the rest needs the list form.
_NOT_PLAIN_TEXT = re.compile(r"[\n;&|<>()#`'\"\\$]")
_COMPOSE_VARIABLE = re.compile(r"\$\{\w+\}")


def _command_parts(service: dict) -> list:
    """Docker runs the entrypoint followed by the command."""
    return [part for part in (service.get("entrypoint"), service.get("command")) if part]


def _words(service: dict) -> list[str]:
    """The command line: a list as it is, a text split at blanks."""
    words: list[str] = []
    for part in _command_parts(service):
        words.extend(re.findall(r"[^ \t\r\n]+", part) if isinstance(part, str) else map(str, _items(part)))
    return words


def _is_plain(service: dict) -> bool:
    """No shell, no script inside a list item, and no shell syntax in a text."""
    if any(word.rsplit("/", 1)[-1] in _SHELLS for word in _words(service)):
        return False
    for part in _command_parts(service):
        if isinstance(part, str):
            if _NOT_PLAIN_TEXT.search(_COMPOSE_VARIABLE.sub("", part.strip())):
                return False
        elif any(_BRAIN.search(str(item)) and _SCRIPT.search(str(item)) for item in _items(part)):
            return False
    return True


def _has_variable_option(words: list[str]) -> bool:
    """A `$` anywhere but in the value of an option that takes one; --transport must be literal."""
    for previous, word in pairwise(["", *words]):
        option = word.partition("=")[0]
        if "$" in word and not {previous, option} & VARIABLE_VALUES:
            return True
    return False


def check_commands(compose: dict) -> list[str]:
    """A Brain service runs a plain command. The check refuses a script instead of reading it."""
    errors: list[str] = []
    for name, service in _services(compose).items():
        words = _words(service)
        text = " ".join(words)
        serves = _BRAIN.search(text) and re.search(r"\bserve\b", text)
        if not name.startswith(BRAIN_PREFIX) and not serves:
            continue
        if not _is_plain(service) or (serves and _serve_arguments(service) is None):
            errors.append(
                f"{name} must run personal-brain serve as a plain command, without a shell: "
                "the check cannot read a script (use the list form)"
            )
        elif _has_variable_option(words):
            errors.append(f"{name} must not take an option, or the value of --transport, from a variable")
    return errors


def _serve_arguments(service: dict) -> list[str] | None:
    """The arguments of `personal-brain serve`, None if the command is another one."""
    words = _words(service)
    for index, (program, action) in enumerate(pairwise(words)):
        if program.rsplit("/", 1)[-1] in BRAIN_PROGRAMS and action == "serve":
            return _options(words[index + 2:])
    return None


def _arguments(name: str, service: dict) -> list[str]:
    """Arguments of the Brain server, `--option=value` split in two.

    Empty for other people's services: their `--auth` or `--writable` means something else.
    A brain-* service whose command is not recognized gives its whole command line.
    """
    arguments = _serve_arguments(service)
    if arguments is None:
        return _options(" ".join(_words(service)).split()) if name.startswith(BRAIN_PREFIX) else []
    return arguments


def _options(words: list[str]) -> list[str]:
    """`--option=value` as two words. The value is blank, so it never counts as an option."""
    found: list[str] = []
    for word in words:
        option, equals, value = word.partition("=")
        split = equals and option.startswith("--") and option not in SERVE_FLAGS
        found.extend([option, value if option == "--transport" else ""] if split else [word])
    return found


def check_abbreviations(name: str, service: dict) -> list[str]:
    """argparse accepts `--writ` for `--writable`, which would escape the other rules."""
    errors = []
    for word in _serve_arguments(service) or []:
        option = word.partition("=")[0]
        if len(option) > 2 and option.startswith("--") and option not in SERVE_OPTIONS and any(
            known.startswith(option) for known in SERVE_OPTIONS
        ):
            errors.append(f"{name} must not abbreviate options: {option}")
    return errors


def check_values(name: str, service: dict) -> list[str]:
    """`--model-dir --gateway`: argparse refuses it, so that `--gateway` must not count."""
    return [
        f"{name} must give {option} a value: the next word is an option"
        for option, value in pairwise(_arguments(name, service))
        if option in VALUE_OPTIONS and value.startswith("--")
    ]


# --- labels ---------------------------------------------------------------------------------------


def _labels(service: dict) -> list[str]:
    labels = service.get("labels") or []
    if isinstance(labels, dict):
        return [f"{k}={v}" for k, v in labels.items()]
    return [str(item) for item in labels]


def _is_proxy_key(key: str) -> bool:
    lowered = key.strip().lower()
    return any(hint in lowered for hint in PROXY_HINTS) or bool(_CADDY_KEY.match(lowered))


def _has_proxy_labels(service: dict) -> bool:
    labels = _labels(service)
    text = " ".join(labels).lower()
    return any(hint in text for hint in PROXY_HINTS) or any(
        _is_proxy_key(label.partition("=")[0]) for label in labels
    )


# --- mounts, ports and network --------------------------------------------------------------------

# The only path a service without a login may write: its own index, which is derived data.
PRIVATE_WRITABLE_TARGETS = ("/data/index",)
_VARIABLE = re.compile(r"\$\{[^}]*\}")
_SHARED_NETWORK = re.compile(r"^(host$|service:|container:)")


def _fields(text: str) -> str:
    """`${NAME:-default}` as one plain word, so its colon does not split the field."""
    return _VARIABLE.sub(lambda match: match.group().replace(":", "_"), text)


def _mounts(service: dict) -> list[tuple[str, str, bool]]:
    """(source, target, read_only) of each volume."""
    found = []
    for volume in _items(service.get("volumes")):
        if isinstance(volume, dict):
            source, target = str(volume.get("source") or ""), str(volume.get("target") or "")
            read_only = bool(volume.get("read_only"))
        else:
            parts = _fields(str(volume)).split(":")
            if len(parts) == 1:
                source, target, read_only = "", parts[0], False  # anonymous volume
            else:
                source, target = parts[0], parts[1]
                read_only = len(parts) >= 3 and "ro" in parts[2].split(",")
        found.append((source, target.rstrip("/") or target, read_only))
    return found


def _writable_mounts(service: dict) -> list[str]:
    """Targets mounted read-write, other than the index."""
    return [
        target for _source, target, read_only in _mounts(service)
        if not read_only and target not in PRIVATE_WRITABLE_TARGETS
    ]


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:  # no address, a name or a variable: not known to be loopback
        return False


def _open_ports(service: dict) -> list[str]:
    """Published ports not bound to a loopback address. Without an address, Docker uses all."""
    found = []
    for port in _items(service.get("ports")):
        if isinstance(port, dict):
            host = str(port.get("host_ip") or "")
            shown = str(port.get("published") or port.get("target") or "?")
        else:
            shown = str(port)
            fields = _fields(shown).rsplit(":", 2)  # address (may be IPv6), host port, container port
            host = fields[0] if len(fields) == 3 else ""
        if not _is_loopback(host):
            found.append(shown)
    return found


def _shares_network(service: dict) -> bool:
    return bool(_SHARED_NETWORK.match(str(service.get("network_mode") or "")))


# --- services without a login ---------------------------------------------------------------------


def _runs_image_default(service: dict) -> bool:
    """No command, on the Brain image: its default is `serve --transport http`, no login."""
    if _words(service):
        return False
    image = str(service.get("image") or "").rsplit("/", 1)[-1].partition("@")[0].partition(":")[0]
    targets = {target for _source, target, _read_only in _mounts(service)}
    return image == "personal-brain" or {"/data/records", "/data/index"} <= targets


def is_without_login(name: str, service: dict) -> bool:
    if name == PRIVATE_SERVICE or _runs_image_default(service):
        return True
    words = _serve_arguments(service) or []
    http = any(pair == ("--transport", "http") for pair in pairwise(words))
    return http and "--gateway" not in words and "--auth" not in words


def check_without_login(name: str, service: dict) -> list[str]:
    errors: list[str] = []
    if _has_proxy_labels(service):
        errors.append(f"{name} must not have proxy labels: it runs without a login")
    if "--writable" in " ".join(_words(service)):  # any mention, also inside another word
        errors.append(f"{name} must not run with --writable")
    for target in _writable_mounts(service):
        errors.append(f"{name} must mount {target} read-only (:ro)")
    for port in _open_ports(service):
        errors.append(f"{name} must publish port {port} on a loopback address only")
    if _shares_network(service):
        errors.append(f"{name} must not share a network namespace (network_mode)")
    return errors


def _records_writable(service: dict) -> bool:
    return "/data/records" in _writable_mounts(service)


# --- brain-gateway --------------------------------------------------------------------------------

# The only path matchers a brain-gateway router may use (ADR 022). The trailing slash matters:
# PathPrefix(`/upload`) would also match /uploadx.
FILE_PATH_MATCHERS = frozenset({"PathPrefix(`/upload/`)", "PathPrefix(`/download/`)"})
_HOST_MATCHER = re.compile(r"^Host\(`[^`]+`\)&&")
_ROUTER_LABEL = re.compile(r"^traefik\.http\.routers\.(?P<name>[^.=]+)\.(?P<option>.+)$")
# Middlewares that rewrite the path could map a file path onto /mcp.
REWRITE_MIDDLEWARES = ("stripprefix", "stripprefixregex", "replacepath", "replacepathregex", "addprefix")


def _files_only_rule(rule: str) -> bool:
    """`[Host(`h`) && ] PathPrefix(`/upload/`) [|| PathPrefix(`/download/`)]`, parentheses optional."""
    text = "".join(rule.split())
    if "/mcp" in text:
        return False
    text = _HOST_MATCHER.sub("", text, count=1)
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    alternatives = text.split("||")
    return bool(text) and all(item in FILE_PATH_MATCHERS for item in alternatives)


def _label_pairs(service: dict) -> list[tuple[str, str]]:
    pairs = []
    for label in _labels(service):
        key, _, value = label.partition("=")
        pairs.append((key.strip(), value.strip()))
    return pairs


def check_gateway_files_route(service: dict) -> list[str]:
    """Proxy labels of brain-gateway with --uploads: Traefik routers for the file routes only."""
    errors: list[str] = []
    # Every router named in a label; a router without a rule gets Traefik's default rule,
    # a Host match that covers every path, /mcp included.
    routers: dict[str, str | None] = {}
    for key, value in _label_pairs(service):
        lowered = key.lower()
        if not _is_proxy_key(lowered):
            continue
        if not lowered.startswith("traefik."):
            errors.append(f"{GATEWAY_SERVICE} may only have Traefik labels for the file routes")
        elif lowered.startswith(("traefik.tcp.", "traefik.udp.")):
            errors.append(f"{GATEWAY_SERVICE} may only have HTTP routers for the file routes")
        elif lowered.startswith("traefik.http.middlewares.") and any(
            f".{name}." in lowered for name in REWRITE_MIDDLEWARES
        ):
            errors.append(f"{GATEWAY_SERVICE} must not rewrite the path of the file routes")
        else:
            match = _ROUTER_LABEL.match(key)
            if match:
                routers.setdefault(match["name"], None)
                if match["option"] == "rule":
                    routers[match["name"]] = value
    if not routers:
        errors.append(f"{GATEWAY_SERVICE} proxy labels need a router rule for the file routes")
    for name, rule in sorted(routers.items()):
        if rule is None:
            errors.append(
                f"{GATEWAY_SERVICE} router {name} has no rule: Traefik's default rule would "
                "cover /mcp"
            )
        elif not _files_only_rule(rule):
            errors.append(
                f"{GATEWAY_SERVICE} router rules may only cover PathPrefix(`/upload/`) and "
                "PathPrefix(`/download/`), never /mcp"
            )
    return errors


def check_gateway(compose: dict) -> list[str]:
    """brain-gateway, when present: signed identity on /mcp; public only for the file routes."""
    services = _services(compose)
    service = services.get(GATEWAY_SERVICE)
    if service is None:
        return []
    command = _arguments(GATEWAY_SERVICE, service)
    uploads = "--uploads" in command
    errors: list[str] = []
    if "--gateway" not in command:
        errors.append(f"{GATEWAY_SERVICE} must run with --gateway")
    if "--auth" in command:
        errors.append(f"{GATEWAY_SERVICE} must not run with --auth")
    if uploads and "--writable" not in command:
        errors.append(f"{GATEWAY_SERVICE} with --uploads must run with --writable")
    if uploads != ("--public-url" in command):
        errors.append(f"{GATEWAY_SERVICE} takes --uploads and --public-url together")
    if _has_proxy_labels(service):
        if uploads:
            errors.extend(check_gateway_files_route(service))
        else:
            errors.append(f"{GATEWAY_SERVICE} must not have proxy labels without --uploads")
    if service.get("ports"):
        errors.append(f"{GATEWAY_SERVICE} must not publish ports")
    if _shares_network(service):
        errors.append(f"{GATEWAY_SERVICE} must not share a network namespace (network_mode)")
    if _records_writable(service) and "--writable" not in command:
        errors.append(f"{GATEWAY_SERVICE} must mount /data/records read-only without --writable")
    if _uploads_volumes(service) & _uploads_volumes(services.get(PUBLIC_SERVICE) or {}):
        errors.append(f"{GATEWAY_SERVICE} must not share the /data/uploads volume of {PUBLIC_SERVICE}")
    return errors


def _uploads_volumes(service: dict) -> set[str]:
    return {source for source, target, _ro in _mounts(service) if target == "/data/uploads" and source}


# --- stages ---------------------------------------------------------------------------------------


def _check_every_stage(compose: dict) -> list[str]:
    errors: list[str] = []
    for name, service in _services(compose).items():
        errors.extend(check_abbreviations(name, service))
        errors.extend(check_values(name, service))
        if is_without_login(name, service):
            errors.extend(check_without_login(name, service))
    return errors + check_gateway(compose)


def check_gateway_stage(compose: dict) -> list[str]:
    services = _services(compose)
    errors: list[str] = []
    if GATEWAY_SERVICE not in services:
        errors.append(
            f"missing service: {GATEWAY_SERVICE} (for a layout without it, use --stage public or "
            "--stage private-only)"
        )
    for name, service in services.items():
        if name == GATEWAY_SERVICE:
            continue
        if name == PUBLIC_SERVICE:
            errors.append(f"{name} is not part of this layout: use --stage public")
        elif "--auth" in _arguments(name, service):
            errors.append(f"{name} must not run with --auth in this layout: use --stage public")
        if (
            name.startswith(BRAIN_PREFIX)
            and _has_proxy_labels(service)
            and not is_without_login(name, service)  # has its own message
        ):
            errors.append(f"{name} must not have proxy labels in stage gateway")
    return errors


def check_public(compose: dict) -> list[str]:
    services = _services(compose)
    if PUBLIC_SERVICE not in services:
        return [f"missing service: {PUBLIC_SERVICE}"]
    errors: list[str] = []
    public = services[PUBLIC_SERVICE]
    if "--auth" not in _arguments(PUBLIC_SERVICE, public):
        errors.append(f"{PUBLIC_SERVICE} must run with --auth")
    if not _has_proxy_labels(public):
        errors.append(f"{PUBLIC_SERVICE} must have proxy labels")
    return errors


def check_private_only(compose: dict) -> list[str]:
    services = _services(compose)
    errors: list[str] = []
    public_ready = "--auth" in _arguments(PUBLIC_SERVICE, services.get(PUBLIC_SERVICE) or {})
    if not public_ready and not any(is_without_login(*item) for item in services.items()):
        errors.append(
            f"missing service: {PRIVATE_SERVICE}, another service without a login, or "
            f"{PUBLIC_SERVICE} with --auth"
        )
    for name, service in services.items():
        if (
            name.startswith(BRAIN_PREFIX)
            and _has_proxy_labels(service)
            and not is_without_login(name, service)  # has its own message
        ):
            errors.append(f"{name} must not have proxy labels in stage private-only")
    return errors


STAGE_CHECKS = {
    "gateway": check_gateway_stage,
    "public": check_public,
    "private-only": check_private_only,
}


def _environment(service: dict) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, dict):
        return {str(k): "" if v is None else str(v) for k, v in env.items()}
    pairs = (str(item).split("=", 1) for item in env)
    return {pair[0]: pair[1] if len(pair) > 1 else "" for pair in pairs}


def warnings(compose: dict, stage: str = DEFAULT_STAGE) -> list[str]:
    """Problems that do not fail the check but weaken the deploy."""
    if stage == "private-only":
        return []
    services = _services(compose)
    found: list[str] = []
    if stage == "gateway":
        found.extend(
            f"{name} runs without a login: it is not part of the production layout (ADR 026)"
            for name, service in services.items()
            if is_without_login(name, service)
        )
    public = services.get(PUBLIC_SERVICE)
    if public is not None and not _environment(public).get("FORWARDED_ALLOW_IPS", "").strip():
        found.append(
            f"{PUBLIC_SERVICE} does not set FORWARDED_ALLOW_IPS: behind the proxy every client "
            "shares one rate limit bucket (docs/deploy-oauth.md, section 3)"
        )
    gateway = services.get(GATEWAY_SERVICE)
    if (
        gateway is not None
        and "--uploads" in _arguments(GATEWAY_SERVICE, gateway)
        and not _environment(gateway).get("FORWARDED_ALLOW_IPS", "").strip()
    ):
        found.append(
            f"{GATEWAY_SERVICE} does not set FORWARDED_ALLOW_IPS: behind the proxy every client "
            "of the file routes shares one rate limit bucket (docs/deploy-gateway.md)"
        )
    return found


def check(compose: dict, stage: str = DEFAULT_STAGE) -> list[str]:
    if stage not in STAGE_CHECKS:
        raise ValueError(f"unknown stage: {stage}")
    # The other rules read the commands, so they only run when every command can be read.
    return check_commands(compose) or STAGE_CHECKS[stage](compose) + _check_every_stage(compose)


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
        default=DEFAULT_STAGE,
        help=(
            "gateway (default): brain-gateway, no other login; public: brain-public on the proxy "
            "with --auth; private-only: no Brain service on the proxy"
        ),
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
