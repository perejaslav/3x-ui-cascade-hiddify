#!/usr/bin/env python3
"""Xray-core probes and URI-based client config for the cascade tests.

All validation here runs the REAL pinned Xray binary from the test image
(`xray version`, `xray run -test`); there is no re-implementation of core policy.
"""
import json
import os
import re
import tempfile
import urllib.parse

import cascade_lib as lib


# ---------------------------------------------------------------------------
# Real Xray-core probes (pinned binary inside test containers)
# ---------------------------------------------------------------------------

def xray_version(container):
    """Return the Xray-core version reported by the binary in the container."""
    binary = lib.xray_binary(container)
    r = lib.sh(["docker", "exec", container, binary, "version"], check_rc=True)
    m = re.search(r"Xray\s+v?(\d+\.\d+\.\d+)", r.stdout)
    if not m:
        raise RuntimeError(f"cannot parse Xray version output in {container}")
    return m.group(1)


def xray_test_config(container, config, probe="probe", secrets=()):
    """Validate a full Xray config with the container's own xray run -test.
    Returns (ok, redacted_output_tail). Never returns private keys."""
    local = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                        encoding="utf-8")
    try:
        json.dump(config, local)
        local.close()
        remote = f"/tmp/{probe}.json"
        lib.sh(["docker", "cp", local.name, f"{container}:{remote}"], check_rc=True)
        binary = lib.xray_binary(container)
        r = lib.sh(["docker", "exec", container, binary, "run", "-test",
                "-c", remote])
        text = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return r.returncode == 0, lib.redact(" | ".join(lines[-8:]), secrets)[:700]
    finally:
        if os.path.exists(local.name):
            os.unlink(local.name)


def outbound_test_config(outbound):
    return {"log": {"loglevel": "warning"}, "inbounds": [],
            "outbounds": [outbound]}


def _build_share_uri(user_uuid, host, port, public_key):
    q = urllib.parse.urlencode({
        "type": "tcp", "security": "reality", "pbk": public_key,
        "fp": "chrome", "sni": lib.REALITY_SNI, "sid": lib.REALITY_SID,
        "flow": lib.REALITY_FLOW, "encryption": "none",
    })
    return f"vless://{user_uuid}@{host}:{port}?{q}#hiddify-entry"


def client_xray_config_from_uri(uri, port=lib.CLIENT_HTTP_PORT):
    """Build the xray client probe config from a parsed vless:// share URI."""
    u = urllib.parse.urlparse(uri)
    if u.scheme != "vless" or not u.hostname or not u.port or not u.username:
        raise ValueError("not a complete vless share URI")
    q = dict(urllib.parse.parse_qsl(u.query))
    stream = {"network": q.get("type", "tcp"), "security": q.get("security", "none")}
    if stream["security"] == "reality":
        stream["realitySettings"] = {
            "show": False, "fingerprint": q.get("fp", "chrome"),
            "serverName": q.get("sni", ""), "publicKey": q.get("pbk", ""),
            "shortId": q.get("sid", ""), "spiderX": q.get("spx", "/"),
        }
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [{
            "tag": "http-in", "listen": "0.0.0.0", "port": port,
            "protocol": "http", "settings": {"allowTransparent": False},
        }],
        "outbounds": [{
            "tag": "to-ru", "protocol": "vless",
            "settings": {
                "address": u.hostname, "port": u.port,
                "id": urllib.parse.unquote(u.username),
                "encryption": q.get("encryption", "none"),
                "flow": q.get("flow", ""),
            },
            "streamSettings": stream,
        }],
    }


def client_xray_config(user_uuid, ru_public_key, port=lib.CLIENT_HTTP_PORT):
    """xray client container config built from the RU entry share URI."""
    uri = _build_share_uri(user_uuid, lib.RU_NAME, lib.RU_INBOUND_PORT, ru_public_key)
    return client_xray_config_from_uri(uri, port)
