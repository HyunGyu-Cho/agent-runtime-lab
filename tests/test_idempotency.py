import json

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest

from app.auth import create_key
from app.storage.database import close_pool, open_pool
from app.storage.run_repository import create_run, get_run

from conftest import query, request, running_api, work_once


# 요청을 보내고 (상태 코드, 응답)을 돌려준다.
def submit(port, key, idempotency_key=None, service="payment"):

    extra = (
        {} if idempotency_key is None
        else {"Idempotency-Key": idempotency_key}
    )

    status, _, body = request(
        port, "POST", "/runs", {"service": service}, key, extra=extra
    )

    return status, json.loads(body)


def counts():

    [row] = query(
        "SELECT (SELECT COUNT(*) FROM runs) AS runs,"
        " (SELECT COUNT(*) FROM jobs) AS jobs"
    )

    return row["runs"], row["jobs"]


def test_same_key_creates_one_run(db, api_keys, monkeypatch):

    monkeypatch.setenv("APPROVAL_LAB", "0")

    key = api_keys["requester"]

    with running_api() as port:

        status, first = submit(port, key, "order-1")

        assert (status, first["status"]) == (202, "QUEUED")

        assert submit(port, key, "order-1") == (202, first)

        work_once()

        # 끝난 뒤에 다시 보내도 새로 만들지 않고 현재 상태를 알려 준다.
        assert submit(port, key, "order-1") == (
            202, {**first, "status": "COMPLETED"}
        )

    assert counts() == (1, 1)

    assert work_once() is None


def test_same_key_with_another_service_is_rejected(db, api_keys):

    key = api_keys["requester"]

    with running_api() as port:

        _, first = submit(port, key, "order-1")

        assert submit(port, key, "order-1", "order")[0] == 422

    assert counts() == (1, 1)

    assert get_run(first["run_id"])["service"] == "payment"


def test_other_requester_can_use_the_same_key(db, api_keys, keys_path):

    other = create_key("park", "requester", keys_path)

    with running_api() as port:

        runs = [
            submit(port, key, "order-1")
            for key in (api_keys["requester"], other)
        ]

    assert [status for status, _ in runs] == [202, 202]

    assert runs[0][1]["run_id"] != runs[1][1]["run_id"]

    assert counts() == (2, 2)


def test_requests_without_a_key_create_separate_runs(db, api_keys):

    with running_api() as port:

        for _ in range(2):
            assert submit(port, api_keys["requester"])[0] == 202

        # 빈 키와 너무 긴 키는 무시하지 않고 거부한다.
        for bad in ("", "x" * 256):
            assert submit(port, api_keys["requester"], bad)[0] == 422

    assert counts() == (2, 2)


# 연결을 20개 열어 같은 요청이 DB에서 실제로 겹치게 한다.
def test_concurrent_requests_with_the_same_key_create_one_run(db):

    open_pool(20)

    barrier = Barrier(20)

    def create(_):

        barrier.wait(timeout=10)

        return create_run("payment", "lee", "order-1")["id"]

    try:

        with ThreadPoolExecutor(20) as executor:
            ids = set(executor.map(create, range(20)))

        assert len(ids) == 1

        assert counts() == (1, 1)

    finally:
        close_pool()


# 요청자가 없으면 중복을 막을 수 없으므로 저장하지 않는다.
def test_key_without_a_requester_is_not_saved(db):

    with pytest.raises(psycopg.errors.CheckViolation):
        create_run("payment", None, "order-1")

    assert counts() == (0, 0)
