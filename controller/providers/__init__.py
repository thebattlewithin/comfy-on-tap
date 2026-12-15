# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
"""The provider layer: all the controller knows about the company that rents out the GPU.

The controller decides what to rent and when to end it. A provider only lists, rents, reads and ends machines, and
translates the company's words into the ones below. It never decides anything about money.

To add one, write providers/<name>.py with a class `Provider(Base)`, and set PROVIDER=<name> in config.env.
tests/test_providers.py checks what a provider must promise; add yours to its list. cloudrift.py is the example.

What the controller needs from a machine: root through sudo, systemd, an NVIDIA driver, and SSH as `user` with a key.

Rules that protect the user's money:
  * `account()` must be the balance as it is now. The controller does not turn a GPU on while it cannot read it.
  * `machines()` must list every machine that may cost money, with its tags: that is how a lost one is found and ended.
  * `terminate()` must end the billing. If a company keeps charging for a stopped machine, delete it instead.
  * Raise ProviderError when the company cannot be reached or says no. Never return a guess.
  * Get the key from self.api_key() on every call, and keep it out of error messages: they are logged and shown.

Money is in cents (US dollars). Standard library only.
"""
import copy
import dataclasses
import importlib
import re
import typing


class ProviderError(Exception):
    """The company could not be reached, or refused the request."""


class ApiKeyRefused(ProviderError):
    """The company does not accept the API key. account() raises this, so the settings page can say so."""


def hide_key(text, key):
    """Takes an API key out of a company's answer, also when only the beginning of it is repeated."""
    for n in range(len(key), 3, -1):
        if key[:n] in text:
            return text.replace(key[:n], "(key hidden)")
    return text


@dataclasses.dataclass
class Account:
    balance: float                                  # cents, as the company reports it
    pending: float = 0.0                            # cents not yet in `balance`: negative for charges on their way
    holds: typing.Dict[str, float] = dataclasses.field(default_factory=dict)       # machine id -> cents set aside for it


@dataclasses.dataclass
class Machine:
    id: str
    state: str                                      # starting | running | stopping | ended | failed
    status: str = ""                                # the company's own word for it, for messages
    name: typing.Optional[str] = None
    type: typing.Optional[str] = None               # the `name` of the offer it was rented from
    cost_per_hour_cents: typing.Optional[float] = None
    tags: typing.List[str] = dataclasses.field(default_factory=list)
    node_id: typing.Optional[str] = None            # the physical machine, if the company tells
    host: typing.Optional[str] = None               # where SSH answers, once known
    port: int = 22
    user: str = "root"
    ready: bool = True                              # False while it still boots
    # Seconds used, and how many of those are already in the balance. The difference is taken off the balance. If the
    # company does not tell, set used_s to the time since the start and billed_s to 0: too careful is fine.
    used_s: float = 0.0
    billed_s: float = 0.0
    draining: typing.Optional[str] = None           # set when the company is about to take it away: why and when
    failure: typing.Optional[str] = None            # why it failed, if known


# An offer is a dict, because it goes to the browser as it is. Keys that start with "_" stay in the controller.
OFFER_KEYS = ("name", "datacenter", "brand", "vram_gib", "vcpu", "ram_gib", "disk_gb", "cost_per_hour_cents", "free_nodes")
SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-]+\Z")      # for an offer's name and datacenter, and for a disk's id


class Base:
    label = ""                  # the company's name, as people know it
    console_url = ""            # its website for machines and billing
    key_file = ""               # the file with the API key, in data/controller/secrets
    keeps_disks = False         # True if saved_disks() can return something

    def __init__(self, secrets, env, log):
        self.secrets, self.env, self.log = secrets, env, log

    def api_key(self):
        f = self.secrets / self.key_file
        try:
            key = f.read_text().strip()
        except OSError:
            key = ""
        if not key:
            raise ProviderError(f"no {self.label} API key yet: add it under Settings in the control panel")
        return key

    def with_key(self, key):
        """The same provider with another API key, to try a key before it is saved."""
        other = copy.copy(self)
        other.api_key = lambda: key
        return other

    def key_present(self):
        try:
            return bool(self.api_key())
        except ProviderError:
            return False

    # ---- to be written for each company
    def account(self) -> Account:
        raise NotImplementedError

    def offers(self, gpu_count) -> typing.List[dict]:
        """Every NVIDIA machine with this many GPUs that can be rented now: one dict with OFFER_KEYS for each type and place."""
        raise NotImplementedError

    def machine(self, machine_id) -> typing.Optional[Machine]:
        """One machine, or None if the company does not know it (any more)."""
        raise NotImplementedError

    def machines(self) -> typing.List[Machine]:
        """Every machine on the account that may cost money, whoever started it."""
        raise NotImplementedError

    def ssh_keys(self, public_key, key_name, also):
        """Makes `public_key` usable for new machines, registered as `key_name` if the company keeps keys. `also`: names
        of other keys on the account to let in ("*" for all). Returns (keys, extra): `keys` is passed on to rent() as it
        is; `extra` are the other public keys, which the controller adds itself after logging in."""
        raise NotImplementedError

    def rent(self, offer, keys, name, tag, node_id=None, disk_id=None) -> str:
        """Rents a machine and returns its id. node_id: only that physical machine. disk_id: start from that saved disk."""
        raise NotImplementedError

    def terminate(self, machine_id) -> None:
        raise NotImplementedError

    # ---- optional
    def place(self, datacenter) -> str:
        """Where a datacenter is, in words people know, such as "US West". The name itself if that is not clear."""
        return datacenter

    def saved_disks(self, name) -> typing.List[dict]:
        """Disks left behind by ended machines called `name` that rent() can start from now:
        dicts with disk_id, node_id, type (an offer's `name`), saved_at and, if known, created_at (seconds since 1970)."""
        return []


def load(name, **kw):
    if not re.match(r"^[a-z][a-z0-9_]*\Z", name):
        raise SystemExit(f"PROVIDER={name!r} is not a provider name")
    try:
        module = importlib.import_module(f"providers.{name}")
    except ModuleNotFoundError as e:
        if e.name != f"providers.{name}":
            raise
        raise SystemExit(f"there is no provider called {name!r} (see controller/providers)")
    return module.Provider(**kw)
