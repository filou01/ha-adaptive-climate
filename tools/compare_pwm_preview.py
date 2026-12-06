"""Collect deterministic PWM replay results for a specified checkout."""

import argparse
import asyncio
import importlib.util
import json
from pathlib import Path


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    module_path = arguments.checkout.resolve() / "tools/replay_pwm_budgets.py"
    spec = importlib.util.spec_from_file_location("preview_replay", module_path)
    replay_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay_module)

    results = {}
    for label, hourly_duties in {
        "steady": ([50, 33, 25, 25],),
        "changing": ([35, 18, 30, 21], [45, 28, 22, 38], [55, 33, 18, 25]),
        "overload": ([80, 60, 53, 48], [58, 72, 50, 65]),
        "overflow": ([99.3, 0, 0, 0],),
    }.items():
        trace = {"duration": 86400, "profiles": [{"mode": "heat", "target": 23}] * 4, "updates": []}
        for at in range(0, 86400, 300):
            for zone, output in enumerate(hourly_duties[(at // 3600) % len(hourly_duties)]):
                target = 23.5 if label == "changing" and zone == 3 and 18000 <= at < 36000 else 23
                trace["updates"].append(
                    {"at": at, "zone": zone, "output": output, "target": target, "temperature": 22.4, "mode": "heat"}
                )
        actual = await replay_module.replay(trace)
        results[label] = {key: actual[key] for key in ("zones", "hydraulics", "transitions")}
        results[label]["peak_allocation"] = max(event["after"]["allocation"] for event in actual["budget_events"])

    source = replay_module.source()
    sim = source.simulation.Simulation((1800, 1200, 900, 0))
    await sim.update()
    await sim.advance(3500)
    sim.zones[-1].target += 1
    sim.zones[-1].seconds = 960
    await sim.update(3)
    await sim.advance(28800)
    keys = (
        "budget_period_drift_seconds",
        "requested_period_budget_seconds",
        "delivered_period_budget_seconds",
        "unmet_period_budget_seconds",
        "priority_start_count",
        "priority_start_latency_ms",
        "max_ordinary_deferral_seconds",
        "suppressed_ordinary_starts",
        "estimated_weighted_overlap_seconds",
        "estimated_high_weight_overlap_seconds",
        "hydraulic_consistency",
    )
    results["period_diagnostics"] = [
        {key: sim.manager.diagnostics(zone.entity_id)[key] for key in keys} for zone in sim.zones
    ]
    for row in results["period_diagnostics"]:
        row["hydraulic_consistency"].pop("collection_id", None)
    arguments.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
