FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY security.py db.py mcp_client.py server.py ./
COPY nvidia_nemotron ./nvidia_nemotron
RUN python -m compileall -q . && python -c "import server, db, security, mcp_client, nvidia_nemotron"
EXPOSE 10000
CMD ["sh", "-c", "python server.py"]
