# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
"""Tests of the controller's login and money guards, against a fake CloudRift. Nothing is rented.

    python3 -m unittest discover tests          (Python 3.9 or newer; no packages needed)
"""
import http.client
import importlib.util
import io
import json
import os
import pathlib
import subprocess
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
REAL_MEASURE = ctl.measure_speed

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
        ctl.measure_speed = lambda st: {}
        ctl.RT.need = ctl.RT.start_need = ctl.RT.switching = None
        ctl.RT.start_args, ctl.RT.sizes = ([], []), {}
        ctl.RT.setup_hist.clear()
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

    def test_disks_that_cloudrift_renamed_are_found(self):
        a = self.cloud.add_disk(1)
        b = self.cloud.add_disk(3, name="comfy-on-tap-worker-33333333")     # as on 2026-12-13, with the start of its id
        self.cloud.add_disk(4, name="comfy-on-tap-worker-33333333")         # not its own id
        self.cloud.add_disk(5, name="comfy-on-tap-worker-test")
        ctl.offers(refresh=True)
        self.assertEqual([d["disk_id"] for d in ctl.RT.disks], [b, a])
        self.assertAlmostEqual(ctl.RT.disks[1]["saved_at"], 1764583200.0 + 365 * 86400, delta=1)        # when it ended: 10:00, protected until 10:10

    def test_a_disk_of_an_unfinished_setup_says_so(self):
        disk = self.cloud.add_disk(1, created_at="2026-12-01T09:20:00Z")
        other = self.cloud.add_disk(2, created_at="2026-12-02T09:20:00Z")
        at = ctl.parse_time("2026-12-01T09:20:04Z") if hasattr(ctl, "parse_time") else 1764580804.0 + 365 * 86400
        def ended(**kw):
            ctl.set_state(**{**dict(phase="stopping", instance_id="w", node_id="node1", rented_at=at, setup_done=False), **kw})
            ctl.finish_stop(None)
            ctl.offers(refresh=True)
            return {d["disk_id"]: d["unfinished"] for d in ctl.RT.disks}
        self.assertEqual(ended(), {disk: True, other: False})
        self.assertEqual(ended(boot_disk=disk, rented_at=at + 9000, setup_done=True), {disk: False, other: False})      # resumed and done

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


class StartProgress(Base):
    """What a start shows while it runs, so that minutes of silence do not look like a hang."""
    def starting(self, step="install", minutes=1.0, **kw):
        now = time.time()
        ctl.RT.setup_bytes, ctl.RT.setup_seen = None, 0.0
        ctl.set_state(**{**dict(phase="starting", step=step, step_at=now - minutes * 60, start_at=now - minutes * 60 - 60,
                                start_models=False, instance_id="w1", cost_per_hour_cents=195.0, rented_at=now), **kw})

    def now(self):
        return ctl.status()["progress"]

    def test_only_while_starting(self):
        for phase in ("off", "on", "stopping", "error"):
            self.starting(phase=phase)
            self.assertIsNone(self.now())
        self.starting()
        self.assertEqual([s["state"] for s in self.now()["steps"]], ["done", "done", "now", "next"])

    def test_state_from_before_this_existed(self):
        ctl.set_state(phase="starting", detail="Starting")
        self.assertIsNone(self.now())

    def test_a_start_goes_through_the_steps_in_order(self):
        seen = []
        real = ctl.set_step
        def note(step, detail):
            real(step, detail)
            if not seen or seen[-1] != step:
                seen.append(step)
        def setup(st, preload, extra):
            ctl.set_step("install", "Copying setup files to the worker")
            for line in ("== Machine", "== System packages", "== ComfyUI (v1)", "== Custom nodes", "== Waiting for model downloads",
                         "== Models", "== ComfyUI service", " ready", "== Done"):
                ctl.setup_line(line)
        def vm():
            ctl.set_step("boot", "Waiting for the VM")
        ctl.set_state(gpu_choice="auto", phase="starting", start_models=True)
        ctl.RT.worker_err = None
        with mock.patch.object(ctl, "set_step", note), mock.patch.object(ctl, "setup_worker", setup), \
                mock.patch.object(ctl, "wait_vm", vm), mock.patch.object(ctl, "wait_ssh", lambda: None), \
                mock.patch.object(ctl, "worker_ssh_keys", lambda: []), mock.patch.object(ctl, "add_extra_keys", lambda st: None):
            ctl.provision([], [])
        self.assertEqual(seen, ["rent", "boot", "install", "models", "launch"])
        self.assertEqual(ctl.st_get("phase"), "on")

    def test_models_are_a_step_only_when_some_were_chosen(self):
        self.starting()
        ctl.setup_line("== Waiting for model downloads")
        self.assertEqual((self.now()["step"], len(self.now()["steps"])), (3, 4))
        self.starting(start_models=True)
        ctl.setup_line("== Waiting for model downloads")
        self.assertEqual((self.now()["step"], len(self.now()["steps"])), (4, 5))

    def test_the_clock_of_a_step_is_not_reset_by_news_about_it(self):
        self.starting(minutes=4)
        ctl.setup_line("== Custom nodes")
        self.assertAlmostEqual(self.now()["step_s"], 240, delta=2)
        self.assertAlmostEqual(self.now()["elapsed_s"], 300, delta=2)
        ctl.setup_line("== ComfyUI service")
        self.assertLess(self.now()["step_s"], 2)

    def test_slow_but_reporting_is_not_called_stuck(self):
        self.starting(minutes=20)
        ctl.setup_line("@@ disk 3000000000")
        g = self.now()
        self.assertEqual((g["setup_bytes"], g["silent"]), (3000000000, False))
        self.assertIn("still reporting", g["note"])
        ctl.RT.setup_seen -= 180
        g = self.now()
        self.assertTrue(g["silent"])
        self.assertIn("has not reported for 3 min", g["note"])

    def test_a_report_in_the_middle_of_a_line(self):
        self.starting()
        lines = []
        with mock.patch.object(ctl, "ensure_master", lambda st: None), mock.patch.object(ctl, "log", lambda m, src="": lines.append(m)), \
                mock.patch.object(ctl, "ssh_cmd", lambda st, remote: ["printf", "== ComfyUI service\\nwaiting..@@ disk 5\\n@@ disk 7\\n ready\\n"]):
            ctl.stream({}, "x", on_line=ctl.setup_line)
        self.assertEqual(lines, ["== ComfyUI service", "waiting..", " ready"])
        self.assertEqual((ctl.RT.setup_bytes, ctl.st_get("step")), (7, "launch"))

    def test_odd_reports_are_ignored(self):
        self.starting()
        for line in ("@@ ", "@@ disk", "@@ disk x", "@@ disk -5"):
            ctl.setup_line(line)
        self.assertEqual(self.now()["setup_bytes"], 0)

    def test_billing_is_mentioned_only_once_something_is_rented(self):
        self.starting()
        self.assertIn("billed", " ".join(self.now()["tips"]))
        self.starting(step="rent", instance_id=None)
        self.assertNotIn("billed", " ".join(self.now()["tips"]))

    def test_a_saved_disk_is_expected_to_be_quicker(self):
        self.starting(boot_disk="d1")
        self.assertIn("already on the saved disk", self.now()["hint"])
        self.assertNotIn("half an hour", self.now()["expect"])


def offer(name, dc, cents, vram=24, disk=800, **kw):
    return {**{"name": name, "datacenter": dc, "brand": name.upper(), "vram_gib": vram, "vcpu": 8, "ram_gib": 64, "disk_gb": disk,
               "cost_per_hour_cents": cents, "free_nodes": 1}, **kw}


def need(total_gb, largest_gb):
    return {"files": [], "bytes": total_gb * 1e9, "unknown": 0, "unlinked": [], "at": time.time(),
            "largest": {"name": "big.safetensors", "bytes": largest_gb * 1e9}, "room_gib": 3, "modern": True,
            "peak_gib": largest_gb / 1.0737 + 3, "all_gib": total_gb / 1.0737 + 3}


class Choosing(Base):
    """Places that were slow, and workflows that need room."""
    FAST, SLOW = {"PyPI": 20.0, "PyTorch": 30.0}, {"PyPI": 0.06, "PyTorch": 6.8}

    def setUp(self):
        super().setUp()
        self.market = [offer("small", "ap-east-tw-1", 25, 16), offer("mid", "usny-1", 40, 24), offer("large", "ustx-1", 190, 96),
                       offer("dear", "ustx-1", 900, 96)]
        self.rents, self.speed = [], {}
        ctl.set_state(gpu_choice="cheapest")
        def rent(o, keys, name, tag, node_id=None, disk_id=None):
            self.rents.append(o["name"])
            self.cloud.add("m%d" % len(self.rents), [tag])
            return "m%d" % len(self.rents)
        def patch(obj, name, value):
            m = mock.patch.object(obj, name, value)
            m.start()
            self.addCleanup(m.stop)
        patch(ctl.PROVIDER, "offers", lambda n: [dict(o) for o in self.market])
        patch(ctl.PROVIDER, "rent", rent)
        patch(ctl, "measure_speed", lambda st: self.speed.get(st["datacenter"], self.FAST))
        patch(ctl, "worker_ssh_keys", lambda: [])
        patch(ctl, "setup_worker", lambda *a: None)
        for name in ("wait_vm", "wait_ssh"):
            patch(ctl, name, lambda: None)
        for name in ("add_extra_keys", "wipe_secrets"):
            patch(ctl, name, lambda st: None)
        ctl.RT.worker = ctl.RT.worker_err = None

    def start(self, choice="cheapest"):
        ctl.offers(refresh=True)
        ctl.set_state(phase="starting", gpu_choice=choice)
        ctl.RT.start_need = ctl.current_need()
        ctl.provision([], [])
        return self.rents

    def shown(self, choice="cheapest"):
        ctl.offers(refresh=True)
        ctl.set_state(gpu_choice=choice)
        o = ctl.chosen_offer()
        return o and o["name"]

    def test_auto_moves_on_once_from_a_slow_place(self):
        self.speed = {"ap-east-tw-1": self.SLOW}
        self.assertEqual(self.start(), ["small", "mid"])
        self.assertEqual((self.cloud.terminated, ctl.st_get("phase")), (["m1"], "on"))
        self.assertIn("somewhere else", self.alerts())

    def test_two_slow_places_do_not_start_a_tour(self):
        self.speed = {"ap-east-tw-1": self.SLOW, "usny-1": self.SLOW}
        self.assertEqual(self.start(), ["small", "mid"])
        self.assertEqual((self.cloud.terminated, ctl.st_get("phase")), (["m1"], "on"))

    def test_a_slow_place_is_kept_when_there_is_no_better_one_under_the_price_cap(self):
        self.market = [self.market[0], self.market[3]]
        self.speed = {"ap-east-tw-1": self.SLOW}
        self.assertEqual(self.start(), ["small"])
        self.assertEqual(self.cloud.terminated, [])

    def test_a_gpu_picked_by_hand_is_never_replaced(self):
        self.speed = {"ap-east-tw-1": self.SLOW}
        self.assertEqual(self.start("small|ap-east-tw-1"), ["small"])
        self.assertEqual(self.cloud.terminated, [])
        self.assertIn("downloads slowly", self.alerts())

    def test_no_measurement_changes_nothing(self):
        self.speed = {"ap-east-tw-1": {}}
        self.assertEqual(self.start(), ["small"])

    def test_auto_avoids_a_place_that_was_slow_and_shows_that_before_renting(self):
        ctl.remember_place("ap-east-tw-1", slow=True)
        self.assertEqual(self.shown(), "mid")
        self.assertEqual(self.start(), ["mid"])

    def test_slow_is_forgotten_after_a_while(self):
        ctl.remember_place("ap-east-tw-1", slow=True)
        ctl.STATE["places"]["ap-east-tw-1"]["ts"] -= 15 * 86400
        self.assertEqual(self.shown(), "small")

    def test_a_quick_start_is_remembered(self):
        self.start()
        self.assertFalse(ctl.st_get("places")["ap-east-tw-1"]["slow"])
        self.assertIsNotNone(ctl.st_get("places")["ap-east-tw-1"]["ready_min"])

    def test_auto_takes_a_gpu_that_holds_the_largest_model(self):
        ctl.RT.need = need(30, 20)
        self.assertEqual(self.shown(), "mid")
        ctl.RT.need = need(60, 40)
        self.assertEqual(self.shown(), "large")
        self.assertEqual(self.start(), ["large"])
        ctl.RT.need = need(200, 150)                                         # none holds it: the least spill-over, with a warning
        self.assertEqual(self.shown(), "large")                              # not "dear": over the price cap
        s = ctl.status()
        self.assertEqual({o["fit"] for o in s["offers"]}, {"tight"})
        self.assertEqual((s["recommend"]["choice"], s["recommend"]["spill_gib"] > 40), ("large|ustx-1", True))

    def test_the_recommendation_for_flux_fill_on_a_real_gpu_list(self):
        """Sizes and offers as they were on 2026-12-13."""
        self.market = [offer("v16", "usny-1", 25, 16, 410, brand="V100 SXM2"), offer("v32", "ustx-1", 27.84, 32, 400, brand="V100 SXM3"),
                       offer("4090", "ap-east-tw-2", 39, 24, 450, brand="RTX 4090"), offer("l40s", "ap-east-tw-2", 65, 48, 300, brand="L40S"),
                       offer("5090uk", "eu-west-uk-1", 65, 32, 400, brand="RTX 5090"), offer("5090us", "na_west_us_1", 89, 32, 750, brand="RTX 5090"),
                       offer("a100", "ustx-1", 149, 40, 1000, brand="A100 SXM4 40GB")]
        files = [("text_encoders", "clip_l.safetensors", 246144152), ("text_encoders", "t5xxl_fp16.safetensors", 9787841024),
                 ("vae", "ae.safetensors", 335304388), ("diffusion_models", "flux1-fill-dev.safetensors", 23804922408)]
        nodes = [{"type": "UNETLoader", "properties": {"models": [
            {"directory": d, "name": n, "url": "https://huggingface.co/x/" + n} for d, n, _ in files]}}]
        ctl.RT.sizes = {"https://huggingface.co/x/" + n: b for _, n, b in files}
        ctl.remember_place("ap-east-tw-2", slow=True)
        ctl.RT.need = ctl.workflow_need({"nodes": nodes})
        self.assertEqual((ctl.RT.need["peak_gib"], ctl.RT.need["all_gib"]), (24.2, 33.8))
        self.assertEqual(self.shown(), "5090uk")                             # Auto agrees with the recommendation
        s = ctl.status()
        self.assertEqual(s["recommend"], {"choice": "5090uk|eu-west-uk-1", "spill_gib": 0, "holds_all": False, "all_choice": "a100|ustx-1"})
        seen = {o["name"]: (o["fit"], o["spill_gib"], o["old"]) for o in s["offers"]}
        self.assertEqual(seen["4090"], ("tight", 0.9, False))
        self.assertEqual(seen["v32"], (None, 0, True))
        self.assertEqual(seen["l40s"], ("all", 0, False))

    def test_a_disk_that_is_too_small_is_not_rented_by_auto(self):
        self.market[0]["disk_gb"] = 100
        ctl.RT.need = need(70, 10)
        self.assertEqual(self.shown(), "mid")
        self.market = self.market[:1]
        self.assertIsNone(self.shown())
        self.start()
        self.assertEqual((self.rents, ctl.st_get("phase")), ([], "off"))
        self.assertEqual(self.start("small|ap-east-tw-1"), ["small"])        # by hand it is the user's decision

    def test_a_workflow_is_forgotten(self):
        ctl.RT.need = {**need(60, 40), "at": time.time() - 3601}
        self.assertEqual(self.shown(), "small")

    def test_place_names(self):
        for dc, place in (("eu_west_nl_am_1", "Netherlands"), ("eu-west-uk-lo-4", "UK"), ("na_west_us_gr_1", "US West"),
                          ("usny01_a01", "New York, US"), ("mars_1", "mars_1")):
            self.assertEqual(ctl.PROVIDER.place(dc), place)

    def test_more_than_one_datacenter_in_one_place(self):
        self.market.append(offer("small", "ap-east-tw-2", 26, 16))
        ctl.offers(refresh=True)
        self.assertEqual([o["place"] for o in ctl.RT.offers][:3], ["Taiwan (ap-east-tw-1)", "Taiwan (ap-east-tw-2)", "New York, US"])

    # ---- switching
    def slow_start(self):
        ctl.offers(refresh=True)
        self.cloud.add("w1", [ctl.TAG])
        now = time.time()
        ctl.set_state(phase="starting", step="install", step_at=now, start_at=now, instance_id="w1", datacenter="ap-east-tw-1",
                      vram_gib=16, cost_per_hour_cents=25.0, rented_at=now, slow_note="slow", last_activity=now)

    def settle(self):
        for _ in range(60):
            ctl.RT.inst_due = 0
            ctl.guard_tick()
            if ctl.st_get("phase") == "on" or ctl.RT.switching is None and ctl.st_get("phase") == "off":
                return
            time.sleep(0.1)

    def test_the_switch_that_is_offered_works(self):
        self.slow_start()
        g = ctl.status()["progress"]["switch"]
        self.assertEqual((g["choice"], g["cents"]), ("mid|usny-1", 40))
        self.assertTrue(ctl.switch_worker(g["choice"], g["cents"])[0])
        self.settle()
        for _ in range(50):
            if ctl.st_get("phase") == "on":
                break
            time.sleep(0.1)
        self.assertEqual((self.cloud.terminated, self.rents, ctl.st_get("phase")), (["w1"], ["mid"], "on"))

    def test_nothing_ends_when_the_other_gpu_is_gone_or_dearer(self):
        self.slow_start()
        self.market[1]["cost_per_hour_cents"] = 80
        self.assertIn("now costs", ctl.switch_worker("mid|usny-1", 40)[1])
        self.market.pop(1)
        self.assertIn("no longer free", ctl.switch_worker("mid|usny-1", 40)[1])
        self.assertEqual((self.cloud.terminated, ctl.st_get("phase")), ([], "starting"))

    def test_turning_off_during_a_switch_rents_nothing(self):
        self.slow_start()
        ctl.switch_worker("mid|usny-1", 40)
        ctl.RT.switching = None                                              # what /api/off does first
        self.settle()
        time.sleep(0.7)
        self.assertEqual((self.rents, ctl.st_get("phase")), ([], "off"))

    def test_a_running_worker_cannot_be_switched(self):
        self.worker_on()
        self.assertFalse(ctl.switch_worker("mid|usny-1", 40)[0])
        self.assertEqual(self.cloud.terminated, [])

    def test_crawling_is_noticed_during_the_setup(self):
        self.slow_start()
        ctl.set_state(slow_note=None)
        now = time.time()
        ctl.RT.setup_seen, ctl.RT.setup_bytes = now, 3e9
        ctl.RT.setup_hist.extend((now - 200 + 10 * i, 3e9 + 1e5 * i) for i in range(21))
        g = ctl.status()["progress"]
        self.assertIn("Very little is arriving", g["note"])
        self.assertTrue(g["switch"])
        ctl.RT.setup_hist.append((now, 4e9))
        self.assertEqual(ctl.status()["progress"]["note"], "")


class WorkflowModels(Base):
    GRAPH = {"nodes": [
        {"type": "UNETLoader", "widgets_values": ["big.safetensors"], "properties": {"models": [
            {"name": "big.safetensors", "directory": "diffusion_models", "url": "https://huggingface.co/a/big.safetensors"}]}},
        {"type": "LoraLoader", "widgets_values": ["sub/mine.safetensors", 1.0]},
        {"type": "LoraLoader", "mode": 4, "widgets_values": ["bypassed.safetensors"]},
        {"type": "MarkdownNote", "widgets_values": ["get note.safetensors"]}],
        "definitions": {"subgraphs": [{"nodes": [{"type": "VAELoader", "properties": {"models": [
            {"name": "vae.sft", "directory": "vae", "url": "https://huggingface.co/a/vae.sft"},
            {"name": "bad.sft", "directory": "vae", "url": "https://elsewhere.example/bad.sft"}]}}]}]}}

    def test_sizes(self):
        sizes, asked = {"big": 12e9, "vae": None}, []
        def head(url):
            asked.append(url)
            return sizes["vae" if "vae" in url else "big"]
        with mock.patch.object(ctl, "head_size", head):
            n = ctl.workflow_need(self.GRAPH)
            self.assertEqual((n["bytes"], n["unknown"], n["largest"]["name"]), (12e9, 1, "big.safetensors"))
            self.assertEqual(n["unlinked"], ["mine.safetensors", "bad.sft"])
            self.assertFalse([u for u in asked if "elsewhere" in u])         # only from MODEL_HOSTS
            ctl.workflow_need(self.GRAPH)
            self.assertEqual(len(asked), 3)                                  # the known size is not asked again

    def need_of(self, types=(), **dirs):
        files = [{"directory": d.replace("__", "/"), "name": "m.sft", "bytes": g * 2**30} for d, gs in dirs.items() for g in gs]
        return ctl.memory_need(files, {"nodes": [{"type": x} for x in types]})

    def test_memory(self):
        m = self.need_of(diffusion_models=[20, 20], text_encoders=[5, 9], vae=[1], loras=[2], types=["KSampler"])
        self.assertEqual((m["peak_gib"], m["all_gib"], m["modern"]), (22, 57, True))          # two models take turns
        self.assertEqual(self.need_of(diffusion_models=[4], text_encoders=[5, 9])["peak_gib"], 16)       # the texts are the hardest step
        self.assertEqual(self.need_of(checkpoints=[6], controlnet=[2, 3])["peak_gib"], 13)               # used together
        self.assertFalse(self.need_of(checkpoints=[6])["modern"])
        self.assertEqual(self.need_of(diffusion_models=[10], types=["WanImageToVideo"])["peak_gib"], 18)
        self.assertEqual(self.need_of(diffusion_models=[10], types=["SwanNode"])["peak_gib"], 12)
        self.assertIsNone(self.need_of()["peak_gib"])

    def test_a_workflow_without_models(self):
        n = ctl.workflow_need({"nodes": []})
        self.assertEqual((n["files"], n["bytes"], n["largest"]), ([], 0, None))
        self.assertIsNone(ctl.fit(offer("x", "y", 1), n))
        self.assertIsNone(ctl.recommend([offer("x", "y", 1, cheap_ok=True)], n))


class SpeedCheck(Base):
    def test_reading_the_answers(self):
        real = REAL_MEASURE
        def answer(text):
            return mock.patch.object(ctl, "ssh_run", lambda *a, **k: mock.Mock(stdout=text))
        with answer("200 60000\n206 6800000.5\n206 3715257\n"):
            self.assertEqual(real({}), {"PyPI": 0.06, "PyTorch": 6.8, "Hugging Face": 3.72})
        with answer("000 0\n206 6800000\n404 900\n"):
            self.assertEqual(real({}), {"PyTorch": 6.8, "PyPI": 0.0})          # no connection is slow; a moved file is not
        for text in ("", "000 0\n000 0\n000 0\n", "curl: not found"):
            with answer(text):
                self.assertEqual(real({}), {})


class SetupScript(unittest.TestCase):
    """The reports of worker/bootstrap.sh, with the real script but without installing anything."""
    def run_all(self, base):
        text = (ROOT / "worker" / "bootstrap.sh").read_text()
        self.assertEqual(text.count("while sleep 10 "), 1)
        text = text.replace("while sleep 10 ", "while sleep 0.2 ")
        head, case = text.split('case "$STEP" in', 1)
        stubs = "base() { %s; }; comfy() { :; }; nodes() { :; }; models() { :; }; service() { :; }\n" % base
        with tempfile.TemporaryDirectory() as home:
            (pathlib.Path(home) / "comfy-worker" / "ComfyUI" / ".git").mkdir(parents=True)
            script = pathlib.Path(home) / "bootstrap.sh"
            script.write_text(head + stubs + 'case "$STEP" in' + case)
            t0 = time.time()
            # As the controller runs it: the pipe closes only when nothing is left that can write to it.
            p = subprocess.run(["bash", "-c", "bash bootstrap.sh all 2>&1 | cat; exit ${PIPESTATUS[0]}"], cwd=home, timeout=20,
                               env={**os.environ, "HOME": home}, capture_output=True, text=True)
            return p.returncode, p.stdout, time.time() - t0

    def test_it_reports_and_ends(self):
        code, out, secs = self.run_all("sleep 1.5")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"@@ disk -?\d+\n")
        self.assertIn("== Done", out)
        self.assertLess(secs, 5)

    def test_a_failed_setup_still_ends_with_its_error(self):
        code, out, secs = self.run_all("sleep 0.5; die broken")
        self.assertEqual(code, 1)
        self.assertIn("ERROR: broken", out)
        self.assertLess(secs, 5)


class PackageRetries(unittest.TestCase):
    """Ubuntu's servers can lack a file for a while; worker/bootstrap.sh then tries again. No real sudo, apt or waiting."""
    def run_base(self, failures):
        text = (ROOT / "worker" / "bootstrap.sh").read_text()
        with tempfile.TemporaryDirectory() as home:
            h = pathlib.Path(home)
            (h / "base.sh").write_text(text[:text.index("# --------------------------------------------------------------------------- ComfyUI")] + "base\necho BASE-OK\n")
            (h / "bin").mkdir()
            stubs = {"uname": "echo Linux", "nvidia-smi": "echo GPU", "df": "echo disk; echo disk", "uv": "echo uv", "sleep": "echo $1 >> $HOME/sleeps",
                     "sudo": 'case "$*" in *" install "*) echo x >> $HOME/installs; '
                             f'[ $(wc -l < $HOME/installs) -gt {failures} ] || {{ echo "E: 404 Not Found" >&2; exit 100; }};; '
                             "*) echo x >> $HOME/updates;; esac"}
            for name, body in stubs.items():
                (h / "bin" / name).write_text("#!/bin/sh\n" + body + "\n")
                (h / "bin" / name).chmod(0o755)
            p = subprocess.run(["bash", str(h / "base.sh")], cwd=home, capture_output=True, text=True, timeout=20,
                               env={"HOME": home, "PATH": f"{h / 'bin'}:/usr/bin:/bin"})
            count = lambda n: len((h / n).read_text().split()) if (h / n).exists() else 0
            return p, count("installs"), count("updates")

    def test_tries_again_with_a_fresh_list(self):
        p, installs, updates = self.run_base(2)
        self.assertEqual((p.returncode, installs, updates), (0, 3, 3), p.stdout + p.stderr)
        self.assertIn("BASE-OK", p.stdout)

    def test_gives_up_after_five(self):
        p, installs, _ = self.run_base(99)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(installs, 5)
        self.assertNotIn("BASE-OK", p.stdout)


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


class WebBase(Base):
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
        self.real_start = ctl.start_worker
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


class Login(WebBase):
    def test_without_a_login_nothing_is_shown_or_done(self):
        _, st, _ = self.call("GET", "/api/status")
        self.assertEqual(st, {"phase": "off", "login_required": True, "first_password": False, "choose_password": False, "min_password": 8})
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

    def test_a_new_installation_opens_nothing_until_a_password_is_chosen(self):
        ctl.PASSWORD_FILE.unlink()
        (ctl.SECRETS / "cloudrift_api_key").unlink()
        self.assertEqual(self.call("GET", "/api/status")[1]["first_password"], True)
        self.assertEqual(ctl.PASSWORD_FILE.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.call("POST", "/api/login", {"password": "wrong"})[0], 403)
        code, _, cookie = self.call("POST", "/api/login", {"password": "Gustav"})
        self.assertEqual(code, 200)
        me = {"Cookie": cookie.split(";")[0]}
        st = self.call("GET", "/api/status", **me)[1]
        self.assertTrue(st["choose_password"])
        self.assertNotIn("balance", st)
        for path in ("/api/settings", "/api/log", "/api/offers", "/api/templates"):
            self.assertEqual(self.call("GET", path, **me)[0], 401, path)
        for path in ("/api/on", "/api/off", "/api/settings/key", "/api/settings/limits", "/api/floor", "/api/models/ensure"):
            code, j, _ = self.call("POST", path, {"id": "provider", "key": "new-key-1234"}, **me)
            self.assertEqual((code, "choose your own" in j["message"]), (401, True), path)
        for bad in ("Gustav", "gustav", "gustav1234", "my-gustaf-99", "short"):
            self.assertEqual(self.call("POST", "/api/settings/password", {"current": "Gustav", "new": bad}, **me)[0], 400, bad)
        self.assertEqual(self.call("POST", "/api/settings/password", {"current": "Gustav", "new": "my own password"})[0], 401)
        code, _, cookie = self.call("POST", "/api/settings/password", {"current": "Gustav", "new": "my own password"}, **me)
        self.assertEqual(code, 200)
        self.assertEqual(self.call("GET", "/api/settings", Cookie=cookie.split(";")[0])[0], 200)
        self.assertEqual(self.call("POST", "/api/login", {"password": "Gustav"})[0], 403)
        self.assertFalse(self.call("GET", "/api/status")[1]["first_password"])

    def test_the_first_spelling_still_asks_for_an_own_password(self):
        ctl.PASSWORD_FILE.write_text("Gustaf\n")                   # installed in the few hours it was spelled like this
        self.assertTrue(self.call("GET", "/api/status")[1]["first_password"])
        for typed in ("Gustav", "gustaf", " GUSTAV "):
            code, _, cookie = self.call("POST", "/api/login", {"password": typed})
            self.assertEqual(code, 200, typed)
        me = {"Cookie": cookie.split(";")[0]}
        self.assertEqual(self.call("POST", "/api/on", **me)[0], 401)
        self.assertEqual(self.call("POST", "/api/settings/password", {"current": "Gustav", "new": "my own password"}, **me)[0], 200)
        for typed in ("Gustav", "Gustaf"):
            self.assertEqual(self.call("POST", "/api/login", {"password": typed})[0], 403)

    def test_generated_password_when_there_is_a_key_already(self):
        ctl.PASSWORD_FILE.unlink()
        pw = ctl.panel_password()
        self.assertGreaterEqual(len(pw), 20)
        self.assertEqual(ctl.PASSWORD_FILE.stat().st_mode & 0o777, 0o600)
        self.assertEqual(ctl.panel_password(), pw)


class Settings(WebBase):
    """The settings page: keys go in and never come out, and nothing there can leave a rented GPU without a guard."""

    def setUp(self):
        super().setUp()
        self.auth = {"Authorization": "Bearer correct horse"}
        self.key = ctl.SECRETS / "cloudrift_api_key"
        self.good = {"new-key-1234"}
        real = type(ctl.PROVIDER)
        cloud = self.cloud

        def api(p, path, data, auth=True, timeout=60):         # a copy with another key asks the same fake company
            if path == "/account/info" and p.api_key() not in self.good | {"fake"}:
                raise ctl.ApiKeyRefused("/account/info: HTTP 403: API key (key hidden) not found")
            return cloud(path, data, auth, timeout)
        ctl.PROVIDER.__dict__.pop("api", None)
        self.addCleanup(setattr, real, "api", real.api)
        real.api = api
        for f in ("hf_token", "civitai_token"):
            (ctl.SECRETS / f).unlink(missing_ok=True)
        self.addCleanup(lambda: [(ctl.SECRETS / f).unlink(missing_ok=True) for f in ("hf_token", "civitai_token")])
        self.addCleanup(ctl.C.update, {k: ctl.CONFIGURED[k] for k in ctl.LIMITS})

    def post(self, what, **body):
        code, j, cookie = self.call("POST", "/api/settings/" + what, body, **self.auth)
        return code, j["message"], cookie

    def test_login_is_needed(self):
        self.assertEqual(self.call("GET", "/api/settings")[0], 401)
        token = {"X_Bridge_Token": ctl.bridge_token()}
        self.assertEqual(self.call("GET", "/api/settings", **token)[0], 401)
        for what in ("key", "limits", "password"):
            self.assertEqual(self.call("POST", "/api/settings/" + what, {"id": "provider", "key": "new-key-1234"})[0], 401)
            self.assertEqual(self.call("POST", "/api/settings/" + what, {}, **token)[0], 401)
        self.assertEqual(self.key.read_text(), "fake")

    def test_a_key_is_checked_saved_privately_and_never_shown(self):
        code, msg, _ = self.post("key", id="provider", key="  new-key-1234\n")
        self.assertEqual((code, "$20.00" in msg), (200, True), msg)
        self.assertEqual(self.key.read_text().strip(), "new-key-1234")
        self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)
        everything = json.dumps([self.call("GET", p, **self.auth)[1] for p in ("/api/settings", "/api/status", "/api/log")])
        self.assertNotIn("new-key-1234", everything)
        self.assertEqual(ctl.RT.balance, 2000)

    def test_a_wrong_key_changes_nothing(self):
        code, msg, _ = self.post("key", id="provider", key="wrong-key-99")
        self.assertEqual(code, 400)
        self.assertIn("does not accept", msg)
        for bad in ("", "short", "has a space in it", "line\nbreak-inside"):
            self.assertEqual(self.post("key", id="provider", key=bad)[0], 400, bad)
        self.assertEqual(self.post("key", id="../panel_password", key="new-key-1234")[0], 400)
        self.assertEqual(self.key.read_text(), "fake")

    def test_no_answer_from_the_company_saves_nothing(self):
        with mock.patch.object(type(ctl.PROVIDER), "account", side_effect=ctl.ProviderError("timed out")):
            code, msg, _ = self.post("key", id="provider", key="new-key-1234")
        self.assertEqual((code, "Try again" in msg), (400, True))
        self.assertEqual(self.key.read_text(), "fake")

    def test_a_rented_gpu_keeps_a_key_that_can_end_it(self):
        self.worker_on()
        self.assertEqual(self.post("key", id="provider", remove=True)[0], 400)
        mine = self.cloud.instances.pop("w1")                   # the new key's account does not have this machine
        code, msg, _ = self.post("key", id="provider", key="new-key-1234")
        self.assertEqual((code, "another account" in msg), (400, True))
        self.assertEqual(self.key.read_text(), "fake")
        self.cloud.instances["w1"] = mine                       # a new key of the same account is fine
        self.assertEqual(self.post("key", id="provider", key="new-key-1234")[0], 200)
        self.assertIsNotNone(ctl.effective_balance())

    def test_removing_the_key(self):
        self.assertEqual(self.post("key", id="provider")[0], 400)      # only when asked to
        self.assertEqual(self.post("key", id="provider", remove=True)[0], 200)
        self.assertFalse(ctl.PROVIDER.key_present())

    def test_model_site_tokens(self):
        refuse = ctl.urllib.error.HTTPError("u", 401, "no", {}, None)
        with mock.patch.object(ctl.urllib.request, "urlopen", side_effect=refuse):
            self.assertEqual(self.post("key", id="hf", key="hf_wrong_token")[0], 400)
        self.assertEqual(ctl.secret("hf_token"), "")
        with mock.patch.object(ctl.urllib.request, "urlopen", side_effect=OSError("down")):
            code, msg, _ = self.post("key", id="hf", key="hf_some_token")
        self.assertEqual((code, "could not check" in msg), (200, True))
        self.assertEqual(ctl.secret("hf_token"), "hf_some_token")

    def test_a_removed_token_also_leaves_the_running_gpu(self):
        (ctl.SECRETS / "hf_token").write_text("hf_some_token")
        self.worker_on()
        did = []
        with mock.patch.object(ctl, "wipe_secrets", lambda st: did.append(("wipe", ctl.secret("hf_token")))), \
                mock.patch.object(ctl, "push_secrets", lambda st: did.append(("push", ctl.secret("hf_token")))):
            self.assertEqual(self.post("key", id="hf", remove=True)[0], 200)
        self.assertEqual(did, [("wipe", "hf_some_token"), ("push", "")])

    def test_creator_mode_hides_the_balance_everywhere(self):
        self.cloud.balance = 1234.0
        ctl.refresh_balance()
        ctl.LOG.append("2026-01-01 00:00:00 [ctl] ALERT WARN: CloudRift balance low: $12.34 - in about 9 min")
        ctl.set_state(alerts=[{"id": "1", "ts": 1, "level": "warn", "title": "CloudRift balance low: $12.34", "text": "It ends in about 9 min."},
                              {"id": "2", "ts": 2, "level": "info", "title": "Rented a GPU worker", "text": "RTX 5090 at $0.65/h."}])
        self.assertIn("12.34", json.dumps(self.call("GET", "/api/status", **self.auth)[1]["alerts"]))
        self.assertEqual(self.call("POST", "/api/creator", {"on": True})[0], 401)
        self.assertEqual(self.call("POST", "/api/creator", {"on": True}, **self.auth)[0], 200)
        st = self.call("GET", "/api/status", **self.auth)[1]
        self.assertTrue(st["creator_mode"])
        self.assertEqual(st["alerts"][0]["title"], "CloudRift balance low: $*****.**")
        self.assertIn("soon", st["alerts"][0]["text"])
        self.assertIn("$0.65/h", st["alerts"][1]["text"])                    # prices stay
        self.assertNotIn("12.34", json.dumps(self.call("GET", "/api/log", **self.auth)[1]))
        self.assertIn("$*****.**", self.post("key", id="provider", key="new-key-1234")[1])
        ctl.start_worker = self.real_start
        self.cloud.balance = 501.0
        msg = self.call("POST", "/api/on", {}, **self.auth)[1]["message"]
        self.assertIn("too low", msg)
        self.assertNotIn("5.01", msg)
        self.assertEqual(ctl.STATE["alerts"][0]["title"], "CloudRift balance low: $12.34")       # only hidden, not lost
        self.call("POST", "/api/creator", {"on": False}, **self.auth)
        self.assertIn("12.34", json.dumps(self.call("GET", "/api/log", **self.auth)[1]))

    def test_limits(self):
        self.assertEqual(self.post("limits", max_price=1.25, max_hours=4)[0], 200)
        self.assertEqual((ctl.C["max_price"], ctl.C["max_hours"]), (125, 4))
        ctl.C.update(max_price=1, max_hours=1)
        ctl.init_state()                                        # after a restart
        self.assertEqual((ctl.C["max_price"], ctl.C["max_hours"]), (125, 4))
        for bad in ({"max_price": 0}, {"max_price": "x"}, {"max_price": "nan"}, {"max_hours": -1}, {"max_hours": 1e9}, {"floor": 1},
                    {"max_price": 2, "max_hours": None}):
            self.assertEqual(self.post("limits", **bad)[0], 400, bad)
        self.assertEqual((ctl.C["max_price"], ctl.C["max_hours"]), (125, 4))

    def test_a_lower_price_limit_shows_at_once(self):
        ctl.offers(refresh=True)
        ctl.set_state(gpu_choice="cheapest")
        self.assertEqual(ctl.chosen_offer()["name"], "rtxpro6000.1")       # $1.95
        self.post("limits", max_price=1.5)
        self.assertIsNone(ctl.chosen_offer())

    def test_the_session_limit_from_the_page_ends_the_gpu(self):
        self.worker_on(rented_at=time.time() - 2 * 3600)
        self.assertEqual(self.post("limits", max_hours=1)[0], 200)
        ctl.guard_tick()
        self.assertEqual(self.cloud.terminated, ["w1"])

    def test_changing_the_password(self):
        other = self.login()
        self.assertEqual(self.post("password", current="wrong", new="a new password")[0], 400)
        for bad in ("short", " starts with a space", "two\nlines here", None, 12345678):
            self.assertEqual(self.post("password", current="correct horse", new=bad)[0], 400, bad)
        code, _, cookie = self.post("password", current="correct horse", new="a new password")
        self.assertEqual(code, 200)
        self.assertEqual(self.call("GET", "/api/settings", Cookie=other)[0], 401)
        self.assertEqual(self.call("GET", "/api/settings", Cookie=cookie.split(";")[0])[0], 200)
        self.assertEqual(ctl.PASSWORD_FILE.stat().st_mode & 0o777, 0o600)

    def test_what_cloudrift_really_answers_to_a_wrong_key(self):
        """The whole way, with its answer of 2026-12-15: HTTP 403 and the first 15 characters of the key."""
        self.doCleanups()
        ctl.PROVIDER.__dict__.pop("api", None)                  # the real api(), not the fake one
        real = ctl.urllib.request.urlopen

        def answer(req, timeout=None):
            if "cloudrift" not in req.full_url:
                return real(req, timeout=timeout)
            raise ctl.urllib.error.HTTPError("u", 403, "no", {}, io.BytesIO(b"API key cr-made-up-key- not found"))
        with mock.patch.object(ctl.urllib.request, "urlopen", answer):
            code, msg, _ = self.post("key", id="provider", key="cr-made-up-key-0123456789")
            self.assertEqual((code, "does not accept" in msg), (400, True), msg)
            with self.assertRaises(ctl.ApiKeyRefused) as e:
                ctl.PROVIDER.with_key("cr-made-up-key-0123456789").account()
        self.assertNotIn("made-up", str(e.exception))
        self.assertEqual(self.key.read_text(), "fake")


class Https(unittest.TestCase):
    """The certificate that setup.sh makes, and a login cookie that never travels unencrypted."""
    def setUp(self):
        spec = importlib.util.spec_from_file_location("cert", ROOT / "controller" / "cert.py")
        self.cert = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.cert)

    def test_names(self):
        env = {"COMFY_PUBLIC_URL": '"https://gpu.example:8188"', "CONTROLLER_PUBLIC_URL": "https://gpu.example:8190",
               "ALLOWED_HOSTS": "Other.example, x/y,evil;rm", "BIND_IP": "192.168.1.20"}
        self.assertEqual(self.cert.names(env), ["127.0.0.1", "192.168.1.20", "gpu.example", "localhost", "other.example"])

    def test_kept_until_the_server_gets_another_name(self):
        with tempfile.TemporaryDirectory() as d:
            folder = pathlib.Path(d) / "tls"
            self.assertFalse(self.cert.still_good(folder, ["localhost"]))
            self.cert.make(folder, ["127.0.0.1", "localhost"])
            self.assertTrue(self.cert.still_good(folder, ["localhost"]))
            self.assertFalse(self.cert.still_good(folder, ["gpu.example", "localhost"]))
            self.assertEqual((folder / "key.pem").stat().st_mode & 0o777, 0o600)
            first = self.cert.fingerprint(folder)
            self.assertEqual(len(first.split(":")), 32)
            self.cert.make(folder, ["gpu.example", "localhost"])
            self.assertNotEqual(self.cert.fingerprint(folder), first)

    @unittest.skipIf("LibreSSL" in __import__("ssl").OPENSSL_VERSION, "the LibreSSL in Apple's Python cannot be this server")
    def test_gustav_tap_talks_only_to_the_accepted_certificate(self):
        import importlib.machinery
        import ssl
        import urllib.request
        loader = importlib.machinery.SourceFileLoader("gustav_tap", str(ROOT / "client" / "gustav-tap"))
        with mock.patch.object(sys, "dont_write_bytecode", True):
            tap = importlib.util.module_from_spec(importlib.util.spec_from_loader("gustav_tap", loader))
            loader.exec_module(tap)
        got = []

        class H(ctl.http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                got.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *a):
                pass
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            for name in ("right", "wrong"):
                self.cert.make(d / name, ["localhost"])
            srv = ctl.Server(("127.0.0.1", 0), H)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(d / "right" / "cert.pem", d / "right" / "key.pem")
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            req = urllib.request.Request("https://127.0.0.1:%d/" % srv.server_address[1], headers={"Authorization": "Bearer secret"})
            tap.CERT = d / "right" / "cert.pem"
            self.assertEqual(tap.send(req, 10).read(), b"ok")
            tap.CERT = d / "wrong" / "cert.pem"
            with self.assertRaises(SystemExit) as e:
                tap.send(req, 10)
            self.assertIn("not the one you accepted", str(e.exception))
            tap.CERT = d / "none"
            with self.assertRaises(SystemExit):
                tap.send(req, 10)
        self.assertEqual(got, ["Bearer secret"])                   # the password went out once, to the right server

    def test_cookie(self):
        self.addCleanup(ctl.C.update, https=ctl.C["https"])
        ctl.C["https"] = True
        self.assertIn("; Secure", ctl.Handler._login_cookie(None)[0][1])
        ctl.C["https"] = False
        self.assertNotIn("Secure", ctl.Handler._login_cookie(None)[0][1])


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
