# Cascade implementation notes

This reference is a compact summary for agents applying the `3x-ui-cascade-hiddify` skill (v2.2.0). Detailed procedures live in the sibling references: `api-compatibility.md` (endpoints, discovery, auth), `acceptance-tests.md` (test table, DNS/IPv6/UDP), `security-and-rollback.md` (backup, rollback), `troubleshooting.md` (symptom tables).

## Core topology

- User-facing profile: Hiddify on Windows 11 connects only to the Russian entry server.
- Russian server: Hiddify inbound `hiddify-entry`, RU outbound `to-foreign`, routing rule between them.
- Foreign server: service inbound `from-ru` for the RU → foreign hop, then direct/freedom outbound to the internet.

## Client roles

- `windows-hiddify-client`: user-facing client created on the Russian server; the only profile imported into Hiddify.
- `ru-to-foreign-client`: service client created on the foreign server and consumed only by the Russian outbound. Never given to the user as the main profile.

If existing configuration uses different names, adopt them; do not rename working objects without need.

## Mandatory safety gates

- Confirm the task and capture `approved_scope` (one approval for the whole routine scope; extra confirmation only for destructive/deletion/SSH/firewall-off/reboot/rollback-with-loss cases).
- Collect SSH access details for both servers.
- Prefer the already configured SSH key on the user's Windows computer.
- Run discovery on both servers: system, firewall (OS + provider), 3x-ui version, API capabilities.
- Run 3X-UI API discovery before the first write (modern vs legacy, auth mode, serialization mode).
- Create backups before modifying 3X-UI/Xray/routing/firewall (WAL-safe DB copy).
- Build the change plan with reuse/update/create per object; check port collisions before creating inbounds.
- Keep a rollback path available — if unknown for a planned change, do not make it.
- Do not expose secrets in the final report.

## Idempotency

- Before creating any object, search for it (inbound tag/remark/port/protocol, client email/UUID, outbound tag, routing rule tag/match).
- Not found → create; compatible → reuse; minor change → update; conflict with the architecture → stop and report, do not overwrite.
- A second run on a configured system must end with `NO CHANGES REQUIRED` (no duplicate inbound/client/outbound/rule/firewall entry, no unnecessary restart).

## Verification intent

- The Russian host must be the primary Hiddify target.
- The foreign host must be the exit IP observed from the Hiddify client.
- If the Hiddify profile points to the foreign server as the primary target, stop and report an error.

## Protocol note

- Default scheme: **VLESS + REALITY + `xtls-rprx-vision` on both legs** (Hiddify → RU and RU → foreign). Both legs use the same family; server privateKey, client publicKey, SNI, shortId, fingerprint and flow must match per leg.
- RU → foreign must be encrypted: Xray-core already in v26.10.21 (3x-ui v3.11.0) refuses an unencrypted VLESS/Trojan outbound when the server address is public (`validateOutboundTransportSecurity`, `infra/conf/xray.go`). Since v26.10.29 (withdrawn; v26.10.31+ and v26.12.22 in 3x-ui v3.13.5) the exemption is Go `IsPrivate`/loopback/link-local only, so CGNAT `100.64.0.0/10` and `198.18.0.0/15` are also refused (3x-ui v3.12.0 release notes).
- Alternative for RU → foreign: **VLESS Encryption** — `xray vlessenc` produces a PAIR of different strings: server inbound `settings.decryption` gets one, outbound `settings.encryption` gets the OTHER; inbound client entries have no `encryption` field. Supported only when both installed Xray and client support it. Use `flow: xtls-rprx-vision` with it only if both ends are verified to support that combination, otherwise empty flow.
- Unencrypted VLESS is allowed **only to private addresses** (RFC1918/loopback/link-local IP or private domain) — that is why the old Docker test with plain VLESS to the Docker hostname passed; it is not a production scheme.
- XHTTP is optional, not default: VLESS+XHTTP can be chosen as a transport when TCP is unusable; `xtls-rprx-vision` does not work with XHTTP (flow empty) and client support in Hiddify must be verified.
- Reality must be treated as a VLESS-family option, not a generic transport for every protocol.
- For UDP-based transports, open UDP only when the selected protocol requires it.

## Live apply

- Prefer live apply after a config change; validate; restart only when live apply is unavailable/failed, the change requires it, or runtime state diverges from config. State the reason and check the backup before restarting.

## Rollback intent

- Restore the previous config from backup if needed. On 3x-ui v3.13.5 `updateSetting` saves FIRST and restarts Xray afterwards; `success:false` does not prove the template was not saved — re-read, restore the snapshot, verify, and check Xray. There is no automatic "restore previous config" in `updateSetting`.
- Remove only objects created by this run; never delete unknown pre-existing objects. Deleting an inbound does NOT delete client rows: delete recorded emails via `POST /panel/api/clients/del/:email` and verify; never use `delOrphans`.
- Backup DB via `GET /panel/api/server/getDb` (SQLite); fallback `sqlite3 .backup`; PostgreSQL — `pg_dump`. There is no x-ui CLI/panel "backup" menu item to assume.
- Close newly opened ports.
- Restart services and verify the old state is healthy.
- Output `ROLLBACK STATUS: SUCCESS` or `ROLLBACK STATUS: PARTIAL FAILURE` (with the list of what remains changed).

## Pitfalls (learned the hard way)

### 3x-ui regenerates Xray config from DB on restart

**Never** edit `/app/bin/config.json` (or wherever xray config.json lives) directly. 3x-ui overwrites it from its SQLite database (`/etc/x-ui/x-ui.db`) on every restart. All changes must go through:
1. The 3X-UI panel UI (preferred for outbounds/routing).
2. The 3X-UI API (inbounds API + Xray template update — see `api-compatibility.md`).
3. Direct DB modification (last resort, requires copying db out since containers lack sqlite3).

### 3x-ui API requires CSRF token (session mode)

The API has CSRF protection. Correct flow:
```bash
# Full base URL includes scheme, port and webBasePath (ask user or `x-ui settings`).
# 1. Get CSRF token (no auth needed)
CSRF=$(curl -s -c cookies.txt "$PANEL/csrf-token" | jq -r '.obj')

# 2. Login with CSRF header (field names are "username" and "password", NOT "user"/"passwd")
curl -s -b cookies.txt -c cookies.txt \
  -X POST http://HOST:PORT/login \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: $CSRF" \
  -d '{"username":"...","password":"..."}'

# 3. Use session cookie for subsequent API calls
curl -s -b cookies.txt http://HOST:PORT/panel/api/inbounds/list
```

After a successful login, re-fetch `GET /csrf-token` and use the new token: v3.13.5 rotates it on login (old token gives 403 empty body). Bearer token auth (Settings → Security → API Token) bypasses CSRF entirely — use it when available and prefer it.

### Probe endpoints before use (modern vs legacy)

Xray template endpoints moved between versions:

```text
modern: POST /panel/api/xray/                  (read CURRENT saved template)
        POST /panel/api/xray/update            (form field xraySetting)
legacy: POST /panel/xray/                      (same semantics)
        POST /panel/xray/update
```

**Do not read the current template via `GET getDefaultJsonConfig`** — despite the name, it returns the *default* template, not the saved one; a read-modify-write cycle through it silently wipes existing outbounds/routing. Probe modern first; fall back to legacy only if modern is absent (404) — never because the version "looks old". A 404/405 or schema mismatch on a known endpoint means: re-run discovery, do not assume breakage.

Handy diagnostic: `POST /panel/api/xray/testOutbound` (form fields `outbound` = JSON of the outbound, `mode` = `tcp` for dial-only or `real` for a full request) tests a VLESS outbound end-to-end without touching traffic.

### Port conflict: metrics listener vs inbound

Do not assume metrics is on `127.0.0.1:11111` — detect the metrics listener dynamically (template `metrics`/`api` blocks + `ss -lntup`). If it collides with a desired inbound port, change `metrics.listen` in the template. Xray error signature: `listen tcp 127.0.0.1:11111: bind: address already in use`.

### Outbound + routing: use API with xraySetting field

The 3x-ui API handles inbounds and the Xray template through different endpoints:

**Inbounds** — `POST /panel/api/inbounds/add` with JSON body. Creates database records.

**Outbound + routing** — Xray template update with form field `xraySetting`. Read the CURRENT template first:
```python
saved = requests.post(f'{BASE}/panel/api/xray/', headers=auth).json()
data = json.loads(saved['obj']) if isinstance(saved['obj'], str) else saved['obj']
config = data['xraySetting']            # parse again if it is a string
if isinstance(config, str): config = json.loads(config)
# Add your outbound to config['outbounds']
# Add routing rule to config['routing']['rules']
# Change metrics.listen if it conflicts
requests.post(f'{BASE}/panel/api/xray/update',
              data={'xraySetting': json.dumps(config)},
              headers=auth)
```

**Flat VLESS outbound (Xray-core v26.12.22):** append the outbound with flat settings, no `vnext`:

```json
{
  "tag": "to-foreign", "protocol": "vless",
  "settings": {
    "address": "foreign-cascade", "port": 22220,
    "id": "<service client UUID>", "encryption": "none",
    "flow": "xtls-rprx-vision"
  },
  "streamSettings": { "network": "tcp", "security": "reality", "realitySettings": { "...": "..." } }
}
```

`settings.vnext` is rejected by Xray-core v26.12.22 (`VLESS outbound "settings.vnext"` removed-feature error); the 3x-ui v3.13.5 panel rewrites a pasted nested outbound into flat form on save, so the rejection is the core's. The stream settings must be REALITY/TLS (full client `realitySettings`: `serverName`, `publicKey`, `shortId`, `fingerprint`, `spiderX`) or `encryption` must be a VLESS Encryption value whenever `address` is not private. Server inbound `realitySettings` also carries nested `settings: {publicKey, fingerprint, spiderX}` so generated share links include `pbk`. Flow rule: the RU → foreign outbound `flow` follows the foreign inbound client entry; do not derive it from the RU inbound's REALITY settings. `xtls-rprx-vision` drops UDP/443 (QUIC) unless `xtls-rprx-vision-udp443` is selected.

**Pitfalls:** Sending as JSON body (`json=...`) or wrong field name returns `"unexpected end of JSON input"`. Must use `data=` (form-encoded) with exact field name `xraySetting`. Reading via `GET getDefaultJsonConfig` gives the DEFAULT template — using it in a read-modify-write cycle wipes existing outbounds/routing.

Prefer typed nested JSON where the API accepts it (v3.x does for both inbounds and the template); fall back to string serialization only on a type/encoding error (probe once, record the mode). Client field `tgId` must be an int (0), not a string.

After changes: live apply if supported; otherwise restart the container/service or click "Перезапуск Xray".

### Inbound settings fields: typed on v3.x, strings on legacy

v3.x (v3.7.0 through v3.13.5 sources) accepts **typed nested JSON** in add/update inbound payloads and returns typed dicts in list/get responses. Legacy versions use JSON-encoded strings and may return strings. Normalize both on read (`as_dict` helper in `tests/cascade_lib.py`); prefer typed on write. The `tgId` client field must be an **int** (`0`) — a string fails with `cannot unmarshal string into Go struct field .0.tgId of type int64`.

### Clients API changed (v3.13.5)

Client CRUD is under `/panel/api/clients/*` (`add`, `update/:email`, `del/:email`, `:email/attach`), present since at least v3.11.0; `/panel/api/inbounds/addClient|updateClient/:clientId|delClient/:clientId` are absent in v3.13.5 and v3.11.0. Capability detection still probes `/panel/api/clients/list`. See `api-compatibility.md`.

## Docker testing approach

When no real servers are available, simulate the cascade with two Docker containers. Use the **official image with a pinned version** — never `bigbugcc/3x-ui` (removed) and never `latest` for acceptance tests:

```bash
THREEXUI_VERSION=v3.13.5   # pinned; CI checks it matches SKILL.md and cascade_lib.py
docker pull ghcr.io/mhsanaei/3x-ui:$THREEXUI_VERSION

docker network create cascade-net

# Foreign exit (panel 22210, inbound 22220)
docker run -d --name foreign-cascade --network cascade-net --hostname foreign-cascade \
  -p 22210:2053 -p 22220:22220 ghcr.io/mhsanaei/3x-ui:$THREEXUI_VERSION

# RU entry (panel 11110, inbound 11112 — NOT 11111, common metrics port)
docker run -d --name ru-cascade --network cascade-net --hostname ru-cascade \
  -p 11110:2053 -p 11112:11112 ghcr.io/mhsanaei/3x-ui:$THREEXUI_VERSION
```

Containers resolve each other by hostname within the Docker network. Outbound address on RU = `foreign-cascade`.

Automated harness (local Docker run): `tests/cascade_lib.py` + `tests/cascade_docker_test.py` (network + two panels + xray client container; VLESS+Reality+xtls-rprx-vision on both legs, flat outbound, `/panel/api/clients/*` add/update/del checks, actual Xray version check, drift auto-rollback, backup/restore, traffic, idempotency snapshot compare). The same default scheme is used by `rollback_rehearsal.py`, `negative_tests.py` and `reality_test.py`. Real `xray run -test` from the pinned container replaces the old offline policy imitation; `tests/test_hardening.py` covers template guards, failed-update rollback and Docker ownership by ID.

**Validates:** config correctness, Xray startup, protocol handshake, traffic flow, idempotency of a re-run.
**Does NOT validate:** real IPs, firewalls/provider ACLs, Reality/TLS with domains, Hiddify from Windows, DNS leaks, UDP over the production path.

Docker is an integration test, not production validation. See `acceptance-tests.md` for the full scope split.

## Version awareness

- Record the 3x-ui and Xray versions in the discovery summary of every run.
- The capability decision table (SKILL.md) is driven by probes; the version is a hint only.
- Tested/pinned baselines are listed in `api-compatibility.md` (3x-ui v3.13.5, Xray-core v26.12.22; Hiddify v4.1.1 manually checked earlier, Hiddify v6.4.0 NOT manually verified).
