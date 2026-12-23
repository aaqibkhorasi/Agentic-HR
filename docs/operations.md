# Operations

How to run, operate and recover the dev stack. Back to the [README](../README.md).

## Web app

The chat page and the manager inbox are hosted on CloudFront. Open the site, then sign in on the hosted page as a seeded demo user (for example `sofia.marquez@acme.example`, a manager, to see the inbox). The demo password is the one in `.env.demo` (see `make seed`).

```sh
terraform -chdir=infra/envs/dev output -raw site_url
```

To run the page locally, copy `web/config.example.json` to `web/config.json` and fill in the dev values (`terraform -chdir=infra/envs/dev output`, with `redirect_uri` and `logout_uri` set to `http://localhost:8000/index.html`), then serve it with `python3 -m http.server 8000 --directory web` and open `http://localhost:8000`. The dev stack allows that origin for sign-in and CORS. `web/config.json` is gitignored.

How sign-in and the inbox work: [web sign-in and inbox flow](diagrams/web-sign-in-and-inbox.drawio.png).

When the HR agent prepares a booking, a cancel, a decision or an HR ticket, the chat shows the exact action with a Confirm button; nothing is written until you press it.

Terraform state lives in S3. Set it up once per AWS account, then once per environment:

```sh
terraform -chdir=infra/bootstrap init
terraform -chdir=infra/bootstrap apply   # create the state bucket (once)
make tf-backend ENV=dev                  # write infra/envs/dev/backend.hcl
make tf-init ENV=dev                     # connect dev to the bucket
```

## HR admin console

Open `admin.html` on the site (HR users see an "HR admin" link in the header of the inbox page) and sign in as an HR user. In the demo tenant that is `priya.raman@acme.example` (same demo password as above); other roles see "This page is for HR." and the API refuses them anyway.

- **Employees.** A searchable table (name, id or department) of each person's available, pending and used hours per leave type. Open a row to adjust it: the form changes one balance by a signed number of hours (up to 400, two decimals) and needs a reason of 10 to 300 characters. The change and the reason are written to the audit log. A balance cannot go below zero, and an HR user cannot adjust their own balance (another HR user must).
- **Tickets.** Open HR tickets from the agent's refusals and "not in the handbook" answers, newest first.
- **Traces.** Pick a day (UTC), pick a session, and see the tools the HR agent called, their inputs and results, and the policy sections it cited. A trace shows tool calls only. The conversation text is not stored.
- **Policy.** Paste a handbook in Markdown (up to 200 KB) and upload it. A re-index starts and the page shows RUNNING, SUCCEEDED or FAILED for that run and the indexed documents. While a run is in progress, another upload is refused (409) until it finishes.

How it works: [HR admin console flow](diagrams/admin-console.drawio.png) and "How P5 works" in [docs/architecture.md](architecture.md).

## Onboard a tenant

A tenant bundle lives in `seed/tenants/<tenant>/` (`tenant.json`, `employees.json`, `handbook.md`). The onboarding workflow validates it, writes the records, creates the Cognito users and group, indexes the handbook, sets the budget and activates the tenant. It is safe to run again: employee and tenant records are updated from the bundle, but balances are created once and never overwritten, so live leave hours survive a rerun.

```sh
make onboard TENANT=globex          # upload the bundle, run the workflow, print counts per step
make demo-passwords TENANT=globex   # dev only: set the .env.demo password for the tenant's users
```

`make onboard` prints `status: SUCCEEDED` and one line of counts per step (for example `write_records: written=49, unchanged=0` for Globex and `create_users: created=12, existing=0`). A rerun shows `written=0` (49 unchanged), `created=0`, the handbook `unchanged` and `status=ACTIVE`. It never prints names, emails or passwords. The exit code is 0 only on success. How it works: [tenant onboarding flow](diagrams/tenant-onboarding.drawio.png).

## Nightly nudges

A scheduled job checks each listed tenant every night at 02:00 UTC and sends a short nudge for three things: a manager's team has too many people off on a day in the next 14 days, an employee will lose vacation hours at the end of the year (31 December), and an approver has requests waiting more than 24 hours. The checks and the wording are code, and the job makes no model calls. Nudges use counts only, never other people's names, and go to the notices SNS topic (no subscriptions yet). Each person gets at most one nudge per topic per week. Tenants come from the `nudge_tenants` Terraform variable. How it works: [nightly nudges flow](diagrams/nightly-nudges.drawio.png) and the [architecture](architecture.md#a2-nightly-nudges).

```sh
aws stepfunctions start-execution \
  --state-machine-arn "$(terraform -chdir=infra/envs/dev output -raw nudge_state_machine_arn)" \
  --input '{"tenants": ["acme"]}'          # run it now; the Makefile passes the ARN to the integration test as AGENTIC_HR_NUDGE_MACHINE_ARN
make test-integration                      # includes tests/integration/test_nightly_nudges.py
```

A run on demand sends real nudges to the tenant's seeded people (the topic has no subscribers, so nobody receives them).

## Data lifecycle

Two operator-run commands remove data. Neither is reachable by the HR agent, the API or a schedule. Each starts a Step Functions execution, waits, and exits 0 only when the report is verified; a refusal or an unclean report fails the execution and fires an alarm.

```sh
make offboard-employee TENANT=demo EMPLOYEE=e0007     # delete one employee's data
make offboard-tenant TENANT=demo CONFIRM=demo         # delete a whole tenant; repeat the id to confirm
```

Employee deletion is refused (no change) for a manager, the tenant's top approver or an approver with pending requests. Otherwise it removes the person's Cognito user, requests, balances, tickets, confirmations and nudge records, and their entry in the tenant's onboarding bundle (`employees.json` is rewritten without them and its older versions are deleted, so a rerun of onboarding cannot bring them back), and replaces their id in other people's records with a random alias. An id that matches nothing fails the execution with `OffboardingNotFound` instead of reporting success. The report lists counts deleted and rewritten, the alias, and one check per store. Tenant offboarding is refused for a protected tenant (`PROTECTED_TENANTS`) or when the two ids differ. It removes the Cognito users and group, policy vectors, onboarding files and every table item, then re-reads each store. Its report holds counts only and is written to the onboarding bucket under `offboarding-reports/<tenant_id>/<timestamp>.json`. Before offboarding a tenant, remove it from `nudge_tenants` in `infra/envs/dev/main.tf`, or the nightly nudge job keeps visiting it. Audit records expire 730 days after they are written. Limits and the full design: [architecture](architecture.md#production-readiness) and the [data lifecycle flow](diagrams/data-lifecycle.drawio.png). The integration test is `tests/integration/test_data_lifecycle.py`; it runs against dev with a throwaway tenant.

## Events

Request changes are published on a custom EventBridge bus, so other systems can react. The bus name is a Terraform output:

```sh
terraform -chdir=infra/envs/dev output -raw pto_event_bus_name
```

Three events, source `agentic-hr.pto`: `PTORequested` (new pending request), `PTOApproved` and `PTOCancelled`. Rejected and expired requests have no event. The detail has ids, dates and hours only, never names, emails or reasons:

```json
{
  "event_id": "<request_id>#PTOApproved",
  "tenant_id": "acme",
  "request_id": "<request_id>",
  "employee_id": "<employee_id>",
  "leave_type": "VACATION",
  "start_date": "2026-12-28",
  "end_date": "2026-12-30",
  "hours": 2400,
  "status": "APPROVED",
  "occurred_at": "<iso time>"
}
```

`hours` is an integer, hours x 100 (2400 is 24 hours). Delivery is at least once and not ordered, so a consumer must dedupe on `event_id` and use `status` and `occurred_at` to order changes. Webhooks receive the detail only. Approved requests also get an out-of-office entry (`CAL#<request_id>`) in the employee's partition. Failed deliveries end in the dead-letter queue (see below).

To post a tenant's events to a webhook:

1. Create a Secrets Manager secret that holds the API key. The key is sent in the `x-api-key` header.
2. Set `event_webhooks` in a gitignored tfvars file for the environment (for example `infra/envs/dev/webhooks.auto.tfvars`): `event_webhooks = { acme = { url = "https://example.com/hooks/pto", api_key_secret_arn = "<secret arn>" } }`. The URL must be HTTPS and only the secret ARN goes in the file. The dev environment passes the variable to the workflows module; it defaults to no webhooks.
3. Run `terraform plan`, then apply.

Terraform reads the key from the secret to build the EventBridge connection, so the key is also in the Terraform state. Keep the state bucket encrypted and private. Details: [architecture](architecture.md#production-readiness) and the [events diagram](diagrams/pto-events.drawio.png).

## Dead-letter queue

Async hops send a message to the queue `<prefix>-async-dlq` when they give up after 3 retries: the pipe that starts the approval workflow from the table stream, the nightly nudge schedule, the event publisher's stream mapping and the event bus rules (calendar and webhooks). The alarm `<prefix>-async-dlq-not-empty` goes to the alarms topic when the queue holds a message. Nothing replays it by itself.

```sh
Q=$(aws sqs get-queue-url --queue-name "$(terraform -chdir=infra/envs/dev output -raw async_dlq_name)" --query QueueUrl --output text)
aws sqs get-queue-attributes --queue-url "$Q" --attribute-names ApproximateNumberOfMessages
aws sqs receive-message --queue-url "$Q" --max-number-of-messages 10 --message-attribute-names All --attribute-names All
```

- **A stream record (from the pipe).** A new PENDING request did not start its approval workflow. For a stream source the message holds batch metadata (the shard and the sequence-number range, and the failure reason), not the record itself, and the stream keeps records for only 24 hours, so do not rely on reading the record back. Replay from the request item in the table: find the PENDING requests from around the message time that have no approval execution (list the machine's executions and compare their input `request_id` values), and check each is still PENDING. Then start the approval machine by hand with the input shape the pipe sends:

```sh
aws stepfunctions start-execution \
  --state-machine-arn "$(terraform -chdir=infra/envs/dev output -raw approval_state_machine_arn)" \
  --input '{"pk": "<PK>", "sk": "<SK>", "request_id": "<request_id>", "approver_id": "<approver_id>"}'
```

- **The event publisher (stream mapping).** The message holds batch metadata only (shard, sequence-number range, reason), and the stream keeps records for 24 hours. To republish, find REQ# items whose status changed around the message time (`APPROVED`, `CANCELLED`, or new `PENDING`) and that have no claim item (`PK TENANT#<t>#EVENT`, `SK <request_id>#<detail-type>`). Build the event from the request item (detail fields as in the Events section, `event_id` `<request_id>#<detail-type>`) and put it by hand with `aws events put-events --entries '[{"Source": "agentic-hr.pto", "DetailType": "<detail-type>", "Detail": "<detail json>", "EventBusName": "<bus name>"}]'`. Consumers dedupe on `event_id`, so a repeat is safe. Do not purge the queue before this is done.
- **The calendar rule.** The message body is the event. Re-put it on the bus with `aws events put-events` (source `agentic-hr.pto`, the same detail type and detail). The calendar consumer is idempotent, but a webhook rule that matches the event for that tenant will receive it again.
- **A webhook rule.** The message body is the event for one tenant. Re-put it on the bus the same way; the rules are filtered on `detail.tenant_id`, so only that tenant's webhook (and the calendar rule, which is idempotent) sees it. Check first that the endpoint is back.
- **A scheduled start (from the nudge schedule).** The nightly run did not start. For a schedule the body is the schedule input (`{"tenants": [...]}`). Start the nudge machine by hand, as in [Nightly nudges](#nightly-nudges), with the tenants from the message.

Then delete the message with `aws sqs delete-message --queue-url "$Q" --receipt-handle "<handle>"`, or purge the queue once every message is handled. The alarm clears when the queue is empty. Messages are kept for 14 days. Details: [architecture](architecture.md#production-readiness) and the [failure handling flow](diagrams/failure-handling.drawio.png).

## Releases

The agent version is a short hash of the prompt, the tool roles and schemas, the briefing step, the model id, the guardrail, the locked dependencies and the eval cases (`python -m scripts.agent_version`). It is stamped on every audit record and in the `agent_turn` log. `make eval` records a score only for the model and build that is deployed and not pinned. `make agent-versions` lists stored agent zips and shows the current pin; `make rollback-agent VERSION=<id>` pins the dev runtime to one (kept in the gitignored `infra/envs/dev/rollback.auto.tfvars` until `VERSION=latest`), and does not change the tool Lambdas. Pull requests run checks and the eval gate in CI; the design is in [How P2 works](architecture.md).

```
make eval SUITE=policy_qa REPEAT=1   # run a suite on the deployed agent; writes evals/scores/<suite>.json
python -m evals.gate                 # offline: committed scores match this agent version and meet evals/baseline.json
make agent-versions                  # stored agent zips: S3 version id, upload time, agent version
make rollback-agent VERSION=<id>     # run the runtime from an older zip (VERSION=latest clears the pin)
```

Change the prompt, tool roles, model or guardrail, then run the suites and commit the new score files, or the gate fails. Rollback applies the whole dev stack and leaves the tool Lambdas as they are.

## Dashboard and alarms

The HR agent dashboard shows turn latency p50 and p95, tool error rate, approvals started minus finished (approximate, over the selected range; use at least 2 days), escalation calls, turns and budget refusals, and tokens and estimated cost per tenant per day.

```sh
terraform -chdir=infra/envs/dev output dashboard_name   # agentic-hr-dev-hr-agent
terraform -chdir=infra/envs/dev output dashboard_url    # open in the browser (signed in to the AWS console)
```

Alarms (tool error rate, inbox or confirm API 500s (`<prefix>-api-errors`), failed Step Functions executions, Lambda errors per function, a tenant over its budget) publish to the SNS topic `<prefix>-alarms` (`terraform -chdir=infra/envs/dev output alarm_topic_arn`). To get them by email, set the `alarm_email` variable for the environment (in a gitignored `*.tfvars` file, for example `alarm_email = "you@example.com"`), apply, and confirm the subscription mail.
