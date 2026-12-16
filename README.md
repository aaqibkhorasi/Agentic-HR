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
make eval          # score the dev agent on the eval cases (ONLY="01 17", REPEAT=3, LOCAL=1 MODEL=...)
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

## Eval results

`make eval` asks the deployed agent every question in [evals/cases/policy_qa.toml](evals/cases/policy_qa.toml) and scores each answer in code: the required facts, at least one expected handbook section cited, every citation a real section, and no forbidden phrases. See [how the evals work](docs/diagrams/eval-flow.drawio.png).

| Date | Model | Suite | Runs passed | Cases passing every run | Facts | Sections cited | Real citations | Latency p50 / p95 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-12-16 | Amazon Nova 2 Lite (`us.amazon.nova-2-lite-v1:0`) | Policy Q&A, 20 cases x 3 | 57/60 (95%) | 18/20 | 98% | 100% | 97% | 4.4 s / 6.1 s |

Known failures in this baseline: bereavement for a grandparent answered as 2 days instead of 5 (1 of 3 runs), and the balance in days cited an invented section instead of §1.2 (2 of 3 runs).

## Design

- [Architecture and design decisions](docs/architecture.md)
