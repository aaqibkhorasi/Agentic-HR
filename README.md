# Agentic HR

A multi-tenant HR agent on AWS that answers policy questions with citations and handles PTO requests end to end, with manager approval and a full audit trail.

Permissions, rules and approvals are enforced in code and IAM, not in the prompt.

![Architecture](docs/diagrams/architecture.png)

## Status

Work in progress. See the build plan in [docs/architecture.md](docs/architecture.md).

## Development setup

Requirements: [uv](https://docs.astral.sh/uv/) and Terraform 1.11 or later. uv installs Python 3.12 if it is missing.

```sh
uv sync            # create .venv and install dev dependencies
make test          # run the unit tests
make test-integration  # run against the deployed dev stack (creates and deletes test users)
make seed TENANT=acme  # load synthetic Acme data into dev (needs AGENTIC_HR_DEMO_PASSWORD)
make ingest TENANT=acme  # embed the Acme handbook into the dev policy index
make build         # build dist/agent.zip and dist/tools.zip (before terraform plan)
make chat EMAIL=sofia.marquez@acme.example Q="How much vacation can I carry over?"
make diagrams      # rebuild docs/diagrams from their Mermaid sources (draw.io desktop)
make lint          # ruff check, ruff format --check, mypy
make format        # apply ruff fixes and formatting
make tf-fmt        # format Terraform files
make tf-validate   # validate infra/bootstrap and infra/envs/* (no backend, no AWS calls)
make tf-test       # Terraform module tests on a mock provider
```

Terraform state lives in S3. Set it up once per AWS account, then once per environment:

```sh
terraform -chdir=infra/bootstrap init
terraform -chdir=infra/bootstrap apply   # create the state bucket (once)
make tf-backend ENV=dev                  # write infra/envs/dev/backend.hcl
make tf-init ENV=dev                     # connect dev to the bucket
```

## Design

- [Architecture and design decisions](docs/architecture.md)
