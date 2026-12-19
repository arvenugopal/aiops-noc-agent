import numpy as np
import pytest

from aiops_noc.telemetry.nms import raise_alarms
from aiops_noc.telemetry.simulator import FAULT_KINDS, Simulator, Telemetry, random_scenario
from aiops_noc.telemetry.topology import build_reference_topology


def test_topology_shape():
    topo = build_reference_topology()
    assert len(topo.devices) == 16
    assert len(topo.interfaces) == 60
    assert sum(i.external for i in topo.interfaces) == 2
    assert topo.hops("leaf1", "edge1") == 3
    assert topo.siblings("edge1") == {"edge2"}
    assert topo.siblings("agg1") == {"agg2"}


def test_parallel_link_is_the_redundant_path():
    topo = build_reference_topology()
    par = topo.parallel_links("agg1:Eth1/2")  # agg1 <-> leaf2
    assert [{lk.a.device, lk.b.device} for lk in par] == [{"agg2", "leaf2"}]
    par = topo.parallel_links("core1:Hu0/0/2/3")  # core1 <-> agg3
    assert {frozenset({lk.a.device, lk.b.device}) for lk in par} == {frozenset({"core2", "agg3"})}


def test_simulation_is_deterministic():
    a, b = Simulator(seed=3).run(), Simulator(seed=3).run()
    assert np.array_equal(a.interfaces, b.interfaces)
    assert [e.to_line() for e in a.events] == [e.to_line() for e in b.events]


def test_every_fault_kind_has_ground_truth(reference_day):
    kinds = {f.kind for f in reference_day.faults}
    assert kinds == set(FAULT_KINDS)
    optic = next(f for f in reference_day.faults if f.kind == "optic_degradation")
    assert optic.start < optic.failure_minute < optic.end
    cut = next(f for f in reference_day.faults if f.kind == "fiber_cut")
    assert "<->" in cut.root_entity


def test_fiber_cut_takes_link_down_and_shifts_traffic(reference_day):
    cut = next(f for f in reference_day.faults if f.kind == "fiber_cut")
    up = reference_day.interface_series("core1:Hu0/0/2/3", "oper_up")
    assert up[cut.start : cut.end].max() == 0 and up[cut.start - 1] == 1
    backup = reference_day.interface_series("agg3:Hu1/0/2", "util")
    assert backup[cut.start : cut.end].mean() > backup[cut.start - 60 : cut.start].mean() * 1.5


def test_optic_degrades_before_failing(reference_day):
    optic = next(f for f in reference_day.faults if f.kind == "optic_degradation")
    rx = reference_day.interface_series(optic.root_entity, "rx_dbm")
    assert rx[optic.failure_minute - 1] < rx[optic.start] - 8


def test_random_scenarios_cover_all_kinds():
    specs = random_scenario(11)
    assert {s.kind for s in specs} >= set(FAULT_KINDS)
    assert all(isinstance(s.kind, str) for s in specs)


def test_save_and_load_roundtrip(tmp_path, reference_day):
    path = tmp_path / "day.npz"
    reference_day.save(path)
    back = Telemetry.load(path)
    assert np.array_equal(back.interfaces, reference_day.interfaces)
    assert back.faults[0].affected == reference_day.faults[0].affected
    assert back.events == reference_day.events


def test_nms_raises_a_storm_for_one_fault(reference_day):
    alarms = raise_alarms(reference_day)
    cut = next(f for f in reference_day.faults if f.kind == "fiber_cut")
    storm = [a for a in alarms if cut.start <= a.minute <= cut.start + 5]
    assert len(storm) >= 4
    assert len({a.device for a in storm}) >= 2


@pytest.mark.parametrize("kind", ["bgp_policy_change", "cpu_runaway", "ddos_surge"])
def test_nms_sees_each_fault(reference_day, kind):
    fault = next(f for f in reference_day.faults if f.kind == kind)
    alarms = raise_alarms(reference_day)
    assert any(fault.start <= a.minute <= fault.end and a.device == fault.root_device for a in alarms)
