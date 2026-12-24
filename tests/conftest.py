import asyncio
import sys

import pytest

from incident_agent.config import get_settings
from incident_agent.simulation.generator import generate_all

if sys.platform == "win32":  # psycopg async needs a selector loop on Windows
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


@pytest.fixture(scope="session", autouse=True)
def scenarios():
    s = get_settings()
    if not any(s.scenarios_dir.glob("*.json")):
        generate_all(s.scenarios_dir)
    return s.scenarios_dir
