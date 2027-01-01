#!/usr/bin/env python3
"""Docker integration test for the 3x-ui cascade skill (v2.2.0).

Production-default scheme in Docker:
    xray client (HTTP :10800) -> VLESS+Reality+xtls-rprx-vision -> RU
    -> routing -> VLESS+Reality+xtls-rprx-vision -> foreign -> freedom.
Uses the OFFICIAL image with a PINNED version; credentials are ephemeral.
"""

import copy
import os
import sys
import time
import uuid as uuidlib

import cascade_lib as lib
import xray_probes as probes
from cascade_ops import configure_default_cascade, count_outbound_tag, count_routing_rule
from cascade_lib import (
    Results, docker_available, docker_cleanup, docker_up, wait_panel,
    connect_panels, traffic_through_cascade, foreign_traffic_nonzero,
    canonical, as_dict, rand_subid, docker_up_client, start_xray_client,
)

results = Results()
CLIENT_NAME = lib.CLIENT_NAME


def cascade_snapshot(foreign, ru):
    """Canonical snapshot of both inbounds (stream+clients) and RU egress."""
    def inbound(panel, tag):
        inb = panel.find_inbound(tag)
        if not inb:
            return None
        return {
            "tag": inb.get("tag"), "port": inb.get("port"),
            "protocol": inb.get("protocol"),
            "settings": as_dict(inb.get("settings")),
            "streamSettings": as_dict(inb.get("streamSettings")),
        }
    tpl = ru.get_saved_template()
    out = next((o for o in tpl.get("outbounds", [])
                if o.get("tag") == lib.RU_OUTBOUND_TAG), None)
    rules = [r for r in tpl.get("routing", {}).get("rules", [])
             if lib.RU_TAG in (r.get("inboundTag") or [])
             and r.get("outboundTag") == lib.RU_OUTBOUND_TAG]
    return canonical({
        "foreign_inbound": inbound(foreign, lib.FOREIGN_TAG),
        "ru_inbound": inbound(ru, lib.RU_TAG),
        "ru_outbound": out,
        "ru_rules": rules,
    })


def main():
    version = sys.argv[1] if len(sys.argv) > 1 else None
    pinned = version or os.getenv("THREEXUI_VERSION", lib.THREEXUI_VERSION_DEFAULT)
    print(f"3x-ui cascade Docker integration test — image "
          f"{lib.IMAGE}:{pinned}\n")
    if not docker_available():
        return 2
    keep = os.environ.get("KEEP_CONTAINERS", "") == "1"
    rc = 1
    try:
        print("Phase 0: environment")
        docker_up(version)
        docker_up_client(version)
        wait_panel(lib.FOREIGN_URL, "foreign")
        wait_panel(lib.RU_URL, "ru")

        print("\nPhase 1: API discovery + login + Xray version (both panels)")
        foreign, ru = connect_panels()
        results.check("API discovery modern/legacy",
                      foreign.api_mode and ru.api_mode,
                      f"foreign={foreign.api_mode}, ru={ru.api_mode}")
        results.check("Client API /panel/api/clients/* detected",
                      foreign.client_api == "clients" and ru.client_api == "clients",
                      f"foreign={foreign.client_api}, ru={ru.client_api}")
        xv_f = probes.xray_version(lib.FOREIGN_NAME)
        xv_r = probes.xray_version(lib.RU_NAME)
        if pinned == "latest":
            print(f"  Xray-core in latest image: foreign={xv_f}, ru={xv_r} (non-blocking)")
        else:
            results.check("Pinned image bundles Xray-core 26.12.22 on both nodes",
                          xv_f == "26.12.22" and xv_r == "26.12.22",
                          f"foreign={xv_f}, ru={xv_r}")

        print("\nPhase 2: template backup (semantic snapshot)")
        foreign_backup = foreign.backup_template()
        ru_backup = ru.backup_template()
        results.check("Templates snapshotted", bool(foreign_backup) and bool(ru_backup),
                      f"foreign {len(canonical(foreign_backup))}B, "
                      f"ru {len(canonical(ru_backup))}B")

        print("\nPhase 3: configure cascade (VLESS+Reality+vision, planned updates)")
        cfg = configure_default_cascade(foreign, ru)
        tpl_ru = ru.get_saved_template()
        tpl_f = foreign.get_saved_template()
        out = next(o for o in tpl_ru["outbounds"]
                   if o.get("tag") == lib.RU_OUTBOUND_TAG)
        osettings = as_dict(out.get("settings"))
        ostream = as_dict(out.get("streamSettings"))
        f_inb = foreign.find_inbound(lib.FOREIGN_TAG)
        r_inb = ru.find_inbound(lib.RU_TAG)
        fin_stream = as_dict(f_inb.get("streamSettings"))
        rin_stream = as_dict(r_inb.get("streamSettings"))
        fin_settings = as_dict(f_inb.get("settings"))
        rin_settings = as_dict(r_inb.get("settings"))
        f_flow = [c.get("flow") for c in fin_settings.get("clients", [])]
        r_flow = [c.get("flow") for c in rin_settings.get("clients", [])]
        results.check("Default scheme: Reality+xtls-rprx-vision on both legs "
                      "(no security=none)",
                      fin_stream.get("security") == "reality"
                      and rin_stream.get("security") == "reality"
                      and ostream.get("security") == "reality"
                      and ostream.get("realitySettings", {}).get("publicKey") == cfg["foreign_pub"]
                      and f_flow == [lib.REALITY_FLOW]
                      and r_flow == [lib.REALITY_FLOW]
                      and osettings.get("flow") == lib.REALITY_FLOW,
                      f"foreign={fin_stream.get('security')}, ru={rin_stream.get('security')}, "
                      f"outbound={ostream.get('security')}, flow={osettings.get('flow')}")
        results.check("RU outbound uses flat VLESS settings (no vnext)",
                      "vnext" not in osettings
                      and osettings.get("address") == lib.FOREIGN_NAME
                      and osettings.get("port") == lib.FOREIGN_INBOUND_PORT
                      and osettings.get("id") == cfg["service_uuid"]
                      and osettings.get("encryption") == "none")
        ok_ru_cfg, detail_ru_cfg = probes.xray_test_config(
            lib.RU_NAME, tpl_ru, "ru-template", (cfg["ru_priv"], cfg["foreign_priv"]))
        ok_f_cfg, detail_f_cfg = probes.xray_test_config(
            lib.FOREIGN_NAME, tpl_f, "foreign-template", (cfg["foreign_priv"],))
        results.check("Real Xray accepts restored RU and foreign templates (run -test)",
                      ok_ru_cfg and ok_f_cfg,
                      f"ru={ok_ru_cfg}, foreign={ok_f_cfg} {detail_ru_cfg[:70]}")

        start_xray_client(probes.client_xray_config(cfg["user_uuid"], cfg["ru_pub"]))
        time.sleep(3)

        # Client API (v3.13.5): /panel/api/clients/add|update/:email|del/:email
        probe_email = "api-probe-client"
        probe_uuid = str(uuidlib.uuid4())
        probe = {
            "id": probe_uuid, "flow": "", "email": probe_email,
            "limitIp": 0, "totalGB": 0, "expiryTime": 0, "enable": True,
            "tgId": 0, "comment": "api probe", "subId": rand_subid(), "reset": 0,
        }
        if ru.find_client(probe_email):
            ru.delete_client(probe_email)
        add_resp = ru.add_client(r_inb["id"], probe)
        added = ru.find_client(probe_email)
        inb_after_add = ru.find_inbound(lib.RU_TAG)
        add_ok = (bool(add_resp.get("success")) and added is not None
                  and added.get("uuid") == probe_uuid
                  and r_inb["id"] in (added.get("inboundIds") or [])
                  and any(c.get("id") == probe_uuid and c.get("email") == probe_email
                          for c in as_dict(inb_after_add.get("settings")).get("clients", [])))
        probe["comment"] = "api probe updated"
        upd_resp = ru.update_client(probe_email, probe)
        found = ru.find_client(probe_email)
        update_ok = bool(upd_resp.get("success")) and found is not None \
            and found.get("comment") == "api probe updated"
        del_resp = ru.delete_client(probe_email)
        inb_after_del = ru.find_inbound(lib.RU_TAG)
        del_ok = (bool(del_resp.get("success"))
                  and ru.find_client(probe_email) is None
                  and not any(c.get("email") == probe_email or c.get("id") == probe_uuid
                              for c in as_dict(inb_after_del.get("settings")).get("clients", [])))
        results.check("Clients API add: UUID + inbound binding",
                      add_ok,
                      f"success={add_resp.get('success')}, uuid_ok={bool(added and added.get('uuid') == probe_uuid)}, "
                      f"bound={bool(added and r_inb['id'] in (added.get('inboundIds') or []))}")
        results.check("Clients API update comment", update_ok)
        results.check("Clients API del: gone from list and inbound",
                      del_ok,
                      f"success={del_resp.get('success')}, gone={ru.find_client(probe_email) is None}, "
                      f"inbound_clean={not any(c.get('email') == probe_email for c in as_dict(inb_after_del.get('settings')).get('clients', []))}")
        service_client = foreign.find_client(lib.SERVICE_CLIENT_EMAIL)
        results.check("Service client listed via clients/list",
                      service_client is not None
                      and service_client.get("uuid") == cfg["service_uuid"]
                      and f_inb["id"] in (service_client.get("inboundIds") or []),
                      f"uuid_ok={bool(service_client and service_client.get('uuid') == cfg['service_uuid'])}")

        print("\nPhase 4: end-to-end traffic")
        ok, detail = traffic_through_cascade()
        results.check("TCP end-to-end through cascade (Reality+vision)", ok, detail)
        ok2, detail2 = foreign_traffic_nonzero(foreign)
        results.check("Foreign inbound traffic counters > 0", ok2, detail2)

        print("\nPhase 5: idempotency re-run (compare saved inbound/outbound settings)")
        snap_before = cascade_snapshot(foreign, ru)
        cfg2 = configure_default_cascade(foreign, ru, reuse=cfg)
        created_foreign, created_egress, created_ru, created_tpl = cfg2["created"]
        snap_after = cascade_snapshot(foreign, ru)
        results.check("Re-run creates no duplicates",
                      not any(cfg2["created"]),
                      f"foreign_inbound={created_foreign}, egress={created_egress}, "
                      f"ru_inbound={created_ru}, template={created_tpl}")
        results.check("Re-run kept saved inbound/outbound settings identical "
                      "(security, flow, clients, stream)",
                      snap_before == snap_after,
                      "identical" if snap_before == snap_after else "settings changed")
        tag_f = [i["tag"] for i in foreign.list_inbounds()]
        tag_r = [i["tag"] for i in ru.list_inbounds()]
        results.check("Single inbound per tag",
                      tag_f.count(lib.FOREIGN_TAG) == 1 and tag_r.count(lib.RU_TAG) == 1,
                      f"foreign tags={tag_f}, ru tags={tag_r}")
        fsettings = as_dict(foreign.find_inbound(lib.FOREIGN_TAG)["settings"])
        clients = [c.get("email") for c in fsettings.get("clients", [])]
        results.check("Single service client", clients.count(lib.SERVICE_CLIENT_EMAIL) == 1,
                      f"clients={clients}")
        tpl = ru.get_saved_template()
        results.check("Single outbound + single routing rule",
                      count_outbound_tag(tpl, lib.RU_OUTBOUND_TAG) == 1
                      and count_routing_rule(tpl) == 1,
                      f"outbounds={count_outbound_tag(tpl, lib.RU_OUTBOUND_TAG)}, "
                      f"rules={count_routing_rule(tpl)}")
        if not any(cfg2["created"]):
            print("  >>> NO CHANGES REQUIRED")

        print("\nPhase 6: unplanned config drift detection (automatic rollback)")
        tpl_before_probe = ru.get_saved_template()
        plan = copy.deepcopy(tpl_before_probe)
        plan.setdefault("outbounds", []).append(
            {"tag": "probe-planned", "protocol": "freedom",
             "settings": {"domainStrategy": "AsIs"}})

        def bad_mutate(config):
            # Rogue payload: drops the cascade outbound and its routing rule.
            config["outbounds"] = [o for o in config["outbounds"]
                                   if o.get("tag") != lib.RU_OUTBOUND_TAG]
            config["routing"]["rules"] = [
                r for r in config["routing"]["rules"]
                if r.get("outboundTag") != lib.RU_OUTBOUND_TAG]
            return config

        drift_msg = ""
        raised = False
        try:
            ru.planned_update(plan, bad_mutate, label="drift probe")
        except RuntimeError as e:
            raised = True
            drift_msg = str(e)
        auto_restored = canonical(ru.get_saved_template()) == canonical(tpl_before_probe)
        time.sleep(3)
        ok_after, detail_after = traffic_through_cascade()
        results.check("Drift probe plan is a real intended state",
                      any(o.get("tag") == "probe-planned" for o in plan["outbounds"])
                      and canonical(plan) != canonical(tpl_before_probe))
        results.check("UNPLANNED CONFIG DRIFT detected; rollback verified in message",
                      raised and "UNPLANNED CONFIG DRIFT" in drift_msg
                      and "rollback verified" in drift_msg,
                      drift_msg[:120])
        results.check("planned_update restored snapshot itself before any manual restore",
                      auto_restored, f"matches_pre_probe={auto_restored}")
        results.check("Cascade works after automatic drift rollback",
                      ok_after, detail_after[:80])

        print("\nPhase 7: backup -> modify -> rollback -> exact restore")
        tpl_before_mod = ru.get_saved_template()
        tpl_mod = {**tpl_before_mod, "outbounds": tpl_before_mod["outbounds"] + [
            {"tag": "rollback-test-marker", "protocol": "freedom",
             "settings": {"domainStrategy": "AsIs"}}]}
        resp = ru.update_template(tpl_mod)
        saved_mod = ru.get_saved_template()
        modified = bool(resp.get("success")) and any(
            o.get("tag") == "rollback-test-marker" for o in saved_mod.get("outbounds", []))
        restored = ru.restore_template(tpl_before_mod)
        results.check("Rollback restores template exactly", modified and restored,
                      f"modified_saved={modified}, restored={restored}")
        time.sleep(3)
        ok_cascade, detail_c = traffic_through_cascade()
        results.check("Cascade unaffected by backup/restore cycle", ok_cascade, detail_c[:80])

        print("\nPhase 8: negative probe (broken routing tag)")
        tpl_bad = copy.deepcopy(ru.get_saved_template())
        for r in tpl_bad.get("routing", {}).get("rules", []):
            if lib.RU_TAG in (r.get("inboundTag") or []):
                r["outboundTag"] = "nonexistent-outbound"
        bad_resp = ru.update_template(tpl_bad)
        restored_bad = ru.restore_template(tpl_before_mod)
        time.sleep(3)
        ok_after, _ = traffic_through_cascade()
        results.check("Broken tag does not destroy setup; restore + traffic works",
                      bool(bad_resp.get("success")) and restored_bad and ok_after,
                      f"update={bool(bad_resp.get('success'))}, restored={restored_bad}, traffic={ok_after}")

        print("\nPhase 9: final restore + delete created clients/inbounds")
        # Deleting an inbound does NOT delete its client rows; delete recorded
        # emails explicitly and verify both lists are clean (no delOrphans).
        for panel, emails in ((ru, [lib.RU_CLIENT_EMAIL]),
                              (foreign, [lib.SERVICE_CLIENT_EMAIL])):
            for email in emails:
                if panel.find_client(email):
                    panel.delete_client(email)
        clients_left = ([c.get("email") for c in ru.list_clients()]
                        + [c.get("email") for c in foreign.list_clients()])
        for inb in list(ru.list_inbounds()):
            if inb.get("tag") == lib.RU_TAG:
                ru.del_inbound(inb["id"])
        for inb in list(foreign.list_inbounds()):
            if inb.get("tag") == lib.FOREIGN_TAG:
                foreign.del_inbound(inb["id"])
        final_ru = ru.restore_template(ru_backup)
        final_f = foreign.restore_template(foreign_backup)
        results.check("Final state: templates restored, no clients/inbounds left",
                      final_ru and final_f and not clients_left
                      and not ru.list_inbounds() and not foreign.list_inbounds(),
                      f"tpl={final_ru and final_f}, clients_left={clients_left}, "
                      f"inbounds={len(ru.list_inbounds())}/{len(foreign.list_inbounds())}")
        rc = results.summary()
    finally:
        if not keep:
            print("\nCleaning up containers/network (owned IDs) ...")
            docker_cleanup()
        else:
            print(f"\nKEEP_CONTAINERS=1 — owned containers left running "
                  f"({lib.RU_NAME}, {lib.FOREIGN_NAME}, {CLIENT_NAME})")
    return rc


if __name__ == "__main__":
    sys.exit(main())
