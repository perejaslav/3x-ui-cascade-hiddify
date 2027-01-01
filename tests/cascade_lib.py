#!/usr/bin/env python3
"""Shared library for 3x-ui cascade Docker tests (skill v2.2.0).

Provides:
  - Panel: authenticated 3x-ui API client with modern/legacy capability
    discovery, CURRENT-template read (getXraySetting), template update,
    planned_update() with semantic pre/post diff and UNPLANNED CONFIG DRIFT
    detection, byte-exact backup/restore.
  - semantic_template_diff / deep helpers.
  - Docker helpers: up/cleanup/wait, port-blocker listeners.
  - Result/check helpers shared by all test scripts.

API facts verified on 3x-ui v3.13.5 sources (see references/api-compatibility.md):
  - modern Xray API under /panel/api/xray/*, legacy /panel/xray/*
  - CURRENT template: POST <xray_base>/  -> {"obj": "<json string>"}
    -> {"xraySetting": <template>};  getDefaultJsonConfig returns the DEFAULT.
  - update: POST form field `xraySetting`.
  - inbounds: typed payloads accepted; tgId must be int; delete via
    POST /panel/api/inbounds/del/{id}.
  - clients: /panel/api/clients/* (add, update/:email, del/:email,
    :email/attach). The old /panel/api/inbounds/addClient routes are gone.
  - Xray-core >= 26.12.22 uses FLAT VLESS outbound settings (address, port,
    id, encryption, flow) and rejects settings.vnext; unencrypted VLESS/Trojan
    outbounds to public addresses are rejected unless VLESS Encryption is set.
"""

import copy
import json
import os
import random
import re
import secrets
import string
import subprocess
import tempfile
import time
import urllib.parse
import uuid as uuidlib

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

THREEXUI_VERSION_DEFAULT = "v3.13.5"
IMAGE = "ghcr.io/mhsanaei/3x-ui"
PANEL_USER = "admin"   # Docker-test-only credentials (fresh container)
PANEL_PASS = secrets.token_urlsafe(24)  # unique per isolated test run

NETWORK = "cascade-net"
FOREIGN_NAME = "foreign-cascade"
RU_NAME = "ru-cascade"
FOREIGN_PANEL_HOST_PORT = 22210  # -> container 2053
RU_PANEL_HOST_PORT = 11110       # -> container 2053
FOREIGN_INBOUND_PORT = 22220
RU_INBOUND_PORT = 11112  # deliberately NOT 11111 (common metrics listener)

FOREIGN_TAG = "from-ru"
SERVICE_CLIENT_EMAIL = "ru-to-foreign-client"
RU_TAG = "hiddify-entry"
RU_OUTBOUND_TAG = "to-foreign"
RU_CLIENT_EMAIL = "windows-hiddify-client"

CLIENT_NAME = "cascade-client"
CLIENT_HTTP_PORT = 10800
REALITY_DEST = "1.1.1.1:443"           # IP literal: no DNS dependency
REALITY_SNI = "cloudflare-dns.com"     # cert served by 1.1.1.1 (verified TLS1.3)
REALITY_SID = "abcdef1234567890"       # hex shortId
REALITY_FLOW = "xtls-rprx-vision"
XRAY_BIN_CANDIDATES = ["/app/bin/xray-linux-amd64", "/app/bin/xray",
                       "/usr/local/x-ui/bin/xray-linux-amd64"]

FOREIGN_URL = f"http://127.0.0.1:{FOREIGN_PANEL_HOST_PORT}"
RU_URL = f"http://127.0.0.1:{RU_PANEL_HOST_PORT}"

TEST_TARGET = "http://1.1.1.1/"  # IP target: independent of host DNS env
TEST_TIMEOUT = 25


# ---------------------------------------------------------------------------
# Results helpers
# ---------------------------------------------------------------------------

class Results:
    def __init__(self):
        self.items = []

    def check(self, name, ok, detail=""):
        status = "PASS" if ok else "FAIL"
        self.items.append((name, status, detail))
        print(f"  [{status}] {name}" + (f" — {detail}" if detail else ""))
        return ok

    def warn(self, name, detail=""):
        self.items.append((name, "WARN", detail))
        print(f"  [WARN] {name}" + (f" — {detail}" if detail else ""))
        return True

    def summary(self):
        print("\n" + "=" * 60)
        failed = [i for i in self.items if i[1] == "FAIL"]
        for name, status, detail in self.items:
            print(f"  [{status:4}] {name}" + (f" — {detail}" if detail else ""))
        print("=" * 60)
        if failed:
            print(f"RESULT: FAIL ({len(failed)} failed of {len(self.items)})")
            return 1
        print(f"RESULT: PASS ({len(self.items)}/{len(self.items)})")
        return 0


def sh(cmd, check_rc=False):
    print(f"  $ {' '.join(cmd)}")
    r = subprocess.run(cmd, capture_output=True, text=True, shell=False)
    if check_rc and r.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(cmd)}\n{r.stdout}\n{r.stderr}")
    return r


def as_dict(value):
    """API may return nested settings as dict (typed, v3.x) or JSON string
    (legacy). Normalize to dict."""
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {}


def rand_subid():
    return "".join(random.choices(string.ascii_letters + string.digits, k=16))


def canonical(tpl):
    return json.dumps(tpl, sort_keys=True, separators=(",", ":"))


def resp_msg(resp):
    """Only the short panel message — never a full response body."""
    if isinstance(resp, dict):
        msg = str(resp.get("msg", "")).splitlines()[0]
        return msg[:200]
    return str(resp)[:200]


def redact(text, secrets=()):
    """Strip secrets and privateKey values from diagnostic text."""
    text = re.sub(r'("privateKey"\s*:\s*)"[^"]*"', r'\1"[REDACTED]"', str(text))
    for s in secrets:
        if s:
            text = text.replace(str(s), "[REDACTED]")
    return text


# ---------------------------------------------------------------------------
# Semantic diff of Xray templates
# ---------------------------------------------------------------------------

def _walk(prefix, a, b, out):
    """Collect JSON pointer paths where a and b differ (a=old, b=new)."""
    if type(a) is not type(b) and not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        out.append(prefix)
        return
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            p = f"{prefix}/{k}"
            if k not in a:
                out.append(p)
            elif k not in b:
                out.append(p)
            else:
                _walk(p, a[k], b[k], out)
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append(prefix)
            return
        for i, (x, y) in enumerate(zip(a, b)):
            _walk(f"{prefix}/{i}", x, y, out)
    else:
        if a != b:
            out.append(prefix)


def semantic_template_diff(old, new):
    """Return sorted list of JSON-pointer paths whose values differ."""
    out = []
    _walk("", old, new, out)
    return sorted(p for p in out if p)  # skip root equality marker


def _get_path(tpl, path):
    cur = tpl
    for part in path.lstrip("/").split("/"):
        if isinstance(cur, list):
            cur = cur[int(part)]
        else:
            cur = cur.get(part)
    return cur


def _set_path(tpl, path, value):
    parts = path.lstrip("/").split("/")
    cur = tpl
    for part in parts[:-1]:
        cur = cur[int(part)] if isinstance(cur, list) else cur.setdefault(part, {})
    last = parts[-1]
    if isinstance(cur, list):
        cur[int(last)] = value
    else:
        cur[last] = value


def subtemplate_at(tpl, paths):
    sub = {}
    for p in paths:
        _set_path(sub, p, _get_path(tpl, p))
    return sub


def _rule_key(rule):
    return canonical({k: rule.get(k) for k in sorted(rule)})


def _normalize_rule_list(rules):
    """Compare rule lists order-insensitively (the panel may reorder rules
    on save; e.g. it keeps the api rule first)."""
    return sorted((_rule_key(r) for r in rules))


def assert_changes_planned(before, after, plan):
    """Every semantic change between before and after must match `plan`.

    Returns (ok, unplanned_paths, detail). All actual changed paths must have
    the same value in `after` as in `plan` — otherwise the update touched
    things outside the change plan (UNPLANNED CONFIG DRIFT).

    Lists of dicts under routing.rules are compared as multisets (order
    ignored); everything else is compared positionally.
    """
    changed = semantic_template_diff(before, after)
    # 3x-ui may place its API rule first when persisting the template.
    # Compare the rule membership separately; all other paths stay strict.
    def normalize(tpl):
        result = copy.deepcopy(tpl)
        rules = result.get("routing", {}).get("rules")
        if isinstance(rules, list):
            result["routing"]["rules"] = _normalize_rule_list(rules)
        return result
    # A successful write must reach the intended state, not merely avoid
    # touching unrelated keys. Otherwise a no-op could incorrectly PASS.
    missing = semantic_template_diff(normalize(after), normalize(plan))
    if missing:
        return False, missing, f"planned state not reached: {missing}"

    def value_matches(path):
        a, b, p = _get_path(before, path), _get_path(after, path), _get_path(plan, path)
        if path == "/routing/rules" or path.startswith("/routing/rules/"):
            if isinstance(a, list) and isinstance(b, list) and isinstance(p, list):
                return _normalize_rule_list(b) == _normalize_rule_list(p)
        return b == p

    unplanned = [p for p in changed if not value_matches(p)]
    if not unplanned:
        return True, [], f"{len(changed)} planned path(s) applied"
    return False, unplanned, f"unplanned paths: {unplanned}"


# ---------------------------------------------------------------------------
# Panel client
# ---------------------------------------------------------------------------

class Panel:
    def __init__(self, base_url, name):
        self.base = base_url.rstrip("/")
        self.name = name
        self.s = requests.Session()
        self.csrf = None
        self.api_mode = None  # "modern" | "legacy"
        self.xray_base = None
        self.client_api = None  # "clients" (v3.13.5+) | "legacy"
        self.tls = False

    # -- auth --

    def login(self, username=PANEL_USER, password=PANEL_PASS):
        r = self.s.get(f"{self.base}/csrf-token", timeout=10)
        r.raise_for_status()
        self.csrf = r.json()["obj"]
        for extra in ({"X-CSRF-Token": self.csrf}, {}):
            r = self.s.post(
                f"{self.base}/login",
                json={"username": username, "password": password},
                headers=extra, timeout=10,
            )
            if r.status_code != 403:
                break
        data = r.json()
        if not data.get("success"):
            raise RuntimeError(f"{self.name}: login failed: {resp_msg(data)}")
        # v3.13.5 rotates the CSRF token on login: refresh it from the server.
        r = self.s.get(f"{self.base}/csrf-token", timeout=10)
        if r.status_code == 200 and r.json().get("obj"):
            self.csrf = r.json()["obj"]

    def try_login(self, username, password):
        """Attempt login, return (ok, msg) without raising."""
        try:
            self.login(username, password)
            return True, "ok"
        except RuntimeError as e:
            return False, str(e)[:160]
        except requests.RequestException as e:
            return False, str(e)[:160]

    def auth_headers(self):
        h = {}
        if self.csrf:
            h["X-CSRF-Token"] = self.csrf
        return h

    # -- capability discovery --

    def discover_api(self):
        """Probe modern /panel/api/xray/* before legacy /panel/xray/*.

        An endpoint counts as present on HTTP 200 with success=true; 401/403
        also proves presence but auth must be fixed first (not expected here).
        """
        for mode, path in (
            ("modern", "/panel/api/xray/getDefaultJsonConfig"),
            ("legacy", "/panel/xray/getDefaultJsonConfig"),
        ):
            r = self.s.get(f"{self.base}{path}", headers=self.auth_headers(), timeout=10)
            if r.status_code == 200:
                try:
                    body = r.json()
                except ValueError:
                    continue
                if body.get("success"):
                    self.api_mode = mode
                    self.xray_base = path.rsplit("/", 1)[0]
                    print(f"  {self.name}: API mode = {mode}")
                    self.discover_client_api()
                    return mode
            else:
                print(f"  {self.name}: probe {path} -> HTTP {r.status_code}")
        raise RuntimeError(f"{self.name}: no working Xray API endpoint found")

    def discover_client_api(self):
        """Probe /panel/api/clients/list (v3.13.5 client API). Falls back to
        "legacy" (client routes under /panel/api/inbounds/* on older panels)."""
        r = self.s.get(f"{self.base}/panel/api/clients/list",
                       headers=self.auth_headers(), timeout=10)
        if r.status_code == 200:
            try:
                if r.json().get("success"):
                    self.client_api = "clients"
                    print(f"  {self.name}: client API = /panel/api/clients/*")
                    return self.client_api
            except ValueError:
                pass
        self.client_api = "legacy"
        print(f"  {self.name}: client API = legacy (no /panel/api/clients/list, HTTP {r.status_code})")
        return self.client_api

    # -- Xray template --

    def get_saved_template(self):
        """Read the CURRENT saved Xray template via POST <xray_base>/.

        getDefaultJsonConfig returns the DEFAULT template — must not be used
        as the read source for read-modify-write cycles.
        """
        r = self.s.post(f"{self.base}{self.xray_base}/",
                        headers=self.auth_headers(), timeout=10)
        r.raise_for_status()
        body = r.json()
        if not body.get("success"):
            raise RuntimeError(f"{self.name}: getXraySetting failed: {resp_msg(body)}")
        data = json.loads(body["obj"]) if isinstance(body["obj"], str) else body["obj"]
        tpl = data.get("xraySetting", data)
        if isinstance(tpl, str):
            tpl = json.loads(tpl)
        return tpl

    def update_template(self, config):
        r = self.s.post(
            f"{self.base}{self.xray_base}/update",
            data={"xraySetting": json.dumps(config)},
            headers=self.auth_headers(),
            timeout=15,
        )
        try:
            return r.json()
        except ValueError:
            return {"success": False, "msg": f"HTTP {r.status_code}"}

    def backup_template(self):
        """Semantic snapshot (dict) of the current saved template."""
        return self.get_saved_template()

    def restore_template(self, snapshot):
        """Restore template from snapshot. Returns True only if the re-read
        current template is byte-identical (canonical JSON) to the snapshot."""
        resp = self.update_template(snapshot)
        time.sleep(2)
        try:
            current = self.get_saved_template()
            exact = canonical(current) == canonical(snapshot)
        except Exception as e:
            print(f"  {self.name}: restore verification failed: {type(e).__name__}")
            exact = False
        if not resp.get("success"):
            print(f"  {self.name}: restore update returned: {resp_msg(resp)}")
        return bool(resp.get("success")) and exact

    def planned_update(self, plan, mutate, label=""):
        """Planned template change with UNPLANNED CONFIG DRIFT detection.

        plan:   the intended full template state after the change;
        mutate: callable applied to a deep copy of the current template to
                build the payload actually sent (normally produces `plan`).

        If the current template already matches the plan (idempotent re-run),
        nothing is sent and (None, None) is returned.
        """
        before = self.get_saved_template()
        if canonical(before) == canonical(plan):
            print(f"  {self.name}: '{label}' already applied — reuse")
            return None, None
        payload = mutate(copy.deepcopy(before))

        def rollback():
            try:
                return bool(self.restore_template(before))
            except Exception:
                return False

        try:
            resp = self.update_template(payload)
        except Exception as e:
            restored = rollback()
            raise RuntimeError(
                f"{self.name}: template update error for '{label}': "
                f"{type(e).__name__} (rollback {'verified' if restored else 'FAILED'})")
        time.sleep(2)
        # success:false does NOT prove the template was not saved: the panel
        # saves first and only then reconciles/restarts Xray. Re-read, restore.
        try:
            after = self.get_saved_template()
        except Exception:
            restored = rollback()
            raise RuntimeError(
                f"{self.name}: template re-read failed after '{label}' "
                f"(rollback {'verified' if restored else 'FAILED'})")
        if not resp.get("success"):
            restored = rollback()
            raise RuntimeError(
                f"{self.name}: template update failed for '{label}': "
                f"{resp_msg(resp)} (rollback {'verified' if restored else 'FAILED'})")
        ok, unplanned, detail = assert_changes_planned(before, after, plan)
        if not ok:
            restored = rollback()
            raise RuntimeError(
                f"{self.name}: UNPLANNED CONFIG DRIFT after '{label}': {detail} "
                f"(rollback {'verified' if restored else 'FAILED'})")
        print(f"  {self.name}: planned update '{label}' applied "
              f"({detail}, no drift)")
        return before, after

    # -- inbounds --

    def list_inbounds(self):
        r = self.s.get(f"{self.base}/panel/api/inbounds/list",
                       headers=self.auth_headers(), timeout=10)
        r.raise_for_status()
        body = r.json()
        if not body.get("success"):
            raise RuntimeError(f"{self.name}: inbounds/list failed: {resp_msg(body)}")
        return body["obj"]

    def add_inbound(self, payload):
        r = self.s.post(f"{self.base}/panel/api/inbounds/add",
                        json=payload, headers=self.auth_headers(), timeout=10)
        try:
            return r.json()
        except ValueError:
            return {"success": False, "msg": f"HTTP {r.status_code}"}

    def get_inbound(self, inbound_id):
        r = self.s.get(f"{self.base}/panel/api/inbounds/get/{inbound_id}",
                       headers=self.auth_headers(), timeout=10)
        r.raise_for_status()
        return r.json()

    def del_inbound(self, inbound_id):
        r = self.s.post(f"{self.base}/panel/api/inbounds/del/{inbound_id}",
                        headers=self.auth_headers(), timeout=10)
        try:
            return r.json()
        except ValueError:
            return {"success": False, "msg": f"HTTP {r.status_code}"}

    def inbound_state(self):
        """Semantic snapshot of all inbounds (for pre/post comparisons)."""
        state = []
        for inb in self.list_inbounds():
            state.append({
                "tag": inb.get("tag"),
                "port": inb.get("port"),
                "protocol": inb.get("protocol"),
                "settings": as_dict(inb.get("settings")),
            })
        state.sort(key=lambda x: (x["tag"], x["port"]))
        return state

    def find_inbound(self, tag):
        for inb in self.list_inbounds():
            if inb.get("tag") == tag or inb.get("remark") == tag:
                return inb
        return None

    def del_inbound_by_tag(self, tag):
        inb = self.find_inbound(tag)
        if not inb:
            return False, "not found"
        resp = self.del_inbound(inb["id"])
        return bool(resp.get("success")), resp.get("msg", "")[:80]

    # -- clients (v3.13.5: /panel/api/clients/*; legacy panels differ) --

    def _require_clients_api(self):
        if self.client_api != "clients":
            raise RuntimeError(
                f"{self.name}: /panel/api/clients not available "
                f"(client_api={self.client_api}); probe prior to client calls")

    def list_clients(self):
        self._require_clients_api()
        r = self.s.get(f"{self.base}/panel/api/clients/list",
                       headers=self.auth_headers(), timeout=10)
        r.raise_for_status()
        body = r.json()
        if not body.get("success"):
            raise RuntimeError(f"{self.name}: clients/list failed: {resp_msg(body)}")
        return body.get("obj") or []

    @staticmethod
    def _email_path(email):
        return urllib.parse.quote(email, safe="")

    def add_client(self, inbound_id, client):
        """POST /panel/api/clients/add {"client": {...}, "inboundIds": [id]}."""
        self._require_clients_api()
        r = self.s.post(f"{self.base}/panel/api/clients/add",
                        json={"client": client, "inboundIds": [inbound_id]},
                        headers=self.auth_headers(), timeout=10)
        try:
            return r.json()
        except ValueError:
            return {"success": False, "msg": f"HTTP {r.status_code}"}

    def update_client(self, email, client):
        """POST /panel/api/clients/update/:email (raw JSON client body)."""
        self._require_clients_api()
        r = self.s.post(
            f"{self.base}/panel/api/clients/update/{self._email_path(email)}",
            json=client, headers=self.auth_headers(), timeout=10)
        try:
            return r.json()
        except ValueError:
            return {"success": False, "msg": f"HTTP {r.status_code}"}

    def delete_client(self, email):
        """POST /panel/api/clients/del/:email."""
        self._require_clients_api()
        r = self.s.post(
            f"{self.base}/panel/api/clients/del/{self._email_path(email)}",
            headers=self.auth_headers(), timeout=10)
        try:
            return r.json()
        except ValueError:
            return {"success": False, "msg": f"HTTP {r.status_code}"}

    def find_client(self, email):
        for c in self.list_clients():
            if c.get("email") == email:
                return c
        return None

    def client_links(self, email):
        """Panel-generated share links for a client (v3.13.5 clients API)."""
        self._require_clients_api()
        r = self.s.get(
            f"{self.base}/panel/api/clients/links/{self._email_path(email)}",
            headers=self.auth_headers(), timeout=10)
        r.raise_for_status()
        body = r.json()
        if not body.get("success"):
            raise RuntimeError(f"{self.name}: clients/links failed: {resp_msg(body)}")
        obj = body.get("obj") or []
        return obj if isinstance(obj, list) else [obj]


# ---------------------------------------------------------------------------
# Traffic helpers
# ---------------------------------------------------------------------------

def host_dns_is_fakeip():
    """Detect a fake-ip DNS environment (e.g. VPN client on the Docker host).

    198.18.0.0/15 is the fake-ip range used by sing-box/Hiddify etc. Docker
    Desktop forwards container DNS through the host, so ALL container DNS —
    including direct queries to public resolvers — can return fake IPs there.
    """
    import socket
    try:
        ip = socket.gethostbyname("ip-api.com")
        return ip.startswith("198.18."), ip
    except OSError:
        return False, "unresolved"


def traffic_through_cascade(port=CLIENT_HTTP_PORT, target=TEST_TARGET,
                            timeout=TEST_TIMEOUT):
    last = "no attempt"
    # A panel save may restart Xray; retry briefly until the client port settles.
    for attempt in range(4):
        try:
            r = requests.get(
                target,
                proxies={"http": f"http://127.0.0.1:{port}"},
                timeout=timeout,
            )
            if r.status_code < 500:
                return True, f"HTTP {r.status_code}, {len(r.content)} bytes"
            last = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last = str(e)[:120]
        if attempt < 3:
            time.sleep(3)
    return False, last


def foreign_traffic_nonzero(foreign):
    inb = foreign.find_inbound(FOREIGN_TAG)
    if not inb:
        return False, "inbound disappeared"
    deadline = time.time() + 90
    total = inb.get("up", 0) + inb.get("down", 0)
    while time.time() < deadline and total == 0:
        time.sleep(5)
        # keep generating traffic so the stats collector sees the connection
        try:
            requests.get(TEST_TARGET,
                         proxies={"http": f"http://127.0.0.1:{CLIENT_HTTP_PORT}"},
                         timeout=15)
        except requests.RequestException:
            pass
        body = foreign.get_inbound(inb["id"])
        if body.get("success") and body.get("obj"):
            inb = body["obj"]
            total = inb.get("up", 0) + inb.get("down", 0)
    return total > 0, f"up+down={total}"


# ---------------------------------------------------------------------------
# Docker helpers
# ---------------------------------------------------------------------------

def docker_available():
    if not shutil_which("docker"):
        print("Docker CLI not found — cannot run integration test.")
        return False
    probe = subprocess.run(["docker", "ps"], capture_output=True, text=True)
    if probe.returncode != 0:
        print("Docker daemon not reachable — cannot run integration test.")
        print(probe.stderr.strip())
        return False
    return True


def shutil_which(name):
    import shutil
    return shutil.which(name)


def docker_cleanup(names=None, network=None):
    """Remove ONLY resources created by this process, by their Docker IDs.
    names/network arguments are accepted for compatibility and ignored."""
    for cid in list(_created_containers):
        sh(["docker", "rm", "-f", cid])
        _created_containers.discard(cid)
    for nid in list(_created_networks):
        sh(["docker", "network", "rm", nid])
        _created_networks.discard(nid)


_created_containers = set()   # container IDs returned by docker run -d
_created_networks = set()     # network IDs returned by docker network create


def docker_run_owned(args, name):
    r = sh(["docker", "run", "-d", "--name", name, *args], check_rc=True)
    ids = [line.strip() for line in r.stdout.splitlines() if line.strip()]
    if not ids:
        raise RuntimeError(f"docker run returned no container ID for {name}")
    _created_containers.add(ids[-1])


def provision_test_login(name):
    """Set ephemeral credentials without printing them or relying on image defaults."""
    result = subprocess.run(["docker", "exec", name, "/app/x-ui", "setting",
                             "-username", PANEL_USER, "-password", PANEL_PASS],
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"Cannot provision isolated test login in {name} (output redacted)")
    sh(["docker", "restart", name], check_rc=True)


def docker_up(version=None, extra_ports=None):
    version = version or os.getenv("THREEXUI_VERSION", THREEXUI_VERSION_DEFAULT)
    img = f"{IMAGE}:{version}"
    r = sh(["docker", "network", "create", NETWORK], check_rc=True)
    nids = [line.strip() for line in r.stdout.splitlines() if line.strip()]
    if not nids:
        raise RuntimeError("docker network create returned no network ID")
    _created_networks.add(nids[-1])
    print(f"  pulling {img} ...")
    sh(["docker", "pull", img], check_rc=True)
    docker_run_owned(["--network", NETWORK,
        "--hostname", FOREIGN_NAME,
        "-p", f"127.0.0.1:{FOREIGN_PANEL_HOST_PORT}:2053",
        "-p", f"127.0.0.1:{FOREIGN_INBOUND_PORT}:{FOREIGN_INBOUND_PORT}", img], FOREIGN_NAME)
    docker_run_owned(["--network", NETWORK,
        "--hostname", RU_NAME,
        "-p", f"127.0.0.1:{RU_PANEL_HOST_PORT}:2053",
        "-p", f"127.0.0.1:{RU_INBOUND_PORT}:{RU_INBOUND_PORT}", img], RU_NAME)
    provision_test_login(FOREIGN_NAME)
    provision_test_login(RU_NAME)


def wait_panel(base_url, name, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = requests.get(base_url + "/", timeout=5, verify=False)
            if r.status_code < 500:
                print(f"  {name}: panel is up (HTTP {r.status_code})")
                return True
        except requests.RequestException:
            pass
        time.sleep(3)
    raise RuntimeError(f"{name}: panel did not come up in {timeout}s")


def occupy_port(container, port):
    """Start a dummy TCP listener inside a container (busybox nc)."""
    sh(["docker", "exec", "-d", container,
        "sh", "-c", f"nc -l -p {port} >/dev/null 2>&1"])
    time.sleep(1)
    r = sh(["docker", "exec", container, "sh", "-c", "netstat -ltn 2>/dev/null"])
    return f":{port}" in r.stdout or f" {port} " in r.stdout


def connect_panels():
    foreign = Panel(FOREIGN_URL, "foreign")
    ru = Panel(RU_URL, "ru")
    foreign.login()
    ru.login()
    foreign.discover_api()
    ru.discover_api()
    return foreign, ru


# ---------------------------------------------------------------------------
# Xray / Reality helpers for Docker containers
# ---------------------------------------------------------------------------

def xray_binary(container):
    for cand in XRAY_BIN_CANDIDATES:
        if sh(["docker", "exec", container, "ls", cand]).returncode == 0:
            return cand
    r = sh(["docker", "exec", container, "sh", "-c",
            "find /app /usr/local -maxdepth 4 -name 'xray*' -type f 2>/dev/null | head -1"])
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip().splitlines()[0]
    raise RuntimeError(f"xray binary not found in {container}")


def x25519_keypair(container):
    binary = xray_binary(container)
    r = sh(["docker", "exec", container, binary, "x25519"], check_rc=True)
    out = r.stdout
    priv = re.search(r"PrivateKey:\s*(\S+)", out)
    pub = re.search(r"Password \(PublicKey\):\s*(\S+)", out)
    if not priv or not pub:
        raise RuntimeError("cannot parse x25519 output (redacted; may contain private key)")
    return priv.group(1), pub.group(1)


def reality_stream_server(private_key, public_key):
    """Server streamSettings. Nested realitySettings.settings carries the
    client-side values so 3x-ui can build a share link with pbk/fp/sid."""
    return {
        "network": "tcp", "security": "reality", "externalProxy": [],
        "realitySettings": {
            "show": False, "dest": REALITY_DEST, "xver": 0,
            "serverNames": [REALITY_SNI], "privateKey": private_key,
            "minClient": "", "maxClient": "", "maxTimediff": 0,
            "shortIds": [REALITY_SID], "spiderX": "/",
            "settings": {"publicKey": public_key, "fingerprint": "chrome",
                         "spiderX": "/"},
        },
        "tcpSettings": {"acceptProxyProtocol": False, "header": {"type": "none"}},
    }


def reality_stream_client(public_key):
    return {
        "network": "tcp", "security": "reality",
        "realitySettings": {
            "show": False, "fingerprint": "chrome", "serverName": REALITY_SNI,
            "publicKey": public_key, "shortId": REALITY_SID, "spiderX": "/",
        },
    }


def docker_up_client(version=None):
    version = version or os.getenv("THREEXUI_VERSION", THREEXUI_VERSION_DEFAULT)
    img = f"{IMAGE}:{version}"
    docker_run_owned(["--network", NETWORK,
        "--hostname", CLIENT_NAME,
        "-p", f"127.0.0.1:{CLIENT_HTTP_PORT}:{CLIENT_HTTP_PORT}",
        "--entrypoint", "/bin/sh", img, "-c", "sleep 3600"], CLIENT_NAME)


def xray_process_running(container):
    """True if the container's live process table has an Xray core process."""
    r = sh(["docker", "top", container, "-eo", "comm,args"])
    if r.returncode != 0:
        r = sh(["docker", "top", container])
    return any("xray" in ln.lower() and "grep" not in ln.lower()
               for ln in (r.stdout or "").splitlines())


def restart_xray_client(config):
    """Stop the probe client core (if any) and start it with a new config."""
    sh(["docker", "exec", CLIENT_NAME, "sh", "-c",
        "pkill -f xray-linux-amd64 2>/dev/null || pkill -x xray 2>/dev/null || true"])
    time.sleep(1)
    start_xray_client(config)


def start_xray_client(config):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                     encoding="utf-8") as f:
        json.dump(config, f)
        cfg_path = f.name
    try:
        sh(["docker", "cp", cfg_path, f"{CLIENT_NAME}:/tmp/client.json"], check_rc=True)
        xbin = xray_binary(CLIENT_NAME)
        sh(["docker", "exec", "-d", CLIENT_NAME, xbin, "run", "-c", "/tmp/client.json"])
    finally:
        if os.path.exists(cfg_path):
            os.unlink(cfg_path)
    time.sleep(5)
