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

from incident_agent.service import IncidentService, selector_loop_factory
from incident_agent.simulation.environment import list_scenarios, load_scenario


def ask_decision(req: dict) -> dict:
    print("\n" + "=" * 70 + "\nAPPROVAL REQUIRED\n" + "=" * 70)
    d = req["diagnosis"]
    print(f"Root cause: [{d['root_cause_category']}] {d['root_cause']} (confidence {d['confidence']:.0%})")
    for i, a in enumerate(req["plan"]):
        flag = "NEEDS APPROVAL" if a["requires_approval"] else "auto"
        print(f"  [{i}] {a['action']}({json.dumps(a['params'])}) risk={a['risk']} {flag}\n      {a['rationale']}")
        if (a.get("justification") or {}).get("observed"):
            print(f"      evidence: {a['justification']['observed']} {a['justification'].get('evidence_ids')}")
    print(f"plan_hash {req['plan_hash'][:12]}... (approval {req['approval_id']})")
    ans = input("Approve? [a]ll / [r]eject / comma-separated indices: ").strip().lower()
    approver = input("Your name: ").strip() or "operator"
    bind = {"approval_id": req["approval_id"], "plan_hash": req["plan_hash"]}  # exactly the plan shown above
    if ans in ("a", "all", "y", "yes"):
        return {"decision": "approve", "approver": approver, **bind}
    if ans in ("r", "reject", "n", "no", ""):
        return {"decision": "reject", "approver": approver, "comment": input("Reason: "), **bind}
    return {"decision": "partial", "approver": approver, **bind,
            "approved_indices": [int(x) for x in ans.split(",") if x.strip().isdigit()]}


async def main(args) -> None:
    svc = await IncidentService.create()
    try:
        sc = load_scenario(args.scenario)
        row = await svc.create_incident(sc["alert"], args.scenario)
        iid = str(row["id"])
        print(f"incident {iid}: {sc['alert']['title']}\ninvestigating... (local models can take a few minutes)")
        out = await svc.start(iid)
        while out["status"] == "awaiting_approval":
            if args.auto_approve:
                out = await svc.decide(iid, "approve", approver="cli-auto")
            else:
                out = await svc.resume_with_decision(iid, ask_decision(out["approval_request"]))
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
