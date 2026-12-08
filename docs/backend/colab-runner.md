# Google Colab CLI runner

Source: backend/colab_runner.py
Integration: selected colab commands were dispatched by shell_extension.py over the authenticated WebSocket terminal.

## Purpose and runtime

The runner operated the Google Colab CLI as a dedicated unprivileged user (UID/GID 10002 in the Docker image), outside the seccomp/network-denied ordinary shell. This separation allowed the CLI to reach Google services without granting the ordinary Bash sandbox network access.

It used a private Colab home and keyring directory under /var/lib/tzone-colab, with mode-restricted files/directories. The Docker image installed google-colab-cli and keyrings.alt.

## Token initialization

If COLAB_TOKEN_JSON was present, the runner parsed it as JSON and required a refresh_token. It wrote the token file with restrictive permissions and seeded the CLI keyring in the Colab service account context. The token file was located at .config/colab-cli/token.json within that account's home.

colab login started the device/OAuth login flow and returned CLI output for browser authorization. The next terminal submission was treated as the verification code. After successful login, the runner attempted to export the saved token; it instructed the operator to store the JSON in the Render environment variable COLAB_TOKEN_JSON and redeploy so login could survive process restarts.

colab token export retrieved the saved token from the keyring or token file, validated that it contained a refresh token and printed the JSON for an operator to copy into the environment.

## Allowed commands and limits

The allowlist covered auth, drivemount, edit, exec, install, log, logout, ls, new, repl, rm, run, sessions, ssh, status, stop, usage, version and whoami. The command parser used shlex.split(), required the colab executable prefix and rejected NUL bytes.

- Command timeout: 600 seconds.
- Captured output limit: 65,536 bytes.
- Timed-out processes were terminated.
- Login verification had a separate bounded completion period.

## Coupling and removal

The runner depended on the Colab CLI executable, its private service identity and keyring setup from the Dockerfile. It was invoked from the WebSocket handler only. It was unrelated to the NVIDIA client library and was removed with the shell and backend runtime.