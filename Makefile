.PHONY: test test-integration seed ingest lint format tf-fmt tf-validate tf-test tf-backend tf-init

TF_ENVS := infra/envs/dev infra/envs/prod
TF_ROOTS := infra/bootstrap $(TF_ENVS)
TF_TESTED_MODULES := $(patsubst %/tests,%,$(wildcard infra/bootstrap/tests infra/modules/*/tests))

test:
	uv run pytest -q

# Runs against the deployed dev stack. Creates and deletes synthetic users, items and vectors.
test-integration:
	@pool=$$(terraform -chdir=infra/envs/dev output -raw user_pool_id) && \
	client=$$(terraform -chdir=infra/envs/dev output -raw user_pool_client_id) && \
	table=$$(terraform -chdir=infra/envs/dev output -raw table_name) && \
	vbucket=$$(terraform -chdir=infra/envs/dev output -raw vector_bucket_name) && \
	vindex=$$(terraform -chdir=infra/envs/dev output -raw policy_index_name) && \
	AGENTIC_HR_USER_POOL_ID=$$pool AGENTIC_HR_CLIENT_ID=$$client AGENTIC_HR_TABLE_NAME=$$table \
	AGENTIC_HR_VECTOR_BUCKET=$$vbucket AGENTIC_HR_POLICY_INDEX=$$vindex \
	uv run pytest -q -m integration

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
