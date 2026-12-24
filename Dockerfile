FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

COPY pyproject.toml ./
COPY incident_agent ./incident_agent
COPY mcp_server ./mcp_server
COPY eval ./eval
RUN pip install .

COPY data ./data

EXPOSE 8000 8765
CMD ["python", "-m", "incident_agent.api", "--host", "0.0.0.0", "--port", "8000"]
