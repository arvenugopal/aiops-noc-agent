"""Synthetic but realistic network telemetry with labelled faults.

Real NOC data cannot be published, so the pipeline trains and is evaluated on telemetry generated
here. The generator is deterministic for a given seed and models what an operator actually sees:

* one-minute interface counters (utilisation, CRC errors, output discards, optical receive power,
  operational state) and device CPU, with a diurnal traffic curve and per-interface baselines;
* syslog in the shape network operating systems emit it (``%LINK-3-UPDOWN``, ``%OSPF-5-ADJCHG``,
  ``%BGP-5-ADJCHANGE``, ``%SYS-5-CONFIG_I`` and so on);
* benign noise: short traffic bursts that trip threshold alarms without any fault behind them.

Five fault types are injected, each with a ground-truth root cause so that detection, correlation
and root-cause accuracy can be measured rather than asserted:

==================== =============================================== ==========================
fault                what happens                                     root cause entity
==================== =============================================== ==========================
fiber_cut            link hard down, OSPF drops, traffic shifts        the link (both interfaces)
optic_degradation    rx power drifts down, CRC climbs, link fails      the degrading interface
bgp_policy_change    config commit on edge, eBGP reset, traffic moves  the edge device
cpu_runaway          control-plane CPU pegged, OSPF adjacencies flap   the device
ddos_surge           inbound saturation and discards on the edge       the external interface
==================== =============================================== ==========================
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from aiops_noc.telemetry.topology import Topology, build_reference_topology

SGT = timezone(timedelta(hours=8))
EPOCH = datetime(2026, 12, 1, 0, 0, tzinfo=SGT)

IF_FEATURES = ("util", "crc", "discards", "rx_dbm", "oper_up")
DEV_FEATURES = ("cpu",)
FAULT_KINDS = ("fiber_cut", "optic_degradation", "bgp_policy_change", "cpu_runaway", "ddos_surge")


def ts(minute: int) -> str:
    return (EPOCH + timedelta(minutes=minute)).isoformat()


@dataclass(frozen=True)
class SyslogEvent:
    minute: int
    device: str
    code: str
    severity: int
    message: str
    interface: str | None = None

    @property
    def timestamp(self) -> str:
        return ts(self.minute)

    def to_line(self) -> str:
        return f"{self.timestamp} {self.device} %{self.code}: {self.message}"


@dataclass(frozen=True)
class FaultSpec:
    kind: str
    start: int
    duration: int
    target: str  # interface key "dev:intf" or device name


@dataclass
class Fault:
    fault_id: str
    kind: str
    root_entity: str
    root_device: str
    start: int
    end: int
    affected: set[str] = field(default_factory=set)  # interface keys and device names
    failure_minute: int | None = None  # optic degradation: when the link actually fails


@dataclass
class Telemetry:
    topology: Topology
    minutes: int
    interfaces: np.ndarray  # (minutes, n_interfaces, len(IF_FEATURES))
    devices: np.ndarray  # (minutes, n_devices, len(DEV_FEATURES))
    events: list[SyslogEvent]
    faults: list[Fault]
    seed: int

    def interface_series(self, key: str, feature: str) -> np.ndarray:
        return self.interfaces[:, self.topology.interface_index[key], IF_FEATURES.index(feature)]

    def device_series(self, device: str, feature: str) -> np.ndarray:
        return self.devices[:, self.topology.device_index[device], DEV_FEATURES.index(feature)]

    def events_between(self, start: int, end: int) -> list[SyslogEvent]:
        return [e for e in self.events if start <= e.minute < end]

    def save(self, path: str | Path) -> None:
        """Write the telemetry as one .npz archive, the format the pipeline reads from S3."""
        faults = [{**asdict(f), "affected": sorted(f.affected)} for f in self.faults]
        np.savez_compressed(
            path,
            interfaces=self.interfaces,
            devices=self.devices,
            events=np.array(json.dumps([asdict(e) for e in self.events])),
            faults=np.array(json.dumps(faults)),
            meta=np.array(json.dumps({"minutes": self.minutes, "seed": self.seed})),
        )

    @staticmethod
    def load(path: str | Path, topology: Topology | None = None) -> Telemetry:
        with np.load(path, allow_pickle=False) as z:
            meta = json.loads(str(z["meta"]))
            events = [SyslogEvent(**e) for e in json.loads(str(z["events"]))]
            faults = [Fault(**{**f, "affected": set(f["affected"])}) for f in json.loads(str(z["faults"]))]
            return Telemetry(
                topology or build_reference_topology(),
                int(meta["minutes"]),
                z["interfaces"],
                z["devices"],
                events,
                faults,
                int(meta["seed"]),
            )


DEFAULT_SCENARIO: tuple[FaultSpec, ...] = (
    FaultSpec("optic_degradation", 120, 75, "agg1:Eth1/2"),
    FaultSpec("fiber_cut", 300, 50, "core1:Hu0/0/2/3"),
    FaultSpec("bgp_policy_change", 520, 40, "edge1"),
    FaultSpec("cpu_runaway", 760, 45, "agg4"),
    FaultSpec("ddos_surge", 1000, 35, "edge2:Hu0/0/0/0"),
)


class Simulator:
    def __init__(self, topology: Topology | None = None, seed: int = 7) -> None:
        self.topology = topology or build_reference_topology()
        self.seed = seed
        self.rng = np.random.default_rng(seed)

    # ------------------------------------------------------------------ baseline
    def _baseline(self, minutes: int) -> tuple[np.ndarray, np.ndarray]:
        topo, rng = self.topology, self.rng
        n_if, n_dev = len(topo.interfaces), len(topo.device_list)
        t = np.arange(minutes)
        # Diurnal curve: quiet at 04:00, busiest around 21:00 Singapore time.
        diurnal = 0.5 + 0.5 * np.sin(2 * np.pi * (t / 1440.0) - 2 * np.pi * (10 / 24))
        ifs = np.zeros((minutes, n_if, len(IF_FEATURES)))
        for i, intf in enumerate(topo.interfaces):
            role = topo.devices[intf.device]
            base = {"edge": 0.35, "core": 0.30, "aggregation": 0.25, "leaf": 0.18}[role]
            if intf.external:
                base = 0.45
            base *= rng.uniform(0.8, 1.2)
            amp = base * rng.uniform(0.5, 0.8)
            util = base + amp * (diurnal - 0.5) + rng.normal(0, 0.015, minutes)
            ifs[:, i, 0] = np.clip(util, 0.01, 0.99)
            ifs[:, i, 1] = rng.poisson(0.05, minutes)
            ifs[:, i, 2] = rng.poisson(0.3 + 2.0 * np.clip(ifs[:, i, 0] - 0.7, 0, None) * 10)
            ifs[:, i, 3] = rng.uniform(-3.2, -1.8) + rng.normal(0, 0.05, minutes)
            ifs[:, i, 4] = 1.0
        devs = np.zeros((minutes, n_dev, len(DEV_FEATURES)))
        for d in range(n_dev):
            devs[:, d, 0] = np.clip(18 + 14 * diurnal + rng.normal(0, 2.0, minutes), 3, 99)
        return ifs, devs

    def _benign_bursts(self, ifs: np.ndarray, minutes: int, count: int) -> None:
        """Short micro-bursts on leaf uplinks: they trip threshold alarms but are not faults."""
        topo = self.topology
        leaf_ifs = [i for i, intf in enumerate(topo.interfaces) if topo.devices[intf.device] == "leaf"]
        for _ in range(count):
            i = int(self.rng.choice(leaf_ifs))
            start = int(self.rng.integers(30, minutes - 10))
            length = int(self.rng.integers(2, 6))
            ifs[start : start + length, i, 0] = self.rng.uniform(0.92, 0.98)
            ifs[start : start + length, i, 2] += self.rng.poisson(15, length)

    # ------------------------------------------------------------------ faults
    def _link_down(self, ifs, events, key, start, end, fault: Fault, reason="Fiber cut") -> None:
        topo = self.topology
        peer = topo.peer_interface(key)
        ends = [key] + ([peer.key] if peer else [])
        for k in ends:
            idx = topo.interface_index[k]
            ifs[start:end, idx, 0] = 0.0
            ifs[start:end, idx, 2] = 0
            ifs[start:end, idx, 3] = -40.0
            ifs[start:end, idx, 4] = 0.0
            fault.affected.add(k)
            dev, intf = k.split(":", 1)
            events.append(SyslogEvent(start, dev, "LINK-3-UPDOWN", 3, f"Interface {intf}, changed state to down", intf))
            events.append(
                SyslogEvent(
                    start,
                    dev,
                    "OSPF-5-ADJCHG",
                    5,
                    f"Process 1, Nbr {topo.interface(k).peer_device} on {intf} from FULL to DOWN, "
                    f"Neighbor Down: {reason}",
                    intf,
                )
            )
            if end < ifs.shape[0]:
                events.append(SyslogEvent(end, dev, "LINK-3-UPDOWN", 3, f"Interface {intf}, changed state to up", intf))
                events.append(
                    SyslogEvent(
                        end + 1,
                        dev,
                        "OSPF-5-ADJCHG",
                        5,
                        f"Process 1, Nbr {topo.interface(k).peer_device} on {intf} from LOADING to FULL",
                        intf,
                    )
                )
        # Traffic fails over to the redundant links, which run hot.
        for link in topo.parallel_links(key)[:2]:
            for intf in (link.a, link.b):
                if intf is None:
                    continue
                idx = topo.interface_index[intf.key]
                ifs[start:end, idx, 0] = np.clip(ifs[start:end, idx, 0] * 1.9, 0, 0.99)
                ifs[start:end, idx, 2] += self.rng.poisson(4, end - start)
                fault.affected.add(intf.key)

    def _inject(self, spec: FaultSpec, idx: int, ifs, devs, events, minutes) -> Fault:
        topo, rng = self.topology, self.rng
        start, end = spec.start, min(spec.start + spec.duration, minutes)
        root_device = spec.target.split(":")[0]
        fault = Fault(f"F{idx + 1:03d}", spec.kind, spec.target, root_device, start, end)
        fault.affected.add(spec.target)

        if spec.kind == "fiber_cut":
            peer = topo.peer_interface(spec.target)
            if peer is not None:
                fault.root_entity = topo.link_of(spec.target).link_id
            self._link_down(ifs, events, spec.target, start, end, fault)

        elif spec.kind == "optic_degradation":
            i = topo.interface_index[spec.target]
            ramp = end - start
            fail_at = start + int(ramp * 0.8)
            fault.failure_minute = fail_at
            decline = np.linspace(0, 11.5, fail_at - start)
            ifs[start:fail_at, i, 3] -= decline
            low = np.clip(-ifs[start:fail_at, i, 3] - 8.5, 0, None)
            ifs[start:fail_at, i, 1] += rng.poisson(np.minimum(3 * np.exp(low), 4000))
            events.append(
                SyslogEvent(
                    start + int(ramp * 0.5),
                    root_device,
                    "PKT_INFRA-FM-4-FAULT_MINOR",
                    4,
                    f"ALARM_MINOR :OPTICS RX POWER LOW :DECLARE :Optics{spec.target.split(':')[1]}",
                    spec.target.split(":")[1],
                )
            )
            self._link_down(ifs, events, spec.target, fail_at, end, fault, reason="Interface down or detached")

        elif spec.kind == "bgp_policy_change":
            ext = f"{root_device}:Hu0/0/0/0"
            other_edge = "edge2" if root_device == "edge1" else "edge1"
            ext_other = f"{other_edge}:Hu0/0/0/0"
            peer_name = topo.interface(ext).peer_device
            events.append(
                SyslogEvent(
                    start,
                    root_device,
                    "MGBL-CONFIG-6-DB_COMMIT",
                    6,
                    "Configuration committed by user 'netops-auto'. Use 'show configuration commit changes "
                    "1000000412' to view the changes.",
                )
            )
            events.append(
                SyslogEvent(
                    start + 2,
                    root_device,
                    "BGP-5-ADJCHANGE",
                    5,
                    f"neighbor {peer_name} Down - Peer closed the session (Cease: policy change)",
                    "Hu0/0/0/0",
                )
            )
            events.append(
                SyslogEvent(start + 4, root_device, "BGP-5-ADJCHANGE", 5, f"neighbor {peer_name} Up", "Hu0/0/0/0")
            )
            events.append(
                SyslogEvent(
                    start + 5,
                    root_device,
                    "BGP-4-PREFIX_DROP",
                    4,
                    f"Received prefixes from {peer_name} dropped from 912,402 to 18,220 after inbound policy",
                    "Hu0/0/0/0",
                )
            )
            i, j = topo.interface_index[ext], topo.interface_index[ext_other]
            ifs[start + 2 : end, i, 0] *= 0.15
            ifs[start + 2 : end, j, 0] = np.clip(ifs[start + 2 : end, j, 0] * 1.85, 0, 0.99)
            ifs[start + 2 : end, j, 2] += rng.poisson(6, end - start - 2)
            for core_intf in topo.interfaces_of(root_device):
                if not core_intf.external:
                    k = topo.interface_index[core_intf.key]
                    ifs[start + 2 : end, k, 0] *= 0.3
                    fault.affected.add(core_intf.key)
            fault.affected |= {ext, ext_other, root_device}

        elif spec.kind == "cpu_runaway":
            d = topo.device_index[root_device]
            devs[start:end, d, 0] = np.clip(rng.normal(97, 1.5, end - start), 90, 100)
            events.append(
                SyslogEvent(
                    start + 1,
                    root_device,
                    "SYS-3-CPUHOG",
                    3,
                    "Task is running for (2004)msecs, more than (2000)msecs",
                )
            )
            nbr_ifs = [i for i in topo.interfaces_of(root_device) if not i.external]
            for m in range(start + 3, end, 6):
                intf = nbr_ifs[int(rng.integers(0, len(nbr_ifs)))]
                for ent, dev, port, nbr in (
                    (intf.key, intf.device, intf.name, intf.peer_device),
                    (
                        f"{intf.peer_device}:{intf.peer_interface}",
                        intf.peer_device,
                        intf.peer_interface,
                        intf.device,
                    ),
                ):
                    events.append(
                        SyslogEvent(
                            m,
                            dev,
                            "OSPF-5-ADJCHG",
                            5,
                            f"Process 1, Nbr {nbr} on {port} from FULL to DOWN, Neighbor Down: Dead timer expired",
                            port,
                        )
                    )
                    events.append(
                        SyslogEvent(
                            m + 1,
                            dev,
                            "OSPF-5-ADJCHG",
                            5,
                            f"Process 1, Nbr {nbr} on {port} from LOADING to FULL",
                            port,
                        )
                    )
                    fault.affected.add(ent)
                    fault.affected.add(dev)
            fault.affected.add(root_device)

        elif spec.kind == "ddos_surge":
            i = topo.interface_index[spec.target]
            ifs[start:end, i, 0] = np.clip(rng.normal(0.985, 0.005, end - start), 0.95, 0.999)
            ifs[start:end, i, 2] += rng.poisson(2500, end - start)
            for core_intf in topo.interfaces_of(root_device):
                if not core_intf.external:
                    k = topo.interface_index[core_intf.key]
                    ifs[start:end, k, 0] = np.clip(ifs[start:end, k, 0] * 1.6, 0, 0.99)
                    fault.affected.add(core_intf.key)
            d = topo.device_index[root_device]
            devs[start:end, d, 0] = np.clip(devs[start:end, d, 0] + 25, 0, 99)
        else:  # pragma: no cover - guarded by FAULT_KINDS
            raise ValueError(f"unknown fault kind {spec.kind}")
        return fault

    # ------------------------------------------------------------------ public
    def run(
        self,
        minutes: int = 1440,
        scenario: tuple[FaultSpec, ...] | list[FaultSpec] = DEFAULT_SCENARIO,
        benign_bursts: int = 12,
    ) -> Telemetry:
        ifs, devs = self._baseline(minutes)
        self._benign_bursts(ifs, minutes, benign_bursts)
        events: list[SyslogEvent] = []
        faults = [self._inject(spec, i, ifs, devs, events, minutes) for i, spec in enumerate(scenario)]
        ifs[:, :, 1] = np.maximum(ifs[:, :, 1], 0)
        events.sort(key=lambda e: (e.minute, e.device, e.code))
        return Telemetry(self.topology, minutes, ifs, devs, events, faults, self.seed)


def random_scenario(seed: int, minutes: int = 1440, count: int = 6) -> list[FaultSpec]:
    """A different fault mix for hold-out evaluation: new targets, new times, every fault kind present."""
    rng = np.random.default_rng(seed + 1000)
    topo = build_reference_topology()
    internal = [i.key for i in topo.interfaces if not i.external]
    leaf_facing = [i.key for i in topo.interfaces if topo.devices[i.device] == "aggregation" and "Eth" in i.name]
    devices = [d for d, r in topo.devices.items() if r in ("aggregation", "core")]
    kinds = list(FAULT_KINDS) + [str(k) for k in rng.choice(FAULT_KINDS, size=max(0, count - len(FAULT_KINDS)))]
    slot = (minutes - 120) // len(kinds)
    specs: list[FaultSpec] = []
    for n, kind in enumerate(kinds):
        start = 60 + n * slot + int(rng.integers(0, max(1, slot - 90)))
        duration = int(rng.integers(35, 70))
        if kind == "fiber_cut":
            target = str(rng.choice(internal))
        elif kind == "optic_degradation":
            target = str(rng.choice(leaf_facing))
            duration = int(rng.integers(60, 90))
        elif kind == "bgp_policy_change":
            target = str(rng.choice(["edge1", "edge2"]))
        elif kind == "cpu_runaway":
            target = str(rng.choice(devices))
        else:
            target = f"{rng.choice(['edge1', 'edge2'])}:Hu0/0/0/0"
        specs.append(FaultSpec(kind, start, duration, target))
    return specs
