"""Admin API policy routes and the re-index Lambda: upload, status, retries, tenant checks."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

import tools.admin_api.handler as admin_module
from ingest.embed import DIMENSIONS
from seed.model import load_handbook
from tests.unit.request_helpers import table
from tests.unit.test_admin_api import FIXED_403, GLOBEX_HR, LIAM_CLAIMS, PRIYA, event, payload
from tools.admin_api.handler import MAX_POLICY_BYTES, handler
from workflows.onboarding import steps
from workflows.policy import reindex as reindex_module
from workflows.policy.reindex import handler as reindex_handler

__all__ = ["table"]

POST = "POST /admin/policy"
GET = "GET /admin/policy"
BUCKET = "test-onboarding"
MACHINE = "arn:aws:states:us-east-1:123456789012:stateMachine:hr-reindex-policy"
MARKDOWN = "# Handbook\n\n## Vacation\n\nTwenty days a year.\n"


class FakeSfn:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []
        self.listed: list[dict[str, Any]] = []

    def start_execution(self, **kwargs: Any) -> dict[str, Any]:
        if any(s["name"] == kwargs["name"] for s in self.started):
            raise ClientError(
                {"Error": {"Code": "ExecutionAlreadyExists", "Message": "exists"}}, "Start"
            )
        self.started.append(kwargs)
        arn = MACHINE.replace(":stateMachine:", ":execution:") + ":" + kwargs["name"]
        return {"executionArn": arn, "startDate": datetime.now(UTC)}

    def list_executions(self, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["stateMachineArn"] == MACHINE
        if "statusFilter" in kwargs:
            return {"executions": [r for r in self.listed if r["status"] == kwargs["statusFilter"]]}
        return {"executions": self.listed}


@pytest.fixture
def env(table: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSfn]:
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket=BUCKET)
    s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
    fake = FakeSfn()
    monkeypatch.setenv("BUNDLE_BUCKET", BUCKET)
    monkeypatch.setenv("REINDEX_MACHINE_ARN", MACHINE)
    monkeypatch.setattr(admin_module, "_sfn_client", lambda: fake)
    yield fake


def upload(
    claims: dict[str, str] = PRIYA,
    markdown: Any = MARKDOWN,
    key: str = "policy-key-0001",
    **extra: Any,
) -> dict[str, Any]:
    body = {"markdown": markdown, "idempotency_key": key, **extra}
    return handler(event(POST, claims, body), None)


def handbook(tenant: str = "acme") -> str:
    obj = boto3.client("s3").get_object(Bucket=BUCKET, Key=f"tenants/{tenant}/handbook.md")
    return str(obj["Body"].read().decode())


def uploads(table: Any) -> list[dict[str, Any]]:
    return [i for i in table.scan()["Items"] if i.get("tool") == "upload_policy"]


def test_upload_writes_the_handbook_starts_the_run_and_audits(table: Any, env: FakeSfn) -> None:
    response = upload()

    assert response["statusCode"] == 200
    out = payload(response)
    assert out["status"] == "STARTED"
    assert out["size"] == len(MARKDOWN.encode())
    assert out["sha256"] == hashlib.sha256(MARKDOWN.encode()).hexdigest()
    assert handbook() == MARKDOWN
    assert len(env.started) == 1
    started = env.started[0]
    assert started["stateMachineArn"] == MACHINE
    version_id = boto3.client("s3").head_object(Bucket=BUCKET, Key="tenants/acme/handbook.md")[
        "VersionId"
    ]
    assert json.loads(started["input"]) == {"tenant_id": "acme", "version_id": version_id}
    name = started["name"]
    assert name == out["execution_name"] and len(name) <= 80
    assert name.startswith("policy_acme_") and all(c.isalnum() or c in "-_" for c in name)
    [audit] = uploads(table)
    assert audit["actor_id"] == "e002" and audit["role"] == "hr"
    assert audit["inputs"] == {"size": out["size"], "sha256": out["sha256"]}
    assert audit["result"]["execution_name"] == name


def test_the_size_limit_is_bytes_not_characters(table: Any, env: FakeSfn) -> None:
    exact = "a" * MAX_POLICY_BYTES
    assert upload(markdown=exact, key="policy-exact-01")["statusCode"] == 200
    assert upload(markdown=exact + "a", key="policy-over-001")["statusCode"] == 400
    two_byte = "é" * (MAX_POLICY_BYTES // 2 + 1)  # 200 KB + 2 bytes in UTF-8
    assert upload(markdown=two_byte, key="policy-bytes-01")["statusCode"] == 400
    assert len(env.started) == 1 and len(uploads(table)) == 1


@pytest.mark.parametrize("markdown", ["", "   \n", None, 5, ["x"]])
def test_empty_or_non_text_markdown_is_refused(table: Any, env: FakeSfn, markdown: Any) -> None:
    response = upload(markdown=markdown)

    assert response["statusCode"] == 400
    assert env.started == [] and uploads(table) == []


@pytest.mark.parametrize("key", [None, "short", "bad key with spaces", 12345678])
def test_a_bad_idempotency_key_is_refused(table: Any, env: FakeSfn, key: Any) -> None:
    assert upload(key=key)["statusCode"] == 400
    assert handler(event(POST, PRIYA, "not json"), None)["statusCode"] == 400
    assert env.started == []


def test_a_retry_returns_the_same_run_and_audits_once(table: Any, env: FakeSfn) -> None:
    first = payload(upload())
    second_response = upload()

    assert second_response["statusCode"] == 200
    assert payload(second_response) == first
    assert len(env.started) == 1
    assert len(uploads(table)) == 1


def test_a_retry_after_a_lost_reply_finds_the_running_execution(table: Any, env: FakeSfn) -> None:
    # The run started but the record was never written: the same name is the retry case.
    first = payload(upload())
    for item in table.scan()["Items"]:
        if "#IDEM#" in item["PK"] or item.get("tool") == "upload_policy":
            table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})

    again = payload(upload())

    assert again["execution_name"] == first["execution_name"]
    assert again["execution_arn"] == first["execution_arn"]
    assert len(env.started) == 1
    assert len(uploads(table)) == 1


def test_the_same_key_with_other_content_is_a_conflict(table: Any, env: FakeSfn) -> None:
    upload()
    response = upload(markdown=MARKDOWN + "More.\n")

    assert response["statusCode"] == 409
    assert payload(response)["status"] == "IDEMPOTENCY_KEY_REUSED"
    assert handbook() == MARKDOWN
    assert len(env.started) == 1 and len(uploads(table)) == 1


def test_keys_are_per_caller(table: Any, env: FakeSfn) -> None:
    other_hr = {**PRIYA, "employee_id": "e003"}
    first = payload(upload())
    second = payload(upload(other_hr, markdown=MARKDOWN + "Other.\n"))

    assert first["execution_name"] != second["execution_name"]
    assert len(env.started) == 2


def test_an_upload_while_a_run_is_in_progress_is_refused_and_writes_nothing(
    table: Any, env: FakeSfn
) -> None:
    env.listed = [
        {"name": "policy_globex_" + "a" * 32, "status": "RUNNING"},
        {"name": "policy_acme_" + "b" * 32, "status": "RUNNING"},
    ]

    response = upload()

    assert response["statusCode"] == 409 and payload(response)["status"] == "RUN_IN_PROGRESS"
    assert env.started == [] and uploads(table) == []
    assert boto3.client("s3").list_objects_v2(Bucket=BUCKET).get("KeyCount") == 0


def test_another_tenants_running_run_does_not_block_an_upload(table: Any, env: FakeSfn) -> None:
    env.listed = [{"name": "policy_globex_" + "a" * 32, "status": "RUNNING"}]

    assert upload()["statusCode"] == 200


def test_a_failed_s3_put_audits_the_stage_and_raises_a_500(
    table: Any, env: FakeSfn, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        def put_object(self, **kwargs: Any) -> None:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "PutObject")

    monkeypatch.setattr(admin_module, "_s3_client", lambda: Broken())

    assert upload()["statusCode"] == 500
    [audit] = uploads(table)
    assert audit["result"]["status"] == "ERROR" and audit["result"]["stage"] == "s3_put"
    assert audit["inputs"]["sha256"] == hashlib.sha256(MARKDOWN.encode()).hexdigest()
    assert env.started == []


def test_a_failed_start_audits_the_stage(
    table: Any, env: FakeSfn, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**kwargs: Any) -> None:
        raise ClientError({"Error": {"Code": "ServiceUnavailable", "Message": "x"}}, "Start")

    monkeypatch.setattr(env, "start_execution", boom)

    assert upload()["statusCode"] == 500
    [audit] = uploads(table)
    assert audit["result"]["status"] == "ERROR" and audit["result"]["stage"] == "start_execution"
    assert handbook() == MARKDOWN  # the file was already replaced: that is what the record says


@pytest.mark.parametrize("route", [POST, GET])
def test_only_hr_may_use_the_policy_routes(table: Any, env: FakeSfn, route: str) -> None:
    body = {"markdown": MARKDOWN, "idempotency_key": "policy-key-0001"}
    response = handler(event(route, LIAM_CLAIMS, body), None)

    assert response["statusCode"] == 403 and payload(response) == FIXED_403
    assert env.started == [] and uploads(table) == []


def test_a_tenant_in_the_body_is_ignored(table: Any, env: FakeSfn) -> None:
    response = upload(GLOBEX_HR, tenant_id="acme", tenant="acme")

    assert response["statusCode"] == 200
    assert handbook("globex") == MARKDOWN
    assert json.loads(env.started[0]["input"])["tenant_id"] == "globex"
    assert env.started[0]["name"].startswith("policy_globex_")
    with pytest.raises(ClientError):
        handbook("acme")


def test_status_shows_the_latest_run_of_this_tenant_and_its_documents(
    table: Any, env: FakeSfn
) -> None:
    table.put_item(
        Item={
            "PK": "TENANT#acme",
            "SK": "DOC#handbook",
            "doc_id": "acme-handbook",
            "chunk_count": 7,
            "ingested_at": "2027-03-01T09:00:00Z",
            "doc_version": "v1",
        }
    )
    table.put_item(
        Item={
            "PK": "TENANT#globex",
            "SK": "DOC#handbook",
            "doc_id": "globex-handbook",
            "chunk_count": 3,
            "ingested_at": "2027-03-01T09:00:00Z",
        }
    )
    start = datetime(2027, 3, 1, 9, 30, tzinfo=UTC)
    stop = datetime(2027, 3, 1, 9, 31, tzinfo=UTC)
    env.listed = [
        {"name": "policy_globex_" + "a" * 32, "status": "RUNNING", "startDate": start},
        {
            "name": "policy_acme_" + "b" * 32,
            "status": "SUCCEEDED",
            "startDate": start,
            "stopDate": stop,
        },
        {"name": "policy_acme_" + "c" * 32, "status": "FAILED", "startDate": start},
    ]

    response = handler(event(GET, PRIYA), None)

    assert response["statusCode"] == 200
    out = payload(response)
    assert out["execution"] == {
        "name": "policy_acme_" + "b" * 32,
        "status": "SUCCEEDED",
        "started_at": start.isoformat(),
        "stopped_at": stop.isoformat(),
    }
    assert out["documents"] == [
        {
            "doc_id": "acme-handbook",
            "name": "handbook",
            "chunk_count": 7,
            "indexed_at": "2027-03-01T09:00:00Z",
        }
    ]


def test_status_can_ask_for_one_run_of_this_tenant(table: Any, env: FakeSfn) -> None:
    older = "policy_acme_" + "1" * 32
    newer = "policy_acme_" + "2" * 32
    env.listed = [
        {"name": newer, "status": "RUNNING"},
        {"name": older, "status": "SUCCEEDED"},
    ]

    asked = payload(handler(event(GET, PRIYA, query={"execution": older}), None))
    latest = payload(handler(event(GET, PRIYA), None))
    missing = payload(
        handler(event(GET, PRIYA, query={"execution": "policy_acme_" + "3" * 32}), None)
    )

    assert asked["execution"]["name"] == older and asked["execution"]["status"] == "SUCCEEDED"
    assert latest["execution"]["name"] == newer
    assert missing["execution"] is None


@pytest.mark.parametrize(
    "asked", ["policy_globex_" + "1" * 32, "policy_acme_x", "policy_acme_" + "1" * 33, "", "../x"]
)
def test_status_refuses_an_execution_outside_the_tenants_prefix(
    table: Any, env: FakeSfn, asked: str
) -> None:
    response = handler(event(GET, PRIYA, query={"execution": asked}), None)

    assert response["statusCode"] == 400


def test_status_with_no_runs_or_documents(table: Any, env: FakeSfn) -> None:
    out = payload(handler(event(GET, GLOBEX_HR), None))

    assert out == {"execution": None, "documents": []}


# --- re-index Lambda ---------------------------------------------------------


class FakeEmbedder:
    model_id = "fake-model"

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, text: str) -> list[float]:
        self.calls += 1
        seed = hashlib.sha256(text.encode()).digest()
        return [seed[i % len(seed)] / 255 for i in range(DIMENSIONS)]


@pytest.fixture
def reindex_env(table: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeEmbedder]:
    boto3.client("s3").create_bucket(Bucket=BUCKET)
    vectors = boto3.client("s3vectors")
    vectors.create_vector_bucket(vectorBucketName="vec")
    vectors.create_index(
        vectorBucketName="vec",
        indexName="policy-chunks",
        dataType="float32",
        dimension=DIMENSIONS,
        distanceMetric="cosine",
    )
    fake = FakeEmbedder()
    monkeypatch.setenv("BUNDLE_BUCKET", BUCKET)
    monkeypatch.setenv("VECTOR_BUCKET", "vec")
    monkeypatch.setenv("POLICY_INDEX", "policy-chunks")
    monkeypatch.setattr(steps, "embedder", lambda: fake)
    yield fake


def put_handbook(markdown: str, tenant: str = "acme") -> str:
    """Store the handbook and return its S3 version id."""
    s3 = boto3.client("s3")
    s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
    return str(
        s3.put_object(Bucket=BUCKET, Key=f"tenants/{tenant}/handbook.md", Body=markdown.encode())[
            "VersionId"
        ]
    )


def test_reindex_ingests_the_tenants_handbook(table: Any, reindex_env: FakeEmbedder) -> None:
    version = put_handbook(load_handbook("acme"))
    put_handbook(load_handbook("globex"), "globex")

    out = reindex_handler({"tenant_id": "acme", "version_id": version}, None)

    assert out["status"] == "ingested" and out["written"] >= 1 and out["deleted"] == 0
    stored = table.get_item(Key={"PK": "TENANT#acme", "SK": "DOC#handbook"})["Item"]
    assert stored["doc_id"] == out["doc_id"] and int(stored["chunk_count"]) == out["written"]
    assert table.get_item(Key={"PK": "TENANT#globex", "SK": "DOC#handbook"}).get("Item") is None
    calls = reindex_env.calls

    assert (
        reindex_handler({"tenant_id": "acme", "version_id": version}, None)["status"] == "unchanged"
    )
    assert reindex_env.calls == calls


def test_reindex_uses_the_tenant_name_from_meta(
    table: Any, reindex_env: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = put_handbook(load_handbook("acme"))
    seen: list[Any] = []
    real = reindex_module.ingest_document
    monkeypatch.setattr(
        reindex_module, "ingest_document", lambda doc, **kw: (seen.append(doc), real(doc, **kw))[1]
    )
    name = table.get_item(Key={"PK": "TENANT#acme", "SK": "META"})["Item"]["name"]

    reindex_handler({"tenant_id": "acme", "version_id": version}, None)

    assert seen[0].title == f"{name} handbook"
    assert seen[0].tenant_id == "acme" and seen[0].markdown == load_handbook("acme")


@pytest.mark.parametrize("tenant", [None, "", "ACME", "acme/../x", "a", 5, "acme_x"])
def test_reindex_refuses_a_bad_tenant(table: Any, reindex_env: FakeEmbedder, tenant: Any) -> None:
    with pytest.raises(steps.InvalidTenantIdError):
        reindex_handler({"tenant_id": tenant, "version_id": "v1"}, None)
    assert reindex_env.calls == 0


def test_reindex_fails_on_a_missing_handbook_or_tenant(
    table: Any, reindex_env: FakeEmbedder
) -> None:
    with pytest.raises(steps.BundleError):
        reindex_handler({"tenant_id": "acme", "version_id": "no-such-version"}, None)
    with pytest.raises(steps.TenantNotFoundError):
        reindex_handler({"tenant_id": "nobody", "version_id": "v1"}, None)


def test_reindex_reads_exactly_the_version_it_was_given(
    table: Any, reindex_env: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = put_handbook("# Old\n\n## 1 Time off\n\n### 1.1 Vacation\n\nTen days.\n")
    put_handbook("# New\n\n## 1 Time off\n\n### 1.1 Vacation\n\nTwenty days.\n")
    seen: list[Any] = []
    real = reindex_module.ingest_document
    monkeypatch.setattr(
        reindex_module, "ingest_document", lambda doc, **kw: (seen.append(doc), real(doc, **kw))[1]
    )

    reindex_handler({"tenant_id": "acme", "version_id": first}, None)

    assert "Ten days" in seen[0].markdown and "Twenty" not in seen[0].markdown


@pytest.mark.parametrize("version", [None, "", 5, "v" * 1025, ["v1"]])
def test_reindex_refuses_a_bad_version_id(
    table: Any, reindex_env: FakeEmbedder, version: Any
) -> None:
    put_handbook(load_handbook("acme"))

    with pytest.raises(steps.BundleError):
        reindex_handler({"tenant_id": "acme", "version_id": version}, None)
    assert reindex_env.calls == 0
