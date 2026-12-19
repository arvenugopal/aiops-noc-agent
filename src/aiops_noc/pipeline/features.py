"""Feature engineering: one row per interface per scoring window.

The same function runs in three places, which is what keeps training and serving consistent:
the SageMaker processing step, the real-time scoring handler, and the tests. Features are chosen
so an engineer can read them: every one maps to a counter or a syslog stream a NOC already has.

Each row describes one interface over a short window, with context from its device:

* ``util_mean``, ``util_max`` and ``util_shift`` (change against the interface's own last hour,
  which catches both surges and sudden drops such as traffic leaving after a BGP policy error)
* ``crc_log`` and ``discards_log`` (log-scaled error and drop rates)
* ``rx_drop_db`` (receive power against the interface's own six-hour median) and ``rx_slope``
  (dB per minute over the last 15 minutes: the early warning for a failing optic)
* ``down_frac`` (share of the window the interface was down)
* ``if_events`` and ``dev_events`` (syslog volume on the interface and on its device)
* ``cpu`` (device control-plane CPU)
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np

from aiops_noc.telemetry.simulator import IF_FEATURES, Fault, Telemetry

FEATURE_NAMES: tuple[str, ...] = (
    "util_mean",
    "util_max",
    "util_shift",
    "crc_log",
    "discards_log",
    "rx_drop_db",
    "rx_slope",
    "down_frac",
    "if_events",
    "dev_events",
    "cpu",
)
FEATURE_SCHEMA_VERSION = "1"
WINDOW = 5
WARMUP = 60  # minutes of history needed before the first scored window


@dataclass
class FeatureSet:
    X: np.ndarray  # (rows, len(FEATURE_NAMES))
    entities: list[str]  # interface key per row
    devices: list[str]
    minutes: np.ndarray  # window end minute per row
    labels: np.ndarray  # 1 if the row overlaps a ground-truth fault on that entity
    fault_ids: list[str | None]

    def __len__(self) -> int:
        return len(self.entities)


def _event_counts(tel: Telemetry) -> tuple[np.ndarray, np.ndarray]:
    topo = tel.topology
    if_ev = np.zeros((tel.minutes, len(topo.interfaces)))
    dev_ev = np.zeros((tel.minutes, len(topo.device_list)))
    for ev in tel.events:
        dev_ev[ev.minute, topo.device_index[ev.device]] += 1
        if ev.interface:
            key = f"{ev.device}:{ev.interface}"
            if key in topo.interface_index:
                if_ev[ev.minute, topo.interface_index[key]] += 1
    return if_ev, dev_ev


def _label_for(fault: Fault, key: str, device: str) -> bool:
    if key in fault.affected:
        return True
    return fault.root_device == device and fault.kind in ("cpu_runaway", "bgp_policy_change")


def build_features(tel: Telemetry, stride: int = WINDOW, start: int | None = None) -> FeatureSet:
    topo = tel.topology
    ifs = tel.interfaces
    f = {name: ifs[:, :, IF_FEATURES.index(name)] for name in IF_FEATURES}
    if_ev, dev_ev = _event_counts(tel)
    dev_idx = np.array([topo.device_index[i.device] for i in topo.interfaces])
    cpu = tel.devices[:, :, 0][:, dev_idx]  # (minutes, n_if) device CPU per interface
    dev_ev_if = dev_ev[:, dev_idx]

    rows, ents, devs, mins, labels, fids = [], [], [], [], [], []
    first = max(WARMUP, start if start is not None else WARMUP)
    for end in range(first, tel.minutes + 1, stride):
        w = slice(end - WINDOW, end)
        hist = slice(max(0, end - WINDOW - 60), end - WINDOW)
        long_hist = slice(max(0, end - 360), end - WINDOW)
        slope_w = slice(max(0, end - 15), end)

        util = f["util"][w]
        up = f["oper_up"][w]
        # Baselines use only minutes when the interface was up, so an outage does not poison them.
        hist_util = np.where(f["oper_up"][hist] > 0, f["util"][hist], np.nan)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            base = np.nanmedian(hist_util, axis=0)
            rx_base_raw = np.nanmedian(np.where(f["oper_up"][long_hist] > 0, f["rx_dbm"][long_hist], np.nan), axis=0)
        base = np.where(np.isnan(base), util.mean(axis=0), base)
        rx_base = np.where(np.isnan(rx_base_raw), -2.5, rx_base_raw)
        rx_now = np.where(up > 0, f["rx_dbm"][w], np.nan)
        rx_mean = np.where(np.isnan(rx_now), rx_base, rx_now).mean(axis=0)
        rx_series = f["rx_dbm"][slope_w]
        t = np.arange(rx_series.shape[0]) - (rx_series.shape[0] - 1) / 2
        rx_slope = (t[:, None] * np.clip(rx_series, -20, 5)).sum(axis=0) / (t**2).sum()

        block = np.column_stack(
            [
                util.mean(axis=0),
                util.max(axis=0),
                (util.mean(axis=0) - base) / np.maximum(base, 0.05),
                np.log1p(f["crc"][w].mean(axis=0)),
                np.log1p(f["discards"][w].mean(axis=0)),
                np.clip(rx_base - rx_mean, -5, 30),
                np.clip(rx_slope, -2, 2),
                1.0 - up.mean(axis=0),
                np.log1p(if_ev[w].sum(axis=0)),
                np.log1p(dev_ev_if[w].sum(axis=0)),
                cpu[w].mean(axis=0) / 100.0,
            ]
        )
        rows.append(block)
        for intf in topo.interfaces:
            ents.append(intf.key)
            devs.append(intf.device)
            mins.append(end)
            hit = None
            for fault in tel.faults:
                if fault.start < end and end - WINDOW < fault.end and _label_for(fault, intf.key, intf.device):
                    hit = fault.fault_id
                    break
            labels.append(1 if hit else 0)
            fids.append(hit)
    X = np.vstack(rows) if rows else np.zeros((0, len(FEATURE_NAMES)))
    return FeatureSet(
        X=np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0),
        entities=ents,
        devices=devs,
        minutes=np.array(mins),
        labels=np.array(labels),
        fault_ids=fids,
    )


def concat(sets: list[FeatureSet]) -> FeatureSet:
    return FeatureSet(
        X=np.vstack([s.X for s in sets]),
        entities=[e for s in sets for e in s.entities],
        devices=[d for s in sets for d in s.devices],
        minutes=np.concatenate([s.minutes for s in sets]),
        labels=np.concatenate([s.labels for s in sets]),
        fault_ids=[f for s in sets for f in s.fault_ids],
    )
