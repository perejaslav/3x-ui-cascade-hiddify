#!/usr/bin/env python3
"""Reality compatibility test for the 3x-ui cascade skill (v2.2.0).

Production-default scheme, end to end in Docker, with the client probe built
from the parsed share URI and the URI verified against the SAVED RU inbound.
"""
import json
import os
import re
import sys
import time
import urllib.parse
import uuid as uuidlib

import requests

import cascade_lib as lib
import xray_probes as probes
from cascade_ops import configure_default_cascade
from cascade_lib import (
    Results, docker_available, docker_cleanup, docker_up, wait_panel,
    connect_panels, foreign_traffic_nonzero, traffic_through_cascade,
    docker_up_client, start_xray_client, as_dict, canonical,
)

results = Results()

REALITY_SNI = lib.REALITY_SNI
REALITY_SID = lib.REALITY_SID
CLIENT_NAME = lib.CLIENT_NAME
CLIENT_HTTP_PORT = lib.CLIENT_HTTP_PORT


def _run():
    print("Phase 0: environment (foreign + RU + xray client container)")
    docker_up()
    docker_up_client()
    wait_panel(lib.FOREIGN_URL, "foreign")
    wait_panel(lib.RU_URL, "ru")
    foreign, ru = connect_panels()

    print("\nPhase 1: key pairs (xray x25519 per server)")
    f_priv, f_pub = lib.x25519_keypair(lib.FOREIGN_NAME)
    r_priv, r_pub = lib.x25519_keypair(lib.RU_NAME)
    results.check("Reality key pairs generated (both servers)",
                  bool(f_priv and f_pub and r_priv and r_pub),
                  f"foreign pub={f_pub[:8]}…, ru pub={r_pub[:8]}…")
    results.check("Key roles distinct (no shared private/public values)",
                  f_priv != f_pub and r_priv != r_pub and f_priv != r_priv)

    print("\nPhase 2: configure cascade (Reality, xtls-rprx-vision)")
    cfg = configure_default_cascade(foreign, ru, reuse={
        "service_uuid": str(uuidlib.uuid4()),
        "user_uuid": str(uuidlib.uuid4()),
        "foreign_priv": f_priv, "foreign_pub": f_pub,
        "ru_priv": r_priv, "ru_pub": r_pub,
    })
    created_f, _egress, created_r, _tpl = cfg["created"]
    results.check("Service client UUID valid",
                  re.fullmatch(r"[0-9a-f-]{36}", cfg["service_uuid"]) is not None)
    results.check("Foreign Reality inbound created", bool(created_f))
    results.check("RU Reality inbound created", bool(created_r))

    r_inb = ru.find_inbound(lib.RU_TAG)
    f_inb = foreign.find_inbound(lib.FOREIGN_TAG)
    r_stream = as_dict(r_inb.get("streamSettings"))
    f_stream = as_dict(f_inb.get("streamSettings"))
    r_rs = r_stream.get("realitySettings", {})
    f_rs = f_stream.get("realitySettings", {})
    r_clients = as_dict(r_inb.get("settings")).get("clients", [])

    # T9/D5: saved RU inbound must carry nested realitySettings.settings so that
    # the panel-generated share link includes pbk; private keys stay server-side.
    results.check("Saved RU inbound has no private key leak in nested link settings",
                  r_rs.get("privateKey") == r_priv
                  and (r_rs.get("settings") or {}).get("publicKey") == r_pub
                  and (r_rs.get("settings") or {}).get("fingerprint") == "chrome"
                  and (r_rs.get("settings") or {}).get("spiderX") == "/"
                  and r_priv not in json.dumps(r_rs.get("settings") or {}),
                  f"nested_pbk={(r_rs.get('settings') or {}).get('publicKey', '')[:8]}…")
    results.check("Saved foreign inbound has nested Reality link settings",
                  f_rs.get("privateKey") == f_priv
                  and (f_rs.get("settings") or {}).get("publicKey") == f_pub,
                  f"nested_pbk={(f_rs.get('settings') or {}).get('publicKey', '')[:8]}…")

    tpl = ru.get_saved_template()
    out = next(o for o in tpl["outbounds"] if o.get("tag") == lib.RU_OUTBOUND_TAG)
    out_ser = json.dumps(out)
    osettings = as_dict(out.get("settings"))
    ostream = as_dict(out.get("streamSettings"))
    ors = ostream.get("realitySettings", {})
    results.check("No private key in RU outbound (role check)",
                  r_priv not in out_ser and f_priv not in out_ser)
    results.check("RU outbound flat VLESS + Reality + vision",
                  "vnext" not in osettings
                  and osettings.get("address") == lib.FOREIGN_NAME
                  and osettings.get("id") == cfg["service_uuid"]
                  and osettings.get("flow") == lib.REALITY_FLOW
                  and osettings.get("encryption") == "none"
                  and ostream.get("security") == "reality"
                  and ors.get("publicKey") == f_pub
                  and ors.get("serverName") == REALITY_SNI
                  and ors.get("shortId") == REALITY_SID
                  and ors.get("fingerprint") == "chrome"
                  and "spiderX" in ors)
    ok_out, d_out = probes.xray_test_config(
        lib.RU_NAME, probes.outbound_test_config(out), "reality-out",
        (cfg["ru_priv"], cfg["foreign_priv"]))
    results.check("Pinned Xray accepts the RU outbound config (run -test)", ok_out, d_out[:90])

    print("\nPhase 3: share URI from panel link, compared with SAVED RU inbound")
    links = ru.client_links(lib.RU_CLIENT_EMAIL)
    vless_links = [l for l in links if isinstance(l, str) and l.startswith("vless://")]
    results.check("Panel generated a vless share link for RU client", bool(vless_links),
                  f"links={len(links)}")
    link = vless_links[0]
    parsed = urllib.parse.urlparse(link)
    q = dict(urllib.parse.parse_qsl(parsed.query))
    r_client = next((c for c in r_clients if c.get("email") == lib.RU_CLIENT_EMAIL), {})
    # Panel link must include pbk (nested settings worked); host is the panel's
    # advertised address, while the RU inbound itself stores listen+port.
    link_fields_ok = (
        q.get("security") == r_stream.get("security") == "reality"
        and q.get("type") == r_stream.get("network") == "tcp"
        and q.get("pbk") == (r_rs.get("settings") or {}).get("publicKey") == r_pub
        and q.get("sni") == (r_rs.get("serverNames") or [None])[0] == REALITY_SNI
        and q.get("sid") == (r_rs.get("shortIds") or [None])[0] == REALITY_SID
        and q.get("fp") == (r_rs.get("settings") or {}).get("fingerprint") == "chrome"
        and q.get("flow") == r_client.get("flow") == lib.REALITY_FLOW
        and q.get("encryption") in (None, "", r_client.get("encryption") or "none")
        and q.get("pbk") == r_pub and "pbk" in q)
    no_priv = r_priv not in link and f_priv not in link
    results.check("Panel share URI includes pbk and matches saved RU inbound params",
                  link_fields_ok and no_priv,
                  f"pbk_present={'pbk' in q}, security={q.get('security')}, "
                  f"sni={q.get('sni')}, sid={q.get('sid')}, flow={q.get('flow')}, "
                  f"priv_leak={not no_priv}")
    results.check("Panel share URI UUID == saved RU inbound client UUID and port == inbound port",
                  urllib.parse.unquote(parsed.username or "") == r_client.get("id")
                  and parsed.port == r_inb.get("port"),
                  f"port={parsed.port}, inbound_port={r_inb.get('port')}, "
                  f"uuid_match={urllib.parse.unquote(parsed.username or '') == r_client.get('id')}")
    # Build the client probe from the PARSED URI. In Docker the panel advertises
    # itself on the host-mapped address; inside cascade-net the RU entry is
    # reached by the saved inbound host name (RU_NAME) on the saved inbound port.
    probe_host = lib.RU_NAME
    probe_port = r_inb["port"]
    probe_uri = parsed._replace(netloc=f"{parsed.username}@{probe_host}:{probe_port}").geturl()
    results.check("Client probe host/port == RU entry inbound (not foreign)",
                  probe_host == lib.RU_NAME and probe_port == r_inb["port"]
                  and probe_host != lib.FOREIGN_NAME
                  and probe_port != f_inb.get("port"))

    print("\nPhase 4: xray client container config built from parsed URI")
    client_config = probes.client_xray_config_from_uri(probe_uri)
    c_out = client_config["outbounds"][0]
    results.check("Probe outbound mirrors parsed URI (UUID, pbk, sni, sid, fp, flow)",
                  c_out["settings"]["id"] == urllib.parse.unquote(parsed.username or "")
                  and c_out["settings"]["address"] == probe_host
                  and c_out["settings"]["port"] == probe_port
                  and c_out["settings"]["flow"] == q.get("flow")
                  and c_out["streamSettings"]["realitySettings"]["publicKey"] == q.get("pbk")
                  and c_out["streamSettings"]["realitySettings"]["serverName"] == q.get("sni")
                  and c_out["streamSettings"]["realitySettings"]["shortId"] == q.get("sid")
                  and c_out["streamSettings"]["realitySettings"]["fingerprint"] == q.get("fp"))
    start_xray_client(client_config)
    time.sleep(2)

    print("\nPhase 5: end-to-end traffic through full Reality chain")
    ok, detail = traffic_through_cascade(port=CLIENT_HTTP_PORT)
    results.check("TCP end-to-end (Reality + vision, both legs)", ok, detail)

    ok2, detail2 = foreign_traffic_nonzero(foreign)
    results.check("Foreign Reality inbound counters > 0", ok2, detail2)

    fake, sample_ip = lib.host_dns_is_fakeip()
    if fake:
        results.warn("Domain-exit probe skipped (fake-ip DNS on host)",
                     f"host resolves domains to {sample_ip} (198.18.0.0/15)")
    else:
        try:
            r = requests.get(
                "http://ip-api.com/json/?fields=query,countryCode",
                proxies={"http": f"http://127.0.0.1:{CLIENT_HTTP_PORT}"},
                timeout=20)
            results.check("Domain-exit probe works", r.status_code == 200,
                          r.text[:80])
        except requests.RequestException as e:
            results.warn("Domain-exit probe failed", str(e)[:80])

    return results.summary()


def main():
    print(f"3x-ui Reality compatibility test — image "
          f"{lib.IMAGE}:{lib.THREEXUI_VERSION_DEFAULT}\n")
    if not docker_available():
        return 2
    keep = os.environ.get("KEEP_CONTAINERS", "") == "1"
    try:
        return _run()
    finally:
        if not keep:
            print("\nCleaning up containers/network (owned IDs) ...")
            docker_cleanup()
        else:
            print("\nKEEP_CONTAINERS=1 — owned containers left running")


if __name__ == "__main__":
    sys.exit(main())
