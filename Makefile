.PHONY: offboard-employee offboard-tenant test test-integration eval-briefing seed ingest onboard demo-passwords load-setup load-test load-clean build chat warm eval diagrams lint format tf-fmt tf-validate tf-test tf-backend tf-init agent-versions rollback-agent

TF_ENVS := infra/envs/dev infra/envs/prod
TF_ROOTS := infra/bootstrap $(TF_ENVS)
TF_TESTED_MODULES := $(patsubst %/tests,%,$(wildcard infra/bootstrap/tests infra/modules/*/tests))

test:
	uv run pytest -q

# Loads the demo password from .env.demo (gitignored) when it exists.
LOAD_DEMO_ENV := set -a; if [ -f .env.demo ]; then . ./.env.demo; fi; set +a

# Runs against the deployed dev stack. Creates and deletes synthetic users, items and vectors.
# Agent tests skip until the agent module is applied.
test-integration:
	@$(LOAD_DEMO_ENV); \
	pool=$$(terraform -chdir=infra/envs/dev output -raw user_pool_id) && \
	client=$$(terraform -chdir=infra/envs/dev output -raw user_pool_client_id) && \
	table=$$(terraform -chdir=infra/envs/dev output -raw table_name) && \
	vbucket=$$(terraform -chdir=infra/envs/dev output -raw vector_bucket_name) && \
	vindex=$$(terraform -chdir=infra/envs/dev output -raw policy_index_name) && \
	runtime=$$(terraform -chdir=infra/envs/dev output -raw runtime_arn 2>/dev/null || true) && \
	gateway=$$(terraform -chdir=infra/envs/dev output -raw gateway_url 2>/dev/null || true) && \
	api=$$(terraform -chdir=infra/envs/dev output -raw api_url 2>/dev/null || true) && \
	apilogs=$$(terraform -chdir=infra/envs/dev output -raw api_access_log_group 2>/dev/null || true) && \
	machine=$$(terraform -chdir=infra/envs/dev output -raw approval_state_machine_arn 2>/dev/null || true) && \
	site=$$(terraform -chdir=infra/envs/dev output -raw site_url 2>/dev/null || true) && \
	nudgefn=$$(terraform -chdir=infra/envs/dev output -raw nudge_function_name 2>/dev/null || true) && \
	nudgemachine=$$(terraform -chdir=infra/envs/dev output -raw nudge_state_machine_arn 2>/dev/null || true) && \
	onboardmachine=$$(terraform -chdir=infra/envs/dev output -raw onboarding_state_machine_arn 2>/dev/null || true) && \
	onboardbucket=$$(terraform -chdir=infra/envs/dev output -raw onboarding_bucket_name 2>/dev/null || true) && \
	offboardemployee=$$(terraform -chdir=infra/envs/dev output -raw offboard_employee_state_machine_arn 2>/dev/null || true) && \
	offboardtenant=$$(terraform -chdir=infra/envs/dev output -raw offboard_tenant_state_machine_arn 2>/dev/null || true) && \
	tablearn=$$(terraform -chdir=infra/envs/dev output -raw table_arn 2>/dev/null || true) && \
	prefix=$$(terraform -chdir=infra/envs/dev output -raw name_prefix) && \
	dashboard=$$(terraform -chdir=infra/envs/dev output -raw dashboard_name 2>/dev/null || true) && \
	alarmtopic=$$(terraform -chdir=infra/envs/dev output -raw alarm_topic_arn 2>/dev/null || true) && \
	agentlogs=$$(terraform -chdir=infra/envs/dev output -raw agent_log_group 2>/dev/null || true) && \
	guardrail=$$(terraform -chdir=infra/envs/dev output -raw guardrail_id 2>/dev/null || true) && \
	guardrailversion=$$(terraform -chdir=infra/envs/dev output -raw guardrail_version 2>/dev/null || true) && \
	AGENTIC_HR_GUARDRAIL_ID=$$guardrail AGENTIC_HR_GUARDRAIL_VERSION=$$guardrailversion \
	AGENTIC_HR_USER_POOL_ID=$$pool AGENTIC_HR_CLIENT_ID=$$client AGENTIC_HR_TABLE_NAME=$$table \
	AGENTIC_HR_VECTOR_BUCKET=$$vbucket AGENTIC_HR_POLICY_INDEX=$$vindex \
	AGENTIC_HR_RUNTIME_ARN=$$runtime AGENTIC_HR_GATEWAY_URL=$$gateway \
	AGENTIC_HR_API_URL=$$api AGENTIC_HR_API_LOG_GROUP=$$apilogs \
	AGENTIC_HR_STATE_MACHINE_ARN=$$machine AGENTIC_HR_SITE_URL=$$site \
	AGENTIC_HR_ONBOARDING_MACHINE_ARN=$$onboardmachine AGENTIC_HR_ONBOARDING_BUCKET=$$onboardbucket \
	AGENTIC_HR_OFFBOARD_EMPLOYEE_MACHINE_ARN=$$offboardemployee AGENTIC_HR_OFFBOARD_TENANT_MACHINE_ARN=$$offboardtenant \
	AGENTIC_HR_TABLE_ARN=$$tablearn AGENTIC_HR_NAME_PREFIX=$$prefix \
	AGENTIC_HR_NUDGE_FUNCTION=$$nudgefn AGENTIC_HR_NUDGE_MACHINE_ARN=$$nudgemachine \
	AGENTIC_HR_DASHBOARD_NAME=$$dashboard AGENTIC_HR_ALARM_TOPIC_ARN=$$alarmtopic \
	AGENTIC_HR_AGENT_LOG_GROUP=$$agentlogs \
	uv run pytest -q -m integration

# Scores the deployed dev agent on the eval cases through the chat API (results in
# evals/results/), for example:
#   make eval                     all cases once
#   make eval ONLY="01 17" REPEAT=3
#   make eval SUITE=refusals      the refusal cases (legal, medical, others' data, injection)
#   make eval SUITE=goals         goal-based requests (best dates for a week off); needs the
#                                 find_candidate_dates tool deployed
#   make eval DIRECT=1            call the runtime directly, skipping API Gateway
#   make eval LOCAL=1 MODEL=us.amazon.nova-pro-v1:0   run the agent here with another model
eval:
	@$(LOAD_DEMO_ENV); \
	pool=$$(terraform -chdir=infra/envs/dev output -raw user_pool_id) && \
	client=$$(terraform -chdir=infra/envs/dev output -raw user_pool_client_id) && \
	runtime=$$(terraform -chdir=infra/envs/dev output -raw runtime_arn) && \
	gateway=$$(terraform -chdir=infra/envs/dev output -raw gateway_url) && \
	api=$$(terraform -chdir=infra/envs/dev output -raw api_url) && \
	model=$${MODEL:-$$(terraform -chdir=infra/envs/dev output -raw model_id)} && \
	guardrail=$$(terraform -chdir=infra/envs/dev output -raw guardrail_id) && \
	guardrailversion=$$(terraform -chdir=infra/envs/dev output -raw guardrail_version) && \
	table=$$(terraform -chdir=infra/envs/dev output -raw table_name) && \
	uv run python -m evals.run --model $$model --guardrail-id $$guardrail --table $$table \
		--guardrail-version $$guardrailversion --user-pool-id $$pool --client-id $$client \
		--runtime-arn $$runtime --gateway-url $$gateway $(if $(DIRECT),,--api-url $$api) \
		--cases evals/cases/$(or $(SUITE),policy_qa).toml \
		$(if $(LOCAL),--local) $(if $(ONLY),--only $(ONLY)) $(if $(REPEAT),--repeat $(REPEAT))

# Scores the manager briefing: builds briefings from fixture cases (evals/cases/briefing.toml) and
# asks the real model for the summary sentence, as the approval workflow's briefing step does.
# Needs no table and no sign-in. Results go to evals/results/. For example:
#   make eval-briefing REPEAT=3
#   make eval-briefing ONLY="01 08"
eval-briefing:
	@model=$${MODEL:-$$(terraform -chdir=infra/envs/dev output -raw model_id)} && \
	uv run python -m evals.briefing --model $$model \
		$(if $(ONLY),--only $(ONLY)) $(if $(REPEAT),--repeat $(REPEAT))

# Builds dist/agent.zip and dist/tools.zip. Run before terraform plan or apply.
build:
	uv run python -m scripts.build

# Lists the stored versions of the agent zip (newest first, at most 20): S3 version id, upload
# time and the agent version recorded in the object metadata. Shows the current pin first, so a
# forgotten rollback is visible.
agent-versions:
	@bucket=$$(terraform -chdir=infra/envs/dev output -raw agent_artifact_bucket) && \
	key=$$(terraform -chdir=infra/envs/dev output -raw agent_artifact_key) && \
	echo "pinned to: $$(terraform -chdir=infra/envs/dev output -raw agent_artifact_pin)" && \
	aws s3api list-object-versions --bucket "$$bucket" --prefix "$$key" --max-items 20 \
		--query 'Versions[?Key==`'"$$key"'`].[VersionId,LastModified,IsLatest]' --output text | \
	while read -r vid modified latest; do \
		[ "$$vid" = None ] && continue; \
		av=$$(aws s3api head-object --bucket "$$bucket" --key "$$key" --version-id "$$vid" \
			--query 'Metadata."agent-version"' --output text 2>/dev/null); \
		{ [ -z "$$av" ] || [ "$$av" = None ]; } && av=none; \
		printf '%s\t%s\tagent-version=%s%s\n' "$$vid" "$$modified" "$$av" "$$([ "$$latest" = True ] && echo ' (latest)')"; \
	done

# Pins the dev runtime to an earlier agent zip, for example:
#   make agent-versions
#   make rollback-agent VERSION=<s3 version id>
#   make rollback-agent VERSION=latest     clears the pin (runs the zip built from the working tree)
# The pin is written to infra/envs/dev/rollback.auto.tfvars (gitignored), so later applies keep it
# until VERSION=latest. The target runs make build, then applies only the runtime
# (-target=module.agent.aws_bedrockagentcore_agent_runtime.agent): Terraform also applies what
# the runtime depends on (the zip upload, its role and policies, the guardrail, the gateway), but
# not the tool Lambdas. Terraform prints a warning for -target runs; that is expected.
rollback-agent:
	@test -n "$$VERSION" || { echo 'usage: make rollback-agent VERSION=<s3 version id | latest>  (list ids with: make agent-versions)'; exit 2; }
	@printf '%s' "$$VERSION" | grep -Eq '^[A-Za-z0-9._-]{1,128}$$' || { echo 'VERSION must be an S3 version id (letters, digits, . _ -) or latest'; exit 2; }
	@$(MAKE) --no-print-directory build
	@if [ "$$VERSION" = latest ]; then \
		echo 'agent_artifact_version_id = null' > infra/envs/dev/rollback.auto.tfvars; \
	else \
		printf 'agent_artifact_version_id = "%s"\n' "$$VERSION" > infra/envs/dev/rollback.auto.tfvars; \
	fi
	@terraform -chdir=infra/envs/dev apply -target=module.agent.aws_bedrockagentcore_agent_runtime.agent

# Operator-run offboarding. Each target starts the state machine and waits for the result;
# the execution fails when the report is not verified or the request is refused.
#   make offboard-employee TENANT=acme EMPLOYEE=e0007
#   make offboard-tenant TENANT=demo CONFIRM=demo
# The ids reach the script as environment variables and arguments, never inside a shell or
# JSON string; the script validates them before it calls AWS.
export TENANT EMPLOYEE CONFIRM VERSION

offboard-employee:
	@test -n "$$TENANT" -a -n "$$EMPLOYEE" || (echo 'usage: make offboard-employee TENANT=<tenant_id> EMPLOYEE=<employee_id>' && exit 2)
	@scripts/run_machine.sh "$$(terraform -chdir=infra/envs/dev output -raw offboard_employee_state_machine_arn)" employee "$$TENANT" "$$EMPLOYEE"

offboard-tenant:
	@test -n "$$TENANT" -a -n "$$CONFIRM" || (echo 'usage: make offboard-tenant TENANT=<tenant_id> CONFIRM=<tenant_id again>' && exit 2)
	@scripts/run_machine.sh "$$(terraform -chdir=infra/envs/dev output -raw offboard_tenant_state_machine_arn)" tenant "$$TENANT" "$$CONFIRM"

# Asks the deployed agent a question as a seeded user, through the chat API, for example:
#   make chat EMAIL=sofia.marquez@acme.example Q="How much vacation can I carry over?"
# Add DIRECT=1 to call the runtime directly, skipping API Gateway.
chat:
	@test -n "$(EMAIL)" -a -n "$(Q)" || (echo 'usage: make chat EMAIL=<email> Q="<question>" [SESSION=<id>] [DIRECT=1]' && exit 2)
	@$(LOAD_DEMO_ENV); \
	pool=$$(terraform -chdir=infra/envs/dev output -raw user_pool_id) && \
	client=$$(terraform -chdir=infra/envs/dev output -raw user_pool_client_id) && \
	runtime=$$(terraform -chdir=infra/envs/dev output -raw runtime_arn) && \
	api=$$(terraform -chdir=infra/envs/dev output -raw api_url) && \
	uv run python -m agent.chat "$(EMAIL)" "$(Q)" --runtime-arn $$runtime \
		$(if $(DIRECT),,--api-url $$api) --user-pool-id $$pool --client-id $$client \
		$(if $(SESSION),--session $(SESSION))

# Run once after `terraform apply`: sends an empty prompt (no model call, no tokens) through the
# chat API and retries a 502, which the runtime endpoint can return just after an update.
warm:
	@$(LOAD_DEMO_ENV); \
	pool=$$(terraform -chdir=infra/envs/dev output -raw user_pool_id) && \
	client=$$(terraform -chdir=infra/envs/dev output -raw user_pool_client_id) && \
	api=$$(terraform -chdir=infra/envs/dev output -raw api_url) && \
	uv run python -m agent.chat "$${WARM_EMAIL:-kwame.asante@globex.example}" --warm --api-url $$api \
		--user-pool-id $$pool --client-id $$client

# Loads synthetic tenant data into dev. Needs AGENTIC_HR_DEMO_PASSWORD for the
# demo logins. Add RESET=1 to delete the tenant's items first.
seed:
	@test -n "$(TENANT)" || (echo "usage: make seed TENANT=acme [RESET=1]" && exit 2)
	@table=$$(terraform -chdir=infra/envs/dev output -raw table_name) && \
	pool=$$(terraform -chdir=infra/envs/dev output -raw user_pool_id) && \
	uv run python -m seed.load $(TENANT) --table $$table --user-pool-id $$pool --users $(if $(RESET),--reset)

# Embeds a tenant's handbook into the dev policy index. Skips Bedrock when the
# handbook is unchanged; add FORCE=1 to re-embed anyway.
ingest:
	@test -n "$(TENANT)" || (echo "usage: make ingest TENANT=acme [FORCE=1]" && exit 2)
	@table=$$(terraform -chdir=infra/envs/dev output -raw table_name) && \
	vbucket=$$(terraform -chdir=infra/envs/dev output -raw vector_bucket_name) && \
	vindex=$$(terraform -chdir=infra/envs/dev output -raw policy_index_name) && \
	uv run python -m ingest.run $(TENANT) --table $$table --bucket $$vbucket --index $$vindex $(if $(FORCE),--force)

# Runs the onboarding workflow for a tenant bundle in seed/tenants/<TENANT>: uploads it to the
# bundle bucket, starts the state machine and waits. Exit code 0 only on SUCCEEDED.
onboard:
	@test -n "$(TENANT)" || (echo "usage: make onboard TENANT=globex" && exit 2)
	@bucket=$$(terraform -chdir=infra/envs/dev output -raw onboarding_bucket_name) && \
	machine=$$(terraform -chdir=infra/envs/dev output -raw onboarding_state_machine_arn) && \
	uv run python -m scripts.onboard run $(TENANT) --bucket $$bucket --state-machine $$machine

# Sets AGENTIC_HR_DEMO_PASSWORD (from .env.demo) as the permanent password of the tenant's users.
# Dev only. Refuses users that belong to another tenant.
demo-passwords:
	@test -n "$(TENANT)" || (echo "usage: make demo-passwords TENANT=globex" && exit 2)
	@$(LOAD_DEMO_ENV); \
	pool=$$(terraform -chdir=infra/envs/dev output -raw user_pool_id) && \
	uv run python -m scripts.onboard demo-passwords $(TENANT) --user-pool-id $$pool

# Creates the 50 synthetic load tenants (100 employees each, 2 sign-in users each) in dev and
# indexes their handbook. Reruns write nothing new. Needs AGENTIC_HR_DEMO_PASSWORD.
load-setup:
	@$(LOAD_DEMO_ENV); \
	table=$$(terraform -chdir=infra/envs/dev output -raw table_name) && \
	pool=$$(terraform -chdir=infra/envs/dev output -raw user_pool_id) && \
	vbucket=$$(terraform -chdir=infra/envs/dev output -raw vector_bucket_name) && \
	vindex=$$(terraform -chdir=infra/envs/dev output -raw policy_index_name) && \
	uv run python -m loadtest.setup --table $$table --user-pool-id $$pool \
		--bucket $$vbucket --index $$vindex

# Drives the dev chat API with the load users (needs load-setup first and AGENTIC_HR_DEMO_PASSWORD).
# Read-only questions, so balances stay intact. Results go to loadtest/results/. For example:
#   make load-test                      0.2 turns/s for 300 s, max 10 in flight
#   make load-test RATE=1 DURATION=10 MAXFLIGHT=5
load-test:
	@$(LOAD_DEMO_ENV); \
	pool=$$(terraform -chdir=infra/envs/dev output -raw user_pool_id) && \
	client=$$(terraform -chdir=infra/envs/dev output -raw user_pool_client_id) && \
	api=$$(terraform -chdir=infra/envs/dev output -raw api_url) && \
	table=$$(terraform -chdir=infra/envs/dev output -raw table_name) && \
	uv run python -m loadtest.run --api-url $$api --user-pool-id $$pool --client-id $$client \
		--table $$table $(if $(RATE),--rate $(RATE)) $(if $(DURATION),--duration $(DURATION)) \
		$(if $(MAXFLIGHT),--max-in-flight $(MAXFLIGHT))

# Removes everything load-setup and the load test created: TENANT#load* items, vectors, users, groups.
load-clean:
	@table=$$(terraform -chdir=infra/envs/dev output -raw table_name) && \
	pool=$$(terraform -chdir=infra/envs/dev output -raw user_pool_id) && \
	vbucket=$$(terraform -chdir=infra/envs/dev output -raw vector_bucket_name) && \
	vindex=$$(terraform -chdir=infra/envs/dev output -raw policy_index_name) && \
	uv run python -m loadtest.clean --table $$table --user-pool-id $$pool \
		--bucket $$vbucket --index $$vindex

# Rebuilds docs/diagrams/*.drawio.png from their Mermaid sources with the
# draw.io desktop app. Set DRAWIO if it is not installed in the default place.
DRAWIO ?= /Applications/draw.io.app/Contents/MacOS/draw.io
diagrams:
	@test -x "$(DRAWIO)" || { echo "draw.io desktop not found; set DRAWIO=/path/to/draw.io"; exit 2; }
	@tmp=$$(mktemp -d) && for src in docs/diagrams/*.mmd; do \
		name=$$(basename $$src .mmd); \
		"$(DRAWIO)" -x -f xml -o $$tmp/$$name.drawio $$src >/dev/null 2>&1 && \
		"$(DRAWIO)" -x -f png -e -b 10 -s 1.5 -o docs/diagrams/$$name.drawio.png $$tmp/$$name.drawio >/dev/null 2>&1 && \
		echo "docs/diagrams/$$name.drawio.png" || exit 1; \
	done

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy

format:
	uv run ruff check --fix .
	uv run ruff format .

tf-fmt:
	terraform fmt -recursive infra

tf-validate:
	@for root in $(TF_ROOTS); do \
		echo "==> $$root"; \
		terraform -chdir=$$root init -backend=false -input=false >/dev/null && \
		terraform -chdir=$$root validate || exit 1; \
	done

tf-test:
	@for mod in $(TF_TESTED_MODULES); do \
		echo "==> $$mod"; \
		terraform -chdir=$$mod init -backend=false -input=false >/dev/null && \
		terraform -chdir=$$mod test || exit 1; \
	done

# Write infra/envs/$(ENV)/backend.hcl from the bootstrap outputs (bootstrap must be applied).
tf-backend:
	@test -n "$(ENV)" || { echo "usage: make tf-backend ENV=dev"; exit 1; }
	@bucket=$$(terraform -chdir=infra/bootstrap output -raw state_bucket_name) && \
	region=$$(terraform -chdir=infra/bootstrap output -raw region) && \
	printf 'bucket = "%s"\nregion = "%s"\n' "$$bucket" "$$region" > infra/envs/$(ENV)/backend.hcl && \
	echo "wrote infra/envs/$(ENV)/backend.hcl"

tf-init:
	@test -n "$(ENV)" || { echo "usage: make tf-init ENV=dev"; exit 1; }
	@test -f infra/envs/$(ENV)/backend.hcl || { echo "missing backend.hcl: run make tf-backend ENV=$(ENV)"; exit 1; }
	terraform -chdir=infra/envs/$(ENV) init -backend-config=backend.hcl
