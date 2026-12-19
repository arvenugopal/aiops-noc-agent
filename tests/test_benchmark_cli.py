import json

from aiops_noc.benchmark import run_day
from aiops_noc.cli import main


def test_reference_day_end_to_end(model, reference_day):
    res = run_day(reference_day, model)
    assert res.faults_with_incident == res.faults == 5
    assert res.rca_accuracy == 1.0
    assert res.replay_identical == res.incidents
    assert res.log_chain == "chain intact"
    assert res.proposals == 5
    optic = next(o for o in res.outcomes if o.fault and o.fault["kind"] == "optic_degradation")
    assert optic.warning_before_failure_min >= 30
    assert all(o.execution["status"] == "dry_run" for o in res.outcomes if o.execution)


def test_cli_train_benchmark_drift(tmp_path, capsys):
    reg = tmp_path / "reg"
    assert main(["train", "--registry", str(reg), "--approve-as", "ops.lead@example.com"]) == 0
    capsys.readouterr()
    assert main(["benchmark", "--registry", str(reg), "--days", "2"]) == 0
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert summary["faults_with_incident"] == summary["faults"]
    assert main(["drift", "--registry", str(reg), "--traffic-growth", "0.4"]) == 0
    assert json.loads(capsys.readouterr().out)["decision"]["retrain"] is True


def test_cli_demo_and_render(tmp_path, capsys):
    out = tmp_path / "report.json"
    assert main(["demo", "--registry", str(tmp_path / "r"), "--extra-days", "0", "--out", str(out)]) == 0
    text = capsys.readouterr().out
    assert "reference day" in text and "MISS" not in text
    assert json.loads(out.read_text())[0]["rca_accuracy"] == 1.0
    target = tmp_path / "p.json"
    assert main(["render-pipeline", "--path", str(target)]) == 0
    assert json.loads(target.read_text())["Version"] == "2020-12-01"


def test_cost_model(capsys):
    from aiops_noc.cost import PRICES, Volumes, estimate

    base = estimate()
    assert base.total > 0 and len(base.lines) == 11
    assert estimate(Volumes(incidents_per_day=200)).total > base.total
    assert all(p.source for p in PRICES.values())
    assert {k for k, p in PRICES.items() if p.verified} == {
        "agentcore_vcpu_hour",
        "agentcore_gb_hour",
        "agentcore_gateway_1k",
    }
    assert main(["cost", "--incidents-per-day", "10"]) == 0
    assert "Total" in capsys.readouterr().out
