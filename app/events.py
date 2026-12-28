import json
import sys

from datetime import datetime, timezone


# 측정 이벤트를 stderr에 한 줄 JSON으로 기록
# 사람이 읽는 기존 출력(stdout)과 섞이지 않게 분리한다.
def emit(event: str, **fields) -> None:

    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": event,
        **fields,
    }

    line = json.dumps(record, ensure_ascii=False, default=str)

    # 기록에 실패해도 작업 처리는 계속한다.
    # stderr를 닫고 실행하면 sys.stderr가 None이라 AttributeError도 난다.
    try:

        sys.stderr.write(line + "\n")

        sys.stderr.flush()

    except (AttributeError, OSError, ValueError):

        pass
