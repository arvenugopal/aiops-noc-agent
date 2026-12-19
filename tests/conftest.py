from __future__ import annotations

import pytest

from aiops_noc.agent.correlate import correlate
from aiops_noc.agent.state import NetworkState
from aiops_noc.pipeline.registry import LocalModelRegistry
from aiops_noc.pipeline.run import run_training
from aiops_noc.pipeline.serve import score_telemetry
from aiops_noc.telemetry.nms import raise_alarms
from aiops_noc.telemetry.simulator import Simulator


@pytest.fixture(scope="session")
def reference_day():
    return Simulator(seed=7).run()


@pytest.fixture(scope="session")
def trained(tmp_path_factory):
    reg = LocalModelRegistry(tmp_path_factory.mktemp("registry"))
    result = run_training(reg)
    reg.approve(result.record.version, "ops.lead@example.com")
    return reg, result


@pytest.fixture(scope="session")
def model(trained):
    reg, _ = trained
    return reg.load()


@pytest.fixture(scope="session")
def day_signals(reference_day, model):
    alarms = raise_alarms(reference_day)
    anomalies = score_telemetry(model, reference_day)
    incidents = correlate(reference_day.topology, alarms, anomalies)
    return alarms, anomalies, incidents


@pytest.fixture()
def state(reference_day, day_signals):
    alarms, anomalies, _ = day_signals
    return NetworkState(reference_day, alarms, anomalies, now=0)


def incident_for(incidents, fault):
    for inc in incidents:
        if (
            inc.opened_minute <= fault.end
            and inc.last_minute >= fault.start
            and (inc.entities & fault.affected or fault.root_device in inc.devices)
        ):
            return inc
    raise AssertionError(f"no incident for {fault.fault_id}")
