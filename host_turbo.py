#!/usr/bin/env python3
"""호스트 전용 턴보 전사 러너. FR42.4 (v5.17)

`./yt.sh transcribe --engine turbo`의 ② 단계로 **호스트에서** `python3 -I host_turbo.py <run_dir>`
로만 실행된다 — Docker Desktop(macOS)은 Metal GPU를 컨테이너에 노출하지 않으므로(DQ-76)
whisper.cpp `whisper-cli`를 호스트에서 돌린다. 표준 라이브러리만 쓴다(호스트에 의존성을 깔지 않는다).

입력:  <run_dir>/manifest.json (컨테이너 prepare 단이 쓴다 — DESIGN §5.13)
출력:  <run_dir>/<vid>.srt · <vid>.json (whisper-cli -osrt -oj) · host_result.json
환경:  YT_WHISPER_CLI   (기본 PATH의 `whisper-cli`)
       YT_WHISPER_MODEL (기본 ~/models/whisper/ggml-large-v3-turbo.bin)
       YT_WHISPER_THREADS (기본: whisper-cli 기본값)
종료코드: 0 전부 성공 · 1 일부 실패 · 2 시작 불가(바이너리·모델·매니페스트 없음)
"""
import os
import sys
import json
import time
import shutil
import subprocess
from pathlib import Path

DEFAULT_MODEL = Path.home() / "models" / "whisper" / "ggml-large-v3-turbo.bin"
MAX_LEN_CHARS = "60"        # -ml: 세그먼트를 짧게 끊어 골격 큐(2~3초)와 시간 동기를 쉽게 한다(DQ-78)


def _resolve_cli() -> str:
    cli = os.environ.get("YT_WHISPER_CLI") or shutil.which("whisper-cli") or ""
    if cli and Path(cli).exists():
        return cli
    sys.stderr.write("✗ whisper-cli를 찾지 못했습니다. `brew install whisper-cpp` 또는 "
                     "YT_WHISPER_CLI=/경로/whisper-cli 를 지정하세요.\n")
    sys.exit(2)


def _resolve_model() -> str:
    model = Path(os.environ.get("YT_WHISPER_MODEL") or DEFAULT_MODEL).expanduser()
    if not model.exists():
        sys.stderr.write(f"✗ whisper 모델이 없습니다: {model}\n   YT_WHISPER_MODEL=/경로/ggml-*.bin 을 지정하세요.\n")
        sys.exit(2)
    return str(model)


def run_item(cli: str, model: str, run_dir: Path, item: dict, threads: str = "") -> dict:
    vid = item["vid"]
    wav = run_dir / item["wav"]
    if not wav.exists():
        return {"ok": False, "seconds": 0, "returncode": -1, "stderr_tail": f"wav 없음: {wav.name}"}
    out_base = run_dir / vid
    # `-np`를 쓰지 않는다 — 시스템 정보(ggml_metal 초기화)가 stderr에 찍혀야 GPU 사용 여부를 기록할 수 있다.
    # 세그먼트 출력(stdout)은 버리고 결과는 -osrt/-oj 파일로 받는다.
    cmd = [cli, "-m", model, "-f", str(wav), "-l", item.get("lang") or "ko",
           "-osrt", "-oj", "-of", str(out_base), "-ml", MAX_LEN_CHARS, "-sow"]
    if threads:
        cmd += ["-t", threads]
    prompt = (item.get("prompt") or "").strip()
    if prompt:
        cmd += ["--prompt", prompt]
    t0 = time.time()
    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    secs = round(time.time() - t0, 1)
    tail = (proc.stderr or "")[-600:]
    ok = proc.returncode == 0 and (run_dir / f"{vid}.srt").exists()
    err = proc.stderr or ""
    return {"ok": ok, "seconds": secs, "returncode": proc.returncode,
            "stderr_tail": "" if ok else tail,
            "metal": ("ggml_metal" in err) or ("GPU name" in err)}


def main(argv) -> int:
    if len(argv) != 2:
        sys.stderr.write("사용: python3 -I host_turbo.py <run_dir>\n")
        return 2
    run_dir = Path(argv[1]).expanduser().resolve()
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        sys.stderr.write(f"✗ 매니페스트가 없습니다: {manifest_path}\n")
        return 2
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        sys.stderr.write(f"✗ 매니페스트를 읽지 못했습니다: {exc}\n")
        return 2
    items = [it for it in (manifest.get("items") or []) if it.get("vid") and it.get("wav")]
    cli, model = _resolve_cli(), _resolve_model()
    threads = os.environ.get("YT_WHISPER_THREADS", "").strip()
    print(f"▢ 호스트 턴보 전사: {len(items)}편 · 모델 {Path(model).name} · {cli}")

    results = {}
    result_path = run_dir / "host_result.json"
    if result_path.exists():                       # 재개(--run): 이미 성공한 항목은 건너뛴다
        try:
            results = json.loads(result_path.read_text(encoding="utf-8"))
        except Exception:
            results = {}
    failed = 0
    for i, item in enumerate(items, 1):
        vid = item["vid"]
        prev = results.get(vid) or {}
        if prev.get("ok") and (run_dir / f"{vid}.srt").exists():
            print(f"  [{i}/{len(items)}] {vid} — 이미 전사됨, 건너뜀")
            continue
        print(f"  [{i}/{len(items)}] {vid} 전사 중 …", flush=True)
        res = run_item(cli, model, run_dir, item, threads)
        results[vid] = res
        result_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        if res["ok"]:
            gpu = " (Metal)" if res.get("metal") else ""
            print(f"      ✅ {res['seconds']}초{gpu}")
        else:
            failed += 1
            print(f"      ✗ 실패 rc={res['returncode']}: {res['stderr_tail'][-160:].strip()}")
    ok_n = sum(1 for r in results.values() if r.get("ok"))
    print(f"▢ 호스트 전사 완료: 성공 {ok_n} · 실패 {failed} → {result_path}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
