# Brain behind the MCP gateway

For day-to-day operation (alerts, rollback, restore) see the [runbook](runbook.md). The decision is in [ADR 021](adr/021-gateway-backend-mode.md).

This document lists the steps that only the owner of the data can take. The code in this repository does not create networks, write secrets or change the gateway configuration.

`brain-gateway` is a third container from the same image. It runs `serve --transport http --gateway`. It is reached only by the MCP gateway, on the internal Docker network that the two deployments share. It has no published port and no proxy label. `brain-public` and `brain-private` do not change.

## 1. Environment

| Variable | On | Value |
|---|---|---|
| `GATEWAY_KEY_BRAIN` | the deploy environment | base64url of at least 32 random bytes; the gateway signs with the same value for this backend only |
| `BRAIN_GATEWAY_HMAC_KEY` | `brain-gateway` | `${GATEWAY_KEY_BRAIN}` |
| `BRAIN_GATEWAY_HMAC_KEY_PREVIOUS` | `brain-gateway`, only during a rotation | the old key |
| `BRAIN_MCP_ALLOWED_HOSTS` | `brain-gateway` | the `Host` the gateway sends, for example `brain-gateway:8000` |
| `BRAIN_MCP_AUDIENCE` | `brain-gateway`, optional | default `brain`; it must equal the `aud` the gateway signs |
| `MCP_INTERNAL_NETWORK` | the deploy environment | the real name of the shared internal network, from `docker network ls` (default `mcp-internal`) |

Generate a key once, on the server, and keep it only in the deploy environment:

```
python -c "import base64,secrets;print(base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode())"
```

Placeholders are in [.env.example](../.env.example). Never commit a real value.

The service does not start without a valid key. The message names the variable and never prints the value. The example compose file passes an empty value when `GATEWAY_KEY_BRAIN` is unset, so `brain-gateway` refuses to start while the other services still start.

## 2. Compose service

The layout is in `docker-compose.example.yml`, service `brain-gateway`:

- `--gateway`, never with `--auth`, `--uploads` or `--public-url` (the service refuses to start with them);
- only the `mcp-internal` network, declared `external: true` with `name: ${MCP_INTERNAL_NETWORK}`;
- no `ports`, no proxy labels;
- its own index volume (`index-gateway`);
- `/data/records` read-only (`:ro`) unless the service runs with `--writable`.

Check the compose you actually deploy:

```
python scripts/check-deploy.py <compose actually deployed>
```

The check fails if `brain-gateway` has proxy labels or ports, runs without `--gateway` or with `--auth` or `--uploads`, or mounts the records read-write without `--writable`.

## 3. Healthcheck

`GET /health` answers 405 in this mode. The image healthcheck uses it, so the example compose file overrides it.

**The check is a `POST /mcp` without the `X-Gateway-Assertion` header. It must answer 401.** That proves that the app and its identity check are up. The body is one JSON-RPC message, for example `{"jsonrpc":"2.0","id":1,"method":"ping"}`. From another container on the internal network:

```
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' http://brain-gateway:8000/mcp
```

| Answer | Meaning |
|---|---|
| `401` | healthy |
| `400` | the body was not one JSON-RPC message |
| `405` | the request was not a `POST` |
| `200` | **stop.** The identity check is not running. Stop `brain-gateway` |
| no answer | the container is down, or the caller is not on the internal network |

## 4. Writes through the gateway

Start read-only. To validate writes:

1. The data repository must already be owned by uid 10001, as for `brain-public` ([deploy-oauth.md](deploy-oauth.md#one-time-ownership-change-of-the-data-repository)).
2. Add `--writable` to the `brain-gateway` command and drop `:ro` on `/data/records`.
3. Grant `brain:<domain>:write` to the gateway client on the gateway side. A write scope needs the read scope of the same domain.

Both services then write the same repository. The write lock is a file in its `.git` folder, so the two writers must share the same volume on the same host (ADR 021, section 5).

Attachments are not available through the gateway. Originals still go through `brain-public`.

## 5. Key rotation

1. Generate a new key.
2. On `brain-gateway`, set `BRAIN_GATEWAY_HMAC_KEY` to the new key and `BRAIN_GATEWAY_HMAC_KEY_PREVIOUS` to the old one. Restart it.
3. Change the gateway's key for this backend to the new one. Restart the gateway.
4. Remove `BRAIN_GATEWAY_HMAC_KEY_PREVIOUS` and restart `brain-gateway`.

## 6. Rollback

Stop `brain-gateway`:

```
docker compose stop brain-gateway
```

`brain-public` is untouched and keeps serving the connector it already serves. On the gateway side, remove or disable the Brain backend so its tools are not listed. No volume is deleted. The data repository keeps every commit, including the ones written through the gateway.
