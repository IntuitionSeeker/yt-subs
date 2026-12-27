#!/bin/bash
# ─────────────────────────────────────────────────────────────
# yt.sh — YouTube 자막 KL 파이프라인 Docker 래퍼. FR8
# 사용: ./yt.sh add https://youtube.com/@채널
#       ./yt.sh run
#       ./yt.sh review [--llm]
#       ./yt.sh index
#       ./yt.sh ask 채널 "질문" [--multistep]
#       ./yt.sh serve        (대시보드, 포그라운드 — 터미널을 닫으면 종료)
#       ./yt.sh serve --detach   (상시 운용: -d --restart unless-stopped, FR37.18)
#       ./yt.sh migrate-groups [--apply [--yes]] [--rollback] [--unlock] [--no-backup]
#       ./yt.sh backfill-tickers [채널] [--apply]   (기본 dry-run, FR12.2)
#       ./yt.sh terms [폴더|채널] --from 후보파일 [--min N] [--hold 도메인] [--json]
#                            (교정 후보 계량 — 읽기 전용·네트워크 0, FR40.18)
#       ./yt.sh correct [폴더|채널] [--apply] [--status] [--json]
#                            (자막 용어 교정 — 기본 dry-run, 원본 불변, FR40)
#       ./yt.sh audit [--json] [--strict] [--check ID] [--baseline "N passed / M skipped"]
#                            (문서·코드 정합 감사 — 읽기 전용·output/ 불필요, FR38)
#       ./yt.sh doctor [채널] [--json] [--strict] [--check ID]
#                            (데이터 건전성 점검 — 읽기 전용 전수, FR38)
#       ./yt.sh transcribe [채널] [--limit N]          (무자막 Whisper 전사 — 컨테이너 CPU, FR30)
#       ./yt.sh transcribe --engine turbo [채널] [--video ID …] [--limit N] [--no-llm] [--keep-run] [--run ID]
#                            (턴보 전사 3단 파이프 + 자막 비교 병합 — 호스트 whisper-cli·Metal, FR42)
#       종료코드: 0 이상없음 / 1 경고만 / 2 오류 / 3 점검 자체 실패
# ─────────────────────────────────────────────────────────────
set -e

IMAGE="youtube-subs"
CONTAINER="yt-subs-dashboard"      # serve --detach 전용 이름 (FR37.18)
DIR="$(cd "$(dirname "$0")" && pwd)"

# 이미지 없으면 자동 빌드 (FR8.5)
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  echo "▢ Docker 이미지 빌드 중 (최초 1회)..."
  docker build -t "$IMAGE" "$DIR"
fi

# ── channels.yaml 파일 보장 (폴더 오생성 근본 방지) ──
# Docker는 마운트 대상이 없으면 빈 폴더를 만든다. 미리 파일로 만들어 차단.
if [ -d "$DIR/channels.yaml" ]; then
  rm -rf "$DIR/channels.yaml"
fi
if [ ! -f "$DIR/channels.yaml" ]; then
  echo "channels: {}" > "$DIR/channels.yaml"
fi
mkdir -p "$DIR/output"
mkdir -p "$DIR/glossary"      # 없으면 docker가 빈 폴더를 만든다 (channels.yaml 교훈)

# ── Firefox 프로필 마운트 (있을 때만) FR13.6 ──
# Firefox에 로그인만 해두면 매 실행 최신 쿠키를 직접 읽는다 (내보내기 불필요).
# cookies.sqlite가 있는 프로필 중 가장 최근 사용된 것을 자동 선택.
FF_OPT=()
FF_BASE="$HOME/Library/Application Support/Firefox/Profiles"
if [ -d "$FF_BASE" ]; then
  FF_PROFILE=""
  while IFS= read -r d; do
    if [ -f "$d/cookies.sqlite" ]; then FF_PROFILE="$d"; break; fi
  done < <(ls -td "$FF_BASE"/*/ 2>/dev/null)
  if [ -n "$FF_PROFILE" ]; then
    FF_OPT=(-v "$FF_PROFILE:/app/firefox_profile:ro")
    echo "▢ Firefox 쿠키 사용: $(basename "$FF_PROFILE")"
  fi
fi
# U17(ingest-kl ADR-0031): cookies.txt(전용 Chrome 내보내기)를 쓰려면 Firefox 마운트 생략 — YT_NO_FIREFOX=1 ./yt.sh serve --detach
if [ "${YT_NO_FIREFOX:-0}" = "1" ] && [ ${#FF_OPT[@]} -gt 0 ]; then
  FF_OPT=(); echo "▢ Firefox 쿠키 생략(YT_NO_FIREFOX=1) → cookies.txt 사용"
fi

# ── 쿠키 파일 마운트 (있을 때만, Firefox 없을 때 폴백) FR13.2 ──
COOKIE_OPT=""
if [ -f "$DIR/cookies.txt" ]; then
  COOKIE_OPT="-v $DIR/cookies.txt:/app/cookies.txt:ro"
  if [ ${#FF_OPT[@]} -eq 0 ]; then
    echo "▢ 쿠키 인증 사용: cookies.txt"
  fi
fi

# ── migrate-groups --apply: 호스트측 자동 백업 (FR35.11⑦) ──
# 컨테이너에는 output/·channels.yaml만 마운트돼 내부에서는 형제 경로를 만들 수 없고,
# output/ 안에 두면 채널 열거·purge rmtree와 섞인다 → 반드시 호스트에서 output/ 바깥에.
EXTRA_ARGS=()
if [ "$1" = "migrate-groups" ]; then
  HAS_APPLY=0; HAS_NOBACKUP=0
  for a in "$@"; do
    [ "$a" = "--apply" ] && HAS_APPLY=1
    [ "$a" = "--no-backup" ] && HAS_NOBACKUP=1
  done
  if [ "$HAS_APPLY" = "1" ] && [ "$HAS_NOBACKUP" = "0" ]; then
    BACKUP="$DIR/output_backup_$(date +%Y%m%d_%H%M%S)"
    echo "▢ 백업 생성 중: $BACKUP"
    cp -a "$DIR/output" "$BACKUP"
    echo "▢ 백업 완료 (자동 삭제하지 않습니다 — 확인 후 직접 지우세요: rm -rf '$BACKUP')"
    EXTRA_ARGS=(--backup-path "$BACKUP")
  fi
fi

# serve 명령은 포트 노출 필요
PORT_OPT=""
if [ "$1" = "serve" ]; then
  PORT_OPT="-p 8800:8800"
  echo "▢ 대시보드: http://localhost:8800"
fi

# ── serve --detach: 상시 운용 기동 (FR37.18) ──
# 주기 자동 추출(FR37)은 serve 프로세스 안에서만 살아 있다. 기본(포그라운드)
# 동작은 그대로 두고, --detach일 때만 -d + 재시작 정책 + 고정 이름으로 띄운다.
# 마운트 구성은 아래 docker run 한 곳을 공유하므로 포그라운드와 동일하다.
DETACH=0
ARGS=()
for a in "$@"; do
  if [ "$1" = "serve" ] && [ "$a" = "--detach" ]; then DETACH=1; continue; fi
  ARGS+=("$a")
done
RUN_OPTS=(--rm -it)
if [ "$DETACH" = "1" ]; then
  RUN_OPTS=(-d --restart unless-stopped --name "$CONTAINER")
  if docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER"; then
    echo "▢ 기존 컨테이너 교체: $CONTAINER"
    docker rm -f "$CONTAINER" >/dev/null
  fi
  echo "▢ 백그라운드 기동 (로그: docker logs -f $CONTAINER · 중지: docker stop $CONTAINER)"
fi

# HuggingFace 캐시를 호스트와 공유 (모델 재다운로드 방지)
HF_CACHE="$HOME/.cache/huggingface"
mkdir -p "$HF_CACHE"

# 컨테이너 1회 실행 — 마운트 구성은 모든 명령이 이 한 곳을 공유한다
run_container() {   # $1.. = 컨테이너 인자, RUN_OPTS는 호출 전에 설정
  docker run "${RUN_OPTS[@]}" \
    $PORT_OPT \
    $COOKIE_OPT \
    "${FF_OPT[@]}" \
    -v "$DIR/output:/app/output" \
    -v "$DIR/channels.yaml:/app/channels.yaml" \
    -v "$DIR/glossary:/app/glossary" \
    -v "$HF_CACHE:/root/.cache/huggingface" \
    -e ANTHROPIC_API_KEY="${ANTHROPIC_API_KEY}" \
    -e MERGE_LLM_MODEL="${MERGE_LLM_MODEL:-}" \
    "$IMAGE" "$@"
}

# ── transcribe --engine turbo: 3단 CLI 파이프 (FR42.1, DQ-76) ──
# ① 컨테이너 prepare(오디오→16kHz wav·manifest) → ② 호스트 whisper-cli(Metal GPU)
# → ③ 컨테이너 ingest(1차 자막 저장 / 비교 병합). 어느 단이 실패하면 거기서 멈추고
# run 디렉터리(output/.turbo/<run>)를 남긴다 — 재개는 `--run <ID>`.
IS_TURBO=0; TURBO_RUN=""
if [ "$1" = "transcribe" ]; then
  prev=""
  for a in "$@"; do
    [ "$prev" = "--engine" ] && [ "$a" = "turbo" ] && IS_TURBO=1
    [ "$prev" = "--run" ] && TURBO_RUN="$a"
    prev="$a"
  done
fi
if [ "$IS_TURBO" = "1" ]; then
  set +e
  RUN_OPTS=(--rm)                      # stdout을 읽어야 하므로 -t 없이
  if [ ${#FF_OPT[@]} -gt 0 ]; then
    # 카나리아 실측(2026-12-26): serve는 cookies.txt(YT_NO_FIREFOX=1)로 돌고 있는데 prepare가 낡은
    # Firefox 프로필로 돌면 yt-dlp 쿠키 무효 경고가 공용 .cookie_status.json에 기록된다(FR19).
    echo "⚠️ Firefox 프로필 쿠키로 오디오를 받습니다 — serve를 YT_NO_FIREFOX=1로 띄웠다면 같은 플래그로 실행하세요."
  fi
  if [ -z "$TURBO_RUN" ]; then
    echo "▢ ① prepare (컨테이너: 오디오 다운로드 → 16kHz wav)"
    PREP_LOG="$(mktemp)"
    run_container "${ARGS[@]}" --stage prepare | tee "$PREP_LOG"
    rc=${PIPESTATUS[0]}
    TURBO_RUN="$(sed -n 's/^TURBO_RUN_ID=\([^ ]*\) ITEMS=.*/\1/p' "$PREP_LOG" | tail -1)"
    ITEMS="$(sed -n 's/^TURBO_RUN_ID=[^ ]* ITEMS=\([0-9]*\).*/\1/p' "$PREP_LOG" | tail -1)"
    rm -f "$PREP_LOG"
    if [ "$rc" != "0" ] || [ -z "$TURBO_RUN" ]; then
      echo "✗ prepare 실패 (rc=$rc) — 중단합니다."; exit 2
    fi
    if [ "${ITEMS:-0}" = "0" ]; then
      echo "▢ 대상 영상 없음 — 종료"; rm -rf "$DIR/output/.turbo/$TURBO_RUN"; exit 0
    fi
  else
    echo "▢ run 재개: $TURBO_RUN (prepare 생략)"
  fi
  RUN_DIR="$DIR/output/.turbo/$TURBO_RUN"
  echo "▢ ② 호스트 전사 (whisper-cli · Metal): $RUN_DIR"
  python3 -I "$DIR/host_turbo.py" "$RUN_DIR"
  hrc=$?
  if [ "$hrc" = "2" ]; then
    echo "✗ 호스트 전사를 시작하지 못했습니다 — run 유지: $RUN_DIR (재개: ./yt.sh transcribe --engine turbo --run $TURBO_RUN)"
    exit 2
  fi
  echo "▢ ③ ingest (컨테이너: 저장 · 비교 병합)"
  run_container "${ARGS[@]}" --stage ingest --run "$TURBO_RUN"
  irc=$?
  [ "$hrc" != "0" ] && echo "⚠️ 호스트 전사 일부 실패 — run 유지됨: $RUN_DIR"
  exit $irc
fi

run_container "${ARGS[@]}" "${EXTRA_ARGS[@]}"
