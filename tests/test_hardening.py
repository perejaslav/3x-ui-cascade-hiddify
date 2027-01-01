"""Offline regression tests; no Docker, network or VPS required."""
import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import cascade_lib as lib
from cascade_ops import ensure_foreign_inbound


class TemplateGuardTests(unittest.TestCase):
    def setUp(self):
        self.before = {"routing": {"rules": []}, "outbounds": [{"tag": "direct"}]}
        self.plan = copy.deepcopy(self.before)
        self.plan["outbounds"].append({"tag": "to-foreign"})

    def test_missing_planned_change_rejected(self):
        ok, missing, _ = lib.assert_changes_planned(self.before, self.before, self.plan)
        self.assertFalse(ok)
        self.assertTrue(missing)

    def test_exact_plan_accepted(self):
        ok, _, _ = lib.assert_changes_planned(self.before, self.plan, self.plan)
        self.assertTrue(ok)

    def test_unplanned_change_rejected(self):
        after = copy.deepcopy(self.plan)
        after["dns"] = {"servers": ["9.9.9.9"]}
        ok, _, _ = lib.assert_changes_planned(self.before, after, self.plan)
        self.assertFalse(ok)

    def test_failed_rollback_not_reported_as_success(self):
        p = lib.Panel("http://localhost", "mock")
        p.get_saved_template = lambda: copy.deepcopy(self.before)
        p.update_template = lambda _: {"success": True}
        p.restore_template = lambda _: False
        with patch.object(lib.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "rollback FAILED"):
                p.planned_update(self.plan, lambda data: {"outbounds": []})

    def test_update_success_false_may_have_saved_template(self):
        # Panel saves first, then restarts Xray; success:false can mean the
        # bad template IS stored. planned_update must re-read and restore.
        state = {"tpl": copy.deepcopy(self.before), "restored": None}
        p = lib.Panel("http://localhost", "mock")
        p.get_saved_template = lambda: copy.deepcopy(state["tpl"])
        def fake_update(config):
            state["tpl"] = copy.deepcopy(self.plan)  # bad update was saved
            return {"success": False, "msg": "xray core rejects outbound"}
        def fake_restore(snapshot):
            state["tpl"] = copy.deepcopy(snapshot)
            state["restored"] = snapshot
            return True
        p.update_template = fake_update
        p.restore_template = fake_restore
        with patch.object(lib.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "template update failed.*rollback verified"):
                p.planned_update(self.plan, lambda data: copy.deepcopy(data))
        self.assertEqual(lib.canonical(state["tpl"]), lib.canonical(self.before))
        self.assertIsNotNone(state["restored"])


    def test_update_exception_triggers_restore_and_reports_verified(self):
        p = lib.Panel("http://localhost", "mock")
        calls = []
        p.get_saved_template = lambda: copy.deepcopy(self.before)
        def raise_timeout(_):
            raise TimeoutError("read timed out")
        p.update_template = raise_timeout
        def fake_restore(snapshot):
            calls.append(snapshot)
            return True
        p.restore_template = fake_restore
        with patch.object(lib.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "template update error.*rollback verified"):
                p.planned_update(self.plan, lambda data: copy.deepcopy(data))
        self.assertEqual(len(calls), 1)

    def test_update_exception_restore_failure_reports_failed(self):
        p = lib.Panel("http://localhost", "mock")
        p.get_saved_template = lambda: copy.deepcopy(self.before)
        def raise_timeout(_):
            raise TimeoutError("read timed out")
        p.update_template = raise_timeout
        def broken_restore(_):
            raise ConnectionError("panel unreachable")
        p.restore_template = broken_restore
        with patch.object(lib.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "template update error.*rollback FAILED"):
                p.planned_update(self.plan, lambda data: copy.deepcopy(data))


class DockerOwnershipTests(unittest.TestCase):
    def setUp(self):
        lib._created_containers.clear()
        lib._created_networks.clear()

    def test_cleanup_never_removes_unowned_resources(self):
        with patch.object(lib, "sh") as shell:
            lib.docker_cleanup()
            shell.assert_not_called()

    def test_cleanup_only_removes_owned_resources(self):
        lib._created_containers.add("cid-owned-test")
        lib._created_networks.add("nid-owned-net")
        with patch.object(lib, "sh") as shell:
            lib.docker_cleanup(names=("owned-test", "not-owned"), network="owned-net")
        self.assertEqual(shell.call_count, 2)
        self.assertEqual(shell.call_args_list[0].args[0], ["docker", "rm", "-f", "cid-owned-test"])
        self.assertEqual(shell.call_args_list[1].args[0], ["docker", "network", "rm", "nid-owned-net"])
        self.assertNotIn("cid-owned-test", lib._created_containers)

    def test_environment_version_overrides_default(self):
        class Cmd:
            stdout = "docker-id-123\n"
            stderr = ""
            returncode = 0
        seen = []
        def fake_sh(cmd, check_rc=False):
            seen.append(cmd)
            return Cmd()
        with patch.dict("os.environ", {"THREEXUI_VERSION": "latest"}):
            with patch.object(lib, "sh", side_effect=fake_sh), patch.object(lib, "provision_test_login"):
                lib.docker_up()
        self.assertIn(["docker", "pull", "ghcr.io/mhsanaei/3x-ui:latest"], seen)
        publish_args = [part for cmd in seen for part in cmd if part.startswith("127.0.0.1:")]
        self.assertEqual(len(publish_args), 4)

    def test_wrong_foreign_client_uuid_rejected(self):
        class Panel:
            def find_inbound(self, tag):
                return {"port": lib.FOREIGN_INBOUND_PORT, "protocol": "vless", "settings": {
                    "clients": [{"email": lib.SERVICE_CLIENT_EMAIL, "id": "other-uuid"}]}}
        with self.assertRaisesRegex(RuntimeError, "credentials mismatch"):
            ensure_foreign_inbound(Panel(), "expected-uuid")


class DefaultsTests(unittest.TestCase):
    def test_default_scheme_is_reality_vision(self):
        self.assertEqual(lib.THREEXUI_VERSION_DEFAULT, "v3.13.5")
        self.assertEqual(lib.REALITY_FLOW, "xtls-rprx-vision")


if __name__ == "__main__":
    unittest.main()
