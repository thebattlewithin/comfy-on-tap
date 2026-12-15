# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
"""CloudRift (https://www.cloudrift.ai): full Ubuntu VMs with NVIDIA GPUs.

API description: https://api.cloudrift.ai/api-docs/openapi.json. Every call is a POST with {"version", "data"}.
Settings read from config.env: IMAGE_RECIPE, IMAGE_RECIPE_PROPRIETARY, PUBLIC_IP.
"""
import datetime
import json
import re
import urllib.error
import urllib.request

from providers import Account, ApiKeyRefused, Base, Machine, ProviderError, hide_key

API = "https://api.cloudrift.ai/api/v1"
FALLBACK_IMAGE = ("https://storage.googleapis.com/cloudrift-vm-disks/disks/github/"
                  "ubuntu-noble-server-gpu-580-13-20260716-134457.img")
FALLBACK_CLOUDINIT = "https://storage.googleapis.com/cloudrift-vm-disks/cloudinit/ubuntu-base.cloudinit"
STATES = {"Initializing": "starting", "Active": "running", "Deactivating": "stopping", "Inactive": "ended", "Failed": "failed"}


# CloudRift's datacenter names start with where they are, as far as that could be worked out (2026-12-13).
PLACES = (("ap-east-tw", "Taiwan"), ("na-west-us", "US West"), ("usny", "New York, US"), ("ustx", "Texas, US"), ("eu-west-uk", "UK"),
          ("eu-west-nl", "Netherlands"))                # they write both eu-west and eu_west


def parse_time(text):
    try:
        return datetime.datetime.fromisoformat(re.sub(r"(\.\d{1,6})\d*", r"\1", text).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


class Provider(Base):
    label = "CloudRift"
    console_url = "https://console.cloudrift.ai/console"
    key_file = "cloudrift_api_key"
    keeps_disks = True

    def __init__(self, **kw):
        super().__init__(**kw)
        self.recipe = self.env("IMAGE_RECIPE", "Ubuntu 24.04 Server (R580, CUDA 13.3)")
        self.recipe_proprietary = self.env("IMAGE_RECIPE_PROPRIETARY", "Ubuntu 24.04 Server (R580 proprietary, CUDA 12.9)")
        self.public_ip = self.env("PUBLIC_IP", "0").lower()          # 0 | 1 | auto (where the datacenter offers them)

    def api(self, path, data, auth=True, timeout=60):
        body = json.dumps({"version": "~upcoming", "data": data}).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        key = self.api_key() if auth else ""
        if key:
            headers["X-API-Key"] = key
        req = urllib.request.Request(API + path, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            text = hide_key(e.read().decode(errors="replace"), key)       # "API key ... not found" has its first 15 characters
            raise (ApiKeyRefused if e.code in (401, 403) and path == "/account/info" else ProviderError)(f"{path}: HTTP {e.code}: {text[:500]}")
        except (urllib.error.URLError, OSError) as e:
            raise ProviderError(f"{path}: {getattr(e, 'reason', e)}")
        if not raw:
            return {}
        j = json.loads(raw)
        return j.get("data", j) if isinstance(j, dict) else j

    # ------------------------------------------------------------------------- account
    def account(self):
        """`pending` is negative for charges on their way: a finished rental shows up there first, while `balance`
        stays put. A new instance gets a "Boot" hold of about 15 minutes of its price, released within a minute or so."""
        a = self.api("/account/info", {}, timeout=30)
        holds = {}
        for h in a.get("holds") or []:
            if isinstance(h, dict):
                k = h.get("instance_id")
                holds[k] = holds.get(k, 0.0) + max(0.0, float(h.get("amount") or 0))
        try:
            return Account(balance=float(a.get("balance")), pending=float(a.get("pending") or 0), holds=holds)
        except (TypeError, ValueError):
            raise ProviderError(f"/account/info: no balance in the answer: {str(a)[:200]}")

    # ------------------------------------------------------------------------- what can be rented
    def place(self, datacenter):
        return next((name for start, name in PLACES if (datacenter or "").replace("_", "-").startswith(start)), datacenter)

    def offers(self, gpu_count):
        """One per variant and datacenter. Volta and older (V100) only work with the image with the proprietary
        NVIDIA driver; everything newer with the open one."""
        out = []
        for t in self.api("/instance-types/list", {"selector": "All"}).get("instance_types", []):
            if (t.get("manufacturer") or "NVIDIA").upper() != "NVIDIA":
                continue
            kmod = t.get("nvidia_kernel_module_support")
            for v in t.get("variants", []):
                if v.get("gpu_count") != gpu_count:
                    continue
                for dc, n in (v.get("available_nodes_per_dc") or {}).items():
                    if n:
                        out.append({
                            "name": v["name"], "datacenter": dc, "brand": t.get("brand_short") or t.get("name") or "?",
                            "vram_gib": round((v.get("vram") or 0) / 2**30), "vcpu": v.get("logical_cpu_count"),
                            "ram_gib": round((v.get("dram") or 0) / 2**30), "disk_gb": round((v.get("disk") or 0) / 1e9),
                            "cost_per_hour_cents": v.get("cost_per_hour"), "free_nodes": n,
                            "_recipe": self.recipe_proprietary if kmod == "ProprietaryOnly" else self.recipe,
                            "_public_ips": bool(((v.get("ip_availability_per_dc") or {}).get(dc) or {}).get("public_ips"))})
        return out

    def _image(self, recipe):
        """(image, cloud-init) of a VM image recipe, by the name shown in the console."""
        try:
            for g in self.api("/recipes/list", {}, auth=False).get("groups", []):
                for r in g.get("recipes", []):
                    vm = (r.get("details") or {}).get("VirtualMachine") or {}
                    if r.get("name") == recipe and vm.get("image_url"):
                        return vm["image_url"], vm.get("cloudinit_url") or FALLBACK_CLOUDINIT
        except ProviderError as e:
            self.log(f"recipe list failed: {e}")
        if recipe != self.recipe:
            raise RuntimeError(f"VM image recipe '{recipe}' not found in CloudRift's recipe list")
        self.log(f"recipe '{recipe}' not found; using the built-in image URL")
        return FALLBACK_IMAGE, FALLBACK_CLOUDINIT

    # ------------------------------------------------------------------------- machines
    @staticmethod
    def _endpoint(i):
        """(host, port, user, ready) for SSH."""
        port, user, vms = 22, "riftuser", i.get("virtual_machines") or []
        for pair in i.get("port_mappings") or []:       # [internal, external]; accept either order
            if len(pair) == 2 and 22 in (int(pair[0]), int(pair[1])):
                port = int(pair[1]) if int(pair[0]) == 22 else int(pair[0])
        for vm in vms:
            for v in (vm.get("login_info") or {}).values():
                if isinstance(v, dict) and v.get("username"):
                    user = v["username"]
        return i.get("host_address"), port, user, all(vm.get("ready") for vm in vms)

    def _machine(self, i):
        try:
            host, port, user, ready = self._endpoint(i)
        except (AttributeError, TypeError, ValueError) as e:        # must not get in the way of the money guards
            self.log(f"cannot read the connection details of {str(i.get('id'))[:8]}: {e}")
            host, port, user, ready = None, 22, "riftuser", False
        usage, info, drain = i.get("usage_info") or {}, i.get("resource_info") or {}, i.get("node_drain_info")
        status = i.get("status") or ""
        return Machine(
            id=i.get("id"), state=STATES.get(status, "starting"), status=status, name=i.get("instance_name"),
            type=info.get("instance_type"), cost_per_hour_cents=info.get("cost_per_hour"), tags=i.get("tags") or [],
            node_id=i.get("node_id"), host=host, port=port, user=user, ready=ready,
            used_s=(usage.get("usage") or {}).get("secs") or 0, billed_s=(usage.get("accounted_usage") or {}).get("secs") or 0,
            draining=f"{drain.get('reason', '')} (stop at {drain.get('scheduled_stop_at')})" if drain else None,
            failure=json.dumps(i["failure"])[:300] if i.get("failure") else None)

    def machine(self, machine_id):
        found = self.api("/instances/list", {"selector": {"ById": [machine_id]},
                                             "mask": {"with_connection_info": True, "with_usage_info": True}}).get("instances")
        return self._machine(found[0]) if found else None

    def machines(self):
        d = self.api("/instances/list", {"selector": {"ByStatus": {"statuses": ["Initializing", "Active", "Deactivating"],
                                                                   "scope": "All"}},
                                         "mask": {"with_usage_info": True}})
        return [self._machine(i) for i in d.get("instances") or []]

    def terminate(self, machine_id):
        self.api("/instances/terminate", {"selector": {"ById": [machine_id]}})

    # ------------------------------------------------------------------------- renting
    def ssh_keys(self, public_key, key_name, also):
        """Saved account keys by id, the way the console sends them."""
        same = lambda k: (k.get("public_key") or "").split()[:2] == public_key.split()[:2]
        try:
            keys = self.api("/ssh-keys/list", {}).get("keys") or []
            mine = next((k for k in keys if same(k)), None)
            if not mine:
                mine = (self.api("/ssh-keys/add", {"name": key_name, "public_key": public_key}) or {}).get("public_key")
                self.log(f"registered the controller's SSH key on the CloudRift account as {key_name}")
                if not (mine or {}).get("id"):
                    keys = self.api("/ssh-keys/list", {}).get("keys") or []
                    mine = next(k for k in keys if same(k))
            extra = [k for k in keys if k.get("id") and k["id"] != mine["id"] and k.get("public_key")
                     and ("*" in also or k.get("name") in also)]
            self.log("worker SSH keys: " + ", ".join([mine.get("name") or key_name] + [k.get("name") or "?" for k in extra]))
            return ({"ById": [mine["id"]] + [k["id"] for k in extra]},
                    [" ".join(k["public_key"].split()[:2]) for k in extra])
        except (ProviderError, KeyError, StopIteration, TypeError) as e:
            self.log(f"account SSH keys unavailable ({e}); sending the controller's public key")
            return {"PublicKeys": [public_key]}, []

    def _want_public_ip(self, offer):
        """Some machines need a public IP: without one the rental's address was the host's own, whose SSH refused every
        key. (Some datacenters ignore the flag and forward a port on a shared gateway instead; that works too.)"""
        return self.public_ip in ("1", "true", "yes") or (self.public_ip == "auto" and offer["_public_ips"])

    def rent(self, offer, keys, name, tag, node_id=None, disk_id=None):
        if "_image" not in offer:                       # once per offer, not for each node that is tried
            offer["_image"] = self._image(offer["_recipe"])
        image, cloudinit = offer["_image"]
        data = {
            "selector": ({"ByNodeId": {"node_id": node_id, "instance_type": offer["name"]}} if node_id else
                         {"ByInstanceTypeAndLocation": {"instance_type": offer["name"], "datacenters": [offer["datacenter"]]}}),
            "config": {"VirtualMachine": {"cloudinit_url": cloudinit, "ssh_key": keys}},
            "with_public_ip": self._want_public_ip(offer),
            "name": name,
            "tags": [tag],
        }
        if disk_id:
            data["boot_volume_id"] = disk_id            # keeps the disk's own system, so no image
        else:
            data["config"]["VirtualMachine"]["image_url"] = image
            data["recipe"] = offer["_recipe"]           # the console sends the recipe name too
        r = self.api("/instances/rent", data)
        iid = (r.get("instance_ids") or [None])[0]
        if not iid:
            raise ProviderError(f"rent returned no instance id: {str(r)[:200]}")
        return iid

    # ------------------------------------------------------------------------- saved disks
    def saved_disks(self, name):
        """CloudRift keeps the disk of a terminated VM on its machine: for about 10 minutes for sure, then until the
        machine needs the space. A disk has the name of the VM that made it. Whether its machine is free is not shown,
        so renting can still fail."""
        out = []
        for v in self.api("/volumes/list", {"selector": "All"}).get("volumes") or []:
            q = (v.get("backend") or {}).get("Qemu") or {}
            # It adds the start of the id to the name when there is a disk with that name already.
            if (v.get("name") in (name, f"{name}-{str(v.get('id'))[:8]}") and v.get("status") == "Available" and not v.get("attached_executor_id")
                    and q.get("node_id") and q.get("instance_type_name") and q.get("variant_name")):
                out.append({"disk_id": v["id"], "node_id": q["node_id"], "type": f"{q['instance_type_name']}.{q['variant_name']}",
                            "created_at": parse_time(v.get("created_at")),
                            # protected for 10 minutes from the end of the session
                            "saved_at": (parse_time(q.get("protected_until")) or 600) - 600 or parse_time(v.get("updated_at")) or 0})
        return out
