import os
import threading

import psycopg

from dotenv import load_dotenv
from psycopg_pool import ConnectionPool


load_dotenv()


# 연결을 빌리거나 재접속할 때 기다리는 최대 시간(초)
POOL_TIMEOUT = 5


def connection_options() -> dict:

    return {
        "host": "127.0.0.1",
        "port": os.getenv("POSTGRES_PORT"),
        "dbname": os.getenv("POSTGRES_DB"),
        "user": os.getenv("POSTGRES_USER"),
        "password": os.getenv("POSTGRES_PASSWORD"),
        "connect_timeout": 5,
    }


# 풀을 거치지 않는 연결. 측정과 테스트에 사용한다.
def get_connection():

    return psycopg.connect(**connection_options())


# ===== 오류 구분 =====

# 잠시 뒤 다시 하면 성공할 수 있는 오류 코드
TRANSIENT_SQLSTATES = {
    "40001",  # 직렬화 실패
    "40P01",  # 교착 상태
    "53300",  # 연결 수 초과
    "57P01",  # 관리자가 연결 종료
    "57P02",  # DB 비정상 종료
    "57P03",  # DB 시작 또는 종료 중
}


def is_transient(error: Exception) -> bool:

    # 디스크 부족이나 비밀번호 오류도 OperationalError라 코드까지 확인한다.
    if not isinstance(error, psycopg.OperationalError):
        return False

    # 코드가 없으면 서버 응답 없이 끊겼거나 풀에서 연결을 빌리지 못한 것이다.
    return (
        error.sqlstate is None
        or error.sqlstate.startswith("08")
        or error.sqlstate in TRANSIENT_SQLSTATES
    )


# ===== 커넥션 풀 =====

# 프로세스마다 하나만 연다.
_pool: ConnectionPool | None = None

_pool_lock = threading.Lock()


def create_pool(size: int) -> ConnectionPool:

    # 끊긴 연결을 하나 발견하면 나머지도 끊겼을 수 있어 모두 교체한다.
    # 하나씩 확인하면 재시도 간격이 늘어나 대기 시간을 넘길 수 있다.
    def check(conn) -> None:

        try:
            ConnectionPool.check_connection(conn)
        except Exception:
            pool.drain()
            raise

    pool = ConnectionPool(
        kwargs=connection_options(),
        min_size=size,
        max_size=size,
        open=False,
        check=check,
        timeout=POOL_TIMEOUT,
        # 길면 재시도 간격도 늘어나 DB가 돌아온 뒤 복구가 늦어진다.
        reconnect_timeout=POOL_TIMEOUT,
    )

    # DB가 꺼져 있어도 프로세스는 시작하도록 연결을 기다리지 않는다.
    pool.open()

    return pool


def open_pool(size: int) -> None:

    global _pool

    with _pool_lock:

        if _pool is not None:
            raise RuntimeError("Connection pool already open")

        _pool = create_pool(size)


def close_pool() -> None:

    global _pool

    with _pool_lock:

        pool, _pool = _pool, None

    if pool is not None:
        pool.close()


# with가 끝나면 커밋(예외면 롤백)하고 연결을 풀에 반납한다.
def pooled_connection():

    global _pool

    with _pool_lock:

        # CLI처럼 풀을 열지 않은 프로세스는 처음 사용할 때 1개로 연다.
        if _pool is None:
            _pool = create_pool(1)

        pool = _pool

    return pool.connection()


if __name__ == "__main__":

    with get_connection() as conn:

        with conn.cursor() as cursor:

            cursor.execute("""
                SELECT current_database(), current_user, version()
            """)

            result = cursor.fetchone()

            print(result)