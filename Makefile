.PHONY: test lint format tf-fmt tf-validate tf-test

TF_ENVS := infra/envs/dev infra/envs/prod
TF_TESTED_MODULES := $(patsubst %/tests,%,$(wildcard infra/modules/*/tests))

test:
	uv run pytest -q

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
	@for env in $(TF_ENVS); do \
		echo "==> $$env"; \
		terraform -chdir=$$env init -backend=false -input=false >/dev/null && \
		terraform -chdir=$$env validate || exit 1; \
	done

tf-test:
	@for mod in $(TF_TESTED_MODULES); do \
		echo "==> $$mod"; \
		terraform -chdir=$$mod init -backend=false -input=false >/dev/null && \
		terraform -chdir=$$mod test || exit 1; \
	done
