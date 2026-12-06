FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY index.html ./index.html
COPY security.py db.py media_store.py mcp_client.py custom_tools.py agent_engine.py server.py ./
COPY nvidia_nemotron ./nvidia_nemotron

# Fail the image build early if any backend module has a syntax or import error.
RUN python -m compileall -q . && python -c "import server, agent_engine, db, media_store, mcp_client, custom_tools, nvidia_nemotron"

EXPOSE 10000

CMD ["sh", "-c", "python server.py"]
