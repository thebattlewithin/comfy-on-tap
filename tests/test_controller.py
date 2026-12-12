# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
"""Tests of the controller's login and money guards, against a fake CloudRift. Nothing is rented.

    python3 -m unittest discover tests          (Python 3.9 or newer; no packages needed)
"""
import http.client
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock as mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory()
os.environ.update(DATA_DIR=TMP.name, WORKER_FILES=str(ROOT / "worker"), BIND_IP="192.0.2.10",
                  COMFY_PUBLIC_URL="http://gpu.example:8188", CONTROLLER_PUBLIC_URL="http://gpu.example:8190",
                  BALANCE_FLOOR="5", BALANCE_WARN="7.5", IDLE_MINUTES="30", FAILURE_GRACE_MINUTES="10",
                  MAX_SESSION_HOURS="0", NTFY_URL="", GPU_MATCH="RTX PRO 6000", MAX_PRICE_PER_HOUR="2.50")
sys.path.insert(0, str(ROOT / "controller"))              # for providers/, as when controller.py runs by itself
spec = importlib.util.spec_from_file_location("controller", ROOT / "controller" / "controller.py")
ctl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ctl)
ctl.log = lambda *a, **k: None

GPU = {"name": "rtxpro6000.1", "gpu_count": 1, "cost_per_hour": 195, "vram": 96 * 2**30, "dram": 64 * 2**30,
       "disk": 750e9, "logical_cpu_count": 7, "available_nodes_per_dc": {"dc1": 1}}


class FakeCloudRift:
    def __init__(self):
        self.balance = 2000.0          # cents
        self.holds = []
        self.instances = {}
        self.terminated = []
        self.rented = 0
        self.volumes = []
        self.rent_requests = []
        self.refuse_rent = False

    def add(self, iid, tags=()):
        self.instances[iid] = {"id": iid, "status": "Active", "tags": list(tags), "instance_name": iid,
                               "resource_info": {"cost_per_hour": 195, "instance_type": "rtxpro6000.1"}}

    def add_disk(self, n, name="comfy-on-tap-worker", status="Available", kind="rtxpro6000", **kw):
        """A VM disk as /volumes/list shows it. n: a digit, also the day it was saved."""
        vid = f"{n}" * 8 + "-0000-0000-0000-" + f"{n}" * 12
        self.volumes.append({**{"id": vid, "name": name, "status": status, "attached_executor_id": None,
                                "updated_at": f"2026-12-0{n}T10:00:00.1234567Z", "backend": {"Qemu": {
                                    "node_id": f"node{n}", "instance_type_name": kind, "variant_name": "1",
                                    "protected_until": f"2026-12-0{n}T10:10:00.123456789Z"}}}, **kw})
        return vid

    def __call__(self, path, data, auth=True, timeout=60):
        if path == "/volumes/list":
            return {"volumes": self.volumes}
        if path == "/ssh-keys/list":
            return {"keys": [{"id": "key1", "name": "comfy-on-tap-controller", "public_key": "ssh-ed25519 AAAA x"}]}
        if path == "/recipes/list":
            return {}
        if path == "/account/info":
            return {"balance": self.balance, "pending": 0, "holds": self.holds}
        if path == "/instance-types/list":
            return {"instance_types": [{"manufacturer": "NVIDIA", "brand_short": "RTX PRO 6000", "variants": [GPU]}]}
        if path == "/instances/list":
            ids = data["selector"].get("ById")
            return {"instances": [i for k, i in self.instances.items() if ids is None or k in ids]}
        if path == "/instances/terminate":
            for iid in data["selector"]["ById"]:
                self.terminated.append(iid)
                self.instances.pop(iid, None)
            return {}
        if path == "/instances/rent":
            self.rent_requests.append(data)
            if self.refuse_rent:
                raise ctl.ProviderError("node is not available")
            self.rented += 1
            self.add("rented", data["tags"])
            return {"instance_ids": ["rented"]}
        raise AssertionError(f"unexpected API call {path}")


class Base(unittest.TestCase):
    def setUp(self):
        (ctl.DATA / "state").mkdir(exist_ok=True)
        (ctl.DATA / "logs").mkdir(exist_ok=True)
        ctl.SECRETS.mkdir(exist_ok=True)
        (ctl.SECRETS / "cloudrift_api_key").write_text("fake")
        ctl.PASSWORD_FILE.write_text("correct horse\n")
        self.cloud = ctl.PROVIDER.api = FakeCloudRift()
        ctl.STATE.clear()
        ctl.STATE.update({"phase": "off", "detail": "", "alerts": [], "idle_minutes": 30})
        ctl.TUNNEL.ensure = lambda st: True
        ctl.TUNNEL.stop = lambda st=None: None
        ctl.poll_worker = lambda: None
        ctl.RT.warned = set()
        ctl.RT.busy_tasks = set()
        ctl.RT.orphan_seen = {}
        ctl.RT.others = []
        ctl.RT.queue_info = None
        ctl.RT.provision_thread = None
        ctl.RT.balance_due = ctl.RT.inst_due = 0
        ctl.RT.inst, ctl.RT.holds = None, {}
        ctl.RT.orphans_at = time.time()
        ctl.RT.offers, ctl.RT.offers_at, ctl.RT.disks = None, 0, []
        ctl.RT.cancel.clear()
        ctl.C["max_hours"] = 0

    def worker_on(self, **kw):
        now = time.time()
        self.cloud.add("w1", [ctl.TAG])
        ctl.set_state(**{**dict(phase="on", instance_id="w1", instance_type="rtxpro6000.1", cost_per_hour_cents=195.0,
                                rented_at=now - 600, last_activity=now, host="192.0.2.1", ssh_port=22, user="u",
                                setup_done=True), **kw})

    def alerts(self):
        return " | ".join(a["title"] for a in ctl.st_get("alerts"))


class MoneyGuards(Base):
    def test_healthy_worker_is_left_alone(self):
        self.worker_on()
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, [])

    def test_balance_floor_terminates_before_it_is_crossed(self):
        self.worker_on()
        self.cloud.balance = 505.0                  # above the $5 floor, but the next check could land below it
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["w1"])
        self.assertIn("terminating the GPU worker", self.alerts())

    def test_low_balance_warns_first(self):
        self.worker_on()
        self.cloud.balance = 700.0
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, [])
        self.assertIn("balance low", self.alerts())

    def test_unbilled_usage_counts_against_the_balance(self):
        self.worker_on()
        self.cloud.balance = 700.0
        self.cloud.instances["w1"]["usage_info"] = {"usage": {"secs": 3600}, "accounted_usage": {"secs": 0}}
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["w1"])

    def test_a_hold_for_this_worker_is_not_added_to_its_usage(self):
        self.worker_on()
        self.cloud.balance = 560.0                  # $5 floor + 18 min, just after a start at the $5.65 minimum
        self.cloud.holds = [{"amount": 48.75, "instance_id": "w1", "kind": "Boot"}]          # 15 min of $1.95/h
        self.cloud.instances["w1"]["usage_info"] = {"usage": {"secs": 120}, "accounted_usage": {"secs": 0}}
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, [])
        self.cloud.instances["w1"]["usage_info"]["usage"]["secs"] = 16 * 60                  # more than the hold
        ctl.RT.inst_due = 0
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["w1"])

    def test_turning_off_does_not_show_a_false_negative_balance(self):
        self.worker_on()
        ctl.guard_tick()
        before = ctl.effective_balance()
        self.assertTrue(ctl.stop_worker("turned off")[0])
        self.assertAlmostEqual(ctl.effective_balance(), before, delta=1.0)     # seen: minus hundreds of thousands of dollars
        self.cloud.instances["w1"] = {"id": "w1", "status": "Active", "tags": []}            # CloudRift is slow to stop it
        ctl.guard_tick()
        self.assertAlmostEqual(ctl.effective_balance(), before, delta=1.0)
        self.cloud.instances.pop("w1")
        ctl.RT.inst_due = 0
        ctl.guard_tick()
        self.assertEqual(ctl.st_get("phase"), "off")
        self.assertNotIn("alance", self.alerts())

    def test_a_hold_is_dropped_with_its_worker(self):
        self.worker_on()
        self.cloud.balance = 540.0
        self.cloud.holds = [{"amount": 48.0, "instance_id": "w1", "kind": "Boot"}]
        ctl.refresh_balance()
        ctl.stop_worker("turned off")
        ctl.guard_tick()                                                     # confirms it is off
        self.assertEqual(ctl.st_get("phase"), "off")
        ctl.guard_tick()                                                     # CloudRift still lists the hold
        self.assertEqual(ctl.effective_balance(), 540.0)
        self.assertNotIn("balance is", self.alerts())

    def test_usage_keeps_counting_while_cloudrift_does_not_answer(self):
        self.worker_on()
        ctl.guard_tick()
        ctl.RT.inst_at -= 600                                                # last read 10 minutes ago
        real, ctl.PROVIDER.machine = ctl.PROVIDER.machine, lambda iid: (_ for _ in ()).throw(ctl.ProviderError("down"))
        self.addCleanup(setattr, ctl.PROVIDER, "machine", real)
        ctl.RT.inst_due = 0
        ctl.guard_tick()
        self.assertAlmostEqual(ctl.effective_balance(), 2000 - 195 / 6, delta=1.0)

    def test_chosen_cutoff_replaces_the_default(self):
        self.worker_on()
        self.cloud.balance = 400.0                                           # below the default $5
        self.assertTrue(ctl.set_floor(0.01)[0])
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, [])
        self.cloud.balance, ctl.RT.balance_due = 10.0, 0                     # 10 cents: about 3 minutes at $1.95/h
        ctl.guard_tick()
        ctl.RT.balance_due = 0
        self.cloud.balance = 9.0
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["w1"])

    def test_raising_the_cutoff_above_the_balance_turns_the_gpu_off(self):
        self.worker_on()
        ctl.guard_tick()
        self.assertIn("turned off now", ctl.set_floor(25)[1])
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["w1"])

    def test_cutoff_is_at_least_one_cent(self):
        for bad in (0, -1, 0.004, "", None, "abc", float("nan"), float("inf"), [], {}):
            self.assertFalse(ctl.set_floor(bad)[0], bad)
        self.assertEqual(ctl.floor_cents(), 500.0)
        self.assertTrue(ctl.set_floor("0.01")[0])
        self.assertEqual(ctl.floor_cents(), 1.0)
        self.assertEqual(ctl.warn_cents(), 251.0)                            # keeps its $2.50 distance
        with mock.patch.dict(ctl.C, floor=0.0):
            ctl.STATE.pop("floor_cents")
            self.assertEqual(ctl.floor_cents(), 1.0)

    def test_turning_on_uses_the_chosen_cutoff(self):
        ctl.RT.offers = None
        with mock.patch.object(ctl, "provision", lambda *a: None):
            self.cloud.balance = 600.0                                       # enough for the default $5, not for $5.50
            ctl.set_floor(5.50)
            ok, msg = ctl.start_worker()
            self.assertFalse(ok)
            self.assertIn("5.50", msg)
            self.cloud.balance = 100.0                                       # $1 is enough for a cutoff of one cent
            ctl.set_floor(0.01)
            self.assertTrue(ctl.start_worker()[0])

    def test_a_hold_for_another_instance_counts(self):
        self.worker_on()
        self.cloud.balance = 560.0
        self.cloud.holds = [{"amount": 52.0, "instance_id": "other", "kind": "Boot"}]
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["w1"])

    def test_idle_worker_is_warned_about_then_terminated(self):
        self.worker_on(last_activity=time.time() - 26 * 60)
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, [])
        self.assertIn("idle", self.alerts())
        ctl.set_state(last_activity=time.time() - 31 * 60)
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["w1"])
        ctl.RT.inst_at = 0
        ctl.guard_tick()                            # confirms that it is gone
        self.assertEqual(ctl.st_get("phase"), "off")
        self.assertEqual(ctl.st_get("last_session")["reason"], "idle")

    def test_busy_or_held_worker_is_not_idle(self):
        self.worker_on(last_activity=time.time() - 60 * 60)
        ctl.RT.queue_info, ctl.RT.worker_ok_at = {"queue_running": [1]}, time.time()
        ctl.guard_tick()
        ctl.RT.queue_info = None
        ctl.set_state(last_activity=time.time() - 60 * 60, hold_until=time.time() + 60)
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, [])

    def test_failed_setup_is_terminated_after_the_grace_period(self):
        self.worker_on(phase="error", setup_done=False, failure_at=time.time() - 9 * 60)
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, [])
        ctl.set_state(failure_at=time.time() - 11 * 60)
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["w1"])

    def test_session_limit(self):
        self.worker_on(rented_at=time.time() - 3 * 3600)
        ctl.C["max_hours"] = 2
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["w1"])

    def test_failed_termination_is_retried(self):
        self.worker_on(phase="stopping", terminate_requested_at=time.time() - 120)
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["w1"])

    def test_orphans_are_terminated_and_other_instances_are_not(self):
        self.cloud.add("orphan", [ctl.TAG])
        self.cloud.add("someone-elses", [])
        ctl.check_orphans(False)
        self.assertEqual(self.cloud.terminated, [])
        ctl.check_orphans(False)
        self.assertEqual(self.cloud.terminated, ["orphan"])
        self.assertIn("someone-elses", self.cloud.instances)

    def test_cannot_turn_on_near_the_floor(self):
        self.cloud.balance = 560.0                  # $5 floor + 20 min at $1.95/h = $5.65
        ctl.RT.offers = None
        ok, message = ctl.start_worker()
        self.assertFalse(ok)
        self.assertIn("too low", message)
        self.assertEqual(self.cloud.rented, 0)


class FirstStart(Base):
    def test_a_new_install_starts_with_the_cheapest_gpu_and_a_choice_is_kept(self):
        ctl.STATE_FILE.unlink(missing_ok=True)
        ctl.init_state()
        self.assertEqual(ctl.st_get("gpu_choice"), "cheapest")
        ctl.set_state(gpu_choice="auto")
        ctl.init_state()
        self.assertEqual(ctl.st_get("gpu_choice"), "auto")


class SavedDisks(Base):
    """Starting a worker from the disk that an earlier one left behind."""
    def setUp(self):
        super().setUp()
        ctl.SSH_DIR.mkdir(exist_ok=True)
        ctl.SSH_KEY.with_name(ctl.SSH_KEY.name + ".pub").write_text("ssh-ed25519 AAAA x")
        self.setups = []
        stubs = {"wait_vm": lambda: None, "wait_ssh": lambda: None, "add_extra_keys": lambda st: None,
                 "setup_worker": lambda *a: self.setups.append(a), "wipe_secrets": lambda st: None}
        for name, fn in stubs.items():
            patch = mock.patch.object(ctl, name, fn)
            patch.start()
            self.addCleanup(patch.stop)
        ctl.RT.worker = ctl.RT.worker_err = None

    def resume(self, disk):
        ctl.set_state(gpu_choice="disk:" + disk, phase="starting")
        ctl.provision([], [])
        return ctl.st_get("phase"), ctl.st_get("detail")

    def test_only_our_free_disks_are_listed_newest_first(self):
        old, new = self.cloud.add_disk(1), self.cloud.add_disk(3)
        busy = self.cloud.add_disk(2, kind="v100")
        self.cloud.add_disk(4, name="somebody-elses-vm")
        self.cloud.add_disk(5, status="Attached", attached_executor_id="w1")
        self.cloud.volumes.append({"id": "c", "name": "comfy-on-tap-worker", "status": "Available", "backend": {"Ceph": {}}})
        ctl.offers(refresh=True)
        self.assertEqual([d["disk_id"] for d in ctl.RT.disks], [new, busy, old])
        self.assertEqual([d["free"] for d in ctl.RT.disks], [True, False, True])
        self.assertEqual(ctl.RT.disks[0]["cost_per_hour_cents"], 195)
        self.assertEqual([k for k in ctl.RT.disks[0] if k.startswith("_")], [])

    def test_a_disk_list_error_does_not_hide_the_gpus(self):
        self.cloud.volumes = ["not what we expect"]
        self.assertEqual(len(ctl.offers(refresh=True)), 1)
        self.assertEqual(ctl.RT.disks, [])

    def test_resume(self):
        disk = self.cloud.add_disk(1)
        self.assertEqual(self.resume(disk), ("on", "Ready"))
        req = self.cloud.rent_requests[0]
        self.assertEqual(req["boot_volume_id"], disk)
        self.assertEqual(req["selector"], {"ByNodeId": {"node_id": "node1", "instance_type": "rtxpro6000.1"}})
        self.assertNotIn("image_url", req["config"]["VirtualMachine"])
        self.assertEqual(req["tags"], [ctl.TAG])                             # so a lost one is found and terminated
        self.assertEqual(ctl.st_get("cost_per_hour_cents"), 195)             # the money guards need the price
        self.assertEqual(len(self.setups), 1)
        self.assertIn("Resumed", self.alerts())

    def test_a_normal_start_does_not_use_a_disk(self):
        self.cloud.add_disk(1)
        ctl.set_state(gpu_choice="auto", phase="starting")
        ctl.provision([], [])
        self.assertNotIn("boot_volume_id", self.cloud.rent_requests[0])
        self.assertIsNone(ctl.st_get("boot_disk"))

    def test_nothing_is_rented_when_the_disk_cannot_be_used(self):
        phase, why = self.resume("9" * 8 + "-0000-0000-0000-" + "9" * 12)
        self.assertEqual(phase, "off")
        self.assertIn("gone", why)
        phase, why = self.resume(self.cloud.add_disk(2, kind="v100"))
        self.assertEqual(phase, "off")
        self.assertIn("no v100.1 machine is free", why)
        self.cloud.balance = 510.0
        phase, why = self.resume(self.cloud.add_disk(1))
        self.assertEqual(phase, "off")
        self.assertIn("too low", why)
        self.assertEqual(self.cloud.rent_requests, [])

    def test_machine_taken_by_somebody_else(self):
        self.cloud.refuse_rent = True
        phase, why = self.resume(self.cloud.add_disk(1))
        self.assertEqual(phase, "off")
        self.assertIn("somebody else", why)
        self.assertEqual(len(self.cloud.rent_requests), 1)                   # and it did not rent another one instead

    def test_a_disk_that_refuses_our_key_is_ended_and_not_offered_again(self):
        disk = self.cloud.add_disk(1)
        def refuse():
            raise ctl.KeyRefused("Permission denied")
        with mock.patch.object(ctl, "wait_ssh", refuse):
            phase, why = self.resume(disk)
        self.assertEqual(phase, "off")
        self.assertIn("does not accept", why)
        self.assertEqual(self.cloud.terminated, ["rented"])
        ctl.offers(refresh=True)
        self.assertEqual(ctl.RT.disks, [])

    def test_a_disk_whose_setup_fails_is_not_offered_again(self):
        disk = self.cloud.add_disk(1)
        with mock.patch.object(ctl, "setup_worker", mock.Mock(side_effect=RuntimeError("broken"))):
            self.assertEqual(self.resume(disk)[0], "error")
        ctl.set_state(failure_at=time.time() - 3600)
        ctl.RT.provision_thread = None
        ctl.guard_tick()                                                     # ends it after the grace period
        ctl.RT.inst_due = 0
        ctl.guard_tick()
        self.assertEqual(ctl.st_get("phase"), "off")
        self.assertEqual(ctl.st_get("bad_disks"), [disk])

    def test_guards_cover_a_resumed_worker(self):
        self.resume(self.cloud.add_disk(1))
        self.cloud.balance, ctl.RT.balance_due = 505.0, 0
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["rented"])

    def test_choice_names(self):
        for good in ("auto", "cheapest", "v100-6.1|dc1", "v100-6.1", "disk:12345678-abcd-11f1-a000-000000000001"):
            self.assertTrue(ctl.GPU_CHOICE.match(good), good)
        for bad in ("", "disk:", "disk:../../x", "a|b|c", "a b", "disk:12345678-abcd-11f1-a000-000000000001;x"):
            self.assertFalse(ctl.GPU_CHOICE.match(bad), bad)


class Tokens(Base):
    def test_tokens_are_wiped_before_the_worker_is_ended(self):
        order = []
        (ctl.SECRETS / "hf_token").write_text("secret")
        self.addCleanup((ctl.SECRETS / "hf_token").unlink)
        self.worker_on()
        run = lambda cmd, **kw: order.append(cmd[-1])
        real = ctl.PROVIDER.api
        ctl.PROVIDER.api = lambda path, data, **kw: (order.append(path), real(path, data))[1]
        with mock.patch.object(ctl.subprocess, "run", run):
            ctl.stop_worker("turned off")
        self.assertIn("rm -f secrets.env", order[0])
        self.assertEqual(order[1], "/instances/terminate")

    def test_an_unreachable_worker_is_still_ended(self):
        (ctl.SECRETS / "hf_token").write_text("secret")
        self.addCleanup((ctl.SECRETS / "hf_token").unlink)
        self.worker_on()
        with mock.patch.object(ctl.subprocess, "run", mock.Mock(side_effect=ctl.subprocess.TimeoutExpired("ssh", 8))):
            ctl.stop_worker("turned off")
        self.assertEqual(self.cloud.terminated, ["w1"])


class Login(Base):
    @classmethod
    def setUpClass(cls):
        cls.server = ctl.Server(("127.0.0.1", 0), ctl.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        super().setUp()
        self.started = []
        self.addCleanup(setattr, ctl, "start_worker", ctl.start_worker)
        ctl.start_worker = lambda *a: (self.started.append(a), (True, "started"))[1]

    def call(self, method, path, body=None, host="gpu.example:8190", csrf=True, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        h = {"Host": host, "Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in headers.items()}}
        if csrf:
            h["X-Comfy-On-Tap"] = "1"
        c.request(method, path, json.dumps(body or {}) if method == "POST" else None, h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, (json.loads(raw) if raw[:1] in b"{[" else raw.decode()), r.getheader("Set-Cookie")

    def login(self):
        code, _, cookie = self.call("POST", "/api/login", {"password": "correct horse"})
        self.assertEqual(code, 200)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        return cookie.split(";")[0]

    def test_without_a_login_nothing_is_shown_or_done(self):
        _, st, _ = self.call("GET", "/api/status")
        self.assertEqual(st, {"phase": "off", "login_required": True})
        for path in ("/api/log", "/api/offers", "/api/templates", "/api/models/jobs/x"):
            self.assertEqual(self.call("GET", path)[0], 401, path)
        for path in ("/api/on", "/api/off", "/api/gpu", "/api/idle", "/api/hold", "/api/models/ensure",
                     "/api/nodes/sync", "/api/alerts/clear"):
            self.assertEqual(self.call("POST", path)[0], 401, path)
        self.assertEqual(self.started, [])

    def test_login_page_and_health_are_open(self):
        code, page, _ = self.call("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn('id="login"', page)
        self.assertEqual(self.call("GET", "/api/health")[0], 200)

    def test_password_login(self):
        self.assertEqual(self.call("POST", "/api/login", {"password": "wrong"})[0], 403)
        cookie = self.login()
        self.assertIn("balance", self.call("GET", "/api/status", Cookie=cookie)[1])
        self.assertEqual(self.call("POST", "/api/on", Cookie=cookie)[0], 200)
        self.assertEqual(len(self.started), 1)

    def test_bad_cookies(self):
        good = self.login()
        for bad in ("comfy_on_tap=", "comfy_on_tap=1.2", "comfy_on_tap=9999999999.abc", good[:-1] + "?",
                    f"comfy_on_tap={int(time.time()) - 5}.{ctl._sign(int(time.time()) - 5)}"):
            self.assertEqual(self.call("POST", "/api/on", Cookie=bad)[0], 401, bad)

    def test_changing_the_password_logs_everybody_out(self):
        cookie = self.login()
        ctl.PASSWORD_FILE.write_text("another one\n")
        self.assertEqual(self.call("POST", "/api/on", Cookie=cookie)[0], 401)

    def test_password_as_bearer_token_for_scripts(self):
        self.assertEqual(self.call("POST", "/api/on", Authorization="Bearer correct horse")[0], 200)
        self.assertEqual(self.call("POST", "/api/on", Authorization="Bearer wrong")[0], 401)

    def test_comfyui_container_can_fetch_models_but_not_turn_the_gpu_on(self):
        token = {"X_Bridge_Token": ctl.bridge_token()}
        item = {"directory": "checkpoints", "name": "a.safetensors", "url": "https://huggingface.co/a/b.safetensors"}
        self.assertEqual(self.call("POST", "/api/models/ensure", {"items": [item]}, **token)[0], 409)   # worker is off
        self.assertEqual(self.call("GET", "/api/models/jobs/x", **token)[0], 404)
        for path in ("/api/on", "/api/off", "/api/gpu", "/api/hold", "/api/idle", "/api/floor"):
            self.assertEqual(self.call("POST", path, **token)[0], 401, path)
        self.assertNotIn("balance", self.call("GET", "/api/status", **token)[1])
        self.assertEqual(self.started, [])

    def test_cutoff_route(self):
        self.assertEqual(self.call("POST", "/api/floor", {"dollars": 2})[0], 401)
        bearer = {"Authorization": "Bearer correct horse"}
        self.assertEqual(self.call("POST", "/api/floor", {"dollars": 0}, **bearer)[0], 400)
        self.assertEqual(self.call("POST", "/api/floor", {"dollars": 2}, **bearer)[0], 200)
        self.assertEqual(self.call("GET", "/api/status", **bearer)[1]["balance"]["floor_cents"], 200)

    def test_other_host_names_and_cross_site_posts_are_refused(self):
        cookie = self.login()
        self.assertEqual(self.call("GET", "/api/status", host="evil.example")[0], 403)
        self.assertEqual(self.call("POST", "/api/on", csrf=False, Cookie=cookie)[0], 403)
        self.assertEqual(self.call("GET", "/api/health", host="192.0.2.10:8190")[0], 200)

    def test_generated_password(self):
        ctl.PASSWORD_FILE.unlink()
        pw = ctl.panel_password()
        self.assertGreaterEqual(len(pw), 20)
        self.assertEqual(ctl.PASSWORD_FILE.stat().st_mode & 0o777, 0o600)
        self.assertEqual(ctl.panel_password(), pw)


class ModelDownloads(unittest.TestCase):
    def test_only_safe_names_from_known_hosts(self):
        ok = {"directory": "loras", "name": "a.safetensors", "url": "https://huggingface.co/x/a.safetensors"}
        bad = [{**ok, "url": "http://huggingface.co/x"}, {**ok, "url": "https://huggingface.co.evil.example/x"},
               {**ok, "directory": "../../.ssh"}, {**ok, "name": "../x"}, {**ok, "name": "a b"}, {"name": "x"}]
        good, refused = ctl.validate_models([ok] + bad)
        self.assertEqual(good, [ok])
        self.assertEqual(len(refused), len(bad))


if __name__ == "__main__":
    unittest.main()
