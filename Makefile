.PHONY: test lint format tf-fmt tf-validate

TF_ENVS := infra/envs/dev infra/envs/prod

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
