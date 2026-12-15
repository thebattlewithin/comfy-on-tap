# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
"""Tests of the provider layer (controller/providers). Nothing is rented.

  * Promises: what every provider must do. Add a new one to PROVIDERS below.
  * CloudRift: how its answers are translated.
  * AnotherProvider: the whole controller on a made-up company that works differently, so that the controller does not
    quietly depend on CloudRift again.
"""
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import time
import types
import unittest
import unittest.mock as mock
import urllib.error

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "controller"))
import providers  # noqa: E402
from providers import OFFER_KEYS, SAFE_NAME, Account, Base, Machine, ProviderError, cloudrift  # noqa: E402

TMP = tempfile.TemporaryDirectory()


class FakeCloudRift:
    """Just enough of CloudRift's API, with answers shaped like the real ones."""
    def __init__(self):
        self.instances, self.calls = {}, []

    def __call__(self, path, data, auth=True, timeout=60):
        self.calls.append((path, data))
        if path == "/account/info":
            return {"balance": 2819, "pending": -2.5, "holds": [{"amount": 6, "instance_id": "i1", "kind": "Boot"},
                                                                {"amount": 1, "instance_id": "i1"}, "odd"]}
        if path == "/instance-types/list":
            v = {"name": "v100-6.1", "gpu_count": 1, "cost_per_hour": 25.0, "vram": 16 * 2**30, "dram": 52 * 2**30, "disk": 410e9,
                 "logical_cpu_count": 6, "available_nodes_per_dc": {"dc1": 1, "dc2": 0},
                 "ip_availability_per_dc": {"dc1": {"public_ips": 3}}}
            return {"instance_types": [{"brand_short": "V100", "nvidia_kernel_module_support": "ProprietaryOnly",
                                        "variants": [v, {**v, "name": "v100-12.2", "gpu_count": 2}]},
                                       {"manufacturer": "AMD", "brand_short": "MI350X", "variants": [v]}]}
        if path == "/recipes/list":
            vm = {"VirtualMachine": {"image_url": "https://img", "cloudinit_url": "https://init"}}
            return {"groups": [{"recipes": [{"name": "Ubuntu 24.04 Server (R580 proprietary, CUDA 12.9)", "details": vm}]}]}
        if path == "/ssh-keys/list":
            return {"keys": [{"id": "k1", "name": "laptop", "public_key": "ssh-ed25519 LLLL me@laptop"}]}
        if path == "/ssh-keys/add":
            return {"public_key": {"id": "k9", "name": data["name"], "public_key": data["public_key"]}}
        if path == "/instances/rent":
            iid = f"i{len(self.instances) + 1}"
            self.instances[iid] = {"id": iid, "status": "Active", "instance_name": data["name"], "tags": data["tags"],
                                   "node_id": "node-a", "host_address": "192.0.2.7", "port_mappings": [[22, 40022]],
                                   "virtual_machines": [{"ready": True, "login_info": {"HiddenPassword": {"username": "riftuser"}}}],
                                   "resource_info": {"cost_per_hour": 25.0, "instance_type": "v100-6.1"},
                                   "usage_info": {"usage": {"secs": 90}, "accounted_usage": {"secs": 60}}}
            return {"instance_ids": [iid]}
        if path == "/instances/list":
            ids = data["selector"].get("ById")
            return {"instances": [i for k, i in self.instances.items() if ids is None or k in ids]}
        if path == "/instances/terminate":
            for iid in data["selector"]["ById"]:
                self.instances.pop(iid, None)
            return {}
        if path == "/volumes/list":
            return {"volumes": []}
        raise AssertionError(f"unexpected API call {path}")


class Toybox(Base):
    """A made-up company: containers instead of VMs, dollars instead of cents, its own words, and no saved disks."""
    label, console_url, key_file = "Toybox", "https://toybox.example/pods", "toybox_api_key"

    def __init__(self, **kw):
        super().__init__(**kw)
        self.dollars, self.pods, self.down, self.n = 20.0, {}, False, 0

    def _call(self):
        if self.down:
            raise ProviderError("toybox.example did not answer")

    def account(self):
        self._call()
        return Account(balance=self.dollars * 100)

    def offers(self, gpu_count):
        self._call()
        return [{"name": "rtx-4090", "datacenter": "community", "brand": "RTX 4090", "vram_gib": 24, "vcpu": 8, "ram_gib": 32,
                 "disk_gb": 100, "cost_per_hour_cents": 44.0, "free_nodes": 5, "_gpu_id": "NVIDIA GeForce RTX 4090"}]

    def _machine(self, pid, p):
        up = time.time() - p["started"]
        return Machine(id=pid, state={"CREATED": "starting", "RUNNING": "running", "EXITED": "ended"}[p["status"]],
                       status=p["status"], name=p["name"], type="rtx-4090", cost_per_hour_cents=44.0, tags=[p["env"]["TAG"]],
                       host="198.51.100.4", port=31022, used_s=up)

    def machine(self, machine_id):
        self._call()
        p = self.pods.get(machine_id)
        return self._machine(machine_id, p) if p else None

    def machines(self):
        self._call()
        return [self._machine(k, p) for k, p in self.pods.items() if p["status"] != "EXITED"]

    def ssh_keys(self, public_key, key_name, also):
        return public_key, []

    def rent(self, offer, keys, name, tag, node_id=None, disk_id=None):
        self._call()
        self.n += 1
        pid = f"pod{self.n}"
        self.pods[pid] = {"status": "RUNNING", "name": name, "gpu": offer["_gpu_id"], "started": time.time(),
                          "env": {"PUBLIC_KEY": keys, "TAG": tag}}
        return pid

    def terminate(self, machine_id):
        self._call()
        self.pods.pop(machine_id, None)


def make(cls, log=None):
    secrets = pathlib.Path(tempfile.mkdtemp(dir=TMP.name))
    (secrets / cls.key_file).write_text("test\n")
    return cls(secrets=secrets, env=lambda name, default="": default, log=log or (lambda msg: None))


def make_cloudrift():
    p = make(cloudrift.Provider)
    real = p.api
    p.api = FakeCloudRift()
    unplug = mock.patch.object(cloudrift.urllib.request, "urlopen", side_effect=urllib.error.URLError("no route"))
    return p, lambda: (setattr(p, "api", real), unplug.start()), unplug.stop


def make_toybox():
    p = make(Toybox)
    return p, lambda: setattr(p, "down", True), lambda: None


# For each provider: a function that returns (a provider that talks to a stand-in, cut it off, undo that).
PROVIDERS = {"cloudrift": make_cloudrift, "toybox": make_toybox}


class Promises(unittest.TestCase):
    def each(self):
        for name, make_one in PROVIDERS.items():
            p, unplug, replug = make_one()
            self.addCleanup(replug)
            with self.subTest(provider=name):
                yield p, unplug

    def rent(self, p):
        offer = p.offers(1)[0]
        keys, extra = p.ssh_keys("ssh-ed25519 AAAA controller", "controller", [])
        self.assertIsInstance(extra, list)
        return offer, p.rent(offer, keys, "a-name", "a-tag")

    def test_it_introduces_itself(self):
        for p, _ in self.each():
            self.assertTrue(p.label)
            self.assertTrue(p.console_url.startswith("https://"))
            self.assertRegex(p.key_file, r"^[a-z0-9_]+_api_key$")
            self.assertTrue(p.key_present())
            (p.secrets / p.key_file).unlink()
            self.assertFalse(p.key_present())
            with self.assertRaisesRegex(ProviderError, p.label):
                p.api_key()

    def test_offers(self):
        for p, _ in self.each():
            for o in p.offers(1):
                self.assertEqual([k for k in OFFER_KEYS if k not in o], [])
                self.assertRegex(o["name"], SAFE_NAME)                       # they are used in the browser and in state.json
                self.assertRegex(o["datacenter"], SAFE_NAME)
                self.assertGreater(o["cost_per_hour_cents"], 0)
                json.dumps({k: v for k, v in o.items() if not k.startswith("_")})

    def test_balance_is_a_number_of_cents(self):
        for p, _ in self.each():
            a = p.account()
            self.assertGreater(float(a.balance), 1000)                       # the stand-ins have about $20
            self.assertLessEqual(float(a.pending), 0)

    def test_a_rented_machine_can_be_found_by_its_tag_and_ended(self):
        for p, _ in self.each():
            offer, mid = self.rent(p)
            m = p.machine(mid)
            self.assertEqual((m.id, m.state, m.type), (mid, "running", offer["name"]))
            self.assertEqual(m.cost_per_hour_cents, offer["cost_per_hour_cents"])
            self.assertTrue(m.host and m.ready and m.user and m.status)
            self.assertGreaterEqual(m.used_s, m.billed_s)
            self.assertEqual([x.id for x in p.machines() if "a-tag" in x.tags], [mid])
            p.terminate(mid)
            m = p.machine(mid)
            self.assertTrue(m is None or m.state in ("stopping", "ended"))
            p.terminate(mid)                                                 # asking twice is harmless

    def test_an_unknown_machine_is_none(self):
        for p, _ in self.each():
            self.assertIsNone(p.machine("never-existed"))

    def test_no_guessing_when_the_company_does_not_answer(self):
        for p, unplug in self.each():
            offer, mid = self.rent(p)
            unplug()
            for call in (p.account, p.machines, lambda: p.offers(1), lambda: p.machine(mid), lambda: p.terminate(mid),
                         lambda: p.rent(offer, None, "n", "t")):
                with self.assertRaises(ProviderError):
                    call()


class CloudRift(unittest.TestCase):
    def setUp(self):
        self.p = make_cloudrift()[0]

    def test_account(self):
        a = self.p.account()
        self.assertEqual((a.balance, a.pending, a.holds), (2819.0, -2.5, {"i1": 7.0}))
        self.p.api = lambda *a, **k: {"message": "maintenance"}
        with self.assertRaises(ProviderError):
            self.p.account()

    def test_only_free_nvidia_machines_with_the_right_number_of_gpus(self):
        self.assertEqual([(o["name"], o["datacenter"]) for o in self.p.offers(1)], [("v100-6.1", "dc1")])
        self.assertEqual([o["name"] for o in self.p.offers(2)], ["v100-12.2"])

    def test_states(self):
        for word, state in {"Initializing": "starting", "Active": "running", "Deactivating": "stopping", "Inactive": "ended",
                            "Failed": "failed", "SomethingNew": "starting", None: "starting"}.items():
            self.assertEqual(self.p._machine({"id": "x", "status": word}).state, state)

    def test_odd_connection_details_do_not_stop_the_guards(self):
        for odd in ({"port_mappings": [["a", "b"]]}, {"port_mappings": 7}, {"virtual_machines": [None]},
                    {"virtual_machines": [{"login_info": "x"}]}):
            m = self.p._machine({"id": "x", "status": "Active", "host_address": "192.0.2.7", **odd,
                                 "usage_info": {"usage": {"secs": 50}}})
            self.assertEqual((m.state, m.ready, m.used_s), ("running", False, 50))

    def test_ports_in_either_order(self):
        for pair in ([22, 40022], [40022, 22], ["22", "40022"]):
            self.assertEqual(self.p._machine({"id": "x", "port_mappings": [[80, 8080], pair]}).port, 40022)
        self.assertEqual(self.p._machine({"id": "x", "port_mappings": []}).port, 22)

    def test_the_v100_gets_the_proprietary_driver_and_a_public_ip(self):
        self.p.public_ip = "auto"
        offer = self.p.offers(1)[0]
        self.p.rent(offer, {"ById": ["k"]}, "n", "t", node_id="node-a")
        self.p.rent(offer, {"ById": ["k"]}, "n", "t")
        rents = [d for path, d in self.p.api.calls if path == "/instances/rent"]
        self.assertEqual([list(d["selector"]) for d in rents], [["ByNodeId"], ["ByInstanceTypeAndLocation"]])
        self.assertIn("proprietary", rents[0]["recipe"])
        self.assertTrue(rents[0]["with_public_ip"])
        self.assertEqual([path for path, _ in self.p.api.calls].count("/recipes/list"), 1)

    def test_ssh_keys(self):
        keys, extra = self.p.ssh_keys("ssh-ed25519 AAAA c", "controller", ["laptop"])
        self.assertEqual((keys, extra), ({"ById": ["k9", "k1"]}, ["ssh-ed25519 LLLL"]))
        self.assertEqual(self.p.ssh_keys("ssh-ed25519 AAAA c", "controller", [])[0], {"ById": ["k9"]})
        self.p.api = mock.Mock(side_effect=ProviderError("down"))
        self.assertEqual(self.p.ssh_keys("ssh-ed25519 AAAA c", "controller", []), ({"PublicKeys": ["ssh-ed25519 AAAA c"]}, []))


class Loading(unittest.TestCase):
    def test_names(self):
        kw = dict(secrets=pathlib.Path(TMP.name), env=lambda n, d="": d, log=print)
        self.assertEqual(providers.load("cloudrift", **kw).label, "CloudRift")
        for bad in ("nobody", "../x", "os", "", "Cloud Rift"):
            with self.assertRaises(SystemExit):
                providers.load(bad, **kw)


# ---------------------------------------------------------------- the controller on another company
def load_controller_with_toybox():
    """A second copy of controller.py, with its own data folder and PROVIDER=toybox."""
    data = tempfile.mkdtemp(dir=TMP.name)
    toy = types.ModuleType("providers.toybox")
    toy.Provider = Toybox
    env = dict(DATA_DIR=data, WORKER_FILES=str(ROOT / "worker"), PROVIDER="toybox", BALANCE_FLOOR="5", BALANCE_WARN="7.5",
               IDLE_MINUTES="30", MAX_PRICE_PER_HOUR="2.50", NTFY_URL="", GPU_MATCH="RTX 4090")
    with mock.patch.dict(os.environ, env), mock.patch.dict(sys.modules, {"providers.toybox": toy}):
        spec = importlib.util.spec_from_file_location("controller_toybox", ROOT / "controller" / "controller.py")
        ctl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ctl)
    return ctl


class AnotherProvider(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctl = load_controller_with_toybox()

    def setUp(self):
        ctl = self.ctl
        self.logged = []
        ctl.log = lambda msg, src="ctl": self.logged.append(msg)
        for d in (ctl.DATA / "state", ctl.DATA / "logs", ctl.SECRETS, ctl.SSH_DIR):
            d.mkdir(parents=True, exist_ok=True)
        (ctl.SECRETS / "toybox_api_key").write_text("test")
        ctl.SSH_KEY.with_name(ctl.SSH_KEY.name + ".pub").write_text("ssh-ed25519 AAAA x")
        self.toy = ctl.PROVIDER
        self.toy.dollars, self.toy.pods, self.toy.down = 20.0, {}, False
        ctl.STATE.clear()
        ctl.STATE.update({"phase": "off", "detail": "", "alerts": [], "idle_minutes": 30})
        rt = ctl.RT
        rt.warned, rt.orphan_seen, rt.others, rt.disks, rt.holds = set(), {}, [], [], {}
        rt.provision_thread = rt.inst = rt.offers = rt.worker = rt.worker_err = None
        rt.balance_due = rt.inst_due = rt.offers_at = 0
        rt.orphans_at = time.time()
        rt.cancel.clear()
        for name in ("wait_ssh", "poll_worker"):
            self.patch(ctl, name, lambda: None)
        for name in ("add_extra_keys", "setup_worker", "wipe_secrets"):
            self.patch(ctl, name, lambda *a: None)
        self.patch(ctl, "measure_speed", lambda st: {})
        self.patch(ctl.TUNNEL, "ensure", lambda st: True)
        self.patch(ctl.TUNNEL, "stop", lambda st=None: None)

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def turn_on(self):
        self.ctl.set_state(phase="starting", gpu_choice="cheapest")
        self.ctl.provision([], [])

    def tick(self):
        self.ctl.RT.balance_due = self.ctl.RT.inst_due = 0
        self.ctl.guard_tick()

    def everything_said(self):
        return json.dumps(self.ctl.status()) + " ".join(self.logged)

    def test_on_and_off(self):
        self.turn_on()
        st = self.ctl.snapshot()
        self.assertEqual((st["phase"], st["host"], st["ssh_port"], st["user"]), ("on", "198.51.100.4", 31022, "root"))
        self.assertEqual(self.toy.pods["pod%d" % self.toy.n]["gpu"], "NVIDIA GeForce RTX 4090")
        self.tick()
        s = self.ctl.status()
        self.assertEqual((s["instance"]["status"], s["provider"]["label"], s["disks"]), ("RUNNING", "Toybox", []))
        self.assertNotIn("_gpu_id", json.dumps(s))
        self.assertTrue(self.ctl.stop_worker("turned off")[0])
        self.tick()
        self.assertEqual((self.ctl.st_get("phase"), self.toy.pods), ("off", {}))
        self.assertNotIn("cloudrift", self.everything_said().lower())

    def test_low_balance_ends_it(self):
        self.turn_on()
        self.toy.dollars = 7.0
        self.tick()
        self.assertEqual(len(self.toy.pods), 1)                              # only a warning
        self.toy.dollars = 5.01
        self.tick()
        self.assertEqual(self.toy.pods, {})
        said = self.everything_said()
        self.assertIn("Toybox balance low", said)
        self.assertIn("Toybox balance below $5.00", said)

    def test_idle_ends_it(self):
        self.turn_on()
        self.ctl.set_state(last_activity=time.time() - 31 * 60)
        self.tick()
        self.assertEqual(self.toy.pods, {})

    def test_usage_the_company_does_not_report_is_assumed_unpaid(self):
        self.turn_on()
        self.toy.pods["pod%d" % self.toy.n]["started"] -= 3600
        self.tick()
        self.assertAlmostEqual(self.ctl.effective_balance(), 2000 - 44, delta=1)

    def test_not_turned_on_without_a_balance_or_a_key(self):
        self.tick()                                                          # it has seen a good balance before
        self.toy.down = True
        ok, why = self.ctl.start_worker()
        self.assertFalse(ok)
        self.assertIn("Could not read the Toybox balance", why)
        self.toy.down = False
        (self.ctl.SECRETS / "toybox_api_key").unlink()
        self.assertEqual(self.ctl.start_worker()[1], "No Toybox API key yet. Add it under Settings in the control panel.")

    def test_one_failed_balance_check_does_not_prevent_a_start(self):
        real, tries = self.toy.account, []
        def flaky():
            tries.append(1)
            if len(tries) == 1:
                raise ProviderError("hiccup")
            return real()
        self.patch(self.toy, "account", flaky)
        self.patch(self.ctl, "provision", lambda *a: None)
        self.assertTrue(self.ctl.start_worker()[0])

    def test_a_machine_the_company_ended_is_noticed(self):
        self.turn_on()
        self.toy.pods["pod%d" % self.toy.n]["status"] = "EXITED"
        self.tick()
        self.assertEqual(self.ctl.st_get("phase"), "off")
        self.assertIn("Toybox reports the instance EXITED", self.ctl.st_get("detail"))

    def test_a_lost_machine_is_found_and_ended(self):
        self.toy.rent(self.toy.offers(1)[0], "k", "x", self.ctl.TAG)
        self.toy.rent(self.toy.offers(1)[0], "k", "mine", "other-tag")
        self.ctl.check_orphans(False)
        self.ctl.check_orphans(False)
        self.assertEqual([p["name"] for p in self.toy.pods.values()], ["mine"])
        self.assertEqual([o["name"] for o in self.ctl.RT.others], ["mine"])


if __name__ == "__main__":
    unittest.main()
