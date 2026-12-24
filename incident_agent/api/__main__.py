"""python -m incident_agent.api [--host 0.0.0.0] [--port 8000]"""
import argparse
import asyncio
import logging

import uvicorn

from incident_agent.api.app import create_app
from incident_agent.service import selector_loop_factory

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = uvicorn.Server(uvicorn.Config(create_app(), host=args.host, port=args.port, loop="none"))
    asyncio.run(server.serve(), loop_factory=selector_loop_factory)
