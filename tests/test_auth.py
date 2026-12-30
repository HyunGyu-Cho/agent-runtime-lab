import asyncio
import json
import os
import stat
import subprocess
import sys
import time

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials

from app.api import app
from app.auth import ApiKeyError, authorize, create_key, hash_key, load_keys
from app.storage.database import get_connection
from app.storage.run_repository import get_run

from conftest import (
    ROOT,
    query,
    request,
    request_ticket_approval,
    running_api,
    wait_until,
    work_once,
)


# API마다 쓸 수 있는 역할. 새 API를 추가하면 여기에도 적어야 통과한다.
ALLOWED = {
    ("POST", "/runs"): {"requester"},
    ("GET", "/runs/{run_id}"): {"requester", "approver"},
    ("GET", "/approvals/{approval_id}"): {"approver"},
    ("POST", "/approvals/{approval_id}/approve"): {"approver"},
    ("POST", "/approvals/{approval_id}/reject"): {"approver"},
}

BODIES = {
    "/runs": {"service": "payment"},
    "/approvals/{approval_id}/approve": {},
    "/approvals/{approval_id}/reject": {"rejection_reason": "not needed"},
}

SUCCESS = {"/runs": 202}

# API 모양만 보이고 데이터는 없어 인증 없이 둔다.
OPEN_PATHS = {
    "/health", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc",
}


def snapshot():

    return [
        query(f"SELECT * FROM {table} ORDER BY id")
        for table in ("runs", "jobs", "approvals", "tickets")
    ]


def protected_routes():

    return {
        (method, route.path)
        for route in app.routes if route.path not in OPEN_PATHS
        for method in route.methods
    }


def call(port, method, path, run_id, approval_id, **credentials):

    url = path.format(run_id=run_id, approval_id=approval_id)

    return request(port, method, url, BODIES.get(path), **credentials)


# ===== C1. 키가 없거나 틀린 요청 =====

def test_every_api_is_listed():

    assert protected_routes() == set(ALLOWED)


def test_requests_without_a_valid_key_are_rejected(db, api_keys):

    run_id, approval = request_ticket_approval()

    before = snapshot()

    key = api_keys["approver"]

    rejected = [
        {},
        {"key": "wrong"},
        {"key": key + "x"},
        # 파일이 새어 나가도 해시로는 쓸 수 없다.
        {"key": hash_key(key)},
        {"authorization": f"Basic {key}"},
        {"authorization": key},
        {"authorization": "Bearer"},
        {"authorization": "Bearer \xe9"},
    ]

    with running_api() as port:

        for method, path in protected_routes():

            for credentials in rejected:

                status, headers, body = call(
                    port, method, path, run_id, approval["id"], **credentials
                )

                assert status == 401, (method, path, credentials)

                assert headers["WWW-Authenticate"] == "Bearer"

                assert json.loads(body) == {"detail": "Unauthorized"}

        # 값이 틀린 요청도 무엇이 틀렸는지 알려 주지 않는다.
        assert request(port, "GET", "/runs/not-a-uuid")[0] == 401

        assert request(port, "POST", "/runs", {})[0] == 401

        assert request(port, "GET", "/health")[0] == 200

    assert snapshot() == before


# 하나뿐인 DB 연결을 다른 요청이 쓰고 있어도 기다리지 않고 거부한다.
def test_rejected_requests_do_not_wait_for_a_connection(db, api_keys):

    post = ("POST", "/runs", {"service": "payment"})

    with running_api() as port, ThreadPoolExecutor(1) as executor:

        with get_connection() as blocker:

            blocker.execute("LOCK TABLE runs IN ACCESS EXCLUSIVE MODE")

            first = executor.submit(
                request, port, *post, api_keys["requester"]
            )

            wait_until(lambda: query(
                "SELECT 1 FROM pg_locks WHERE NOT granted"
                " AND database = (SELECT oid FROM pg_database"
                "                 WHERE datname = current_database())"
            ))

            started = time.monotonic()

            assert request(port, *post)[0] == 401

            assert request(port, *post, api_keys["approver"])[0] == 403

            # 연결을 기다렸다면 5초 뒤 503이 나온다.
            assert time.monotonic() - started < 2

        assert first.result(timeout=5)[0] == 202


# ===== C2. 역할 =====

def test_each_role_can_use_only_its_apis(db, api_keys):

    # POST /runs가 만든 작업과 섞이지 않게 먼저 만든다.
    targets = iter([
        request_ticket_approval() for _ in range(len(ALLOWED) * len(api_keys))
    ])

    with running_api() as port:

        for (method, path), allowed in ALLOWED.items():

            for role, key in api_keys.items():

                run_id, approval = next(targets)

                before = snapshot()

                status, _, body = call(
                    port, method, path, run_id, approval["id"], key=key
                )

                if role in allowed:

                    assert status == SUCCESS.get(path, 200), (path, role)

                else:

                    assert status == 403, (path, role)

                    assert json.loads(body) == {"detail": "Forbidden"}

                    assert snapshot() == before


# 역할을 지정하지 않은 API는 올바른 키로도 쓸 수 없다.
def test_api_without_roles_is_closed(api_keys):

    def forgotten():
        pass

    fake = Request({
        "type": "http",
        "headers": [],
        "route": SimpleNamespace(endpoint=forgotten),
        "app": SimpleNamespace(state=SimpleNamespace(api_keys=load_keys())),
    })

    for key in api_keys.values():

        credentials = HTTPAuthorizationCredentials(
            scheme="Bearer", credentials=key
        )

        with pytest.raises(HTTPException) as error:
            asyncio.run(authorize(fake, credentials))

        assert error.value.status_code == 403


def test_authorization_is_applied_to_the_whole_app():

    for route in app.routes:

        if isinstance(route, APIRoute):

            assert authorize in [d.dependency for d in route.dependencies]


# ===== C3. 승인자 이름 =====

@pytest.mark.parametrize("decision, status, body", [
    ("approve", "APPROVED", {}),
    ("reject", "REJECTED", {"rejection_reason": "not needed"}),
])
def test_decided_by_comes_from_the_key(db, api_keys, decision, status, body):

    _, approval = request_ticket_approval()

    before = snapshot()

    url = f"/approvals/{approval['id']}/{decision}"

    key = api_keys["approver"]

    with running_api() as port:

        forged = {**body, "decided_by": "ceo"}

        assert request(port, "POST", url, forged, key)[0] == 422

        assert snapshot() == before

        assert request(port, "POST", url, body, key)[0] == 200

    assert query("SELECT status, decided_by FROM approvals") == [
        {"status": status, "decided_by": "kim"}
    ]


# ===== C4. 잘못된 키 파일 =====

VALID = {"name": "kim", "role": "approver", "key_sha256": hash_key("a")}

BAD_FILES = {
    "missing": None,
    "empty": "",
    "broken": '[{"name": "kim"',
    "no-keys": "[]",
    "not-a-list": json.dumps(VALID),
    "missing-field": json.dumps([{"name": "kim", "role": "approver"}]),
    "extra-field": json.dumps([{**VALID, "admin": True}]),
    "unknown-role": json.dumps([{**VALID, "role": "admin"}]),
    "raw-key": json.dumps([{**VALID, "key_sha256": "raw-secret"}]),
    "blank-name": json.dumps([{**VALID, "name": " "}]),
    "number-name": json.dumps([{**VALID, "name": 1}]),
    "same-name": json.dumps([VALID, {**VALID, "key_sha256": hash_key("c")}]),
    "same-key": json.dumps([VALID, {**VALID, "name": "lee"}]),
}


@pytest.mark.parametrize("content", BAD_FILES.values(), ids=BAD_FILES)
def test_bad_key_file_is_rejected(keys_path, content):

    if content is not None:
        keys_path.write_text(content)

    with pytest.raises(ApiKeyError) as error:
        load_keys()

    # 원문을 잘못 적었을 때 오류로 새지 않는다.
    assert "raw-secret" not in str(error.value)


@pytest.mark.parametrize(
    "case", ["missing", "empty", "broken", "unknown-role", "same-name"]
)
def test_api_does_not_start_with_a_bad_key_file(keys_path, case):

    if BAD_FILES[case] is not None:
        keys_path.write_text(BAD_FILES[case])

    # 시작해 버리면 끝나지 않으므로 시간 초과로 실패한다.
    result = subprocess.run(
        [sys.executable, "-m", "uvicorn", "app.api:app",
         "--host", "127.0.0.1", "--port", "0"],
        cwd=ROOT, env=os.environ.copy(), capture_output=True, text=True,
        timeout=15,
    )

    assert result.returncode != 0

    assert "ApiKeyError" in result.stderr


# ===== C5. 키 원문 =====

def issue(*args):

    return subprocess.run(
        [sys.executable, "-m", "app.auth", "create", *args],
        cwd=ROOT, env=os.environ.copy(), capture_output=True, text=True,
        timeout=15,
    )


def test_issued_key_is_shown_once_and_stored_as_a_hash(keys_path):

    result = issue("kim", "approver")

    assert result.returncode == 0, result.stderr

    key = result.stdout.strip()

    assert len(key) == 43

    assert key not in result.stderr

    content = keys_path.read_text()

    assert key not in content

    assert json.loads(content) == [
        {"name": "kim", "role": "approver", "key_sha256": hash_key(key)}
    ]

    assert stat.S_IMODE(keys_path.stat().st_mode) == 0o600

    # 임시 파일이 남지 않는다.
    assert list(keys_path.parent.iterdir()) == [keys_path]


def test_existing_key_is_not_overwritten(keys_path):

    create_key("kim", "approver", keys_path)

    before = keys_path.read_text()

    result = issue("kim", "approver")

    assert (result.returncode, result.stdout) == (1, "")

    assert keys_path.read_text() == before

    # 같은 사람에게 다른 역할의 키는 줄 수 있다.
    assert issue("kim", "requester").returncode == 0

    assert [(key.name, key.role) for key in load_keys()] == [
        ("kim", "approver"), ("kim", "requester"),
    ]


# 손으로 고치다 깨진 파일을 새 파일로 덮어쓰지 않는다.
def test_broken_file_is_not_overwritten(keys_path):

    keys_path.write_text("[{")

    assert issue("kim", "approver").returncode == 1

    assert keys_path.read_text() == "[{"


def test_api_output_does_not_contain_keys(db, api_keys, tmp_path):

    _, approval = request_ticket_approval()

    url = f"/approvals/{approval['id']}/approve"

    wrong = "wrong-key-to-find"

    log = tmp_path / "api.log"

    with open(log, "w") as output, running_api(output) as port:

        responses = [
            request(port, "POST", url, body, key)
            for body, key in [
                ({}, wrong),
                ({}, api_keys["requester"]),
                ({"decided_by": "ceo"}, api_keys["approver"]),
                ({}, api_keys["approver"]),
                ({}, api_keys["approver"]),
            ]
        ]

    assert [r[0] for r in responses] == [401, 403, 422, 200, 409]

    text = log.read_text() + "".join(
        f"{headers}{body}" for _, headers, body in responses
    )

    # 로그가 실제로 남았는지 먼저 확인한다.
    assert url in text

    for key in (wrong, *api_keys.values()):

        assert key not in text

        assert hash_key(key) not in text


# ===== C6. 키 없애기 =====

def test_removed_key_stops_working_after_restart(db, api_keys, keys_path):

    run_id, _ = request_ticket_approval()

    def statuses():

        with running_api() as port:

            return {
                role: request(port, "GET", f"/runs/{run_id}", key=key)[0]
                for role, key in api_keys.items()
            }

    assert statuses() == {"requester": 200, "approver": 200}

    keys_path.write_text(json.dumps([
        key for key in json.loads(keys_path.read_text())
        if key["name"] != "lee"
    ]))

    assert statuses() == {"requester": 401, "approver": 200}


# ===== T-016. 자기 요청은 승인하지 못한다 =====

def test_requester_cannot_approve_own_run(db, api_keys, keys_path):

    # 요청자 lee에게 승인자 키도 준다.
    own_key = create_key("lee", "approver", keys_path)

    with running_api() as port:

        status, _, body = request(
            port, "POST", "/runs", {"service": "payment"},
            api_keys["requester"],
        )

        assert status == 202

        run_id = json.loads(body)["run_id"]

        assert get_run(run_id)["requested_by"] == "lee"

        work_once("worker-a")

        [approval] = query("SELECT * FROM approvals")

        url = f"/approvals/{approval['id']}/approve"

        before = snapshot()

        status, _, body = request(port, "POST", url, {}, own_key)

        assert (status, json.loads(body)) == (
            403, {"detail": "Cannot approve own request"}
        )

        assert snapshot() == before

        assert work_once("worker-b") is None

        # 막힌 뒤에도 다른 사람은 승인할 수 있다.
        assert request(
            port, "POST", url, {}, api_keys["approver"]
        )[0] == 200

    work_once("worker-b")

    assert get_run(run_id)["status"] == "COMPLETED"

    assert len(query("SELECT * FROM tickets")) == 1


def test_requester_can_reject_own_run(db, api_keys, keys_path):

    own_key = create_key("lee", "approver", keys_path)

    run_id, approval = request_ticket_approval("lee")

    with running_api() as port:

        assert request(
            port, "POST", f"/approvals/{approval['id']}/reject",
            {"rejection_reason": "not needed"}, own_key,
        )[0] == 200

    assert get_run(run_id)["status"] == "CANCELLED"
