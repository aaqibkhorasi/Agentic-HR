"""Tenant offboarding: refusals, exact removal, prefix safety, the report and reruns."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest

from seed.model import load_seed
from tests.unit.request_helpers import table
from workflows.offboarding import tenant as off
from workflows.offboarding.tenant import Config, offboard_tenant

__all__ = ["table"]

NOW = datetime(2027, 3, 1, 9, 30, tzinfo=UTC)
BUCKET = "bundles"
VECTORS = "vec"
INDEX = "policy"
SEED = load_seed("acme")
EMAILS = {e.email for e in SEED.employees}
EMPLOYEE_IDS = {e.employee_id for e in SEED.employees}
CFG_PROTECTED = frozenset({"globex"})


def items_of(table: Any, tenant: str) -> dict[tuple[str, str], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {}
    while True:
        page = table.scan(**kwargs)
        rows.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    own = (f"TENANT#{tenant}",)
    return {
        (i["PK"], i["SK"]): i
        for i in rows
        if i["PK"] == own[0] or i["PK"].startswith(f"TENANT#{tenant}#")
    }


def clone(table: Any, source: str, target: str) -> None:
    """Copy every item of one tenant to another tenant id (a tenant whose id starts the same)."""
    for item in items_of(table, source).values():
        copy = {
            k: (v.replace(f"TENANT#{source}", f"TENANT#{target}") if isinstance(v, str) else v)
            for k, v in item.items()
        }
        copy["doc_id"] = copy["doc_id"].replace(source, target) if "doc_id" in copy else None
        if copy["doc_id"] is None:
            del copy["doc_id"]
        table.put_item(Item=copy)


class Env:
    def __init__(self, table: Any) -> None:
        self.table = table
        self.s3 = boto3.client("s3")
        self.cognito = boto3.client("cognito-idp")
        self.vectors = boto3.client("s3vectors")
        self.s3.create_bucket(Bucket=BUCKET)
        self.s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
        self.vectors.create_vector_bucket(vectorBucketName=VECTORS)
        self.vectors.create_index(
            vectorBucketName=VECTORS,
            indexName=INDEX,
            dataType="float32",
            dimension=4,
            distanceMetric="cosine",
        )
        self.pool = self.cognito.create_user_pool(
            PoolName="p",
            Schema=[
                {"Name": "tenant_id", "AttributeDataType": "String", "Mutable": True},
                {"Name": "employee_id", "AttributeDataType": "String", "Mutable": True},
            ],
        )["UserPool"]["Id"]
        self.cfg = Config(self.pool, BUCKET, VECTORS, INDEX, CFG_PROTECTED)

    def run(self, tenant: str = "acme", confirm: str | None = None, **over: Any) -> dict[str, Any]:
        args: dict[str, Any] = {
            "table": self.table,
            "cognito": self.cognito,
            "s3": self.s3,
            "vectors": self.vectors,
            "cfg": self.cfg,
        }
        args.update(over)
        return offboard_tenant(
            args["table"],
            args["cognito"],
            args["s3"],
            args["vectors"],
            args["cfg"],
            tenant,
            tenant if confirm is None else confirm,
            NOW,
        )

    def user(self, name: str, tenant: str, employee: str, group: bool) -> None:
        self.cognito.admin_create_user(
            UserPoolId=self.pool,
            Username=name,
            UserAttributes=[
                {"Name": "custom:tenant_id", "Value": tenant},
                {"Name": "custom:employee_id", "Value": employee},
            ],
        )
        if group:
            self.cognito.admin_add_user_to_group(
                UserPoolId=self.pool, Username=name, GroupName=f"tenant-{tenant}"
            )

    def users(self) -> set[str]:
        names: set[str] = set()
        kwargs: dict[str, Any] = {"UserPoolId": self.pool}
        while True:
            page = self.cognito.list_users(**kwargs)
            names.update(u["Username"] for u in page["Users"])
            if "PaginationToken" not in page:
                return names
            kwargs["PaginationToken"] = page["PaginationToken"]

    def groups(self) -> set[str]:
        return {g["GroupName"] for g in self.cognito.list_groups(UserPoolId=self.pool)["Groups"]}

    def objects(self) -> set[str]:
        """Keys with a current version (a delete marker hides a key)."""
        page = self.s3.list_objects_v2(Bucket=BUCKET)
        return {o["Key"] for o in page.get("Contents", [])}

    def versions(self, prefix: str) -> list[tuple[str, str]]:
        page = self.s3.list_object_versions(Bucket=BUCKET, Prefix=prefix)
        return [
            (e["Key"], e["VersionId"])
            for e in (*page.get("Versions", []), *page.get("DeleteMarkers", []))
        ]

    def vector_keys(self, keys: list[str]) -> set[str]:
        found = self.vectors.get_vectors(vectorBucketName=VECTORS, indexName=INDEX, keys=keys).get(
            "vectors", []
        )
        return {v["key"] for v in found}

    def snapshot(self, tenants: tuple[str, ...]) -> dict[str, Any]:
        return {
            "items": {t: items_of(self.table, t) for t in tenants},
            "users": self.users(),
            "groups": self.groups(),
            "objects": self.objects(),
            "vectors": self.vector_keys(ALL_VECTOR_KEYS),
        }


ACME_VECTORS = [f"acme/handbook#{n:04d}" for n in range(3)] + [
    f"acme/travel#{n:04d}" for n in range(2)
]
EU_VECTORS = [f"acme-eu/handbook#{n:04d}" for n in range(3)]
ALL_VECTOR_KEYS = ACME_VECTORS + EU_VECTORS


@pytest.fixture
def env(table: Any) -> Iterator[Env]:
    e = Env(table)
    # Extra acme rows for each kind the seed does not carry.
    for item in (
        {"PK": "TENANT#acme", "SK": "DOC#handbook", "doc_id": "acme/handbook", "chunk_count": 3},
        {"PK": "TENANT#acme", "SK": "DOC#travel", "doc_id": "acme/travel", "chunk_count": 2},
        {"PK": "TENANT#acme", "SK": "CONFIRM#e005#abc", "status": "PROPOSED"},
        {"PK": "TENANT#acme#NUDGE#e005", "SK": "TOPIC#t#WEEK#2027-W09"},
        {"PK": "TENANT#acme#IDEM#submit-abc", "SK": "IDEM"},
        {"PK": "TENANT#acme#AUDIT#2027-02-01", "SK": "TS#1#a", "actor_id": "e005"},
        {"PK": "TENANT#acme#AUDIT#2027-02-02", "SK": "TS#2#b", "actor_id": "e006"},
    ):
        e.table.put_item(Item=item)
    clone(e.table, "acme", "acme-eu")
    e.table.put_item(
        Item={
            "PK": "TENANT#acme-eu",
            "SK": "DOC#handbook",
            "doc_id": "acme-eu/handbook",
            "chunk_count": 3,
        }
    )

    for key in ALL_VECTOR_KEYS:
        e.vectors.put_vectors(
            vectorBucketName=VECTORS,
            indexName=INDEX,
            vectors=[{"key": key, "data": {"float32": [0.1, 0.2, 0.3, 0.4]}}],
        )
    for key in (
        "tenants/acme/tenant.json",
        "tenants/acme/employees.json",
        "tenants/acme/handbook.md",
        "tenants/acme-eu/tenant.json",
        "tenants/acme-eu/handbook.md",
        "tenants/globex/tenant.json",
        "offboarding-reports/acme-eu/20260101T000000Z.json",
    ):
        e.s3.put_object(Bucket=BUCKET, Key=key, Body=b"{}")

    for tenant in ("acme", "acme-eu"):
        e.cognito.create_group(UserPoolId=e.pool, GroupName=f"tenant-{tenant}")
    e.cognito.create_group(UserPoolId=e.pool, GroupName="tenant-globex")
    for tenant in ("acme", "acme-eu"):
        for emp in sorted(EMPLOYEE_IDS)[:3]:
            e.user(f"{emp}-{tenant}@example.test", tenant, emp, group=True)
    # Seeded users are in no group; enough of them to need a second page of ListUsers.
    for n in range(62):
        e.user(f"seeded{n}@example.test", "acme", f"s{n}", group=False)
    e.user("g1@example.test", "globex", "e001", group=True)
    yield e


def test_refuses_without_change(env: Env) -> None:
    before = env.snapshot(("acme", "acme-eu", "globex"))
    mismatch = env.run("acme", confirm="acme-eu")
    protected = env.run("globex")
    assert mismatch["status"] == "refused" and mismatch["reason"] == off.REASON_CONFIRM
    assert protected["status"] == "refused" and protected["reason"] == off.REASON_PROTECTED
    assert not mismatch["verified"] and not protected["verified"]
    for bad in ("", "Acme", "acme#x", "a", "../acme"):
        with pytest.raises(ValueError):
            env.run(bad)
    assert env.snapshot(("acme", "acme-eu", "globex")) == before


def test_prefix_neighbour_is_untouched(env: Env) -> None:
    before = env.snapshot(("acme-eu", "globex"))
    env.run("acme")
    after = env.snapshot(("acme-eu", "globex"))
    assert after["items"] == before["items"]
    assert before["items"]["acme-eu"]
    eu_users = {u for u in before["users"] if "acme-eu@" in u}
    assert eu_users and eu_users <= after["users"]
    assert "tenant-acme-eu" in after["groups"] and "tenant-acme" not in after["groups"]
    assert {"tenants/acme-eu/tenant.json", "tenants/acme-eu/handbook.md"} <= after["objects"]
    assert set(EU_VECTORS) <= env.vector_keys(ALL_VECTOR_KEYS)
    assert "g1@example.test" in after["users"]


def test_every_kind_deleted_with_exact_counts(env: Env) -> None:
    rows = items_of(env.table, "acme")
    expected = {
        "tenant_record": 1,
        "documents": 2,
        "confirmations": 1,
        "nudges": 1,
        "idempotency": 1,
        "audit": 2,
        "employees": len(SEED.employees),
        "requests": sum(1 for k in rows if "#EMP#" in k[0] and k[1].startswith("REQ#")),
        "balances": sum(1 for k in rows if "#EMP#" in k[0] and k[1].startswith("BAL#")),
        "tickets": sum(1 for k in rows if "#EMP#" in k[0] and k[1].startswith("TICKET#")),
    }
    expected = {k: v for k, v in expected.items() if v}
    report = env.run()
    assert report["deleted"]["table_items_by_kind"] == expected
    assert report["deleted"]["table_items"] == len(rows) == sum(expected.values())
    assert items_of(env.table, "acme") == {}
    assert report["verified"] is True and all(report["checks"].values())
    assert report["status"] == "offboarded"


def test_vector_keys_come_from_doc_items(env: Env) -> None:
    report = env.run()
    assert report["deleted"]["vectors"] == 5
    assert env.vector_keys(ALL_VECTOR_KEYS) == set(EU_VECTORS)


def test_users_and_group_deleted_including_ungrouped(env: Env) -> None:
    before = env.users()
    acme_users = {u for u in before if u.endswith("-acme@example.test") or u.startswith("seeded")}
    report = env.run()
    assert report["deleted"]["cognito_users"] == len(acme_users) == 65
    assert env.users() == before - acme_users
    assert "tenant-acme" not in env.groups()
    assert {"tenant-acme-eu", "tenant-globex"} <= env.groups()


def test_s3_prefix_emptied_and_others_kept(env: Env) -> None:
    report = env.run()
    assert report["deleted"]["s3_objects"] == 3
    keys = env.objects()
    assert not any(k.startswith("tenants/acme/") for k in keys)
    assert {
        "tenants/acme-eu/tenant.json",
        "tenants/acme-eu/handbook.md",
        "tenants/globex/tenant.json",
        "offboarding-reports/acme-eu/20260101T000000Z.json",
    } <= keys


def test_report_is_written_with_counts_only(env: Env) -> None:
    report = env.run()
    key = report.pop("report_key")
    assert key == "offboarding-reports/acme/20270301T093000Z.json"
    body = env.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode()
    assert json.loads(body) == report
    for email in EMAILS:
        assert email not in body
    assert "@" not in body
    for emp in EMPLOYEE_IDS | {"s0"}:
        assert f'"{emp}"' not in body
    assert key in env.objects()


class NoDelete:
    """A vectors client whose delete does nothing, so the vectors stay behind."""

    def __init__(self, real: Any) -> None:
        self.real = real

    def delete_vectors(self, **_: Any) -> None:
        return None

    def get_vectors(self, **kwargs: Any) -> Any:
        return self.real.get_vectors(**kwargs)


def test_verified_false_on_leftover(env: Env) -> None:
    report = env.run(vectors=NoDelete(env.vectors))
    assert report["verified"] is False
    assert report["checks"]["vectors_gone"] is False
    assert report["checks"]["table_empty"] is True
    key = report["report_key"]
    body = json.loads(env.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())
    assert body["verified"] is False


class FailOnce:
    def __init__(self, real: Any) -> None:
        self.real = real
        self.failed = False

    def delete_vectors(self, **kwargs: Any) -> Any:
        if not self.failed:
            self.failed = True
            raise RuntimeError("boom")
        return self.real.delete_vectors(**kwargs)

    def get_vectors(self, **kwargs: Any) -> Any:
        return self.real.get_vectors(**kwargs)


def test_rerun_after_vector_failure_finishes(env: Env) -> None:
    flaky = FailOnce(env.vectors)
    with pytest.raises(RuntimeError):
        env.run(vectors=flaky)
    # Users are gone, the table (and so the DOC items) is intact.
    assert env.users() == {u for u in env.users() if "acme-eu@" in u or u.startswith("g1@")}
    assert items_of(env.table, "acme")
    report = env.run(vectors=flaky)
    assert report["verified"] is True
    assert report["deleted"]["vectors"] == 5
    assert env.vector_keys(ALL_VECTOR_KEYS) == set(EU_VECTORS)


def test_rerun_after_table_failure_finishes(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    real = off._delete_items

    def partial(table: Any, items: list[dict[str, Any]]) -> None:
        real(table, items[:30])
        raise RuntimeError("boom")

    monkeypatch.setattr(off, "_delete_items", partial)
    with pytest.raises(RuntimeError):
        env.run()
    left = items_of(env.table, "acme")
    assert left
    monkeypatch.setattr(off, "_delete_items", real)
    report = env.run()
    assert report["verified"] is True
    assert items_of(env.table, "acme") == {}
    assert report["deleted"]["table_items"] == len(left)


def test_meta_is_deleted_last(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    real = off._delete_items
    calls: list[list[tuple[str, str]]] = []

    def spy(table: Any, items: list[dict[str, Any]]) -> None:
        calls.append([(i["PK"], i["SK"]) for i in items])
        real(table, items)

    monkeypatch.setattr(off, "_delete_items", spy)
    env.run()
    assert calls[-1] == [("TENANT#acme", "META")]
    assert ("TENANT#acme", "META") not in calls[0]


def test_unprocessed_items_are_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(off, "_sleep", slept.append)

    class Client:
        def __init__(self) -> None:
            self.calls: list[list[Any]] = []

        def batch_write_item(self, RequestItems: dict[str, list[Any]]) -> dict[str, Any]:  # noqa: N803
            requests = RequestItems["t"]
            self.calls.append(requests)
            if len(self.calls) == 1:
                return {"UnprocessedItems": {"t": requests[:2]}}
            return {}

    class Table:
        name = "t"
        meta = type("M", (), {})()

    fake = Table()
    fake.meta.client = Client()  # type: ignore[attr-defined]
    items = [{"PK": f"TENANT#a#{n}", "SK": "X"} for n in range(30)]
    off._delete_items(fake, items)
    assert slept and all(0 < w <= 5.0 for w in slept)
    sizes = [len(c) for c in fake.meta.client.calls]  # type: ignore[attr-defined]
    assert sizes == [25, 2, 5]


def test_handler_reads_env(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TABLE_NAME", "hr-agent")
    monkeypatch.setenv("USER_POOL_ID", env.pool)
    monkeypatch.setenv("BUNDLE_BUCKET", BUCKET)
    monkeypatch.setenv("VECTOR_BUCKET", VECTORS)
    monkeypatch.setenv("POLICY_INDEX", INDEX)
    monkeypatch.setenv("PROTECTED_TENANTS", " ACME, Globex ")
    refused = off.handler({"tenant_id": "acme", "confirm_tenant_id": "acme"}, None)
    assert refused["reason"] == off.REASON_PROTECTED
    monkeypatch.setenv("PROTECTED_TENANTS", "globex")
    done = off.handler({"tenant_id": "acme", "confirm_tenant_id": "acme"}, None)
    assert done["verified"] is True
    with pytest.raises(ValueError):
        off.handler({"tenant_id": "acme"}, None)


def test_foreign_group_members_are_kept_and_counted(env: Env) -> None:
    env.user("eu-in-acme@example.test", "acme-eu", "e001", group=False)
    env.cognito.admin_add_user_to_group(
        UserPoolId=env.pool, Username="eu-in-acme@example.test", GroupName="tenant-acme"
    )
    env.cognito.admin_create_user(UserPoolId=env.pool, Username="bare@example.test")
    env.cognito.admin_add_user_to_group(
        UserPoolId=env.pool, Username="bare@example.test", GroupName="tenant-acme"
    )
    report = env.run()
    assert report["skipped_foreign_users"] == 2
    assert report["deleted"]["cognito_users"] == 65
    assert {"eu-in-acme@example.test", "bare@example.test"} <= env.users()
    assert report["verified"] is True


def test_foreign_doc_ids_are_skipped(env: Env) -> None:
    env.table.put_item(
        Item={
            "PK": "TENANT#acme",
            "SK": "DOC#borrowed",
            "doc_id": "acme-eu/handbook",
            "chunk_count": 3,
        }
    )
    env.table.put_item(Item={"PK": "TENANT#acme", "SK": "DOC#nodoc", "chunk_count": 2})
    report = env.run()
    assert report["skipped_foreign_documents"] == 2
    assert report["deleted"]["vectors"] == 5
    assert report["vector_keys_checked"] == 5
    assert set(EU_VECTORS) <= env.vector_keys(ALL_VECTOR_KEYS)
    assert items_of(env.table, "acme") == {}


def test_every_version_and_delete_marker_is_deleted(env: Env) -> None:
    for body in (b"1", b"2"):
        env.s3.put_object(Bucket=BUCKET, Key="tenants/acme/employees.json", Body=body)
    env.s3.delete_object(Bucket=BUCKET, Key="tenants/acme/handbook.md")  # a delete marker
    eu_before = env.versions("tenants/acme-eu/")
    assert len(env.versions("tenants/acme/")) > 3
    report = env.run()
    assert env.versions("tenants/acme/") == []
    assert env.versions("tenants/acme-eu/") == eu_before
    assert report["deleted"]["s3_objects"] == 6
    assert report["checks"]["s3_prefix_empty"] is True


def test_version_listing_follows_pages() -> None:
    class S3:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def list_object_versions(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            if "KeyMarker" not in kwargs:
                return {
                    "Versions": [{"Key": "a", "VersionId": "1"}],
                    "IsTruncated": True,
                    "NextKeyMarker": "a",
                    "NextVersionIdMarker": "1",
                }
            return {"DeleteMarkers": [{"Key": "b", "VersionId": "2"}], "IsTruncated": False}

    fake = S3()
    assert off._s3_versions(fake, "b", "tenants/x/") == [
        {"Key": "a", "VersionId": "1"},
        {"Key": "b", "VersionId": "2"},
    ]
    assert fake.calls[1]["VersionIdMarker"] == "1"


def test_scan_follows_pages() -> None:
    class Table:
        def __init__(self) -> None:
            self.calls = 0

        def scan(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            if "ExclusiveStartKey" not in kwargs:
                assert kwargs["ConsistentRead"] is True
                return {"Items": [{"PK": "TENANT#a", "SK": "1"}], "LastEvaluatedKey": {"PK": "x"}}
            return {"Items": [{"PK": "TENANT#a", "SK": "2"}]}

    assert len(off._scan(Table(), "a")) == 2


def test_unknown_partitions_count_as_other(env: Env) -> None:
    env.table.put_item(Item={"PK": "TENANT#acme#WEIRD#x", "SK": "Y"})
    env.table.put_item(Item={"PK": "TENANT#acme", "SK": "ODD#1"})
    report = env.run()
    assert report["deleted"]["table_items_by_kind"]["other"] == 2
    assert report["verified"] is True


@pytest.mark.parametrize("protected", [frozenset(), frozenset({"acme"})])
def test_missing_or_matching_protected_list_refuses(env: Env, protected: frozenset[str]) -> None:
    before = env.snapshot(("acme", "acme-eu"))
    cfg = Config(env.pool, BUCKET, VECTORS, INDEX, protected)
    report = env.run(cfg=cfg)
    want = off.REASON_PROTECTED_MISSING if not protected else off.REASON_PROTECTED
    assert report["reason"] == want
    assert env.snapshot(("acme", "acme-eu")) == before


def test_handler_without_protected_env_refuses(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (
        ("TABLE_NAME", "hr-agent"),
        ("USER_POOL_ID", env.pool),
        ("BUNDLE_BUCKET", BUCKET),
        ("VECTOR_BUCKET", VECTORS),
        ("POLICY_INDEX", INDEX),
    ):
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("PROTECTED_TENANTS", raising=False)
    event = {"tenant_id": "acme", "confirm_tenant_id": "acme"}
    assert off.handler(event, None)["reason"] == "protected_list_missing"
    monkeypatch.setenv("PROTECTED_TENANTS", " ")
    assert off.handler(event, None)["reason"] == "protected_list_missing"


def test_backoff_grows_and_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(off, "_sleep", slept.append)

    class Client:
        def batch_write_item(self, RequestItems: dict[str, list[Any]]) -> dict[str, Any]:  # noqa: N803
            return {"UnprocessedItems": RequestItems}

    class Table:
        name = "t"
        meta = type("M", (), {"client": Client()})()

    with pytest.raises(RuntimeError):
        off._delete_items(Table(), [{"PK": "TENANT#a", "SK": "X"}])
    assert len(slept) == 7
    assert slept[-1] > slept[0] and max(slept) <= 5.0


def test_unknown_tenant_is_not_found_and_writes_no_report(env: Env) -> None:
    report = env.run("nosuchco")
    assert report["status"] == "not_found"
    assert report["verified"] is True
    assert "report_key" not in report
    listed = env.s3.list_objects_v2(Bucket=BUCKET, Prefix="offboarding-reports/nosuchco/")
    assert listed.get("KeyCount", 0) == 0


def test_rerun_of_a_finished_tenant_is_not_found(env: Env) -> None:
    assert env.run()["status"] == "offboarded"
    assert env.run()["status"] == "not_found"


def test_counts_are_logged_when_the_report_write_fails(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    class BrokenPut:
        def __init__(self, real: Any) -> None:
            self.real = real

        def put_object(self, **_: Any) -> None:
            raise RuntimeError("kms denied")

        def __getattr__(self, name: str) -> Any:
            return getattr(self.real, name)

    with caplog.at_level("INFO"), pytest.raises(RuntimeError, match="kms denied"):
        env.run(s3=BrokenPut(env.s3))
    logged = [
        r.getMessage() for r in caplog.records if "tenant_report_write_failed" in r.getMessage()
    ]
    assert len(logged) == 1
    event = json.loads(logged[0])
    assert event["deleted"]["cognito_users"] > 0
    assert event["checks"]["table_empty"] is True
    assert not any(e in logged[0] for e in EMAILS)
