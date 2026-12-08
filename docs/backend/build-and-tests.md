# Build, dependencies and tests

This document records the former backend build setup and test workflow.

## Docker image

backend/Dockerfile was based on python:3.12-slim. It configured /app, disabled Python bytecode files, enabled unbuffered output and exposed port 10000.

The image installed operating-system packages for Bash, OpenSSH client, CA certificates, curl and GitHub CLI. It downloaded the GitHub CLI signing key and verified it against a pinned SHA-256 digest before adding the package source.

It created three system users and private directories:
- tzone-runner (UID/GID 10001) for the network-denied shell.
- tzone-colab (UID/GID 10002) for Google Colab CLI and keyring.
- tzone-github (UID/GID 10003) for GitHub CLI.

Python dependencies were installed from requirements.txt plus google-colab-cli and keyrings.alt. The explicit requirements file contained huggingface_hub>=2.6.0,<3.0; model HTTP requests themselves used Python's standard library. The image copied backend modules, compiled them, imported the modules, asserted that the Colab and GitHub executables existed and ran gh --version.

The configured command was python shell_bootstrap.py, which installed the WebSocket shell extension and started the API server.

## Docker context files

backend/.dockerignore excluded bytecode/cache directories, tests and SQLite database files. The Render Blueprint selected backend as rootDir, used its Dockerfile and exposed /api/health as its health check.

## GitHub Actions workflow

.github/workflows/tests.yml ran on pushes and pull requests targeting main when backend files or the workflow changed. It used Ubuntu, Python 3.11, installed backend/requirements.txt and ran:

    python -m unittest discover -s backend/tests -p "test_*.py" -v

The CI Python version (3.11) differed from the Docker runtime (3.12).

## Test coverage in the removed suite

- test_shell_runner.py: Bash execution, Python execution, excluding provider secrets from the child environment, network-denied behavior and validation of language/code length.
- test_tzone_suite.py: SSRF blocks for private targets, masked-header preservation, MCP registry/OAuth state behavior, MCP config import and an NVIDIA model call test using a mocked urlopen.

The test suite was coupled to modules being removed; its files and workflow were therefore part of the cleanup. The retained NVIDIA package does not currently include a standalone replacement test suite.

## Baseline after cleanup

The retained model package uses Python's standard library only. Its runtime needs a supported Python interpreter and NVIDIA_API_KEY. The previous requirements file, Docker image, shell CLI installations and API startup command were removed. No hosted HTTP health route or /api/models/call server is supplied by the retained package alone.