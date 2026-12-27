"""Deploy layout check: stages, services without a login, and the example compose files (ADR 026)."""

from __future__ import annotations

import copy
import re

import pytest
import yaml
from test_oauth import _all_examples, _load_check_deploy

from personal_brain.cli import main as brain_main

ROOT, MODULE = _load_check_deploy()
STAGES = ("gateway", "public", "private-only")
EXAMPLES = {
    "gateway": "docker-compose.example.yml",
    "public": "docker-compose.oauth.example.yml",
    "private-only": "docker-compose.private.example.yml",
}
SERVICE_FILES = {
    "brain-gateway": EXAMPLES["gateway"],
    "brain-public": EXAMPLES["public"],
    "brain-private": EXAMPLES["private-only"],
}
# brain-private and the same service under a name the script does not know.
WITHOUT_LOGIN = ("brain-private", "reader")


def _load(file):
    return yaml.safe_load((ROOT / file).read_text(encoding="utf-8"))


def _service(name):
    return copy.deepcopy(_load(SERVICE_FILES[name])["services"][name])


def _layout(*names, **extra):
    return {"services": {name: _service(name) for name in names} | extra}


def _read_only_gateway():
    """ADR 021 without the file routes: no uploads, no labels, records read-only."""
    service = _service("brain-gateway")
    for word in ("--writable", "--uploads", "/data/uploads", "--public-url", "https://files.example.invalid"):
        service["command"].remove(word)
    del service["labels"]
    service["volumes"] = ["records:/data/records:ro", "index-gateway:/data/index"]
    return service


def _public_before_its_route():
    service = _service("brain-public")
    del service["labels"]
    return service


def _stage_layout(stage, name, service):
    """A layout that passes `stage` when `service` is correct."""
    base = {
        "gateway": {"brain-gateway": _service("brain-gateway")},
        "public": {"brain-public": _service("brain-public")},
        "private-only": {"brain-gateway": _read_only_gateway()},
    }[stage]
    return {"services": base | {name: service}}


# --- examples and layouts -------------------------------------------------------------------------


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("example", STAGES)
def test_each_example_passes_in_its_own_stage_only(example, stage):
    path = str(ROOT / EXAMPLES[example])
    assert MODULE.main(["--stage", stage, path]) == (0 if example == stage else 1)


def test_each_example_has_one_service():
    for name, file in SERVICE_FILES.items():
        assert list(_load(file)["services"]) == [name]


def test_the_default_stage_is_gateway(capsys):
    assert MODULE.main([str(ROOT / EXAMPLES["gateway"])]) == 0
    assert "stage gateway" in capsys.readouterr().out
    assert MODULE.check(_layout("brain-gateway")) == []


def test_brain_private_back_next_to_the_gateway_passes_with_a_warning():
    compose = _layout("brain-gateway", "brain-private")
    assert MODULE.check(compose, "gateway") == []
    [warning] = MODULE.warnings(compose, "gateway")
    assert "brain-private runs without a login" in warning


def test_no_warning_about_an_absent_brain_private():
    assert MODULE.warnings(_layout("brain-gateway"), "gateway") == []


@pytest.mark.parametrize("names", [("brain-public",), ("brain-public", "brain-gateway")])
def test_brain_public_back_passes_in_stage_public_and_the_default_names_it(names):
    compose = _layout(*names)
    assert MODULE.check(compose, "public") == []
    assert "brain-public is not part of this layout: use --stage public" in MODULE.check(compose)


def test_brain_public_before_its_route_opens():
    compose = {"services": {"brain-public": _public_before_its_route()}}
    assert MODULE.check(compose, "private-only") == []
    assert MODULE.check(compose, "public") == ["brain-public must have proxy labels"]
    # Next to a gateway that already has its file routes, no stage passes. In stage public the
    # labels are the only failure (docs/deploy-oauth.md).
    compose["services"]["brain-gateway"] = _service("brain-gateway")
    assert MODULE.check(compose, "public") == ["brain-public must have proxy labels"]


def test_private_only_needs_a_service_and_accepts_any_without_a_login():
    missing = "missing service: brain-private, another service without a login"
    assert any(missing in e for e in MODULE.check({"services": {"brain-gateway": _read_only_gateway()}},
                                                   "private-only"))
    assert MODULE.check({"services": {"reader": _service("brain-private")}}, "private-only") == []


# --- layouts that used to pass --------------------------------------------------------------------


def _set(name, **fields):
    return lambda services: services[name].update(fields)


def _only_auth_db(services):
    services["brain-public"]["command"].remove("--auth")


def _renamed(**fields):
    return lambda services: services.update(reader=_service("brain-private") | fields)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        pytest.param(_only_auth_db, "brain-public must run with --auth", id="auth-db-alone"),
        pytest.param(_set("brain-gateway", entrypoint=["personal-brain", "serve", "--auth"]),
                     "brain-gateway must not run with --auth", id="auth-in-entrypoint"),
        pytest.param(_set("brain-private", labels=["caddy=brain.example.invalid"]),
                     "brain-private must not have proxy labels: it runs without a login", id="caddy"),
        pytest.param(_set("brain-private", labels=["caddy_0=brain.example.invalid"]),
                     "brain-private must not have proxy labels: it runs without a login", id="caddy_0"),
        pytest.param(_set("brain-private", ports=["8000:8000"]),
                     "brain-private must publish port 8000:8000 on a loopback address only", id="port"),
        pytest.param(_set("brain-private", network_mode="host"),
                     "brain-private must not share a network namespace (network_mode)",
                     id="network-private"),
        pytest.param(_set("brain-gateway", network_mode="host"),
                     "brain-gateway must not share a network namespace (network_mode)",
                     id="network-gateway"),
        pytest.param(_set("brain-gateway", volumes=["records:/data/records", "uploads:/data/uploads"]),
                     "brain-gateway must not share the /data/uploads volume of brain-public",
                     id="shared-uploads"),
        pytest.param(_renamed(labels=["traefik.enable=true"]),
                     "reader must not have proxy labels: it runs without a login", id="renamed-labels"),
        pytest.param(_renamed(ports=["8000:8000"]),
                     "reader must publish port 8000:8000 on a loopback address only", id="renamed-port"),
        pytest.param(_renamed(volumes=["records:/data/records"]),
                     "reader must mount /data/records read-only (:ro)", id="renamed-writable-mount"),
        pytest.param(_renamed(command="personal-brain serve --transport http --writable"),
                     "reader must not run with --writable", id="renamed-writable"),
        pytest.param(_set("brain-private", command="personal-brain serve --transport http --writ"),
                     "brain-private must not abbreviate options: --writ", id="abbreviated"),
    ],
)
def test_a_layout_that_used_to_pass_is_refused(change, error):
    # Stage public accepts all three services, before and after the change.
    compose = _all_examples()
    assert MODULE.check(compose, "public") == []
    change(compose["services"])
    assert error in MODULE.check(compose, "public")


# --- services without a login ---------------------------------------------------------------------

LOOPBACK = "on a loopback address only"


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("name", WITHOUT_LOGIN)
def test_a_correct_service_without_a_login_passes(name, stage):
    service = _service("brain-private")
    service["ports"] = ["127.0.0.1:8000:8000"]
    assert MODULE.check(_stage_layout(stage, name, service), stage) == []


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("name", WITHOUT_LOGIN)
@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"labels": ["traefik.enable=true"]}, "must not have proxy labels: it runs without a login"),
        ({"labels": {"caddy": "brain.example.invalid"}}, "must not have proxy labels: it runs"),
        ({"labels": ["caddy_0=brain.example.invalid"]}, "must not have proxy labels: it runs"),
        ({"labels": {"caddy_1.reverse_proxy": "x"}}, "must not have proxy labels: it runs"),
        ({"volumes": ["records:/data/records", "index:/data/index"]},
         "must mount /data/records read-only (:ro)"),
        ({"volumes": [{"type": "volume", "source": "records", "target": "/data/records"}]},
         "must mount /data/records read-only (:ro)"),
        ({"volumes": ["records:/data/records:ro", "uploads:/data/uploads"]},
         "must mount /data/uploads read-only (:ro)"),
        ({"ports": ["8000:8000"]}, LOOPBACK),
        ({"network_mode": "host"}, "must not share a network namespace"),
        ({"network_mode": "service:proxy"}, "must not share a network namespace"),
        ({"network_mode": "container:proxy"}, "must not share a network namespace"),
    ],
)
def test_a_service_without_a_login_is_checked_in_every_stage(change, error, name, stage):
    service = _service("brain-private") | change
    errors = MODULE.check(_stage_layout(stage, name, service), stage)
    assert len(errors) == 1 and errors[0].startswith(f"{name} must") and error in errors[0]


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("name", WITHOUT_LOGIN)
def test_a_service_without_a_login_never_writes(name, stage):
    service = _service("brain-private")
    service["command"].append("--writable")
    assert MODULE.check(_stage_layout(stage, name, service), stage) == [
        f"{name} must not run with --writable"
    ]


@pytest.mark.parametrize(
    "port",
    [
        "127.0.0.1:8000:8000",
        "127.0.0.1::8000",
        "127.0.0.1:8000-8005:8000-8005",
        "127.0.0.1:${PORT:-8000}:8000/tcp",
        "[::1]:8000:8000",
        "::1:8000:8000",
        {"target": 8000, "published": "8000", "host_ip": "127.0.0.1"},
        {"target": 8000, "published": "8000-8005", "host_ip": "::1"},
    ],
)
def test_loopback_ports_are_accepted(port):
    assert MODULE._open_ports({"ports": [port]}) == []


@pytest.mark.parametrize(
    "port",
    [
        8000,
        "8000",
        "8000:8000",
        "8000-8005:8000-8005",
        "0.0.0.0:8000:8000",
        "192.0.2.10:8000:8000",
        "192.0.2.10:8000-8005:8000-8005",
        "[::]:8000:8000",
        "[2001:db8::1]:8000:8000",
        "2001:db8::1:8000:8000",
        "${BIND:-127.0.0.1}:8000:8000",  # the real value is not known here
        "8000:8000/udp",
        {"target": 8000},
        {"target": 8000, "published": "8000"},
        {"target": 8000, "published": "8000-8005"},
        {"target": 8000, "published": "8000", "host_ip": "0.0.0.0"},
        {"target": 8000, "published": "8000", "host_ip": "2001:db8::1"},
    ],
)
def test_other_ports_are_refused(port):
    service = _service("brain-private") | {"ports": [port]}
    [error] = MODULE.check({"services": {"brain-private": service}}, "private-only")
    assert LOOPBACK in error


# --- detection by command -------------------------------------------------------------------------

BRAIN_VOLUMES = ["records:/data/records:ro", "index:/data/index"]


@pytest.mark.parametrize(
    "service",
    [
        {"command": ["personal-brain", "serve", "--transport", "http"]},
        {"command": "personal-brain serve --transport=http --db /data/index/index.db"},
        {"command": ["env", "HOME=/tmp", "personal-brain", "serve", "--transport", "http"]},
        {"command": "tini -- personal-brain serve --transport http"},
        {"entrypoint": ["personal-brain"], "command": ["serve", "--transport", "http"]},
        {"entrypoint": "/app/.venv/bin/personal-brain serve", "command": "--transport http"},
        {"command": "python -m personal_brain.cli serve --transport http"},
        {"command": "personal-brain serve --transport http --auth-db /data/auth/auth.db"},
        {"image": "personal-brain:local"},
        {"image": "registry.example.invalid:5000/team/personal-brain@sha256:0000"},
        {"image": "registry.example.invalid/renamed:1", "volumes": BRAIN_VOLUMES},
        {"image": "renamed", "volumes": ["${RECORDS:-/srv/r}:/data/records:ro", "index:/data/index/"]},
    ],
)
def test_a_service_without_a_login_is_found_by_its_command(service):
    assert MODULE.is_without_login("reader", service)
    service = service | {"ports": ["8000:8000"]}
    assert any(e.startswith("reader must publish port") for e in MODULE.check(_layout(reader=service)))


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize(
    "service",
    [
        {"image": "personal-brain:local", "command": "personal-brain serve --db /data/index/index.db"},
        {"image": "personal-brain:local", "command": "personal-brain build --records /r --db /i.db"},
        {"image": "personal-brain:local", "command": "personal-brain auth create-client --auth-db /a.db"},
        {"image": "backup:1", "command": "backup /data/records", "volumes": ["records:/data/records"]},
        {"image": "backup:1", "volumes": ["records:/data/records:ro"]},
        {"image": "database:16", "volumes": ["db:/var/lib/data"]},
        {"image": "database:7", "command": ["databased", "--auth", "--writ", "--transport", "http"]},
        {"image": "proxy:3", "network_mode": "host", "command": "--providers.docker=true"},
        {"image": "web:1", "labels": ["traefik.enable=true"], "command": "web serve --transport http"},
        {"image": "personal-brain-site:1"},
        {"image": "personal-brain:local", "command": ["sh", "-c", "personal-brain build --records /r --db /i.db"]},
        {"image": "web:1", "command": "sh -c 'web serve --transport http --auth; true' # $X"},
        {"image": "web:1", "command": ["web", "serve", "${MODE}", "$OPTIONS"]},
        {"build": "."},
        None,
    ],
)
def test_other_services_are_left_alone(service, stage):
    service = service and service | {"ports": ["8080:80"]}
    compose = _stage_layout(stage, "brain-private", _service("brain-private"))
    expected = MODULE.warnings(compose, stage)
    compose["services"]["other"] = service
    assert MODULE.check(compose, stage) == []
    assert MODULE.warnings(compose, stage) == expected


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("name", WITHOUT_LOGIN)
@pytest.mark.parametrize("words", [["--writ"], ["--trans", "http"], ["--trans=http"], ["--gate"]])
def test_abbreviated_options_are_refused(words, name, stage):
    service = _service("brain-private")
    service["command"].extend(words)
    option = words[0].partition("=")[0]
    assert f"{name} must not abbreviate options: {option}" in MODULE.check(
        _stage_layout(stage, name, service), stage)


def test_an_abbreviated_transport_does_not_hide_a_service():
    # `--trans http` alone is not detected as HTTP, so the abbreviation itself must fail.
    service = {"command": "personal-brain serve --trans http", "ports": ["8000:8000"]}
    assert not MODULE.is_without_login("reader", service)
    assert MODULE.check(_layout("brain-gateway", reader=service)) == [
        "reader must not abbreviate options: --trans"
    ]


def test_the_known_options_are_those_of_the_cli(capsys):
    with pytest.raises(SystemExit):
        brain_main(["serve", "--help"])
    options = capsys.readouterr().out.split("options:")[1]
    assert set(re.findall(r"^  (?:-h, )?(--[a-z-]+)", options, re.MULTILINE)) == MODULE.SERVE_OPTIONS


# --- --auth ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "service",
    [
        {"command": "personal-brain serve --transport http --auth"},
        {"command": ["personal-brain", "serve", "--transport", "http", "--auth"]},
        {"entrypoint": ["personal-brain", "serve", "--auth"], "command": ["--transport", "http"]},
        {"entrypoint": "personal-brain serve --transport http --auth"},
    ],
)
def test_the_default_stage_refuses_auth_under_any_name(service):
    for name in ("login", "brain-login", "brain-private"):
        assert f"{name} must not run with --auth in this layout: use --stage public" in MODULE.check(
            _layout("brain-gateway", **{name: service}))


def test_the_default_stage_refuses_proxy_labels_on_another_brain_service():
    service = {"image": "tool:1", "command": "tool", "labels": ["caddy=brain.example.invalid"]}
    assert MODULE.check(_layout("brain-gateway", **{"brain-tool": service})) == [
        "brain-tool must not have proxy labels in stage gateway"
    ]


def test_brain_public_needs_the_whole_auth_argument():
    compose = _layout("brain-public")
    command = compose["services"]["brain-public"]["command"]
    command.remove("--auth")  # --auth-db stays
    assert "--auth-db" in command
    assert "brain-public must run with --auth" in MODULE.check(compose, "public")
    command.append("--auth=true")  # argparse refuses it
    assert "brain-public must run with --auth" in MODULE.check(compose, "public")


def test_auth_in_the_entrypoint_counts():
    compose = _layout("brain-public")
    service = compose["services"]["brain-public"]
    service["command"].remove("--auth")
    service["entrypoint"], service["command"] = [*service["command"][:2], "--auth"], service["command"][2:]
    assert MODULE.check(compose, "public") == []
    gateway = _service("brain-gateway")
    gateway["entrypoint"], gateway["command"] = [*gateway["command"][:2], "--auth"], gateway["command"][2:]
    assert MODULE.check({"services": {"brain-gateway": gateway}}) == ["brain-gateway must not run with --auth"]


# --- brain-gateway --------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["host", "service:proxy", "container:proxy"])
def test_the_gateway_shares_no_network_namespace(mode):
    compose = _layout("brain-gateway")
    compose["services"]["brain-gateway"]["network_mode"] = mode
    assert MODULE.check(compose) == ["brain-gateway must not share a network namespace (network_mode)"]


def test_the_gateway_has_its_own_uploads_volume():
    compose = _layout("brain-gateway", "brain-public")
    volumes = compose["services"]["brain-gateway"]["volumes"]
    volumes[volumes.index("uploads-gateway:/data/uploads")] = {
        "type": "volume", "source": "uploads", "target": "/data/uploads"}
    assert MODULE.check(compose, "public") == [
        "brain-gateway must not share the /data/uploads volume of brain-public"
    ]


@pytest.mark.parametrize("label", ["caddy=files.example.invalid", "caddy_0.reverse_proxy=x"])
def test_the_gateway_file_routes_refuse_caddy_labels(label):
    compose = _layout("brain-gateway")
    compose["services"]["brain-gateway"]["labels"].append(label)
    assert MODULE.check(compose) == ["brain-gateway may only have Traefik labels for the file routes"]


@pytest.mark.parametrize("stage", ["gateway", "public"])
def test_the_gateway_route_never_covers_mcp(stage):
    compose = _stage_layout(stage, "brain-gateway", _service("brain-gateway"))
    labels = compose["services"]["brain-gateway"]["labels"]
    labels.append("traefik.http.routers.brain-files.rule=Host(`files.example.invalid`)")
    assert any("router rules may only cover" in error for error in MODULE.check(compose, stage))


def test_forwarded_ips_warning_in_the_default_stage():
    compose = _layout("brain-gateway")
    del compose["services"]["brain-gateway"]["environment"]["FORWARDED_ALLOW_IPS"]
    for stage in ("gateway", "public"):
        assert any("brain-gateway does not set FORWARDED_ALLOW_IPS" in w
                   for w in MODULE.warnings(compose, stage))


# --- plain commands -------------------------------------------------------------------------------

SERVE_HTTP = "personal-brain serve --transport http"
SCRIPTS = [
    # Arguments after a redirection, which the shell passes on.
    f"{SERVE_HTTP} 2>&1 --writable",
    f"{SERVE_HTTP} 2>&1 --writ",
    "personal-brain serve >>/tmp/l 2>&1 --transport http",
    f"{SERVE_HTTP} 2>&1 --gateway",
    f"{SERVE_HTTP} 2>&1 --auth",
    f"{SERVE_HTTP} &>/tmp/l --gateway",
    # Comments.
    f"{SERVE_HTTP} # --gateway",
    f"{SERVE_HTTP} --domains '# x' --gateway",
    # Options from a variable or a substitution.
    SERVE_HTTP + " ${X:---writable}",
    f"F=--writable; {SERVE_HTTP} $F",
    f'set -- --writable; {SERVE_HTTP} "$@"',
    f"{SERVE_HTTP} $(echo --writable)",
    f"{SERVE_HTTP} `echo --writable`",
    SERVE_HTTP + " {--writable,}",
    # Correct commands: also refused, the check does not read a script.
    f"{SERVE_HTTP} --gateway",
    f"exec {SERVE_HTTP} --auth",
    "personal-brain build --db x && exec personal-brain serve",
]
NAMES = ("brain-gateway", "brain-public", "brain-private", "brain-other", "reader")


def _refused(name):
    rule = "must run personal-brain serve as a plain command, without a shell"
    return [f"{name} {rule}: the check cannot read a script (use the list form)"]


def _from_variable(name):
    return [f"{name} must not take an option, or the value of --transport, from a variable"]


def _check_command(name, stage="gateway", **fields):
    base = _service(name) if name in SERVICE_FILES else {"image": "renamed:1"}
    return MODULE.check(_layout("brain-gateway", **{name: base | fields}), stage)


def _quote(script):
    return "'" + script.replace("'", "'\\''") + "'"


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("script", SCRIPTS)
def test_a_shell_is_refused(script, name):
    for stage in STAGES:
        assert _check_command(name, stage, command=["sh", "-c", script]) == _refused(name)
    assert _check_command(name, command=f"sh -c {_quote(script)}") == _refused(name)
    assert _check_command(name, entrypoint=["/bin/sh", "-c"], command=[script]) == _refused(name)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("command", [
    ["bash", "-c", SERVE_HTTP],
    ["/bin/dash", "-c", SERVE_HTTP],
    ["env", "A=b", "/bin/ash", "-c", SERVE_HTTP],
    ["tini", "--", "sh", "/run.sh", "personal-brain", "serve"],
    "tini -- sh /run.sh personal-brain serve",
    ["bash", "/run.sh", "personal-brain", "serve"],
    ["/usr/bin/dash", "/run.sh", "personal-brain", "serve"],
    "/bin/ash /run.sh personal-brain serve",
    ["env", "-S", SERVE_HTTP],
    ["other-shell", "-c", f"{SERVE_HTTP} --writable", "personal-brain", "serve"],
    ["busybox-shell", "-c", "personal-brain;true", "serve"],
    ["python", "-c", "from personal_brain.cli import main; main(['serve'])"],
    # Plain, but not a form the check can read.
    ["python", "-mpersonal_brain.cli", "serve", "--transport", "http"],
    ["python", "/app/src/personal_brain/cli.py", "serve", "--transport", "http"],
    ["env", "-Spersonal-brain", "serve", "--transport", "http"],
])
def test_a_shell_or_a_script_is_refused_in_any_position(command, name):
    assert _check_command(name, command=command) == _refused(name)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("syntax", [
    ";", "&&", "||", "|", "&", ">/tmp/l", "2>&1", "</dev/null", "(x", "x)", "# x", "'x'", '"x"', "`x`", "\\x",
    "\n--writable", "$X", "$$X", "$(x)", "--db ${X:---writable}",
])
def test_shell_syntax_in_a_text_command_is_refused(syntax, name):
    assert _check_command(name, command=f"{SERVE_HTTP} {syntax}") == _refused(name)


def test_every_brain_service_runs_a_plain_command():
    assert _check_command("brain-tool", command=["sh", "-c", "tool"]) == _refused("brain-tool")
    assert _check_command("brain-tool", command=["tool", "a b; c"]) == []


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("words", [
    ["${X:---writable}"], ["$X"], ["$$X"], ["$(echo --writable)"], ["--writ${X}"], ["--host", "h", "${X}"],
    ["--writable", "${X}"], ["--transport", "${T:-http}"], ["--transport=${T}"], ["--trans", "${T}"],
    ["--unknown", "${X}"],
])
def test_an_option_from_a_variable_is_refused(words, name):
    command = ["personal-brain", "serve", *words]
    assert _check_command(name, command=command) == _from_variable(name)


def test_an_option_from_a_variable_is_refused_in_a_text_command():
    assert _check_command("reader", command="personal-brain serve ${X}") == _from_variable("reader")
    assert _check_command("reader", command="${BIN} personal-brain serve") == _from_variable("reader")


@pytest.mark.parametrize("command", [
    ["--public-url", "${URL}"], ["--public-url=${URL:-https://b.example.invalid?a=b}"],
    ["--public-url", "${URL:-https://b.example.invalid?a=b}"], ["--domains", "a # b"], ["--domains", "a#b"],
    ["--domains", "x; y | z"], " --public-url ${URL} --db=${DB}\n",
])
def test_the_value_of_an_option_may_be_a_variable_or_have_blanks(command):
    serve = ["personal-brain", "serve", "--transport", "http"]
    command = SERVE_HTTP + command if isinstance(command, str) else serve + command
    service = _service("brain-private") | {"command": command}
    assert MODULE.check({"services": {"reader": service}}, "private-only") == []


def test_the_value_of_an_option_is_not_an_option():
    service = _read_only_gateway()
    service["command"] = [*SERVE_HTTP.split(), "--domains", "x --gateway"]
    assert MODULE.check({"services": {"brain-gateway": service}}) == ["brain-gateway must run with --gateway"]


NO_LOGIN_LABELS = "must not have proxy labels: it runs without a login"


def _exposed(name, stage, *words):
    """Errors of a service with proxy labels that runs over HTTP with `words`."""
    service = _service(name) if name in SERVICE_FILES else {"image": "renamed:1"}
    service |= {"command": [*SERVE_HTTP.split(), *words], "labels": ["traefik.enable=true"]}
    return MODULE.check(_stage_layout(stage, name, service), stage)


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("name", ["brain-gateway", "brain-public", "reader"])
@pytest.mark.parametrize("word", [
    "--model-dir=--gateway", "--auth-db=--gateway", "--auth-db=--auth", "--model-dir=--auth",
])
def test_a_value_after_the_equals_sign_is_not_a_login(word, name, stage):
    errors = _exposed(name, stage, word)
    assert f"{name} {NO_LOGIN_LABELS}" in errors
    if name == "brain-gateway":
        assert "brain-gateway must run with --gateway" in errors
    if name == "brain-public" and stage == "public":
        assert "brain-public must run with --auth" in errors


@pytest.mark.parametrize("stage", STAGES)
def test_a_value_after_the_equals_sign_is_not_writable(stage):
    service = _service("brain-gateway")
    service["command"][service["command"].index("--writable")] = "--model-dir=--writable"
    errors = MODULE.check(_stage_layout(stage, "brain-gateway", service), stage)
    assert "brain-gateway with --uploads must run with --writable" in errors
    assert "brain-gateway must mount /data/records read-only without --writable" in errors
    for name in ("brain-public", "reader"):  # without a login, any mention is refused
        assert f"{name} must not run with --writable" in _exposed(name, stage, "--model-dir=--writable")


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("name", ["brain-gateway", "brain-public", "reader"])
@pytest.mark.parametrize("flag", ["--gateway", "--auth", "--writable", "--uploads"])
def test_an_option_in_the_place_of_a_value_is_refused(flag, name, stage):
    error = f"{name} must give --model-dir a value: the next word is an option"
    assert error in _exposed(name, stage, "--model-dir", flag)


def test_an_option_in_the_place_of_a_value_is_refused_with_another_program():
    errors = _check_command("brain-gateway", command=["/run.sh", "--model-dir", "--gateway"])
    assert "brain-gateway must give --model-dir a value: the next word is an option" in errors


@pytest.mark.parametrize("command", [
    ["env", "ARGS=--writable", "/run.sh"], ["/run.sh", "--transport http --writable"], "/run.sh --args=--writable",
])
def test_brain_private_refuses_writable_anywhere_in_the_text(command):
    assert _check_command("brain-private", command=command) == ["brain-private must not run with --writable"]


def test_the_gateway_with_another_program_refuses_auth_anywhere_in_the_text():
    errors = _check_command("brain-gateway", command=["/run.sh", "--gateway --auth"])
    assert "brain-gateway must not run with --auth" in errors
    errors = _check_command("brain-gateway", command=["/run.sh", "--gateway", "--uploads=/data/uploads"])
    assert "brain-gateway with --uploads must run with --writable" in errors


@pytest.mark.parametrize("blank", ["\u00a0", "\u2003", "\x0b", "\x0c"])
def test_only_ascii_blanks_split_words(blank):
    word = f"a{blank}b"
    for command in (["echo", word], f"echo {word}"):
        assert _check_command("tool", command=command) == []
    service = {"command": f"{SERVE_HTTP} --domains x{blank}--gateway"}
    assert MODULE.is_without_login("reader", service)


@pytest.mark.parametrize("stage", STAGES)
def test_brain_private_is_checked_by_name_when_its_command_is_not_recognized(stage):
    service = _service("brain-private") | {
        "command": ["/run.sh"], "labels": ["traefik.enable=true"], "ports": ["8000:8000"],
        "volumes": ["records:/data/records"],
    }
    errors = MODULE.check(_stage_layout(stage, "brain-private", service), stage)
    assert "brain-private must not have proxy labels: it runs without a login" in errors
    assert "brain-private must mount /data/records read-only (:ro)" in errors
    assert any(LOOPBACK in error for error in errors)


def test_no_warnings_in_private_only():
    compose = _layout("brain-private", "brain-public", "brain-gateway")
    for service in compose["services"].values():
        service.pop("environment", None)
    assert MODULE.warnings(compose, "public")
    assert MODULE.warnings(compose, "private-only") == []
