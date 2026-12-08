# GitHub CLI runner

Source: backend/github_runner.py
Integration: called only from the WebSocket command dispatcher in shell_extension.py.

## Purpose and execution identity

The runner allowed selected GitHub CLI operations while keeping them outside the network-denied Bash sandbox. The Docker image installed the official gh CLI. The runner used a dedicated low-privilege identity (UID/GID 10003 in the Docker build) with a private home directory under /var/lib/tzone-github.

Its child environment was constructed explicitly. The process dropped privileges when the parent ran as root, used a controlled working directory and environment, and captured combined stdout/stderr in a temporary file.

## Allowed commands

The allowlist covered these gh top-level command groups:

- alias, api, auth, browse, codespace, config, extension
- gist, gpg-key, issue, org, pr, project, release
- repo, run, search, secret, ssh-key, status, workflow

The command parser used shlex.split(), required the command to start with gh, rejected NUL bytes and rejected unsupported top-level subcommands. --help and --version were allowed as special cases.

## Login and token handling

gh auth login entered the browser/device flow using GitHub.com, HTTPS Git protocol and no SSH key creation. The runner retained the pending process and its output while authorization was completed in the browser.

For safety, gh auth token and --show-token were explicitly blocked so the stored access token could not be printed through the terminal.

## Limits and errors

- Per-command timeout: 120 seconds.
- Output cap: 65,536 bytes, with a truncation marker when exceeded.
- A timed-out process group was first terminated, then force-killed if necessary.
- A command attempted while browser login was still pending returned an instruction to complete approval before retrying.

## Coupling and removal

The runner depended on the GitHub CLI binary in the Docker image and on WebSocket command dispatch from shell_extension.py. It did not form part of the NVIDIA model integration. It was removed with the shell subsystem.