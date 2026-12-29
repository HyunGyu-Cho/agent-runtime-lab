import multiprocessing
import os
import pickle
import signal
import threading


# 프로세스를 새로 띄울 때 기다리는 최대 시간(초)
START_TIMEOUT = 10


# 도구가 제한 시간 안에 끝나지 않은 경우
class ToolTimeoutError(TimeoutError):
    pass


# ===== 도구 프로세스에서 실행 =====

# Worker가 강제 종료돼도 멈춘 도구가 혼자 남지 않게 한다.
def exit_with_parent() -> None:

    multiprocessing.parent_process().join()

    os._exit(1)


# Worker로 보낼 수 없는 예외는 이름과 메시지만 남긴다.
def portable(error: Exception) -> Exception:

    try:

        pickle.loads(pickle.dumps(error))

        return error

    except Exception:

        return RuntimeError(f"{type(error).__name__}: {error}")


def serve(conn) -> None:

    # Ctrl+C는 Worker가 처리한다.
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    threading.Thread(target=exit_with_parent, daemon=True).start()

    # 도구를 불러오는 시간이 제한 시간에 포함되지 않게 미리 불러온다.
    import app.runtime.tools  # noqa: F401

    conn.send(None)

    while True:

        try:

            function, args = conn.recv()

            reply = (True, function(**args))

            pickle.dumps(reply)

        except EOFError:

            return

        except Exception as error:

            reply = (False, portable(error))

        conn.send(reply)


# ===== Worker에서 실행 =====

# 스레드는 강제로 끝낼 수 없어 프로세스 하나를 재사용하고, 멈추면 교체한다.
class ToolProcess:

    def __init__(self):

        self.lock = threading.Lock()

        self.process = None

        self.conn = None

    def start(self) -> None:

        context = multiprocessing.get_context("spawn")

        self.conn, child_conn = context.Pipe()

        self.process = context.Process(
            target=serve, args=(child_conn,), daemon=True
        )

        self.process.start()

        child_conn.close()

        if not self.conn.poll(START_TIMEOUT):
            raise RuntimeError("Tool process did not start")

        self.conn.recv()

    def stop(self) -> None:

        if self.process is not None:

            self.process.kill()

            self.process.join()

            self.conn.close()

        self.process = self.conn = None

    def call(self, function, args: dict, timeout: float):

        with self.lock:

            try:

                if self.process is None or not self.process.is_alive():

                    self.stop()

                    self.start()

                self.conn.send((function, args))

                if not self.conn.poll(timeout):

                    raise ToolTimeoutError(
                        f"Tool timed out: {function.__name__}"
                    )

                succeeded, value = self.conn.recv()

            except (EOFError, ConnectionError) as error:

                self.stop()

                raise RuntimeError("Tool process died") from error

            # 늦게 온 결과를 다음 호출이 받지 않도록 항상 교체한다.
            except BaseException:

                self.stop()

                raise

        if not succeeded:
            raise value

        return value


tool_process = ToolProcess()
