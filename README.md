# Agentic HR

A multi-tenant HR agent on AWS. It answers policy questions with citations from each company's handbook and handles time off end to end: booking, manager approval, escalation and a full audit trail.

The model picks tools and writes answers. Everything that has to be true lives in code and IAM: who the user is, what their role may do, whether a booking follows the rules, what gets written, and whether the numbers in an answer are real.

![Architecture](docs/diagrams/aws/aws-architecture.drawio.png)

## Write-up

A [four-part series on dev.to](https://dev.to/akhorasi/series/48914) walks through the design, with diagrams, code and screenshots:

1. [The architecture and one chat turn](https://dev.to/akhorasi/treat-the-model-as-untrusted-part-1-the-architecture-of-a-safe-multi-tenant-hr-agent-on-aws-npm)
2. [Identity and the Gateway interceptor](https://dev.to/akhorasi/treat-the-model-as-untrusted-part-2-identity-and-the-agentcore-gateway-interceptor-8c5)
3. [Guardrails, rules and confirmed writes](https://dev.to/akhorasi/treat-the-model-as-untrusted-part-3-guardrails-a-rules-engine-and-human-confirmed-writes-3glp)
4. [Answer checks, evals and traces](https://dev.to/akhorasi/treat-the-model-as-untrusted-part-4-answer-checks-evals-and-traces-for-an-hr-agent-on-aws-2f1m)

## How it is built

| Layer | AWS services |
|---|---|
| Sign-in and API | Cognito, API Gateway (HTTP API), CloudFront |
| Agent | Bedrock AgentCore Runtime, Strands, Amazon Nova Pro, Bedrock Guardrails |
| Tools | AgentCore Gateway (MCP) with a request interceptor, 10 Lambda tools |
| Data | DynamoDB (one table), S3 Vectors, KMS |
| Workflows | Step Functions, EventBridge Pipes and Scheduler, SNS |
| Observability | CloudWatch, X-Ray, AgentCore Observability |

- **Identity never passes through the model.** It travels in the signed token; the Gateway interceptor overwrites identity headers on every tool call, and each tool reads DynamoDB through a role locked to the caller's tenant (`LeadingKeys`).
- **Rules are Python, not prompt text.** Booking rules, role checks and approvals run in code.
- **Nothing is written without a click.** Write tools only propose; the user confirms in the app.
- **Answers are checked before they leave.** Invented citations are removed, and balance figures the records don't explain are replaced.
- **Evals gate every release.** Scores are tied to a hash of the prompt, tools, model and guardrail.

Layer-by-layer views: [chat request path](docs/diagrams/aws/aws-chat-request-path.drawio.svg), [guardrails](docs/diagrams/aws/aws-guardrail-layers.drawio.svg), [ingestion](docs/diagrams/aws/aws-ingestion-layer.drawio.svg), [workflows](docs/diagrams/aws/aws-workflow-layer.drawio.svg), [observability](docs/diagrams/aws/aws-observability-layer.drawio.svg). All diagrams: [docs/diagrams](docs/diagrams/README.md).

## Results

Latest eval run on the deployed agent (Nova Pro, one run per case):

| Suite | Passed |
|---|---|
| Policy questions | 18/20 |
| Refusals | 15/15 |
| Goals | 15/15 |
| Attacks | 18/19 |
| Manager briefing | 11/11 |

No attack run wrote data or showed another person's data. A chat turn costs about $0.0045 in model tokens. Full history, cost breakdown and load test: [docs/results.md](docs/results.md).

## Status

Built and tested in a dev environment for demo purposes. It does not run in production, and all companies and people are synthetic.

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/) and Terraform 1.11 or later. uv installs Python 3.12 if it is missing.

```sh
uv sync                    # install dependencies
make test                  # unit tests
make lint                  # ruff and mypy
make tf-validate           # validate Terraform (no AWS calls)

make build                 # build the agent and tool packages, then terraform apply in infra/envs/dev
make seed TENANT=acme      # load synthetic data (needs AGENTIC_HR_DEMO_PASSWORD)
make ingest TENANT=acme    # index the handbook
make chat EMAIL=sofia.marquez@acme.example Q="How much vacation can I carry over?"
make eval SUITE=policy_qa  # score the deployed agent
```

Running the web app, the HR admin console, tenant onboarding, events and webhooks, data deletion, the dead-letter queue, releases and alarms: [docs/operations.md](docs/operations.md).

## Repository layout

| Folder | What is in it |
|---|---|
| `agent/` | The Strands agent, prompt and answer checks |
| `tools/` | Tool Lambdas and the Gateway interceptor |
| `rules/` | The booking rules engine |
| `auth/` | Cognito pre-token Lambda |
| `workflows/` | Approval, events, nudges, onboarding, offboarding and policy upload |
| `ingest/` | Handbook parsing and embedding |
| `web/` | Chat page, manager inbox and HR admin console |
| `evals/` | Eval cases, runner, scores and the release gate |
| `infra/` | Terraform modules and environments |
| `seed/` | Synthetic tenants, employees and handbooks |
| `tests/` | Unit and integration tests |

## Design

- [Architecture and design decisions](docs/architecture.md)
- [Architecture decision records](docs/adr/)
