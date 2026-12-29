# Brain behind the MCP gateway

For day-to-day operation (alerts, rollback, restore) see the [runbook](runbook.md). The decisions are in [ADR 021](adr/021-gateway-backend-mode.md) and, for originals, [ADR 022](adr/022-attachments-through-the-gateway.md).

This document lists the steps that only the owner of the data can take. The code in this repository does not create networks, write secrets or change the gateway configuration.

This is the setup in production. `brain-gateway` has been the only Brain service in production since 2026-12-27, when `brain-public` and `brain-private` were retired ([ADR 026](adr/026-retire-brain-public-and-brain-private.md)). Mentions of the other two below are for an owner who also runs one of those modes ([deploy-oauth.md](deploy-oauth.md)).

`brain-gateway` is a separate container from the same image. It runs `serve --transport http --gateway --semantic on`. Its `/mcp` is reached only by the MCP gateway, on the internal Docker network that the two deployments share. It has no published port. With attachments (section 5) the reverse proxy routes its file routes, `/upload/` and `/download/`, and nothing else.

Since 2026-12-21 `brain-gateway` runs with `--semantic on`, the hybrid search of [ADR 024](adr/024-hybrid-search-and-answer-evaluation.md). The model is inside the image and runs offline, with the default floor (0.848) and fill fusion. It raises the service's memory (RSS) from about 79 MB to about 848 MB; check that the server has that much free before you deploy. To turn it off, start the service with `--semantic off` and recreate only `brain-gateway` ([runbook](runbook.md#turning-hybrid-search-off)).

## 1. Environment

| Variable | On | Value |
|---|---|---|
| `GATEWAY_KEY_BRAIN` | the deploy environment | base64url of at least 32 random bytes; the gateway signs with the same value for this backend only |
| `BRAIN_GATEWAY_HMAC_KEY` | `brain-gateway` | `${GATEWAY_KEY_BRAIN}` |
| `BRAIN_GATEWAY_HMAC_KEY_PREVIOUS` | `brain-gateway`, only during a rotation | the old key |
| `BRAIN_MCP_ALLOWED_HOSTS` | `brain-gateway` | the `Host` the gateway sends, for example `brain-gateway:8000` |
| `BRAIN_MCP_AUDIENCE` | `brain-gateway`, optional | default `brain`; it must equal the `aud` the gateway signs |
| `MCP_INTERNAL_NETWORK` | the deploy environment | the real name of the shared internal network, from `docker network ls` (default `mcp-internal`) |
| `GATEWAY_UPLOADS_PEPPER` | the deploy environment, only with attachments | at least 32 random characters; its own value, never `brain-public`'s `TOKEN_PEPPER` |
| `BRAIN_UPLOADS_PEPPER` | `brain-gateway`, only with attachments | `${GATEWAY_UPLOADS_PEPPER}` |
| `FORWARDED_ALLOW_IPS` | `brain-gateway`, only with attachments | the subnet of the network shared with the proxy, as for `brain-public` |

Generate a key once, on the server, and keep it only in the deploy environment:

```
python -c "import base64,secrets;print(base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode())"
```

Placeholders are in [.env.example](../.env.example). Never commit a real value.

The service does not start without a valid key. The message names the variable and never prints the value. The example compose file passes an empty value when `GATEWAY_KEY_BRAIN` is unset, so `brain-gateway` refuses to start.

## 2. Compose service

The layout is in `docker-compose.example.yml`, where `brain-gateway` is the only service:

- `--gateway`, never with `--auth` (the service refuses to start with it);
- the `mcp-internal` network, declared `external: true` with `name: ${MCP_INTERNAL_NETWORK}`, and, only with attachments, the network shared with the proxy;
- no `ports`; proxy labels only for the file routes, with attachments (section 5);
- its own index volume (`index-gateway`) and, with attachments, its own uploads volume (`uploads-gateway`);
- `/data/records` read-only (`:ro`) unless the service runs with `--writable`.

The example file shows the full layout, with writes and attachments. For a read-only gateway, drop `--writable`, `--uploads`, `--public-url`, the labels and the proxy network, and mount `/data/records` with `:ro`.

Check the compose you actually deploy:

```
python scripts/check-deploy.py <compose actually deployed>
```

The default stage, `gateway`, is this layout. It fails without `brain-gateway`, with `brain-public` or any other Brain service that runs `--auth`, and with proxy labels on another `brain-*` service. If you also run one of the other two modes, see [below](#running-another-mode-next-to-it).

The check fails if `brain-gateway`:

- publishes ports, shares a network namespace (`network_mode: host`, `service:...` or `container:...`), runs without `--gateway` or with `--auth`;
- runs its command through a shell, or takes an option from a variable ([how to fix it](deploy-oauth.md#the-command-of-a-brain-service));
- mounts the records read-write without `--writable`;
- runs `--uploads` without `--writable`, or `--uploads` and `--public-url` one without the other;
- has proxy labels without `--uploads`;
- mounts at `/data/uploads` the same volume as `brain-public`;
- with `--uploads`, has a router rule that covers anything but `PathPrefix(`/upload/`)` and `PathPrefix(`/download/`)` (optionally after `Host(...) &&`), names `/mcp`, names a router without a rule (Traefik's default rule covers every path), rewrites the path with a middleware, or uses a TCP, UDP or non-Traefik proxy label.

It warns when `brain-gateway` runs `--uploads` without `FORWARDED_ALLOW_IPS`.

### Running another mode next to it

Add the service to the compose file you deploy. Do not start `docker-compose.oauth.example.yml` or `docker-compose.private.example.yml` next to this one: in the same project, `--remove-orphans` would remove `brain-gateway`, and in another project `records` would be another volume.

- **With `brain-private`:** the default stage passes, with a warning that a service without a login runs. The script checks that service too ([deploy-oauth.md](deploy-oauth.md#the-service-without-a-login)).
- **With `brain-public`:** use `--stage public`. Both services write the same repository, so they must share the same volume on the same host (ADR 021, section 5). The script does not check that.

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
| `200` | **stop.** The identity check is not running. Take `brain-gateway` down (section 7) |
| no answer | the container is down, or the caller is not on the internal network |

## 4. Writes through the gateway

Start read-only. To validate writes:

1. The data repository must already be owned by uid 10001 ([deploy-oauth.md](deploy-oauth.md#one-time-ownership-change-of-the-data-repository)).
2. Add `--writable` to the `brain-gateway` command and drop `:ro` on `/data/records`.
3. Grant `brain:<domain>:write` to the gateway client on the gateway side. A write scope needs the read scope of the same domain.

In production `brain-gateway` is the only service that writes. If `brain-public` also runs, both write the same repository. The write lock is a file in its `.git` folder, so the two writers must share the same volume on the same host (ADR 021, section 5).

## 5. Attachments through the gateway

Originals can go through the gateway ([ADR 022](adr/022-attachments-through-the-gateway.md)). This needs writes (section 4) first.

1. **Pick the public host** of the file routes, `<BRAIN_FILES_HOST>`, and point its DNS at the reverse proxy. If `brain-public` also runs, use a different host.
2. **Set `GATEWAY_UPLOADS_PEPPER`** in the deploy environment. Generate it once, on the server:

   ```
   python -c "import secrets;print(secrets.token_urlsafe(32))"
   ```

3. **On `brain-gateway`:**
   - add `--uploads /data/uploads` and `--public-url https://<BRAIN_FILES_HOST>` to the command;
   - mount its own volume at `/data/uploads` (`uploads-gateway`), never `brain-public`'s;
   - set `BRAIN_UPLOADS_PEPPER: ${GATEWAY_UPLOADS_PEPPER:-}` and `FORWARDED_ALLOW_IPS`.
   The service refuses to start without a valid pepper.
4. **Proxy rule: only `/upload/` and `/download/`.** Join `brain-gateway` to the network shared with the proxy, next to `mcp-internal`, and add Traefik labels like these (placeholders):

   ```
   traefik.enable=true
   traefik.http.routers.brain-files.rule=Host(`<BRAIN_FILES_HOST>`) && (PathPrefix(`/upload/`) || PathPrefix(`/download/`))
   traefik.http.routers.brain-files.tls=true
   traefik.http.services.brain-files.loadbalancer.server.port=8000
   traefik.docker.network=<PROXY_NETWORK>
   ```

   - The trailing slashes matter.
   - Never route `/mcp`. It stays internal, and the assertion check still guards it.
   - `BRAIN_MCP_ALLOWED_HOSTS` stays the internal host only. A `/mcp` request with `<BRAIN_FILES_HOST>` gets 421.
   - If a deploy tool generates the proxy labels from a domain field, do not set a domain on `brain-gateway` there: the generated router would match every path. Run the check on the compose the tool actually deploys.
5. **Check the compose** with `python scripts/check-deploy.py <compose actually deployed>`.
6. **On the gateway side, add the three tools** with per-tool scopes, then restart the gateway:

   | Public name | Scope |
   |---|---|
   | `brain_create_upload_link` | `brain:<domain>:write` |
   | `brain_attach_to_entry` | `brain:<domain>:write` |
   | `brain_create_download_link` | `brain:<domain>:read` |

   The Brain checks the scopes again from the assertion. Upload and attach need the write scope and the read scope of the domain. A download needs the read scope.
7. **Validate from the connector:**
   - ask for an upload link and open it on the phone;
   - send a fictional PDF and say "enviei";
   - add or attach the record, then open the original with a download link.
   Also check from outside that `https://<BRAIN_FILES_HOST>/mcp` answers 404 from the proxy.

Uploads are bound to the assertion `sub`. A link created through one gateway client is claimed only with the same `sub`.

A link lives 10 minutes and a staged file 30 minutes. `personal-brain auth revoke-all` does not apply here, because this service has no auth database. To cut every link at once, take `brain-gateway` down (section 7).

## 6. Key rotation

1. Generate a new key.
2. On `brain-gateway`, set `BRAIN_GATEWAY_HMAC_KEY` to the new key and `BRAIN_GATEWAY_HMAC_KEY_PREVIOUS` to the old one. Restart it.
3. Change the gateway's key for this backend to the new one. Restart the gateway.
4. Remove `BRAIN_GATEWAY_HMAC_KEY_PREVIOUS` and restart `brain-gateway`.

## 7. Rollback

Remove the container of `brain-gateway`. Do not use `docker compose stop`: a stopped container makes the backups fail.

```
docker compose rm --stop --force brain-gateway
```

This takes the Brain offline for every MCP client, because no other service runs in production. To bring a retired service back, follow [ADR 026](adr/026-retire-brain-public-and-brain-private.md#going-back). This also takes its file routes down. The proxy then answers an error for `<BRAIN_FILES_HOST>`. On the gateway side, remove or disable the Brain backend so its tools are not listed. No named volume is deleted. The data repository keeps every commit, including the ones written through the gateway.

## 8. The studies domain and attachments together (ADR 022 and ADR 023)

[ADR 022](adr/022-attachments-through-the-gateway.md) gives `brain-gateway` the attachment tools and their file routes. [ADR 023](adr/023-studies-domain.md) adds a third domain, `studies`, written by a separate agent through the gateway. Both ship in the same image, so this is one checklist for both. Every value below is a placeholder.

### On the VPS (Infra)

Do these steps before the gateway steps. The studies client must not exist before every Brain service runs the new image.

- [ ] Rebuild the image from the merged `main` and recreate **every** Brain service that runs: `brain-gateway`, and `brain-private` and `brain-public` if you run them. They share the `records` volume, and an image from before ADR 023 reports every file under `studies/` as an invalid record. Run the private eval on the server with the new image too. The new domain needs no migration.
- [ ] If the deployed compose passes `--domains` to a service, add `studies` to the list of `brain-gateway`, and of `brain-public` if it runs and the owner wants studies from that connector. Without `--domains` a service serves every domain, studies included.
- [ ] Writes on `brain-gateway` (section 4): `--writable`, `/data/records` without `:ro`, data repository owned by uid 10001. The studies agent writes, so it cannot work through a read-only `brain-gateway`.
- [ ] Attachments on `brain-gateway` (section 5):
  - `GATEWAY_UPLOADS_PEPPER` in the deploy environment, passed as `BRAIN_UPLOADS_PEPPER`;
  - `--uploads /data/uploads` with its own volume `uploads-gateway`, and `--public-url https://<BRAIN_FILES_HOST>`;
  - `FORWARDED_ALLOW_IPS` set to the proxy network subnet;
  - DNS for `<BRAIN_FILES_HOST>` and the proxy router for `/upload/` and `/download/` only, never `/mcp`;
  - `BRAIN_MCP_ALLOWED_HOSTS` stays the internal host only.
- [ ] Run `python scripts/check-deploy.py <compose actually deployed>`.
- [ ] Healthcheck: a `POST /mcp` without the header answers `401` (section 3). From outside, `https://<BRAIN_FILES_HOST>/mcp` answers 404 from the proxy.

### On the gateway (gateway owner)

- [ ] Per-tool scopes of the Brain backend, each accepting any `brain:<domain>:...` scope, studies included:

  | Public name | Scope |
  |---|---|
  | `brain_search`, `brain_read_entry`, `brain_open_items` | `brain:<domain>:read` |
  | `brain_add_entry`, `brain_confirm_entry`, `brain_track_items`, `brain_set_item_status` | `brain:<domain>:write` |
  | `brain_create_upload_link`, `brain_attach_to_entry` | `brain:<domain>:write` |
  | `brain_create_download_link` | `brain:<domain>:read` |

- [ ] Every call still forwards every `brain:` scope of the token, not one fixed scope (ADR 021).
- [ ] A new client for the agent "Estudos e Conhecimento", for example `<studies-client-id>` with redirect URI `<agent-redirect-uri>`, granted `brain:studies:read` and `brain:studies:write` only. It must never get `brain:health:*`, `brain:training:*` or the scopes of another backend.
- [ ] Existing gateway clients do not get the studies scopes unless the owner asks for them.
- [ ] Restart the gateway.

### Checks after the change

- [ ] Attachments, with the existing client: upload a fictional PDF, add or attach it to a record, open it with a download link (section 5, step 7).
- [ ] With the studies client: `brain_add_entry` with `domain` `studies` and `event_type` `source` answers `pending` and a path under `studies/sources/`.
- [ ] With the studies client: `brain_create_upload_link` for `studies` returns a link, and for `health` answers `insufficient_scope`.
- [ ] With the studies client: `brain_read_entry` of a health or training id answers `not_found`, and `brain_add_entry` in health or training answers `insufficient_scope`.
- [ ] Use throwaway test notes and files, and remove them with a Git commit in the data repository afterwards. Never paste note content into a ticket or a log.

### Rollback

- Studies: remove the studies client on the gateway. The records already written stay in the data repository, under `studies/`, and are only readable with a studies scope.
- Attachments: section 7. Taking `brain-gateway` down also takes its file routes down, and no other service in production serves originals.
- Do not roll back to an image from before ADR 023 once a studies note exists: it reports every file under `studies/` as an invalid record. Roll back by removing the client or taking `brain-gateway` down (section 7), not by downgrading the Brain.
