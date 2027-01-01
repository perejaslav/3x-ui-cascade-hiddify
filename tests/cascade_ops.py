#!/usr/bin/env python3
"""Cascade configuration primitives (idempotent; shared by Docker tests)."""
import copy
import time
import uuid as uuidlib

from cascade_lib import (
    FOREIGN_TAG, SERVICE_CLIENT_EMAIL, RU_TAG, RU_OUTBOUND_TAG, RU_CLIENT_EMAIL,
    FOREIGN_INBOUND_PORT, RU_INBOUND_PORT, REALITY_FLOW, REALITY_DEST,
    REALITY_SNI, REALITY_SID, FOREIGN_NAME, RU_NAME, as_dict, rand_subid,
    resp_msg, reality_stream_server, reality_stream_client, x25519_keypair,
)

# ---------------------------------------------------------------------------
# Cascade configuration primitives (idempotent; shared by all tests)
# ---------------------------------------------------------------------------

def ensure_foreign_inbound(foreign, service_uuid, port=FOREIGN_INBOUND_PORT,
                           stream_settings=None, client_flow=""):
    existing = foreign.find_inbound(FOREIGN_TAG)
    if existing:
        if existing.get("port") != port or existing.get("protocol") != "vless":
            raise RuntimeError("foreign inbound tag conflict: unexpected port/protocol — STOP")
        settings = as_dict(existing["settings"])
        matches = [c for c in settings.get("clients", []) if c.get("email") == SERVICE_CLIENT_EMAIL]
        if len(matches) == 1 and matches[0].get("id") == service_uuid:
            print(f"  foreign: inbound '{FOREIGN_TAG}' + client exist — reuse")
            return False
        raise RuntimeError(
            f"conflict: inbound '{FOREIGN_TAG}' service client missing or credentials mismatch — "
            "STOP, do not overwrite automatically")
    stream = stream_settings or {
        "network": "tcp", "security": "none", "externalProxy": [],
        "tcpSettings": {"acceptProxyProtocol": False, "header": {"type": "none"}},
    }
    payload = {
        "up": 0, "down": 0, "total": 0, "remark": FOREIGN_TAG,
        "enable": True, "expiryTime": 0, "listen": "", "port": port,
        "protocol": "vless", "tag": FOREIGN_TAG,
        "settings": {
            "clients": [{
                "id": service_uuid, "flow": client_flow,
                "email": SERVICE_CLIENT_EMAIL,
                "limitIp": 0, "totalGB": 0, "expiryTime": 0, "enable": True,
                "tgId": 0, "subId": rand_subid(), "reset": 0,
            }],
            "decryption": "none", "fallbacks": [],
        },
        "streamSettings": stream,
        "sniffing": {"enabled": False, "destOverride": [], "metadataOnly": False},
        "allocate": {"strategy": "always", "refresh": 5, "concurrency": 3},
    }
    resp = foreign.add_inbound(payload)
    if not resp.get("success"):
        raise RuntimeError(f"foreign: add inbound failed: {resp_msg(resp)}")
    print(f"  foreign: created inbound '{FOREIGN_TAG}' "
          f"(id={resp.get('obj', {}).get('id')})")
    return True


def ensure_foreign_egress(foreign):
    """Explicit DNS + freedom domainStrategy=UseIPv4 — deterministic egress
    even in fake-ip DNS environments (idempotent)."""
    tpl = foreign.get_saved_template()
    before = copy.deepcopy(tpl)
    changed = False
    if not tpl.get("dns") or not tpl["dns"].get("servers"):
        tpl["dns"] = {"servers": ["8.8.8.8", "1.1.1.1"], "queryStrategy": "UseIPv4"}
        changed = True
    for o in tpl.get("outbounds", []):
        if o.get("protocol") == "freedom":
            if as_dict(o.get("settings")).get("domainStrategy") != "UseIPv4":
                o["settings"] = dict(as_dict(o.get("settings")),
                                     domainStrategy="UseIPv4")
                changed = True
    if changed:
        foreign.planned_update(tpl, lambda _: copy.deepcopy(tpl), label="foreign DNS egress")
        print("  foreign: egress DNS/domainStrategy configured (live apply)")
        time.sleep(3)
        return True
    print("  foreign: egress already configured — reuse")
    return False


def ensure_ru_inbound(ru, client_uuid, port=RU_INBOUND_PORT,
                      stream_settings=None, client_flow=REALITY_FLOW,
                      client_email=RU_CLIENT_EMAIL):
    """RU Hiddify-facing inbound: VLESS + Reality + xtls-rprx-vision."""
    existing = ru.find_inbound(RU_TAG)
    if existing:
        if existing.get("port") != port or existing.get("protocol") != "vless":
            raise RuntimeError("RU inbound tag conflict: unexpected port/protocol — STOP")
        settings = as_dict(existing.get("settings"))
        matches = [c for c in settings.get("clients", []) if c.get("email") == client_email]
        if len(matches) == 1 and matches[0].get("id") == client_uuid:
            print(f"  RU: inbound '{RU_TAG}' + client exist — reuse")
            return False
        raise RuntimeError(
            f"conflict: inbound '{RU_TAG}' client missing or credentials mismatch — "
            "STOP, do not overwrite automatically")
    if not stream_settings:
        raise RuntimeError("RU inbound must use an encrypted stream (Reality)")
    payload = {
        "up": 0, "down": 0, "total": 0, "remark": RU_TAG,
        "enable": True, "expiryTime": 0, "listen": "", "port": port,
        "protocol": "vless", "tag": RU_TAG,
        "settings": {
            "clients": [{
                "id": client_uuid, "flow": client_flow, "email": client_email,
                "limitIp": 0, "totalGB": 0, "expiryTime": 0, "enable": True,
                "tgId": 0, "subId": rand_subid(), "reset": 0,
            }],
            "decryption": "none", "fallbacks": [],
        },
        "streamSettings": stream_settings,
        "sniffing": {"enabled": False, "destOverride": [], "metadataOnly": False},
        "allocate": {"strategy": "always", "refresh": 5, "concurrency": 3},
    }
    resp = ru.add_inbound(payload)
    if not resp.get("success"):
        raise RuntimeError(f"RU: add inbound failed: {resp_msg(resp)}")
    print(f"  RU: created inbound '{RU_TAG}' (id={resp.get('obj', {}).get('id')})")
    return True


def ensure_ru_outbound_and_routing(ru, service_uuid,
                                   foreign_address=FOREIGN_NAME,
                                   port=FOREIGN_INBOUND_PORT,
                                   stream_settings=None, client_flow=""):
    """Planned template change: add to-foreign outbound + routing rule, with
    UNPLANNED CONFIG DRIFT detection. Returns True only when something changed."""
    stream = stream_settings or {"network": "tcp", "security": "none"}

    def mutate(config):
        outbounds = config.setdefault("outbounds", [])
        if not any(o.get("tag") == RU_OUTBOUND_TAG for o in outbounds):
            outbounds.append({
                "tag": RU_OUTBOUND_TAG, "protocol": "vless",
                # Xray-core >= 26.12.22: flat VLESS settings (no "vnext")
                "settings": {
                    "address": foreign_address, "port": port,
                    "id": service_uuid, "encryption": "none",
                    "flow": client_flow,
                },
                "streamSettings": stream,
            })
        rules = config.setdefault("routing", {}).setdefault("rules", [])
        if not any(RU_TAG in (r.get("inboundTag") or [])
                   and r.get("outboundTag") == RU_OUTBOUND_TAG for r in rules):
            # prepend so no earlier catch-all rule shadows the cascade route
            rules.insert(0, {"type": "field", "inboundTag": [RU_TAG],
                             "outboundTag": RU_OUTBOUND_TAG})
        return config

    plan = mutate(copy.deepcopy(ru.get_saved_template()))
    before, after = ru.planned_update(plan, mutate, label="cascade outbound+routing")
    return after is not None


def configure_default_cascade(foreign, ru, reuse=None):
    """Production-default scheme for tests: VLESS+Reality+xtls-rprx-vision on
    both legs (Hiddify->RU and RU->foreign). Returns keys/uuids + created flags.
    Pass `reuse` from a prior call for an idempotent re-run with the same keys."""
    if reuse:
        service_uuid = reuse["service_uuid"]
        user_uuid = reuse["user_uuid"]
        f_priv, f_pub = reuse["foreign_priv"], reuse["foreign_pub"]
        r_priv, r_pub = reuse["ru_priv"], reuse["ru_pub"]
    else:
        service_uuid = str(uuidlib.uuid4())
        user_uuid = str(uuidlib.uuid4())
        f_priv, f_pub = x25519_keypair(FOREIGN_NAME)
        r_priv, r_pub = x25519_keypair(RU_NAME)
    created_f = ensure_foreign_inbound(
        foreign, service_uuid,
        stream_settings=reality_stream_server(f_priv, f_pub),
        client_flow=REALITY_FLOW)
    created_egress = ensure_foreign_egress(foreign)
    created_r = ensure_ru_inbound(
        ru, user_uuid,
        stream_settings=reality_stream_server(r_priv, r_pub),
        client_flow=REALITY_FLOW)
    created_tpl = ensure_ru_outbound_and_routing(
        ru, service_uuid,
        stream_settings=reality_stream_client(f_pub),
        client_flow=REALITY_FLOW)
    return {
        "service_uuid": service_uuid, "user_uuid": user_uuid,
        "foreign_priv": f_priv, "foreign_pub": f_pub,
        "ru_priv": r_priv, "ru_pub": r_pub,
        "created": (created_f, created_egress, created_r, created_tpl),
    }


def count_outbound_tag(config, tag):
    return sum(1 for o in config.get("outbounds", []) if o.get("tag") == tag)


def count_routing_rule(config):
    return sum(
        1 for r in config.get("routing", {}).get("rules", [])
        if RU_TAG in (r.get("inboundTag") or [])
        and r.get("outboundTag") == RU_OUTBOUND_TAG
    )
