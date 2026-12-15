# Agentic HR

A multi-tenant HR agent on AWS that answers policy questions with citations and handles PTO requests end to end, with manager approval and a full audit trail.

Permissions, rules and approvals are enforced in code and IAM, not in the prompt.

![Architecture](docs/images/architecture.png)

## Status

Work in progress. See the build plan in [docs/architecture.md](docs/architecture.md).

## Development setup

Requirements: [uv](https://docs.astral.sh/uv/) and Terraform 1.9 or later. uv installs Python 3.12 if it is missing.

```sh
uv sync            # create .venv and install dev dependencies
make test          # run the test suite
make lint          # ruff check, ruff format --check, mypy
make format        # apply ruff fixes and formatting
make tf-fmt        # format Terraform files
make tf-validate   # validate infra/envs/dev and infra/envs/prod (no backend, no AWS calls)
```

## Design

- [Architecture and design decisions](docs/architecture.md)
