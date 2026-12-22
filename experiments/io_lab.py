import argparse
import asyncio
import os
import resource
import socket
import sys
import threading
import time

from concurrent.futures import ThreadPoolExecutor


# 공통 실험 설정
HOST = "127.0.0.1"
MODES = ("serial", "immediate", "batch", "async")
REQUESTS = range(1, 11)


# ============================================================
# 1. 단일 스레드 + 동기 블로킹
# ============================================================

def serial(fetch):

    for i in REQUESTS:

        fetch(i)


# ============================================================
# 2. Thread Pool + 작업 제출 직후 결과 대기
# ============================================================

def immediate(fetch, limit):

    with ThreadPoolExecutor(max_workers=limit) as pool:

        for i in REQUESTS:

            future = pool.submit(fetch, i)

            future.result()


# ============================================================
# 3. Thread Pool + 전체 작업 제출 후 결과 수집
# ============================================================

def batch(fetch, limit):

    with ThreadPoolExecutor(max_workers=limit) as pool:

        futures = [
            pool.submit(fetch, i)
            for i in REQUESTS
        ]

        for future in futures:

            future.result()


# ============================================================
# 4. asyncio + 비동기 논블로킹
# ============================================================

async def concurrent_io(fetch, limit):

    slots = asyncio.Semaphore(limit)

    async def one(i):

        async with slots:

            await fetch(i)

    await asyncio.gather(
        *(one(i) for i in REQUESTS)
    )


# ============================================================
# 5. HTTP 요청 생성
# ============================================================

def request(i):

    return (
        f"GET /{i} HTTP/1.0\r\n"
        f"Host: localhost\r\n"
        f"\r\n"
    ).encode()


# ============================================================
# 6. HTTP 응답 검증
# ============================================================

def check(data, i):

    if (
        not data.startswith(b"HTTP/1.0 200 ")
        or data.partition(b"\r\n\r\n")[2] != str(i).encode()
    ):

        raise RuntimeError(f"잘못된 응답 #{i}")


# ============================================================
# 7. 클라이언트 실행 및 성능 측정
# ============================================================

def measure(mode, port, limit, delay):

    lock = threading.Lock()

    # 요청을 수행한 스레드 ID 저장
    tids = set()

    # 현재 실행 중인 요청 수
    active = 0

    # 최대 동시 실행 요청 수
    peak = 0

    # 완료된 요청 수
    done = 0


    # --------------------------------------------------------
    # 실행 상태 기록
    # --------------------------------------------------------

    def trace(i, event):

        nonlocal active, peak, done

        with lock:

            tid = threading.get_native_id()

            tids.add(tid)

            if event == "START":

                active += 1
                peak = max(active, peak)

            else:

                active -= 1
                done += 1

            print(
                f"{time.perf_counter() - start:6.2f}s  "
                f"{event:5}  "
                f"#{i:02}  "
                f"TID={tid}  "
                f"진행 중={active}",
                flush=True
            )


    # --------------------------------------------------------
    # 동기 블로킹 HTTP 요청
    # --------------------------------------------------------

    def fetch(i):

        trace(i, "START")

        with socket.create_connection(
            (HOST, port),
            timeout=delay + 5
        ) as sock:

            sock.sendall(request(i))

            with sock.makefile("rb") as stream:

                check(stream.read(), i)

        trace(i, "END")


    # --------------------------------------------------------
    # 비동기 논블로킹 HTTP 요청
    # --------------------------------------------------------

    async def fetch_async(i):

        trace(i, "START")

        async with asyncio.timeout(delay + 5):

            reader, writer = await asyncio.open_connection(
                HOST,
                port
            )

            try:

                writer.write(request(i))

                await writer.drain()

                check(await reader.read(), i)

            finally:

                writer.close()

                await writer.wait_closed()

        trace(i, "END")


    # --------------------------------------------------------
    # 프로세스 및 메인 스레드 정보 출력
    # --------------------------------------------------------

    print(
        f"\n[{mode}] "
        f"PID={os.getpid()}  "
        f"main TID={threading.get_native_id()}",
        flush=True
    )


    # --------------------------------------------------------
    # 시간 측정 시작
    # --------------------------------------------------------

    start = time.perf_counter()

    cpu_start = time.process_time()


    # --------------------------------------------------------
    # 실행 방식 선택
    # --------------------------------------------------------

    if mode == "serial":

        serial(fetch)

    elif mode == "immediate":

        immediate(fetch, limit)

    elif mode == "batch":

        batch(fetch, limit)

    else:

        asyncio.run(
            concurrent_io(fetch_async, limit)
        )


    # --------------------------------------------------------
    # 실행 결과 측정
    # --------------------------------------------------------

    elapsed = time.perf_counter() - start

    cpu = time.process_time() - cpu_start

    rss = (
        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        / 1024
    )


    # 모든 요청이 정상적으로 완료됐는지 검증
    assert done == len(REQUESTS) and active == 0


    # --------------------------------------------------------
    # 측정 결과 출력
    # --------------------------------------------------------

    print(
        f"{mode:10} "
        f"{elapsed:7.3f} "
        f"{cpu * 1000:9.2f} "
        f"{100 * cpu / elapsed:7.2f} "
        f"{rss:9.2f} "
        f"{len(tids):6} "
        f"{peak:6} "
        f"{done:4}"
    )


# ============================================================
# 8. 로컬 HTTP 서버 및 전체 실험 관리
# ============================================================

async def lab(args):

    # --------------------------------------------------------
    # 모의 외부 API 서버
    # --------------------------------------------------------

    async def serve(reader, writer):

        try:

            async with asyncio.timeout(5):

                header = await reader.readuntil(b"\r\n\r\n")

            route = header.split(b" ")[1]

            if route not in [
                f"/{i}".encode() for i in REQUESTS
            ]:

                return

            # 외부 API 응답 지연 모사
            await asyncio.sleep(args.delay)

            body = route[1:]

            writer.write(
                (
                    f"HTTP/1.0 200 OK\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"\r\n"
                ).encode() + body
            )

            await writer.drain()

        finally:

            writer.close()

            await writer.wait_closed()


    # --------------------------------------------------------
    # HTTP 서버 실행
    # --------------------------------------------------------

    server = await asyncio.start_server(
        serve,
        HOST,
        0
    )

    port = server.sockets[0].getsockname()[1]

    print(
        f"로컬 HTTP 서버 PID={os.getpid()}  "
        f"요청 10건 · "
        f"지연 {args.delay}초 · "
        f"동시 실행 한도 {args.limit}",
        flush=True
    )

    rows = []


    # --------------------------------------------------------
    # 각 실험을 독립적인 자식 프로세스에서 실행
    # --------------------------------------------------------

    async with server:

        for mode in MODES if args.mode == "all" else [args.mode]:

            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                __file__,
                "--mode",
                mode,
                "--port",
                str(port),
                "--delay",
                str(args.delay),
                "--limit",
                str(args.limit),
                stdout=asyncio.subprocess.PIPE
            )

            async for line in proc.stdout:

                text = line.decode().rstrip()

                if text.startswith(mode + " "):

                    rows.append(text)

                else:

                    print(text, flush=True)

            if await proc.wait():

                raise RuntimeError(f"{mode} 실패")


    # --------------------------------------------------------
    # 전체 실험 결과 출력
    # --------------------------------------------------------

    print(
        "\nmode        wall(s)   CPU(ms)    CPU%  "
        "RSS(MiB)   TIDs   peak   OK"
    )

    print("\n".join(rows))

    print(
        "TIDs = 요청을 수행한 스레드 수 "
        "| peak = 동시에 진행된 최대 요청 수"
    )

    print(
        "CPU% = 코어 1개 기준 평균 "
        "| RSS = 클라이언트 프로세스 최대 상주 메모리"
    )


# ============================================================
# 9. 프로그램 진입점
# ============================================================

if __name__ == "__main__":

    parser = argparse.ArgumentParser(
        description="로컬 I/O 동시성 비교"
    )

    parser.add_argument(
        "--mode",
        choices=("all", *MODES),
        default="all"
    )

    parser.add_argument(
        "--limit",
        type=int,
        choices=range(1, 11),
        default=10
    )

    parser.add_argument(
        "--delay",
        type=float,
        default=3
    )

    parser.add_argument(
        "--port",
        type=int,
        help=argparse.SUPPRESS
    )

    args = parser.parse_args()

    if not 0 < args.delay <= 60:

        parser.error("0 < delay <= 60")

    if args.port:

        measure(
            args.mode,
            args.port,
            args.limit,
            args.delay
        )

    else:

        asyncio.run(lab(args))