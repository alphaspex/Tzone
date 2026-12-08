FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends bash openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 tzone-runner \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin tzone-runner \
    && groupadd --system --gid 10002 tzone-colab \
    && useradd --system --uid 10002 --gid 10002 --home-dir /var/lib/tzone-colab --no-create-home --shell /usr/sbin/nologin tzone-colab \
    && mkdir -p /var/lib/tzone-colab /tmp/tzone-colab \
    && chown -R 10002:10002 /var/lib/tzone-colab /tmp/tzone-colab \
    && chmod 0700 /var/lib/tzone-colab /tmp/tzone-colab

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt google-colab-cli keyrings.alt

COPY security.py db.py mcp_client.py server.py shell_runner.py shell_launcher.py shell_extension.py shell_bootstrap.py colab_runner.py ./
COPY nvidia_nemotron ./nvidia_nemotron
RUN python -m compileall -q . && python -c "import server, db, security, mcp_client, nvidia_nemotron, shell_runner, shell_launcher, shell_extension, colab_runner; import shutil; assert shutil.which('colab')"
EXPOSE 10000
CMD ["python", "shell_bootstrap.py"]
