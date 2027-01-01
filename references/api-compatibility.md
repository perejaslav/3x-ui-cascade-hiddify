# API Compatibility

Source of truth for 3x-ui API behavior. Runtime API beats documented assumptions: before any write, probe the installed version. This reference documents the endpoint matrix, capability detection, authentication modes, and payload serialization rules.

## Version and capability matrix

| Component | Tested / pinned | Notes |
|---|---|---|
| 3x-ui | v3.13.5 (pinned Docker/CI target, 2026-12-30) | modern `/panel/api/*`, clients under `/panel/api/clients/*`; legacy `/panel/xray/*` fallback only if probed present |
| 3x-ui | v3.11.0 (earlier check) | modern Xray API; `/panel/api/clients/*` already present (`list/add/update/:email/del/:email`); bundles Xray-core v26.10.21 |
| 3x-ui | older releases (v2.x era) | legacy `/panel/xray/*` only — use fallback path |
| Xray-core | v26.12.22 (bundled with 3x-ui v3.13.5) | VLESS, Reality, xtls-rprx-vision, VLESS Encryption; FLAT VLESS outbound settings; unencrypted public VLESS/Trojan outbound rejected |
| Xray-core | v26.10.21 (bundled with 3x-ui v3.11.0) | already enforces outbound transport security (`validateOutboundTransportSecurity`); its private-IP exemption was wider |
| Xray-core | v26.10.29 (withdrawn) / v26.10.31+ | stricter Go `IsPrivate`/loopback/link-local exemption: CGNAT `100.64.0.0/10` and `198.18.0.0/15` no longer exempt (noted in 3x-ui v3.12.0 release notes) |
| Hiddify Windows | v4.1.1 (manually checked earlier) | VLESS+Reality, manual profile & share-link import |
| Hiddify Windows | v6.4.0 (2026-12-31, sing-box 1.15 core) | NOT manually verified in this project — compatibility must be checked on the client before relying on it |
| Ubuntu | 22.04, 24.04 | systemd install |
| Debian | 11, 12 | systemd install |
| Docker | ghcr.io/mhsanaei/3x-ui | test environment only |

CI pins `THREEXUI_VERSION=v3.13.5` and the metadata job verifies that this pin equals `SKILL.md` and `THREEXUI_VERSION_DEFAULT` in `tests/cascade_lib.py`.

Version numbers are hints only. A capability check always wins over a version check.

## Decision rule

```text
1. Determine 3x-ui version.
2. Probe modern API.
3. If modern API exists — use it.
4. Probe /panel/api/clients/list; if present use /panel/api/clients/*, else legacy client endpoints.
5. Legacy endpoints only as fallback.
```

**Mandatory rule:** never pick a legacy endpoint only because the version "seems old". Probe first.

## Endpoint matrix

### Xray template (outbounds, routing, general settings)

| Purpose | Modern (preferred) | Legacy (fallback) |
|---|---|---|
| Read CURRENT saved template | `POST /panel/api/xray/` (getXraySetting) | `POST /panel/xray/` |
| Fetch DEFAULT template | `GET /panel/api/xray/getDefaultJsonConfig` | `GET /panel/xray/getDefaultJsonConfig` |
| Update Xray template | `POST /panel/api/xray/update` | `POST /panel/xray/update` |
| Test an outbound | `POST /panel/api/xray/testOutbound` (form: `outbound` JSON, `mode` = `tcp`/`real`, optional `allOutbounds` JSON) | — |
| Restart Xray core | `POST /panel/api/server/restartXrayService` | panel UI / service manager (`systemctl restart x-ui`) / container restart |

**Critical read-modify-write rule (verified on v3.7.0; same API shape in v3.13.5 sources and Docker tests):** `getDefaultJsonConfig` returns the **DEFAULT** template, not the current one. Using it as the read source overwrites existing outbounds/routing on update — and as a *backup source* it stores the wrong (default) configuration instead of the production state. Always read the CURRENT template via `POST /panel/api/xray/` (getXraySetting) → response `{"obj": "<json string>"}` → parse → `obj.xraySetting` → modify → `POST .../update` with form field `xraySetting`. Backups and rollback snapshots must come from this same current-template read (see `references/security-and-rollback.md`).

### Inbounds (database objects, v3.13.5 sources)

| Purpose | Endpoint |
|---|---|
| List inbounds | `GET /panel/api/inbounds/list` |
| Get inbound | `GET /panel/api/inbounds/get/:id` |
| Create inbound | `POST /panel/api/inbounds/add` |
| Update inbound | `POST /panel/api/inbounds/update/:id` |
| Delete inbound | `POST /panel/api/inbounds/del/:id` (POST only) |

Inbound creation with a `settings.clients` array still creates those clients atomically.

### Clients (present since at least v3.11.0: `/panel/api/clients/*`; verified on v3.13.5)

`/panel/api/inbounds/addClient`, `/panel/api/inbounds/updateClient/:clientId` and `/panel/api/inbounds/delClient/:clientId` do **not** exist in v3.13.5 (nor in v3.11.0; v3.11.0 already has `/panel/api/clients/*`). Routes from `internal/web/controller/client.go` at v3.13.5:

| Purpose | Endpoint | Payload |
|---|---|---|
| List clients | `GET /panel/api/clients/list` | — |
| Get client by email | `GET /panel/api/clients/get/:email` | — |
| Add client | `POST /panel/api/clients/add` | JSON `{"client": {<model.Client fields>}, "inboundIds": [<inboundId>]}` |
| Update client | `POST /panel/api/clients/update/:email` | raw JSON client body (URL-encode email; optional `?inboundIds=`) |
| Delete client | `POST /panel/api/clients/del/:email` (DELETE also routed; POST legacy-compatible) | — |
| Attach to inbounds | `POST /panel/api/clients/:email/attach` | JSON `{"inboundIds": [<inboundId>, ...]}` |
| Detach | `POST /panel/api/clients/:email/detach` | JSON `{"inboundIds": [...]}` |

`ClientCreatePayload` in `internal/web/service/client.go` at v3.13.5: `Client`, `InboundIds`, optional `traffic`, `subIdPrefix`; omitted `enable` defaults to `true`.

The inbounds API lives under `/panel/api/inbounds/*` in both old and new versions; the Xray endpoints are the ones that moved from `/panel/xray/*` to `/panel/api/xray/*`.

## Authentication

### Option A — API token (preferred)

Configured in panel: Settings → Security → API Token. Send as a `Authorization: Bearer <token>` header (some versions also accept `Cookie` based token auth — probe). No CSRF flow needed.

```bash
curl -s -H "Authorization: Bearer $TOKEN" \
  http://HOST:PORT/panel/api/inbounds/list
```

### Option B — session login (fallback)

```bash
# 1. CSRF token (no auth needed)
CSRF=$(curl -s -c cookies.txt http://HOST:PORT/csrf-token | jq -r '.obj')

# 2. Login (field names are "username"/"password", NOT "user"/"passwd")
curl -s -b cookies.txt -c cookies.txt \
  -X POST http://HOST:PORT/login \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: $CSRF" \
  -d '{"username":"...","password":"..."}'

# 3. Re-fetch CSRF token AFTER login (it rotates) and use it with the session cookie
CSRF=$(curl -s -b cookies.txt -c cookies.txt http://HOST:PORT/csrf-token | jq -r '.obj')
curl -s -b cookies.txt -H "X-CSRF-Token: $CSRF" \
  http://HOST:PORT/panel/api/inbounds/list
```

**CSRF token rotates on login (v3.13.5).** The token fetched before `POST /login` is no longer accepted after a successful login: state-changing POSTs (`/panel/api/xray/`, `/panel/api/xray/update`, `/panel/api/clients/add`, ...) return HTTP 403 with an empty body (panel log: `CSRF validation failed`). Fetch `/csrf-token` again after login and send the new value in `X-CSRF-Token`; `Panel.login` in `tests/cascade_lib.py` does this.

### Security requirements

Never: print the token or password, save credentials into the report, write credentials into shell history, commit credentials, keep cookies/token files after work unless needed. Use `curl -H @headerfile` or environment variables instead of inline secrets where possible; delete temp files after work.

## API discovery procedure

Run on each server before the first write. Read-only except the final report.

```bash
# Full base URL = scheme + host + port + webBasePath (may be non-root, e.g. https://host:2053/secret/)
PANEL_URL="https://host:2053/secret"   # ask the user or read `x-ui settings`

# 0. Version: installed binary (path may be /usr/local/x-ui/x-ui or /app/x-ui in containers)
/usr/local/x-ui/x-ui -v 2>/dev/null || /app/x-ui -v 2>/dev/null || true

# 1. Panel reachable (webBasePath may also be inside the URL path)?
curl -s -o /dev/null -w '%{http_code}\n' "$PANEL_URL/"

# 2. AUTH FIRST: API token (Authorization: Bearer ...) or CSRF session (see Authentication).
#    checkAPIAuth hides authed routes: anonymous probes return 404 and prove NOTHING.

# 3. With credentials (AUTH header or cookie + refreshed X-CSRF-Token), probe:
for ep in /panel/api/xray/getDefaultJsonConfig /panel/xray/getDefaultJsonConfig \
          /panel/api/inbounds/list /panel/api/clients/list; do
  code=$(curl -s -o /dev/null -w '%{http_code}' $AUTH "$PANEL_URL$ep")
  echo "$ep -> $code"
done

# 6. Live apply support: after a benign template update, check whether
#    Xray picks it up without a panel restart (compare runtime state or
#    re-read the saved template + check traffic / Xray health).
```

Interpretation:

- Anonymous requests returning `404` on modern/legacy paths are expected (`checkAPIAuth`): authenticate first, then interpret probe codes.
- Authenticated `404` on modern + `200` (with `success=true`) on legacy → API mode: legacy.
- Authenticated `401/403` → credentials/permission problem; fix auth, not endpoint choice.
- `/panel/api/clients/list` returning `200` with `success=true` → client API `clients`; otherwise record `legacy` and use the client endpoints that actually exist on that panel.
- Schema mismatch (unexpected JSON shape) → treat like discovery failure: re-run discovery, do not guess.

### Discovery summary format

```text
3x-ui version: 3.13.5 (from /usr/local/x-ui/x-ui -v)
Panel base URL: https://host:2053/<webBasePath>/
API mode: modern
Client API: /panel/api/clients/*
Authentication: API token
Xray API: available
Inbound API: available
Live apply: supported / restart-on-update (probe)
Legacy fallback: not required
```

Never include secret values (tokens, passwords, cookies, keys) in the summary.

## Typed JSON vs legacy string serialization

Prefer typed payloads when the installed API accepts them:

```json
{
  "settings": { "clients": [] }
}
```

Fallback (legacy string serialization) only when required:

```json
{
  "settings": "{\"clients\":[]}"
}
```

Helper logic:

```text
prefer typed payload
↓
fallback to legacy serialization
```

Practical rule: build the payload typed; if the API responds with a parse/validate error mentioning types or encoding, re-serialize the nested fields as JSON strings and retry once. Record which mode the server accepted in the discovery summary for the rest of the session.

## Xray template update

The update endpoint expects **form-encoded** body with field `xraySetting`, not a raw JSON body:

```python
import requests, json
s = requests.Session()
# ... auth (token header or CSRF+login) ...
# 1. READ the CURRENT template (NOT getDefaultJsonConfig — that is the default)
saved = s.post(f'{BASE}/panel/api/xray/', headers=auth_headers).json()
data = json.loads(saved['obj']) if isinstance(saved['obj'], str) else saved['obj']
config = data['xraySetting']
if isinstance(config, str):
    config = json.loads(config)
# 2. modify config['outbounds'], config['routing']['rules'], metrics, ...
# 3. write back
s.post(f'{BASE}/panel/api/xray/update',
       data={'xraySetting': json.dumps(config),
             'outboundTestUrl': current_outbound_test_url},  # preserve it!
       headers=auth_headers)
```

`xrayTemplateConfig` in the `settings` table is the persisted template key (`xraySetting` is the legacy/UI name). The update endpoint's form field `outboundTestUrl` is reset to a default when sent empty — read the current value before updating and send it back unchanged.

**Pitfalls:**
- JSON body or wrong field name → `"unexpected end of JSON input"`.
- Reading via `getDefaultJsonConfig` silently discards existing outbounds/routing on the next update.
- **VLESS outbound must use flat `settings`** (Xray-core v26.12.22 `infra/conf/vless.go`):

```json
{
  "tag": "to-foreign",
  "protocol": "vless",
  "settings": {
    "address": "<foreign host>",
    "port": 22220,
    "id": "<service client UUID>",
    "encryption": "none",
    "flow": "xtls-rprx-vision"
  },
  "streamSettings": {
    "network": "tcp",
    "security": "reality",
    "realitySettings": {
      "show": false,
      "serverName": "cloudflare-dns.com",
      "publicKey": "<client publicKey from xray x25519>",
      "shortId": "<hex shortId>",
      "fingerprint": "chrome",
      "spiderX": "/"
    }
  }
}
```

  Nested `settings.vnext` is removed and rejected by the core (`VLESS outbound "settings.vnext"` error with hint to use flat settings). The 3x-ui v3.13.5 panel rewrites a pasted nested `vnext` outbound into flat form when saving (its own test `xray_setting_flat_outbounds_test.go`); the rejection comes from Xray-core at config load. For the VLESS Encryption alternative, `settings.encryption` holds the client/outbound string from the `xray vlessenc` pair and the foreign inbound `settings.decryption` holds the OTHER string; client entries in `settings.clients` have no `encryption` field.
- **Unencrypted outbound to a public address is rejected**: `validateOutboundTransportSecurity` in `infra/conf/xray.go` exists already in Xray-core v26.10.21 (3x-ui v3.11.0) and v26.12.22 (v3.13.5); the strict Go `IsPrivate`/loopback/link-local check that also rejects CGNAT `100.64.0.0/10` and `198.18.0.0/15` is in v26.10.29+ (withdrawn) / v26.10.31+ and noted in the 3x-ui v3.12.0 release notes: https://github.com/MHSanaei/3x-ui/releases/tag/v3.12.0 . Use VLESS+REALITY+`xtls-rprx-vision` (default), VLESS Encryption, or TLS.

## Inbound creation

```python
s.post(f'{BASE}/panel/api/inbounds/add', json={
  "up": 0, "down": 0, "total": 0, "remark": "from-ru",
  "enable": True, "expiryTime": 0, "listen": "", "port": 22220,
  "protocol": "vless",
  "tag": "from-ru",
  "settings": {
    "clients": [{
      "id": "<uuid>", "flow": "xtls-rprx-vision", "email": "ru-to-foreign-client",
      "limitIp": 0, "totalGB": 0, "expiryTime": 0, "enable": True,
      "tgId": 0, "subId": "<16-char-id>", "reset": 0
    }],
    "decryption": "none", "fallbacks": []
  },
  "streamSettings": {
    "network": "tcp", "security": "reality", "externalProxy": [],
    "realitySettings": {
      "show": False, "dest": "1.1.1.1:443", "xver": 0,
      "serverNames": ["cloudflare-dns.com"], "privateKey": "<server privateKey>",
      "shortIds": ["<hex shortId>"], "spiderX": "/",
      "settings": {"publicKey": "<client publicKey>", "fingerprint": "chrome", "spiderX": "/"}
    },
    "tcpSettings": {"acceptProxyProtocol": False, "header": {"type": "none"}}
  },
  "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"],
               "metadataOnly": False, "routeOnly": False},
  "allocate": {"strategy": "always", "refresh": 5, "concurrency": 3}
}, headers=auth_headers)
```

The top-level `tag` (`from-ru` / `hiddify-entry`) is explicit in the payload. After creation re-read `GET /panel/api/inbounds/get/:id` and use the actual `obj.tag` from the response (panel may normalize it); the nested `realitySettings.settings {publicKey, fingerprint, spiderX}` is required for 3x-ui to include `pbk` in generated share links. Verified on v3.7.0 and in v3.13.5 Docker tests:

- **Typed payload works**: the API accepts nested JSON objects for `settings`/`streamSettings`/`sniffing`/`allocate` (the typed-vs-string rule above), and also accepts legacy JSON-encoded strings. `list`/`get` responses return typed dicts — handle both shapes when parsing (`as_dict` helper in `tests/cascade_lib.py`).
- **`tgId` must be an int** (`0`), NOT a string — a string produces `json: cannot unmarshal string into Go struct field .0.tgId of type int64`.
- `subId` is an arbitrary string; `allocate` block is optional.
- Supported protocols: `vmess vless trojan shadowsocks wireguard hysteria http mixed tunnel` (verify against the installed version — the list changes between releases). SOCKS is NOT a standalone protocol — use `mixed` for HTTP+SOCKS.

## Client creation (v3.13.5 `/panel/api/clients/add`)

```python
s.post(f'{BASE}/panel/api/clients/add', json={
  "client": {
    "id": "<uuid>", "flow": "xtls-rprx-vision", "email": "windows-hiddify-client",
    "limitIp": 0, "totalGB": 0, "expiryTime": 0, "enable": True,
    "tgId": 0, "comment": "", "subId": "<16-char-id>", "reset": 0
  },
  "inboundIds": [<hiddify-entry inbound id>]
}, headers=auth_headers)
```

Update: `POST /panel/api/clients/update/<url-encoded-email>` with the raw JSON client body. Delete: `POST /panel/api/clients/del/<url-encoded-email>`. `tests/cascade_lib.py` implements these as `Panel.add_client / update_client / delete_client / list_clients` and the Docker suite exercises add → update → delete.

## Live apply behavior

Historical verification on v3.7.0: after `POST /panel/api/xray/update`, Xray picked the change up **without a restart** — panel logs show `Xray config changes applied through the core API, no restart needed`.

On 3x-ui v3.13.5 (`internal/web/controller/xray_setting.go`) `updateSetting` first calls `SaveXraySetting(xraySetting)`, then `SetXrayOutboundTestUrl(outboundTestUrl)` (empty ⇒ default), then — only if Xray is running — `RestartXray(false)`; a manually stopped core stays stopped. **If save succeeds and the restart returns an error, the response is `success:false` but the new template is already persisted.** There is no "restore the previous config" step in `updateSetting`. Therefore treat any error/ambiguity as: re-read the saved template, restore the pre-update snapshot, verify by re-reading and by testing/restarting Xray (`POST /panel/api/server/restartXrayService` if needed). A panel-triggered core restart on update is expected (not an agent-initiated restart). Docker negative scenario 11 and `tests/test_hardening.py` cover the failed-update-saved path.

## Future API resilience

```text
If a known endpoint returns 404/405 or schema mismatch:
do not immediately assume installation failure.
Re-run API discovery.
```

This matters for future 3x-ui releases: endpoints may move, form fields may change names, string serialization may become typed. The skill's behavior must be driven by probes, not by hardcoded expectations.
