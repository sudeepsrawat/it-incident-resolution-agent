"""LLM access: Ollama model factories, retries and token/latency accounting."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from pydantic import BaseModel, ValidationError

from incident_agent.config import Settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

try:  # ollama raises its own error types for HTTP failures
    from ollama import ResponseError as OllamaResponseError
except ImportError:  # pragma: no cover
    OllamaResponseError = RuntimeError  # type: ignore

TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (
    httpx.TransportError, httpx.TimeoutException, ConnectionError, TimeoutError, OllamaResponseError,
)


@dataclass
class Models:
    """The chat models used by the graph. Swap in fakes for tests."""
    agent: BaseChatModel      # specialists (tool calling) + remediation planning
    fast: BaseChatModel       # triage + report summary
    synthesis: BaseChatModel  # root-cause synthesis (optionally with reasoning)


def build_models(s: Settings) -> Models:
    from langchain_ollama import ChatOllama

    def mk(model: str, reasoning: bool = False) -> ChatOllama:
        return ChatOllama(model=model, base_url=s.ollama_base_url, temperature=s.llm_temperature,
                          num_ctx=s.llm_num_ctx, reasoning=reasoning, keep_alive="30m", seed=s.llm_seed,
                          client_kwargs={"timeout": s.llm_timeout_s})

    return Models(agent=mk(s.agent_model), fast=mk(s.fast_model),
                  synthesis=mk(s.agent_model, reasoning=s.synthesis_reasoning))


def build_embedder(s: Settings):
    from langchain_ollama import OllamaEmbeddings

    return OllamaEmbeddings(model=s.embedding_model, base_url=s.ollama_base_url)


def usage_record(node: str, msg: BaseMessage | None, latency_s: float, model: str | None = None) -> dict:
    um = getattr(msg, "usage_metadata", None) or {}
    meta = getattr(msg, "response_metadata", None) or {}
    return {"node": node, "model": model or meta.get("model") or meta.get("model_name"),
            "input_tokens": int(um.get("input_tokens", 0) or 0),
            "output_tokens": int(um.get("output_tokens", 0) or 0),
            "latency_ms": round(latency_s * 1000)}


async def ainvoke_with_retry(runnable: Any, messages: list[BaseMessage], *, attempts: int = 3,
                             base_delay: float = 1.0) -> Any:
    """Invoke with exponential backoff on transient transport errors (Ollama down/overloaded)."""
    for i in range(attempts):
        try:
            return await runnable.ainvoke(messages)
        except TRANSIENT_ERRORS as e:
            if i == attempts - 1:
                raise
            delay = base_delay * (2 ** i)
            log.warning("LLM call failed (%s); retry %d/%d in %.1fs", type(e).__name__, i + 1, attempts - 1, delay)
            await asyncio.sleep(delay)


async def structured_call(model: BaseChatModel, schema: type[T], messages: list[BaseMessage], *, node: str,
                          repair_attempts: int = 1) -> tuple[T, list[dict]]:
    """Constrained JSON output (Ollama json_schema format) validated by pydantic.

    On a validation failure the model is shown the error and asked to repair its output.
    Returns the parsed object and usage records for every call made.
    """
    runnable = model.with_structured_output(schema, method="json_schema", include_raw=True)
    usages: list[dict] = []
    msgs = list(messages)
    last_err: Exception | None = None
    for _ in range(repair_attempts + 1):
        t0 = time.perf_counter()
        out = await ainvoke_with_retry(runnable, msgs)
        raw: AIMessage | None = out.get("raw")
        usages.append(usage_record(node, raw, time.perf_counter() - t0))
        parsed = out.get("parsed")
        if isinstance(parsed, schema):
            return parsed, usages
        last_err = out.get("parsing_error")
        if parsed is not None and last_err is None:
            try:
                return schema.model_validate(parsed), usages
            except ValidationError as e:
                last_err = e
        content = raw.content if raw is not None else ""
        msgs = msgs + [AIMessage(content=content if isinstance(content, str) else json.dumps(content)),
                       HumanMessage(content=f"Your output was invalid: {str(last_err)[:800]}\n"
                                            f"Return ONLY valid JSON matching the schema.")]
    raise ValueError(f"{node}: could not obtain valid {schema.__name__}: {last_err}")


def cost_usd(usages: list[dict], s: Settings) -> float:
    tin = sum(u["input_tokens"] for u in usages)
    tout = sum(u["output_tokens"] for u in usages)
    return round(tin / 1000 * s.cost_per_1k_input_tokens + tout / 1000 * s.cost_per_1k_output_tokens, 6)
