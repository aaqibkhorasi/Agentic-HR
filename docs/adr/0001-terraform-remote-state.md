# 0001. Terraform state in S3 with native locking

- Status: accepted
- Date: 2026-12-15

## Context

Terraform state records every resource it manages. Kept on one laptop, it can be lost, can't be shared with CI, and two runs at once can corrupt it. The state bucket has to exist before any environment can use it, so the environments it serves can't create it.

## Decision

- A separate Terraform root, `infra/bootstrap/`, creates one S3 bucket for state. Its own state stays local and is not committed. It is applied once per AWS account and rarely changed.
- Environments (`infra/envs/*`) use the S3 backend with `use_lockfile = true`. Terraform 1.10 and later lock state with a lock object in the same bucket, so no DynamoDB lock table is needed.
- The bucket name is `agentic-hr-tfstate-<random suffix>`, so no account id appears in code. Each developer generates a gitignored `backend.hcl` with `make tf-backend ENV=<env>`.
- The bucket has versioning, SSE-S3 encryption, all public access blocked, ACLs off, a TLS-only bucket policy, `prevent_destroy`, and a rule that deletes old state versions after 90 days.

## Alternatives considered

- **DynamoDB lock table.** The older pattern. It adds a resource and IAM permissions for no benefit now that S3 locks natively.
- **Dedicated KMS key.** Adds key-level access control and decrypt logging for about $1 a month. Not needed while state holds no secrets: secrets live in Secrets Manager, never in Terraform variables.
- **Terraform Cloud or HCP.** Managed state and runs, but another account and service outside AWS.
- **Account id in the bucket name.** Readable, but puts the account id into config.

## Consequences

- Each new clone runs `make tf-backend ENV=dev` before `make tf-init ENV=dev`.
- `make tf-validate` uses `-backend=false`, so it works without AWS access.
- The bootstrap local state is a single point of loss. If it is lost, the bucket and the state files in it are not affected. Recover by importing the bucket and its settings resources into a fresh bootstrap state (`terraform import aws_s3_bucket.state <bucket>`, and the same for each settings resource), with `random_id.suffix` imported from the suffix in the bucket name.
- Moving to a KMS key later is an in-place change to the encryption setting.
