FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends bash openssh-client ca-certificates curl \
    && install -d -m 0755 /etc/apt/keyrings \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && echo "6084d5d7bd8e288441e0e94fc6275570895da18e6751f70f057485dc2d1a811b  /etc/apt/keyrings/githubcli-archive-keyring.gpg" | sha256sum -c - \
    && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 tzone-runner \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin tzone-runner \
    && groupadd --system --gid 10002 tzone-colab \
    && useradd --system --uid 10002 --gid 10002 --home-dir /var/lib/tzone-colab --no-create-home --shell /usr/sbin/nologin tzone-colab \
    && groupadd --system --gid 10003 tzone-github \
    && useradd --system --uid 10003 --gid 10003 --home-dir /var/lib/tzone-github --no-create-home --shell /usr/sbin/nologin tzone-github \
    && mkdir -p /var/lib/tzone-colab /tmp/tzone-colab /var/lib/tzone-github \
    && chown -R 10002:10002 /var/lib/tzone-colab /tmp/tzone-colab \
    && chown -R 10003:10003 /var/lib/tzone-github \
    && chmod 0700 /var/lib/tzone-colab /tmp/tzone-colab /var/lib/tzone-github

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt google-colab-cli keyrings.alt

COPY security.py db.py bucket_store.py mcp_client.py server.py shell_runner.py shell_launcher.py shell_extension.py shell_bootstrap.py colab_runner.py github_runner.py ./
COPY nvidia_nemotron ./nvidia_nemotron
RUN python -m compileall -q . && python -c "import server, db, bucket_store, security, mcp_client, nvidia_nemotron, shell_runner, shell_launcher, shell_extension, colab_runner, github_runner; import shutil; assert shutil.which('colab'); assert shutil.which('gh')" && gh --version
EXPOSE 10000
CMD ["python", "shell_bootstrap.py"]
