"""Loads scenario data that backs the tools.

An ``environment_id`` is ``<scenario_id>`` or ``<scenario_id>@<run suffix>``; the
suffix isolates remediation state between evaluation runs of the same scenario.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from incident_agent.config import get_settings


def scenario_id_of(environment_id: str) -> str:
    return environment_id.split("@", 1)[0]


@lru_cache(maxsize=128)
def _load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_scenario(environment_id: str, scenarios_dir: Path | None = None) -> dict:
    d = scenarios_dir or get_settings().scenarios_dir
    path = d / f"{scenario_id_of(environment_id)}.json"
    if not path.exists():
        raise KeyError(f"unknown environment '{environment_id}' (no scenario file {path.name})")
    return _load(str(path))


def list_scenarios(scenarios_dir: Path | None = None) -> list[str]:
    d = scenarios_dir or get_settings().scenarios_dir
    return sorted(p.stem for p in d.glob("*.json"))


def fix_matches(applied: dict, fix: dict, scenario: dict | None = None) -> bool:
    """A fix spec matches when the action name matches and every extra key equals the applied param.

    Scaling only fixes saturation when it adds capacity: with the scenario given, ``scale_service``
    must request more replicas than the service currently runs (scaling down never clears a fault)."""
    if applied.get("action") != fix.get("action"):
        return False
    params = applied.get("params") or {}
    if not all(str(params.get(k, "")).strip().lower() == str(v).strip().lower()
               for k, v in fix.items() if k != "action"):
        return False
    if fix["action"] == "scale_service" and scenario is not None:
        current = (scenario.get("hosts", {}).get(str(params.get("service")), {}) or {}).get("replicas")
        try:
            return current is None or int(params.get("replicas")) > int(current)
        except (TypeError, ValueError):
            return False
    return True
