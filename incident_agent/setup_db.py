"""One-time setup: create the database, run migrations, create checkpoint tables,
generate scenarios and index runbooks.

    python -m incident_agent.setup_db
"""
from __future__ import annotations

import asyncio
from urllib.parse import urlparse, urlunparse

import psycopg
from psycopg import sql

from incident_agent.config import get_settings
from incident_agent.llm import build_embedder
from incident_agent.persistence.repository import PostgresRepository
from incident_agent.rag import index_runbooks
from incident_agent.service import selector_loop_factory
from incident_agent.simulation.generator import generate_all


async def ensure_database(dsn: str) -> None:
    u = urlparse(dsn)
    name = u.path.lstrip("/")
    admin = urlunparse(u._replace(path="/postgres"))
    async with await psycopg.AsyncConnection.connect(admin, autocommit=True) as conn:
        exists = await (await conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))).fetchone()
        if not exists:
            await conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            print(f"created database {name}")


async def main() -> None:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    s = get_settings()
    await ensure_database(s.database_url)
    repo = await PostgresRepository.connect(s.database_url)
    print(f"migrations applied (pgvector: {'yes' if repo.has_pgvector else 'no - using in-process cosine fallback'})")
    async with AsyncPostgresSaver.from_conn_string(s.database_url) as cp:
        await cp.setup()
    print("checkpoint tables ready")
    if not any(s.scenarios_dir.glob("*.json")):
        print(f"generated {len(generate_all(s.scenarios_dir))} scenarios")
    n = await index_runbooks(repo, build_embedder(s), s.runbooks_dir)
    print(f"indexed {n} runbook chunks with {s.embedding_model}")
    await repo.close()


if __name__ == "__main__":
    asyncio.run(main(), loop_factory=selector_loop_factory)
