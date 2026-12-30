"""API 키를 발급하고 확인한다. 파일에는 키 원문 대신 SHA-256 해시만 저장한다.

uv run python -m app.auth create <이름> <requester|approver>
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile

from dataclasses import asdict, dataclass
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer


load_dotenv()


ROLES = ("requester", "approver")

DEFAULT_KEYS_FILE = Path(__file__).resolve().parents[1] / ".env.api-keys"


# 파일 내용은 넣지 않고 몇 번째 항목이 왜 잘못됐는지만 알린다.
class ApiKeyError(RuntimeError):
    pass


@dataclass(frozen=True)
class ApiKey:

    name: str
    role: str
    key_sha256: str


# ===== 키 파일 =====

def keys_file() -> Path:

    return Path(os.getenv("API_KEYS_FILE") or DEFAULT_KEYS_FILE)


def hash_key(key: str) -> str:

    return hashlib.sha256(key.encode()).hexdigest()


def check_keys(keys: list[ApiKey]) -> None:

    for number, key in enumerate(keys, 1):

        if not all(isinstance(value, str) for value in asdict(key).values()):
            raise ApiKeyError(f"API 키 {number}번: 값이 문자열이 아닙니다")

        if (
            not key.name
            or key.name != key.name.strip()
            or not key.name.isprintable()
        ):
            raise ApiKeyError(f"API 키 {number}번: 이름이 잘못됐습니다")

        if key.role not in ROLES:
            raise ApiKeyError(
                f"API 키 {number}번: 역할은 {', '.join(ROLES)} 중 하나입니다"
            )

        if not re.fullmatch(r"[0-9a-f]{64}", key.key_sha256):
            raise ApiKeyError(f"API 키 {number}번: 해시가 잘못됐습니다")

    # 이름은 사람을 뜻한다. 한 사람은 역할마다 키를 하나씩 가질 수 있다.
    if len({(key.name, key.role) for key in keys}) != len(keys):
        raise ApiKeyError("이름과 역할이 같은 API 키가 이미 있습니다")

    if len({key.key_sha256 for key in keys}) != len(keys):
        raise ApiKeyError("같은 API 키가 두 번 등록됐습니다")


def read_keys(path: Path) -> list[ApiKey]:

    # 원래 오류에는 파일 내용이 담길 수 있어 연결하지 않는다.
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ApiKeyError(
            f"API 키 파일을 읽을 수 없습니다: {path} ({error.strerror})"
        ) from None
    except ValueError:
        raise ApiKeyError(f"API 키 파일이 JSON이 아닙니다: {path}") from None

    try:
        keys = [ApiKey(**entry) for entry in entries]
    except TypeError:
        raise ApiKeyError(f"API 키 파일의 형식이 잘못됐습니다: {path}") from None

    check_keys(keys)

    return keys


# API가 시작할 때 한 번 읽는다. 키가 없으면 인증 없이 여는 대신 멈춘다.
def load_keys() -> list[ApiKey]:

    path = keys_file()

    keys = read_keys(path)

    if not keys:
        raise ApiKeyError(f"등록된 API 키가 없습니다: {path}")

    return keys


# 새 키를 등록하고 원문을 돌려준다. 원문은 다시 확인할 수 없다.
def create_key(name: str, role: str, path: Path) -> str:

    keys = read_keys(path) if path.exists() else []

    raw = secrets.token_urlsafe(32)

    keys.append(ApiKey(name, role, hash_key(raw)))

    # 이름과 역할이 같은 키가 이미 있으면 여기서 거부한다.
    check_keys(keys)

    content = json.dumps(
        [asdict(key) for key in keys], ensure_ascii=False, indent=2
    )

    # 쓰다가 멈춰도 기존 키가 남도록 새 파일(권한 600)을 만들어 바꾼다.
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=".env.api-keys."
    )

    try:

        with open(descriptor, "w", encoding="utf-8") as file:
            file.write(content + "\n")

        os.replace(temporary, path)

    except BaseException:

        os.unlink(temporary)

        raise

    return raw


# ===== 요청 확인 =====

# 인증 없이 여는 API
def public(endpoint):

    endpoint.api_roles = None

    return endpoint


# 이 역할의 키만 쓸 수 있는 API
def allow(*roles: str):

    def mark(endpoint):

        endpoint.api_roles = roles

        return endpoint

    return mark


bearer = HTTPBearer(auto_error=False)


# DB를 쓰기 전에 끝난다. async라 DB를 기다리는 요청이 스레드를 다 써도 막히지 않는다.
async def authorize(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> ApiKey | None:

    # 표시를 빠뜨린 API는 어떤 역할도 허용하지 않는다.
    roles = getattr(request.scope["route"].endpoint, "api_roles", ())

    if roles is None:
        return None

    found = None

    if credentials is not None:

        received = hash_key(credentials.credentials)

        for key in request.app.state.api_keys:

            if hmac.compare_digest(received, key.key_sha256):
                found = key

    if found is None:

        raise HTTPException(
            status_code=401,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if found.role not in roles:

        raise HTTPException(status_code=403, detail="Forbidden")

    return found


def main() -> None:

    parser = argparse.ArgumentParser(prog="python -m app.auth")

    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create", help="키 발급")
    create.add_argument("name")
    create.add_argument("role", choices=ROLES)

    args = parser.parse_args()

    path = keys_file()

    try:
        raw = create_key(args.name, args.role, path)
    except (ApiKeyError, OSError) as error:
        sys.exit(f"발급하지 못했습니다. {error}")

    # 키만 stdout에 내보내 파일로 바로 저장할 수 있게 한다.
    print(raw)

    print(
        f"{path}에 등록했습니다. 키는 다시 볼 수 없습니다."
        " API를 다시 켜면 적용됩니다.",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
