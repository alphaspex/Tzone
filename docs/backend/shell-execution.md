# Embedded shell and WebSocket terminal

The shell subsystem consisted of shell_runner.py, shell_launcher.py and shell_extension.py. It delegated selected commands to the Colab and GitHub runners.

## WebSocket entry point

server.py alone did not install the shell route. Production startup used shell_bootstrap.py, which called shell_extension.install(server) before starting the HTTP server.

The extension wrapped the server's service factory and registered:
- ShellRunner(max_concurrent=2) for ordinary Bash commands.
- ColabRunner() for Colab CLI commands.
- GitHubRunner() for gh commands.

It patched Handler.do_GET to intercept /shell. Before WebSocket upgrade it validated the tzone_session cookie and, when present, the Origin header. It implemented WebSocket text frames, ping/pong and close handling; fragmented frames were rejected, client frames had to be masked and each incoming message was capped at 8,192 bytes.

## Ordinary Bash runner

ShellRunner.execute() supports Bash or Python one-shot snippets, although the WebSocket handler sends ordinary terminal commands as Bash.

Limits:
- Code length: 32,000 characters.
- Timeout: 1–10 seconds (the WebSocket call uses 10 seconds).
- Output: 65,536 bytes each for stdout and stderr.
- Concurrent ordinary jobs: configured to 2 by the extension.
- Each job gets a fresh temporary working directory removed in a finally block.

The child environment is deliberately small: temporary HOME/TMPDIR/PWD, fixed PATH, locale/timezone and Python I/O flags. It does not inherit application secrets, provider keys or MCP/GitHub tokens.

Jobs run under a dedicated unprivileged UID/GID (defaults to 10001). If the parent is root, the workspace is chowned to that identity; the runner rejects an incompatible non-root setup.

## Trusted launcher and OS restrictions

shell_launcher.py is the trusted bootstrap executed before user code. It drops supplementary groups and privileges, sets a restrictive umask, disables core dumps and applies resource limits for CPU, file size, open files, process count, stack and address space. It installs a seccomp filter on Linux x86_64/aarch64 to deny network and selected privileged syscalls, then replaces itself with Bash or isolated Python.

The code is an ephemeral, restricted process inside the backend container, not a VM or separate machine boundary. It was designed for short offline snippets from trusted authenticated operators, not untrusted multi-tenant execution, package installation or a persistent terminal.

## Command routing

The WebSocket handler dispatches by command prefix:
- colab login, colab token export and colab ... to ColabRunner.
- gh ... to GitHubRunner.
- Everything else to the network-denied ShellRunner as Bash.

The shell extension also handled the pending Google verification code following Colab login and terminated a pending login process when the WebSocket closed.

## Documentation discrepancy

The former root README advertised an authenticated POST /api/shell/execute endpoint. The inspected server.py POST handler did not include that route; its integrated terminal was provided by the /shell WebSocket extension. ShellRunner itself was an internal Python API, not an HTTP endpoint.

## Removal impact

The entire WebSocket/shell subsystem was removed. The retained NVIDIA package does not depend on shell access or any command-execution module.