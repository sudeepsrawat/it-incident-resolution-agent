from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT_DIR / ".env", extra="ignore")

    database_url: str = "postgresql://postgres:postgres@localhost:5432/incident_agent"

    ollama_base_url: str = "http://localhost:11434"
    agent_model: str = "qwen3:8b"
    fast_model: str = "qwen3:8b"
    embedding_model: str = "nomic-embed-text"
    synthesis_reasoning: bool = False
    llm_num_ctx: int = 8192
    llm_temperature: float = 0.1
    llm_timeout_s: float = 180.0

    tool_backend: Literal["local", "mcp"] = "local"
    mcp_url: str = "http://localhost:8765/mcp"

    # Past-incident retrieval. Disable for clean benchmarks so earlier evaluated incidents
    # (including variants of the same scenario) cannot leak into later runs.
    incident_history_enabled: bool = True
    max_investigation_rounds: int = 2
    max_tool_calls_per_specialist: int = 6
    confidence_threshold: float = 0.6
    approval_risk_threshold: Literal["low", "medium", "high"] = "medium"
    # Evidence-driven eligibility of remediation actions (planner + execution boundary).
    remediation_policy_enabled: bool = True
    # After a partial/failed recovery: bounded re-investigation + fresh approval before escalating.
    max_recovery_cycles: int = 1
    # An execution still 'started' within this window is in progress, not abandoned.
    execution_lease_s: float = 120.0
    llm_seed: int | None = None
    # Incident runs in flight at once (one local GPU); further runs queue instead of flooding Ollama.
    max_concurrent_runs: int = 2
    # On startup, only incidents created within this window are resumed; older ones are left alone.
    recover_max_age_hours: float = 24.0

    cost_per_1k_input_tokens: float = 0.0
    cost_per_1k_output_tokens: float = 0.0

    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "http://localhost:3000"

    scenarios_dir: Path = DATA_DIR / "scenarios"
    runbooks_dir: Path = DATA_DIR / "runbooks"

    @property
    def langfuse_enabled(self) -> bool:
        return bool(self.langfuse_public_key and self.langfuse_secret_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()
