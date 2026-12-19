"""Command line: ``noc demo``, ``noc train``, ``noc benchmark``, ``noc drift``, ``noc render-pipeline``."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from aiops_noc.benchmark import run_day
from aiops_noc.cost import Volumes, estimate
from aiops_noc.pipeline.drift import decide_retrain, measure_drift
from aiops_noc.pipeline.features import build_features
from aiops_noc.pipeline.registry import LocalModelRegistry
from aiops_noc.pipeline.run import PipelineConfig, run_training, simulate_day
from aiops_noc.pipeline.sagemaker_pipeline import render
from aiops_noc.telemetry.simulator import Simulator

DEFAULT_PIPELINE_PATH = Path("infra/terraform/pipeline/noc-anomaly-pipeline.json.tftpl")


def _train(registry_dir: Path, approver: str | None) -> LocalModelRegistry:
    reg = LocalModelRegistry(registry_dir)
    result = run_training(reg, PipelineConfig(), output_dir=registry_dir / "last-run")
    print(json.dumps(result.summary(), indent=2))
    if approver and result.record.status == "PendingManualApproval":
        reg.approve(result.record.version, approver)
        print(f"approved {result.record.version} as {approver}")
    return reg


def cmd_demo(args: argparse.Namespace) -> int:
    registry_dir = Path(args.registry or tempfile.mkdtemp(prefix="noc-registry-"))
    reg = _train(registry_dir, "ops.lead@example.com")
    model = reg.load()
    days = [("reference day (seed 7)", Simulator(seed=7).run())]
    days += [(f"hold-out day (seed {s})", simulate_day(s)) for s in range(401, 401 + args.extra_days)]
    report = []
    for label, tel in days:
        res = run_day(tel, model)
        print(f"\n== {label}")
        print(
            f"raw alarms {res.raw_alarms}, model anomalies {res.anomalies} -> {res.incidents} incidents; "
            f"faults found {res.faults_with_incident}/{res.faults}; root cause correct {res.rca_accuracy:.0%}; "
            f"replays identical {res.replay_identical}/{res.incidents}; log {res.log_chain}"
        )
        for o in res.outcomes:
            r = o.report
            truth = f"{o.fault['kind']}" if o.fault else "no fault"
            action = r["proposal_title"] or "no change proposed"
            mark = "ok " if o.correct else "MISS"
            extra = (
                f" ({o.warning_before_failure_min} min before the link would fail)"
                if o.warning_before_failure_min
                else ""
            )
            print(
                f"  [{mark}] {r['incident_id']} m{r['minute']:>4} {r['root_cause']:<21} {r['root_entity']:<34} "
                f"truth: {truth:<18} -> {action}{extra}"
            )
        report.append({"day": label, **res.headline(), "outcomes": [o.__dict__ for o in res.outcomes]})
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2, default=str))
        print(f"\nfull report written to {args.out}")
    return 0


def cmd_train(args: argparse.Namespace) -> int:
    _train(Path(args.registry), args.approve_as)
    return 0


def cmd_benchmark(args: argparse.Namespace) -> int:
    reg = LocalModelRegistry(args.registry)
    model = reg.load()
    rows = []
    for seed in range(args.first_seed, args.first_seed + args.days):
        res = run_day(simulate_day(seed), model)
        rows.append(res.headline())
    total_inc = sum(r["incidents"] for r in rows)
    summary = {
        "days": args.days,
        "raw_alarms": sum(r["raw_alarms"] for r in rows),
        "incidents": total_inc,
        "faults": sum(r["faults"] for r in rows),
        "faults_with_incident": sum(r["faults_with_incident"] for r in rows),
        "rca_accuracy": round(sum(r["rca_accuracy"] * r["incidents"] for r in rows) / max(total_inc, 1), 4),
        "replay_identical": sum(r["replay_identical"] for r in rows),
    }
    print(json.dumps({"summary": summary, "days_detail": rows}, indent=2))
    return 0


def cmd_drift(args: argparse.Namespace) -> int:
    model = LocalModelRegistry(args.registry).load()
    tel = Simulator(seed=args.seed).run(scenario=())
    if args.traffic_growth:
        tel.interfaces[:, :, 0] = (tel.interfaces[:, :, 0] * (1 + args.traffic_growth)).clip(0, 0.99)
    report = measure_drift(model, build_features(tel).X)
    decision = decide_retrain(report)
    print(json.dumps({"drift": report.to_dict(), "decision": decision.to_dict()}, indent=2))
    return 0


def cmd_cost(args: argparse.Namespace) -> int:
    v = Volumes(devices=args.devices, incidents_per_day=args.incidents_per_day)
    est = estimate(v)
    print(est.markdown())
    print(
        f"\nper incident investigated: USD {est.per_incident(v.incidents_per_day * 30)}; "
        f"share of total from prices read on AWS pages: {est.verified_share:.0%}"
    )
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    path = Path(args.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render())
    print(f"wrote {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="noc", description="AIOps NOC reference build")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="train, approve, then run the agent over simulated days")
    d.add_argument("--registry")
    d.add_argument("--extra-days", type=int, default=2)
    d.add_argument("--out")
    d.set_defaults(fn=cmd_demo)
    t = sub.add_parser("train", help="run the training pipeline into a local registry")
    t.add_argument("--registry", required=True)
    t.add_argument("--approve-as", help="named approver; omit to leave the candidate pending")
    t.set_defaults(fn=cmd_train)
    b = sub.add_parser("benchmark", help="agent accuracy over many hold-out days")
    b.add_argument("--registry", required=True)
    b.add_argument("--days", type=int, default=10)
    b.add_argument("--first-seed", type=int, default=500)
    b.set_defaults(fn=cmd_benchmark)
    r = sub.add_parser("drift", help="measure drift on a fault-free day, optionally with traffic growth")
    r.add_argument("--registry", required=True)
    r.add_argument("--seed", type=int, default=900)
    r.add_argument("--traffic-growth", type=float, default=0.0)
    r.set_defaults(fn=cmd_drift)
    c = sub.add_parser("cost", help="monthly AWS run-cost estimate")
    c.add_argument("--devices", type=int, default=2000)
    c.add_argument("--incidents-per-day", type=int, default=60)
    c.set_defaults(fn=cmd_cost)
    p = sub.add_parser("render-pipeline", help="write the SageMaker pipeline template for Terraform")
    p.add_argument("--path", default=str(DEFAULT_PIPELINE_PATH))
    p.set_defaults(fn=cmd_render)
    args = ap.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
