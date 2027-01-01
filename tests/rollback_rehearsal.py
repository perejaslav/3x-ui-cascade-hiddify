#!/usr/bin/env python3
"""Full rollback rehearsal for the 3x-ui cascade skill (v2.2.0).

Snapshot A (pre-cascade, both nodes) -> configure default Reality+vision
cascade -> damage critical config on BOTH nodes (verified persisted in saved
templates) -> restore snapshots + delete created clients/inbounds -> compare
with Snapshot A -> prove both Xray cores are alive and the full cascade path
works again with a fresh probe -> leave the nodes in Snapshot A state.
"""

import copy
import os
import sys
import time

import cascade_lib as lib
import xray_probes as probes
from cascade_ops import configure_default_cascade
from cascade_lib import (
    Results, docker_available, docker_cleanup, docker_up, wait_panel,
    connect_panels, traffic_through_cascade,
    docker_up_client, start_xray_client, canonical, as_dict,
)

results = Results()


def _delete_created_clients(foreign, ru):
    for panel, email in ((ru, lib.RU_CLIENT_EMAIL),
                         (foreign, lib.SERVICE_CLIENT_EMAIL)):
        if panel.find_client(email):
            panel.delete_client(email)
    return [c.get("email") for c in ru.list_clients()] + \
        [c.get("email") for c in foreign.list_clients()]


def _delete_created_inbounds(foreign, ru):
    out = []
    for panel, tag in ((ru, lib.RU_TAG), (foreign, lib.FOREIGN_TAG)):
        for inb in list(panel.list_inbounds()):
            if inb.get("tag") == tag:
                out.append(panel.del_inbound(inb["id"]).get("success", False))
    return out


def _run():
    print("Phase 0: environment")
    docker_up()
    docker_up_client()
    wait_panel(lib.FOREIGN_URL, "foreign")
    wait_panel(lib.RU_URL, "ru")
    foreign, ru = connect_panels()

    print("\nSnapshot A (pre-cascade, pristine)")
    snapA = {
        "ru_tpl": ru.backup_template(),
        "foreign_tpl": foreign.backup_template(),
        "ru_inbounds": ru.inbound_state(),
        "foreign_inbounds": foreign.inbound_state(),
    }
    results.check("Snapshot A captured",
                  bool(snapA["ru_tpl"]) and bool(snapA["foreign_tpl"]))

    print("\nConfigure cascade")
    cfg = configure_default_cascade(foreign, ru)
    start_xray_client(probes.client_xray_config(cfg["user_uuid"], cfg["ru_pub"]))
    time.sleep(3)
    ok, detail = traffic_through_cascade()
    results.check("Cascade configured (VLESS+Reality+vision) and working", ok, detail)

    print("\nDamage critical config on BOTH nodes (verified persisted)")
    tpl = ru.get_saved_template()
    tpl["outbounds"].append({"tag": "evil-out", "protocol": "freedom",
                             "settings": {"domainStrategy": "AsIs"}})
    for r in tpl.get("routing", {}).get("rules", []):
        if lib.RU_TAG in (r.get("inboundTag") or []):
            r["outboundTag"] = "nonexistent-outbound"
    tpl["dns"] = {"servers": ["198.18.0.1"], "queryStrategy": "UseIPv4"}
    ru_resp = ru.update_template(tpl)
    time.sleep(2)
    ru_saved = ru.get_saved_template()
    ru_bad_rule = any(
        r.get("outboundTag") == "nonexistent-outbound"
        for r in ru_saved.get("routing", {}).get("rules", []))
    ru_damaged = (
        any(o.get("tag") == "evil-out" for o in ru_saved.get("outbounds", []))
        and ru_bad_rule
        and (ru_saved.get("dns") or {}).get("servers") == ["198.18.0.1"])
    results.check("RU damage persisted in saved template "
                  "(evil-out + broken rule + fake-ip DNS)",
                  ru_damaged,
                  f"update={bool(ru_resp.get('success'))}, msg={lib.resp_msg(ru_resp)[:60]}")

    ftpl = copy.deepcopy(foreign.get_saved_template())
    ftpl["dns"] = {"servers": ["198.18.0.1"], "queryStrategy": "UseIPv4"}
    f_resp = foreign.update_template(ftpl)
    time.sleep(2)
    f_saved = foreign.get_saved_template()
    f_damaged = (f_saved.get("dns") or {}).get("servers") == ["198.18.0.1"]
    results.check("Foreign damage persisted in saved template (fake-ip DNS)",
                  f_damaged,
                  f"update={bool(f_resp.get('success'))}, msg={lib.resp_msg(f_resp)[:60]}")
    ok_damaged, detail_damaged = traffic_through_cascade()
    print(f"  damaged cascade traffic: {ok_damaged} ({detail_damaged[:70]})")

    print("\nTrigger rollback (restore Snapshot A + remove created clients/inbounds)")
    ru_restored = ru.restore_template(snapA["ru_tpl"])
    f_restored = foreign.restore_template(snapA["foreign_tpl"])
    clients_left = _delete_created_clients(foreign, ru)
    inb_deleted = _delete_created_inbounds(foreign, ru)
    time.sleep(3)

    print("\nCompare final state with Snapshot A + verify both Xray cores")
    ru_tpl_ok = canonical(ru.get_saved_template()) == canonical(snapA["ru_tpl"])
    f_tpl_ok = canonical(foreign.get_saved_template()) == canonical(snapA["foreign_tpl"])
    ru_inb_ok = ru.inbound_state() == snapA["ru_inbounds"]
    f_inb_ok = foreign.inbound_state() == snapA["foreign_inbounds"]
    clients_ok = not clients_left
    results.check("RU Xray template restored exactly", ru_tpl_ok,
                  f"restore_success={ru_restored}")
    results.check("Foreign Xray template restored exactly", f_tpl_ok,
                  f"restore_success={f_restored}")
    results.check("RU inbound list == Snapshot A", ru_inb_ok,
                  f"deleted={inb_deleted}, equal={ru_inb_ok}")
    results.check("Foreign inbound list == Snapshot A", f_inb_ok,
                  f"equal={f_inb_ok}")
    results.check("Created clients removed (list empty)", clients_ok,
                  f"left={clients_left}")
    try:
        ru_proc = lib.xray_process_running(lib.RU_NAME)
        f_proc = lib.xray_process_running(lib.FOREIGN_NAME)
    except Exception as e:
        ru_proc = f_proc = False
        print(f"  process check error: {type(e).__name__}")
    ok_ru_test, d_ru = probes.xray_test_config(
        lib.RU_NAME, snapA["ru_tpl"], "rollback-ru", (cfg["ru_priv"], cfg["foreign_priv"]))
    ok_f_test, d_f = probes.xray_test_config(
        lib.FOREIGN_NAME, snapA["foreign_tpl"], "rollback-f", (cfg["foreign_priv"],))
    xray_alive = ru_proc and f_proc and ok_ru_test and ok_f_test
    results.check("Xray core is running on BOTH nodes with restored Snapshot A config",
                  xray_alive,
                  f"ru_proc={ru_proc}, foreign_proc={f_proc}, "
                  f"ru_cfg_test={ok_ru_test}, foreign_cfg_test={ok_f_test}")

    # Prove the path through both restored Xray nodes works again: configure a
    # fresh probe cascade, run traffic, then roll it back to Snapshot A again.
    print("\nPost-rollback path probe (fresh cascade -> traffic -> roll back again)")
    cfg2 = configure_default_cascade(foreign, ru)
    lib.restart_xray_client(probes.client_xray_config(cfg2["user_uuid"], cfg2["ru_pub"]))
    time.sleep(3)
    path_ok, path_detail = traffic_through_cascade()
    results.check("Full path through both Xray nodes restored (traffic works)",
                  path_ok, path_detail[:80])
    # Cleanup of the probe and final verification of Snapshot A.
    probe_clients_left = _delete_created_clients(foreign, ru)
    _delete_created_inbounds(foreign, ru)
    final_ru = ru.restore_template(snapA["ru_tpl"])
    final_f = foreign.restore_template(snapA["foreign_tpl"])
    time.sleep(3)
    final_ok = (
        final_ru and final_f and not probe_clients_left
        and ru.inbound_state() == snapA["ru_inbounds"]
        and foreign.inbound_state() == snapA["foreign_inbounds"]
        and canonical(ru.get_saved_template()) == canonical(snapA["ru_tpl"])
        and canonical(foreign.get_saved_template()) == canonical(snapA["foreign_tpl"]))
    results.check("Final state == Snapshot A after probe cleanup", final_ok)

    print("\nRollback verdict:")
    all_ok = (ru_tpl_ok and f_tpl_ok and ru_inb_ok and f_inb_ok and clients_ok
              and xray_alive and path_ok and final_ok)
    print(f"  ROLLBACK STATUS: {'SUCCESS' if all_ok else 'PARTIAL FAILURE'}")
    if all_ok:
        results.check("ROLLBACK STATUS: SUCCESS", True)
    else:
        results.check("ROLLBACK STATUS: PARTIAL FAILURE", False,
                      "see failed items above")
    return results.summary()


def main():
    print(f"3x-ui cascade rollback rehearsal — image "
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
