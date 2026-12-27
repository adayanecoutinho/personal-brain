# 021. Gateway backend mode with signed identity

- **Status:** Accepted, amended by [ADR 022](022-attachments-through-the-gateway.md) (with `--uploads`, the attachment tools and the public file routes) and [ADR 026](026-retire-brain-public-and-brain-private.md) (`brain-public` is no longer the running rollback)
- **Date:** 2026-12-10
- **Amends:** [ADR 015](015-oauth-with-github-login.md) (a second way in, next to the OAuth service), [ADR 017](017-writes-from-chat.md) (a second service may write)
- **Builds on:** [ADR 007](007-no-content-in-logs.md) (no content in logs), [ADR 011](011-domains-and-scopes.md) (domains and scopes), [ADR 018](018-attachments.md) (attachments)
- **External references:** mcp-gateway ADR 002 (scopes per backend, checked twice), ADR 004 (public names) and ADR 005 (identity assertion to backends); the training backend's ADR 0012 (the first backend that checks the assertion)

## Context

One connector in Claude should reach both the training data and the Brain. The MCP gateway is a separate service on the same host. It does the OAuth login and sends each call to a backend on an internal Docker network. The training backend already sits behind it.

The Brain has its own public service today (`brain-public`, `serve --auth`, ADR 015). To join the gateway it needs an internal HTTP endpoint. Two rules come with that:

- **Never trust the internal network.** A process on that network must not get records only because it can reach the port.
- **Never accept the client's OAuth token.** The MCP specification forbids passing it through. The gateway sends a short signed assertion instead (gateway ADR 005).

The Brain gates every tool by domain, and every write by a write scope (ADR 011, ADR 017). That gating must keep working when the caller is the gateway.

## Decision

### 1. A new flag, `serve --transport http --gateway`

- **Stateless Streamable HTTP at `/mcp`**, with JSON responses (`stateless_http=True`, `json_response=True`). One uvicorn worker, no access log, log level `warning`.
- **DNS rebinding protection stays on**, with explicit allowed hosts from `BRAIN_MCP_ALLOWED_HOSTS` (comma-separated). If the variable is unset, the default is `127.0.0.1:<port>,localhost:<port>`. A list that is set but empty refuses to start.
- **Before the identity check**, the service refuses:
  - an HTTP method other than `POST`: 405 `method_not_allowed`;
  - a body over 4 MiB: 413 `body_too_large`;
  - anything but one JSON-RPC message, a batch included: 400 `invalid_request`.
- Every error body is `{"error": "<code>"}`.
- **Refused at start, with a clear message:**
  - `--gateway` with `--auth`: mutually exclusive;
  - `--gateway` with `--uploads` or `--public-url`: the gateway mode has no public route;
  - `--gateway` without `--transport http`.
- The `--auth` path is unchanged.

### 2. The assertion check

The verifier is a port of the training backend's `mcp_identity.py`. It uses the standard library only (`src/personal_brain/gateway.py`).

- **Header:** `X-Gateway-Assertion: base64url(payload).base64url(HMAC-SHA256(key, payload))`, without padding.
- **Exact bytes.** The HMAC covers the exact decoded payload bytes, so any key order is accepted. The gateway signs compact JSON in insertion order (`v`, `iss`, `aud`, `sub`, `scopes`, `iat`, `exp`, `jti`, `method`, `name`). The training ADR 0012 says sorted keys; the verifier does not depend on either.
- **Fields:**
  - `v` = 1 and `iss` = `mcp-gateway`;
  - `aud` = `brain`, overridable with `BRAIN_MCP_AUDIENCE`;
  - `exp − iat` of 60 seconds at most, with 30 seconds of clock skew;
  - `jti`, kept in an in-memory cache until it expires, so a replay is refused;
  - `method`, and `name` for `tools/call`, `prompts/get` (`params.name`) and `resources/read` (`params.uri`). They must match the JSON-RPC body, and the `Mcp-Method` and `Mcp-Name` headers when present.
- **Keys:** `BRAIN_GATEWAY_HMAC_KEY` and, during a rotation, `BRAIN_GATEWAY_HMAC_KEY_PREVIOUS`. Each is base64url (padding optional) of at least 32 bytes. Without a valid current key the service does not start. The message names the variable and never prints the value. All keys are checked in constant time, so the timing does not tell which one matched.
- **Refusal codes, in this order** (gateway ADR 005):

  | # | Code | Status | When |
  |---|---|---|---|
  | 1 | `identity.missing` | 401 | no header |
  | 2 | `identity.bad_signature` | 401 | no key matches, undecodable, wrong `v` or `iss` |
  | 3 | `identity.wrong_audience` | 401 | `aud` is not the Brain's |
  | 4 | `identity.expired` | 401 | lifetime over 60 s, `exp ≤ iat`, or outside the window with 30 s of skew |
  | 5 | `identity.wrong_call` | 401 | `method` or `name` differ from the body or the headers |
  | 6 | `identity.replayed` | 401 | `jti` already seen inside its window, or empty |
  | 7 | `identity.insufficient_scope` | 403 | no `brain:<domain>:read` for a known domain |

- **Two differences from the training backend:**
  - **Any domain read scope passes the door.** The Brain has several domains, so the check accepts any `brain:<domain>:read` instead of one fixed scope. A write scope alone is not enough.
  - **The scopes and `sub` reach the tools.** The middleware puts them in a contextvar for the request. `_effective_request_domains`, `_effective_write_domains` and `_subject` in `server.py` read that contextvar in gateway mode, as they read the OAuth token with `--auth`. So per-domain reads and write gating work from the assertion, and the gateway's check is repeated here (gateway ADR 002, defense in depth). The assertion narrows `--domains` and never widens it. Without a verified identity the tools see no domain at all; they never fall back to the local defaults.

### 3. Tools in this mode

- **Read:** `search`, `read_entry`, `open_items`.
- **Write, only with `--writable`:** `add_entry`, `confirm_entry`, `track_items`, `set_item_status`.
- **Not exposed:** `create_upload_link`, `create_download_link`, `attach_to_entry`. Their links need a public route, and this service has none. The `add_entry` description does not name them in this mode.
- The gateway gives these tools public names with the `brain_` prefix (gateway ADR 004). The Brain keeps its own names.

### 4. Healthcheck

- `GET /health` answers 405 in this mode, like any other `GET`.
- **The healthcheck is a `POST /mcp` without the header. It must answer 401** (`identity.missing`), which proves that the app and its identity check are up. The example compose file overrides the image healthcheck with that request.

### 5. Transition from `brain-public`

- **`brain-public` stays as the rollback** until writes through the gateway are validated. Rolling back the gateway mode means stopping `brain-gateway`. `brain-public` is not touched.
- **Attachments stay out of the gateway for now.** Uploading and opening originals still go through `brain-public`.
- **OAuth fixes go to both repositories while both exist.** A fix to the Brain's authorization server (ADR 015, ADR 016) is also checked against the gateway's own authorization server (gateway ADR 006), and the other way round.
- **Two writers for a while.** With `--writable` on both services, `brain-public` and `brain-gateway` write the same data repository. The write lock is a file in the repository's `.git` folder (ADR 017). It serializes the two processes only because they share the same volume on the same host. Do not run the two writers on different hosts.

### 6. Test vectors

- The training backend's published vector (aud `training`, key ASCII `fictional-test-key-for-adr-0012!`) gives the same signature here (`1YjTd0AF3zyWehFI2dcxdNXW41XfWIgkSkWEv6HRcH0`). The Brain refuses it with `identity.wrong_audience`, which also shows that the signature is checked first.
- **Brain vector** (fictional key, also in `tests/test_gateway.py`):
  - key: the ASCII bytes `fictional-brain-key-for-adr-021!`;
  - payload bytes, in the gateway's insertion order: `{"v":1,"iss":"mcp-gateway","aud":"brain","sub":"example-client","scopes":["brain:health:read","brain:training:read"],"iat":1800000000,"exp":1800000060,"jti":"example-jti-1","method":"tools/list"}`;
  - signature part: `HDSC51XyDD1vYtQnyebm9nqoVZ_Px5Qow3r8ezb801o`;
  - the same fields with sorted keys give the signature part `otcBFh5ExdCF2Cq5KG8XZtlDMsrd4Chz5ota8PUPVkQ`, and the verifier accepts both.

## Alternatives considered

- **Move `brain-public` behind the gateway in one step.** Simpler to describe, but there is no rollback while gateway writes are new. Rejected for now.
- **Expose attachments through the gateway.** The links point at the Brain's public origin. Through the gateway they would need a public route on this service, or a proxied route on the gateway. Left for a later ADR.
- **Reuse the SDK's `auth_context_var` with a synthetic access token.** It would avoid touching `server.py`, but it would make an assertion look like an OAuth token to any code that reads it. A separate contextvar keeps the two paths apart.
- **A shared `jti` cache.** Not needed with one worker. A second worker would need one.

## Consequences

- The gateway must match:
  - `aud` = `brain`;
  - one key for this backend only, given to the Brain as `BRAIN_GATEWAY_HMAC_KEY` (in the example compose file, from `${GATEWAY_KEY_BRAIN}`);
  - the scopes `brain:<domain>:read` and `brain:<domain>:write`, with write implying read;
  - the seven public names of section 3;
  - on each call, every `brain:` scope of the token, not one fixed scope, so the Brain can gate by domain;
  - for discovery at start, a `tool_scope` that is a `brain:<domain>:read` (a call without one gets 403);
  - a backend URL whose host and port are listed in `BRAIN_MCP_ALLOWED_HOSTS` (for example `http://brain-gateway:8000/mcp`), or every call gets 421.
- The gateway's own SDK client path is tested here: discovery in `auto` mode and calls with protocol `2026-07-28`, through the ASGI app.
- A bad `Host` without an assertion gets 401, not 421: the identity check runs before the SDK. With a valid assertion, a bad `Host` gets 421.
- Write events from this service carry no record reference: `TOKEN_PEPPER`, the key of those references (ADR 017), belongs to `brain-public` only.
- The deploy needs no published port and no proxy label. `scripts/check-deploy.py` checks that, and that `brain-gateway` never runs with `--auth` or `--uploads`.
