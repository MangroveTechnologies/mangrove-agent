# Contributing

Thanks for your interest in contributing to mangrove-agent. This page covers how to propose
a change. For how the code is organized and how to add a route, tool, migration or config
key, see the [extension guide](docs/contributing.md).

## Getting started

1. Fork the repository and clone your fork.
2. Create a feature branch from the upstream `dev` branch (fetch it first), for example
   `git switch -c feat/your-feature --no-track upstream/dev`. Maintainers use `origin/dev`.
3. Make your change, with tests.
4. Run the checks below.
5. Commit, push, and open a pull request against `dev`.

Keep each pull request to one concern. Do not commit or push directly to `dev` or `main`. Pull requests are
reviewed by the engineering team listed in `.github/CODEOWNERS`.

## Release workflow

`main` remains the stable public default. `dev` integrates reviewed changes before release.
Only a release PR from this repository's `dev` branch can pass the source check for `main`; a fork named `dev`
does not qualify. Both branches run the same application and custody-security CI checks.
There is no `stage` branch or automatic deployment in this workflow.

Test the release candidate before promoting it. Use a merge commit for `dev` -> `main`
so subsequent releases retain their shared history; do not squash or rebase promotions.
If `dev` must catch up with `main`, use a reviewed `main` -> `dev` synchronization PR.
After a release merge passes main CI, Publish Release creates the exact commit's
`v<version>` tag and GitHub release. Set a new stable version and release notes on
dev before each release; see the version files and publication gates in the
[release administration guide](docs/development-release.md#tagged-releases).
Urgent fixes still go through `dev`; there is no label-based bypass. If unrelated unfinished
changes are already there, revert them through reviewed PRs before promoting a smaller release.

The Git branch does not select the application environment. Setup retains main's defaults
and runs with `ENVIRONMENT=local`. Development use can reach real services and spend real
funds when authorized. Use a separate checkout and its own local configuration/database;
do not copy an active installation's state or switch its branch while it is running.
Select the intended wallet explicitly and preserve the existing custody and budget rules.
For side-by-side bare installs, use a distinct `BARE_PORT` and `--no-mcp`, then configure a
separately named client connection. Docker and plugin side-by-side isolation are not added
by this branch workflow.

See [development and release administration](docs/development-release.md) for initial
activation, branch protection, acceptance and recovery. Repository files alone do not
activate GitHub branch protection.

## Development setup

The agent needs Python 3.11 or later. From the repository root:

```bash
./scripts/setup.sh
```

This creates `server/src/config/local-config.json` from the example, generates a local API
key, installs dependencies into `.venv`, starts the agent on port 9080 and registers it with
Claude Code. Run `./scripts/setup.sh --help` for the options, including `--docker` to use
Docker Compose instead of a virtual environment and `--no-mcp` to skip MCP registration.

To run the checks without setting up an agent, install the locked dependencies, which include
`pytest` and `ruff`:

```bash
pip install -r server/requirements.lock
```

## Checks

Run these from the repository root. CI runs the same commands on every pull request.

```bash
ruff check server/src/
python -B scripts/mcp_contract.py
cd server && ENVIRONMENT=test pytest tests/ -v
```

The second command is the offline MCP contract check. If your change adds or alters a tool,
see [MCP contracts](docs/mcp-contracts.md) for how to update the reviewed snapshots.

## Code style

- Python 3.11 or later, linted with [ruff](https://docs.astral.sh/ruff/); the configuration is
  in `server/pyproject.toml`.
- Configuration values come from the per-environment JSON files in `server/src/config/`.
  Do not hardcode them, and do not add environment-variable overrides for them. See the
  [configuration guide](docs/configuration.md).
- Free and authenticated routes live under `/api/v1/`; x402 payment-gated routes live under
  `/api/x402/`.
- REST routes and MCP tools call the same service layer. Do not duplicate business logic.

## Security

Never put a private key, seed phrase, API key or token in a commit, an issue, a test fixture or
a pull request. When describing a vulnerability, leave out real keys and wallet addresses that
hold funds.

## Reporting issues

Open an issue at [github.com/MangroveTechnologies/mangrove-agent/issues](https://github.com/MangroveTechnologies/mangrove-agent/issues).

## License

By contributing, you agree that your contributions will be licensed under the MIT License.
