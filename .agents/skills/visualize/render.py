"""Generate one offline teaching page from a JSON snapshot sequence."""

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUTPUT = HERE.parents[2] / ".agent-visuals"


def strings(obj, *keys):
    for key in keys:
        if not isinstance(obj[key], str) or not obj[key].strip():
            raise ValueError(f"{key}에는 비어 있지 않은 문자열이 필요해요.")


def items(value, name):
    if not isinstance(value, list) or not value:
        raise ValueError(f"{name}에는 비어 있지 않은 배열이 필요해요.")
    return value


def validate(data):
    strings(data, "slug", "kicker", "title", "intro", "relation", "note")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", data["slug"]):
        raise ValueError("slug는 영문 소문자나 숫자로 시작하고 최대 64자예요.")
    for side in ("left", "right"):
        strings(data[side], "name", "role")
        keys = items(data[side]["keys"], "keys")
        if not all(isinstance(k, str) and k.strip() for k in keys):
            raise ValueError("항목 이름을 확인하세요.")
    for case in items(data["scenarios"], "scenarios"):
        strings(case, "label")
        for step in items(case["steps"], "steps"):
            strings(step, "tab", "title", "text", "source")
            if not isinstance(step.get("alert", False), bool):
                raise ValueError("alert는 true 또는 false예요.")
            for side in ("left", "right"):
                values = items(step[side], side)
                if len(values) != len(data[side]["keys"]) or not all(
                    isinstance(value, str) for value in values
                ):
                    raise ValueError(f"{step['tab']}의 {side} 값과 항목을 맞춰 주세요.")


def render(data):
    validate(data)
    template = (HERE / "lesson.html").read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False).replace("<", r"\u003c")
    html = template.replace("__LESSON_JSON__", payload)
    if OUTPUT.is_symlink():
        raise ValueError("출력 폴더에 심볼릭 링크를 사용할 수 없어요.")
    OUTPUT.mkdir(mode=0o700, exist_ok=True)
    for n in range(1, 1001):
        suffix = "" if n == 1 else f"-{n}"
        path = OUTPUT / f"{data['slug']}{suffix}.html"
        try:
            with path.open("x", encoding="utf-8") as file:
                file.write(html)
            return path
        except FileExistsError:
            continue
    raise ValueError("다른 slug를 사용하세요.")


def launch(path):
    if os.getenv("WSL_DISTRO_NAME") or "microsoft" in platform.release().lower():
        if shutil.which("wslview"):
            if subprocess.run(["wslview", str(path)], timeout=10).returncode == 0:
                return True
        win_path = subprocess.check_output(
            ["wslpath", "-w", str(path)], text=True, timeout=5
        ).strip()
        subprocess.Popen(["explorer.exe", win_path])
        return True
    if sys.platform.startswith("linux") and not (
        os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")
    ):
        return False
    return webbrowser.open(path.as_uri())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="결제 분석 사례 재생")
    parser.add_argument("--open", action="store_true", help="기본 브라우저에 열기 요청")
    args = parser.parse_args()
    try:
        if args.demo:
            data = json.loads((HERE / "run-vs-job.json").read_text(encoding="utf-8"))
        else:
            data = json.load(sys.stdin)
        path = render(data)
    except (OSError, KeyError, ValueError, TypeError) as error:
        parser.error(str(error))
    print(path, flush=True)
    if args.open:
        try:
            if launch(path):
                return
        except (OSError, subprocess.SubprocessError):
            pass
        print("브라우저에서 위 HTML 파일을 직접 열어 주세요.", file=sys.stderr)


if __name__ == "__main__":
    main()
