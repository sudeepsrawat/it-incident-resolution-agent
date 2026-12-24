"""Run one scenario end-to-end in the terminal, with interactive approval.

    python -m incident_agent.cli lock_contention-00
    python -m incident_agent.cli disk_full-01 --auto-approve
    python -m incident_agent.cli --list
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import uuid

from incident_agent.service import IncidentService, selector_loop_factory
from incident_agent.simulation.environment import list_scenarios, load_scenario


def ask_decision(req: dict) -> dict:
    print("\n" + "=" * 70 + "\nAPPROVAL REQUIRED\n" + "=" * 70)
    d = req["diagnosis"]
    print(f"Root cause: [{d['root_cause_category']}] {d['root_cause']} (confidence {d['confidence']:.0%})")
    for i, a in enumerate(req["plan"]):
        flag = "NEEDS APPROVAL" if a["requires_approval"] else "auto"
        print(f"  [{i}] {a['action']}({json.dumps(a['params'])}) risk={a['risk']} {flag}\n      {a['rationale']}")
    ans = input("Approve? [a]ll / [r]eject / comma-separated indices: ").strip().lower()
    approver = input("Your name: ").strip() or "operator"
    if ans in ("a", "all", "y", "yes"):
        return {"decision": "approve", "approver": approver}
    if ans in ("r", "reject", "n", "no", ""):
        return {"decision": "reject", "approver": approver, "comment": input("Reason: ")}
    return {"decision": "partial", "approver": approver,
            "approved_indices": [int(x) for x in ans.split(",") if x.strip().isdigit()]}


async def main(args) -> None:
    svc = await IncidentService.create()
    try:
        sc = load_scenario(args.scenario)
        row = await svc.create_incident(sc["alert"], f"{args.scenario}@{uuid.uuid4().hex[:8]}")
        iid = str(row["id"])
        print(f"incident {iid}: {sc['alert']['title']}\ninvestigating... (local models can take a few minutes)")
        out = await svc.start(iid)
        while out["status"] == "awaiting_approval":
            decision = ({"decision": "approve", "approver": "cli-auto"} if args.auto_approve
                        else ask_decision(out["approval_request"]))
            out = await svc.resume_with_decision(iid, decision)
        print("\n" + out.get("report_md", ""))
        print(f"\n(ground truth: {sc['ground_truth']['root_cause_category']} - {sc['ground_truth']['root_cause']})")
    finally:
        await svc.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("scenario", nargs="?")
    ap.add_argument("--auto-approve", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    if a.list or not a.scenario:
        print("\n".join(list_scenarios()))
    else:
        logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING)
        asyncio.run(main(a), loop_factory=selector_loop_factory)
