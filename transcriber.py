"""무자막 영상 Whisper 전사 폴백(FR30) + 턴보 전사 run prepare/ingest(FR42). CLI 전용.

`--engine faster`(기본)는 컨테이너 안 faster-whisper CPU 경로(FR30)다. `--engine turbo`는
컨테이너가 오디오를 준비하고(prepare) 호스트 `whisper-cli`(Metal)가 전사한 뒤 컨테이너가
결과를 받아 저장·병합한다(ingest) — DQ-76. 두 경로의 **저장은 `_save_primary` 하나**다.

안전장치(FR42.18, DQ-84): 원본이 표식(`[음악]` 등) 위주면 대상에서 빼고, 전사 결과가 같은 문장의
반복이면 저장하지 않고 원본을 지킨다 — 거부 기록은 `auto_orig/state.json`.
무자막 영상의 첫 전사도 같은 관문을 받는다(FR42.19, DQ-85) — 걸리면 자막 없음으로 남고 영상 ID로 기록한다.
빈약 자동 자막(FR42.17, DQ-83): 자동 자막의 글자 밀도가 `config.SPARSE_AUTO_CPM` 미만이면
무자막과 같이 **1차 자막(primary)** 대상이다 — 원본 자동 자막은 `auto_orig/`에 보존한다.
"""
import re
import html
import json
import hashlib
import time
import shutil
import logging
import tempfile
import subprocess
from datetime import datetime
from pathlib import Path

import yt_dlp

import config
import subtitle_utils as su
from extractor import Extractor
from state_manager import StateManager

log = logging.getLogger("transcriber")


def _srt_ts(sec: float) -> str:
    """초 → SRT 타임스탬프 (HH:MM:SS,mmm)."""
    ms = int(round(sec * 1000))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def segments_to_srt(segments) -> str:
    """faster-whisper 세그먼트([{start,end,text}] 호환) → SRT 문자열."""
    blocks = []
    for i, seg in enumerate(segments, 1):
        start = seg.start if hasattr(seg, "start") else seg["start"]
        end = seg.end if hasattr(seg, "end") else seg["end"]
        text = (seg.text if hasattr(seg, "text") else seg["text"]).strip()
        if not text:
            continue
        blocks.append(f"{i}\n{_srt_ts(start)} --> {_srt_ts(end)}\n{text}\n")
    return "\n".join(blocks)


# ─── 진행률 (FR30.6) ─────────────────────────────────────────────────────────
def progress_percent(t, duration) -> int:
    """처리 시각(초) / 전체 길이(초) → 0~100 정수. 비정상 입력은 0."""
    try:
        tt, d = float(t), float(duration)
    except (TypeError, ValueError):
        return 0
    if d <= 0 or tt <= 0:
        return 0
    return max(0, min(100, round((tt / d) * 100)))


def _clock(sec) -> str:
    """초 → 분:초 (시가 있으면 시:분:초). 진행 로그 표기용."""
    try:
        sec = max(0, int(float(sec or 0)))
    except (TypeError, ValueError):
        sec = 0
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _seg_end(seg):
    """세그먼트의 end (faster-whisper 객체 / dict 양쪽 지원)."""
    if hasattr(seg, "end"):
        return seg.end
    return seg.get("end") if isinstance(seg, dict) else None


def with_progress(segments, duration, on_progress=None, log_step: int = 10):
    """세그먼트를 흘려보내며 진행률을 보고한다.

    faster-whisper의 segments는 **지연 생성자**라 소비하는 동안 실제 전사가 진행된다 —
    여기서 통과시키는 것 외에 따로 순회하면 안 된다(두 번 돌거나 비어버린다).
    진행률은 세그먼트 end 기준이라 단조 증가하지만, VAD가 건너뛴 무음 구간 때문에
    경과 시간과 정비례하지는 않는다(자막 시각 기준 진척도).
    duration을 모르면(0) 로그는 생략하고 콜백만 0으로 흘린다.
    """
    next_log = log_step
    for seg in segments:
        yield seg
        pct = progress_percent(_seg_end(seg), duration)
        if on_progress:
            on_progress(pct)
        if duration and pct >= next_log:
            log.info(f"    … 전사 {pct}% ({_clock(_seg_end(seg))} / {_clock(duration)})")
            next_log = (pct // log_step) * log_step + log_step


class Transcriber:
    """채널의 sub_type=none(무자막) 영상을 전사해 기존 파이프라인 산출물로 저장."""

    def __init__(self, channel_cfg: dict):
        # Extractor 재사용: dirs·state·meta·쿠키 옵션·로그 경로 (FR30.2)
        self.ext = Extractor(channel_cfg)
        self.channel = channel_cfg["name"]
        self.lang = channel_cfg.get("lang", config.DEFAULT_LANG)
        self._model = None

    def _load_model(self):
        if self._model is None:
            from faster_whisper import WhisperModel
            log.info(f"🎤 Whisper 모델 로드: {config.WHISPER_MODEL} (CPU {config.WHISPER_COMPUTE})")
            self._model = WhisperModel(config.WHISPER_MODEL, device="cpu",
                                       compute_type=config.WHISPER_COMPUTE)
        return self._model

    def targets(self) -> list:
        """state에서 sub_type=none 영상 vid 목록 (기록 순) — 거부 기록이 있는 영상은 뺀다(FR42.19)."""
        rejects = load_rejects(self.channel)
        return [vid for vid, st in self.ext.state.state.items()
                if (st or {}).get("sub_type") == "none" and not has_none_reject(rejects, vid)]

    def _download_audio(self, vid: str, tmpdir: str):
        """bestaudio 다운로드 → (오디오 경로, full info). 쿠키·딜레이는 _ydl_opts 재사용."""
        opts = self.ext._ydl_opts(
            format="bestaudio/best",
            outtmpl=str(Path(tmpdir) / "%(id)s.%(ext)s"),
        )
        url = f"https://www.youtube.com/watch?v={vid}"
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        files = sorted(Path(tmpdir).glob(f"{vid}.*"))
        if not files:
            raise RuntimeError("오디오 파일 다운로드 실패")
        return files[0], info

    def transcribe_video(self, vid: str, on_progress=None) -> str:
        tmpdir = tempfile.mkdtemp(prefix="ytsub_audio_")
        try:
            audio_path, info = self._download_audio(vid, tmpdir)
            title = info.get("title", vid)
            upload_date = info.get("upload_date", "00000000")
            basename = su.make_basename(upload_date, title)
            log.info(f"  🎤 전사 시작: {title[:40]} (영상당 수 분 소요)")

            model = self._load_model()
            segments, winfo = model.transcribe(str(audio_path), language=self.lang,
                                               vad_filter=True)
            # info.duration 을 알아야 진행률을 낼 수 있다 (FR30.6)
            duration = getattr(winfo, "duration", 0) or 0
            srt = segments_to_srt(with_progress(segments, duration, on_progress))
            self._save_primary(vid, info, srt, basename=basename)
            return "ok"
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def _keep_auto_orig(self, basename: str) -> int:
        """교체 직전의 원본 자동 자막을 `auto_orig/`로 복사(FR42.17ⓒ) — 덮어쓴다(가장 최근 원본)."""
        od = auto_orig_dirs(self.channel)
        n = 0
        for kind in ("srt", "txt"):
            src = self.ext.dirs[kind] / f"{basename}.{kind}"
            if src.exists():
                od[kind].mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, od[kind] / f"{basename}.{kind}")
                n += 1
        return n

    def _save_primary(self, vid: str, info: dict, srt: str, basename: str = None,
                      engine: str = "whisper") -> str:
        """전사 SRT를 **1차 자막**으로 저장 — FR30(faster)·FR42 primary(turbo) 공용 경로.

        `srt/`·`txt/`·meta(`sub_type="whisper"`, 출처 `transcribe`)·state·extract_log.
        무자막 영상은 `process_video`가 meta를 쓰지 않으므로 **여기서 처음 만들어진다**(FR39.2).
        `sub_type` 값은 엔진과 무관하게 `whisper` 하나다(FR30.3 — 값 늘리지 않음).
        """
        if not (srt or "").strip():
            raise RuntimeError("전사 결과가 비어 있음")
        title = info.get("title", vid)
        upload_date = info.get("upload_date", "00000000")
        basename = basename or su.make_basename(upload_date, title)
        txt = su.srt_to_txt(srt)
        # 빈약 자동 자막 교체(FR42.17): state가 `auto`인 영상이 여기 오는 경로는 그것뿐이다.
        # 원본을 먼저 `auto_orig/`에 남기고, `save()`가 기본값으로 덮는 재생목록·콘텐츠
        # 유형은 기존 meta에서 이어받는다(무자막 영상은 기존 meta가 없어 기본값 그대로).
        replaced = (self.ext.state.state.get(vid) or {}).get("sub_type") == "auto"
        keep = {}
        # 반복 환각 관문(FR42.18ⓑ·FR42.19) — **아무것도 쓰기 전에** 판정한다. 걸리면 교체는
        # 원본 그대로, 무자막 첫 전사는 자막 없음(`sub_type=none`) 그대로 남는다.
        ratio, top, n = repeat_ratio(srt)
        if ratio is not None and ratio > config.TURBO_REPEAT_REJECT_RATIO:
            entry = {"rejected": "repeat", "vid": vid, "engine": engine,
                     "ratio": round(ratio, 4), "cues": n, "top": top[:80],
                     "threshold": config.TURBO_REPEAT_REJECT_RATIO,
                     "at": datetime.now().isoformat(timespec="seconds")}
            if replaced:
                src_path = self.ext.dirs["srt"] / f"{basename}.srt"
                src = src_path.read_text(encoding="utf-8") if src_path.exists() else ""
                record_reject(self.channel, basename, dict(entry, src_sha256=_sha256(src)))
            else:
                # 지킬 원본이 없다 — 영상 ID로 적는다(제목이 바뀌면 basename도 바뀐다)
                record_reject(self.channel, vid, dict(entry, sub_type="none", basename=basename))
            self.ext._log_row([vid, upload_date, title, f"transcribe:{engine}",
                               "auto" if replaced else "none", "rejected:repeat", basename])
            raise TurboRejected(f"전사 결과가 같은 문장의 반복({ratio:.0%} · {n}큐) — "
                                f"{'원본 유지' if replaced else '자막 없음으로 유지'}")
        if replaced:
            self._keep_auto_orig(basename)
            prev = self.ext.meta._read_prev(self.ext.dirs["meta"] / f"{basename}.json")
            if prev.get("playlists"):
                keep["playlists"] = prev["playlists"]
            if prev.get("content_type"):
                keep["content_type"] = prev["content_type"]
        (self.ext.dirs["srt"] / f"{basename}.srt").write_text(srt, encoding="utf-8")
        (self.ext.dirs["txt"] / f"{basename}.txt").write_text(txt, encoding="utf-8")
        meta = self.ext.meta.save(info, basename, "whisper",
                                  origin_entry={"kind": "transcribe"}, **keep)
        meta["basename"] = basename
        self.ext.state.mark_done(vid, meta)
        if replaced:
            # 빈약 자막을 골격으로 만든 병합본은 의미가 없다 — 함께 지운다(고아 방지)
            import merger
            merger.forget_video(self.channel, basename)
        self.ext._log_row([vid, upload_date, title, f"transcribe:{engine}", "whisper",
                           "ok:replaced_auto" if replaced else "ok", basename])
        log.info(f"  ✅ 전사 완료({engine}{' · 빈약 자동 자막 교체' if replaced else ''}): {basename}")
        return basename

    def run(self, limit: int = None, on_progress=None) -> dict:
        vids = self.targets()
        if limit:
            vids = vids[:limit]
        stats = {"ok": 0, "rejected": 0, "error": 0, "total": len(vids)}
        if not vids:
            log.info(f"━━━ {self.channel}: 무자막 영상 없음 ━━━")
            return stats
        log.info(f"━━━ Whisper 전사: {self.channel} — 대상 {len(vids)}개 ━━━")
        for i, vid in enumerate(vids, 1):
            try:
                self.transcribe_video(vid, on_progress=on_progress)
                stats["ok"] += 1
            except TurboRejected as rej:      # 오류가 아니다 — 기록은 `_save_primary`가 남겼다
                stats["rejected"] += 1
                log.warning(f"  ↩️ {vid}: {rej}")
            except Exception as exc:
                stats["error"] += 1
                msg = str(exc)
                log.error(f"  ✗ 전사 실패 {vid}: {msg[:80]}")
                self.ext._log_row([vid, "-", "-", "transcribe", "whisper",
                                   f"error:{msg[:60]}", "-"])
                if Extractor._is_429(msg):
                    log.warning("  ⛔ 429 차단 — 전사를 중단합니다. 나중에 다시 시도하세요.")
                    break
            if i < len(vids):
                time.sleep(5)     # 영상 간 소휴식 (오디오 다운로드 부하 분산)
        self.ext.state.save()
        log.info(f"  ✅ 전사 {stats['ok']} · ↩️ 거부 {stats['rejected']} · ✗ 실패 {stats['error']} "
                 f"/ 대상 {stats['total']}")
        return stats


# ═══ 턴보 전사 run — prepare / ingest (FR42.2~42.5, DQ-76) ═══════════════════
TURBO_DIRNAME = ".turbo"           # output/.turbo/<run_id>/ — 점 접두 = 채널명과 충돌 불가(DQ-33ⓓ)
MERGE_SUB_TYPES = ("auto", "whisper")   # 병합 대상 자막 유형 — `manual`은 기본 제외(FR42.2)
DEFAULT_LIMIT = 10


AUTO_ORIG_DIRNAME = "auto_orig"    # 교체된 원본 자동 자막 보존처 — `channel_subdirs` 무확장(FR40·42 선례)
REJECT_REASONS = ("repeat", "manual")   # 거부 기록 사유(FR42.18ⓒ) — 반복 환각 관문 / 사람이 적은 제외


class TurboRejected(Exception):
    """전사가 반복 환각 관문에 걸려 저장하지 않았다(FR42.18ⓑ·FR42.19) — 오류가 아니라 정상 판정이다."""


def auto_orig_dirs(channel: str) -> dict:
    base = config.channel_dir(channel) / AUTO_ORIG_DIRNAME
    return {"base": base, "srt": base / "srt", "txt": base / "txt", "state": base / "state.json"}


def _sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


_MARKER_RE = re.compile(r"\[[^\[\]]{1,20}\]|[♪♫]+")   # YouTube 자동 자막의 비언어 표식 — `[음악]`·`[Music]`·♪


def marker_ratio(srt_text: str):
    """원본 자막에서 표식 글자가 차지하는 비율(공백·화자 마커 `>>` 제외). 내용이 없으면 `None`."""
    total = marked = 0
    for _, _, text in su.parse_srt(srt_text or ""):
        body = re.sub(r"\s+|>>", "", html.unescape(text or ""))
        total += len(body)
        marked += sum(len(m) for m in _MARKER_RE.findall(body))
    return (marked / total) if total else None


def repeat_ratio(srt_text: str):
    """전사 결과의 최빈 큐 문장 비율 — `(비율|None, 최빈 문장, 큐 수)`.

    큐 본문은 공백만 정리해 **그대로** 비교한다(어미·조사 변형까지 묶으면 정상 후렴을 버린다).
    내용 있는 큐가 `TURBO_REPEAT_MIN_CUES` 미만이면 비율은 `None`(판정 불가 = 통과)."""
    counts = {}
    for _, _, text in su.parse_srt(srt_text or ""):
        key = re.sub(r"\s+", " ", text or "").strip()
        if key:
            counts[key] = counts.get(key, 0) + 1
    n = sum(counts.values())
    if not n:
        return None, "", 0
    top = max(counts, key=counts.get)
    if n < config.TURBO_REPEAT_MIN_CUES:
        return None, top, n
    return counts[top] / n, top, n


def load_rejects(channel: str) -> dict:
    """`auto_orig/state.json` — `{basename: {rejected, src_sha256, …}}`. 없거나 깨졌으면 `{}`."""
    try:
        data = json.loads(auto_orig_dirs(channel)["state"].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_rejects(channel: str, data: dict):
    path = auto_orig_dirs(channel)["state"]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def record_reject(channel: str, basename: str, entry: dict):
    """거부 기록 1건(FR42.18ⓒ) — 미열거 사유는 `ValueError`(조용한 무효 기록 방지)."""
    if (entry or {}).get("rejected") not in REJECT_REASONS:
        raise ValueError(f"알 수 없는 거부 사유: {(entry or {}).get('rejected')!r}")
    data = load_rejects(channel)
    data[basename] = entry
    _write_rejects(channel, data)


def has_fresh_reject(channel: str, basename: str, rejects=None) -> bool:
    """거부 기록이 **지금의 원본**에 대한 것인가 — 원본 srt 해시가 기록과 같을 때만 True.

    재추출로 자막이 바뀌면 기록은 낡은 것이 되어 다시 판정 대상이 된다(지우지는 않는다)."""
    entry = (rejects if rejects is not None else load_rejects(channel)).get(basename)
    if not isinstance(entry, dict) or entry.get("rejected") not in REJECT_REASONS:
        return False
    try:
        src = (config.channel_subdirs(channel)["srt"] / f"{basename}.srt").read_text(encoding="utf-8")
    except OSError:
        return False
    return entry.get("src_sha256") == _sha256(src)


def has_none_reject(rejects: dict, vid: str) -> bool:
    """무자막 영상의 첫 전사가 거부된 적이 있는가(FR42.19) — 키는 **영상 ID**, `sub_type="none"` 표식.

    대조할 원본이 없어 해시 신선도는 없다. 이 기록은 state가 `none`인 동안만 읽히므로
    재추출로 자막이 생기면 저절로 무효가 된다. 다시 시도하려면 `--video`로 지정하거나 항목을 지운다."""
    entry = (rejects or {}).get(vid)
    return (isinstance(entry, dict) and entry.get("rejected") in REJECT_REASONS
            and entry.get("sub_type") == "none")


def is_marker_dominant(channel: str, basename: str) -> bool:
    """원본 자동 자막이 표식 위주인가(FR42.18ⓐ) — 비율 ≥ `SPARSE_MARKER_RATIO`. 읽을 수 없으면 False."""
    try:
        src = (config.channel_subdirs(channel)["srt"] / f"{basename}.srt").read_text(encoding="utf-8")
    except OSError:
        return False
    ratio = marker_ratio(src)
    return ratio is not None and ratio >= config.SPARSE_MARKER_RATIO


def turbo_skip_reason(channel: str, basename: str, rejects=None):
    """빈약 자동 자막을 **선정에서 빼는 이유**(FR42.18) — `"rejected"`·`"marker"`·`None`."""
    if has_fresh_reject(channel, basename, rejects=rejects):
        return "rejected"
    if is_marker_dominant(channel, basename):
        return "marker"
    return None


def forget_auto_orig(channel: str, basename: str) -> int:
    """영상 삭제 경로용(FR42.17ⓔ) — `auto_orig/` 2파일 + 거부 기록(FR42.18ⓒ). 반환은 지운 파일 수."""
    od = auto_orig_dirs(channel)
    n = 0
    for kind in ("srt", "txt"):
        p = od[kind] / f"{basename}.{kind}"
        if p.exists():
            p.unlink()
            n += 1
    rejects = load_rejects(channel)
    # basename 키(교체 거부) + 그 basename을 가진 영상 ID 키(무자막 첫 전사 거부, FR42.19)
    gone = [k for k, v in rejects.items()
            if k == basename or (isinstance(v, dict) and v.get("sub_type") == "none"
                                 and v.get("basename") == basename)]
    for k in gone:
        rejects.pop(k, None)
    if gone:
        _write_rejects(channel, rejects)
    return n


def caption_cpm(srt_text: str, duration_sec):
    """자막 글자 밀도 = 공백 제외 글자 수 ÷ 영상 길이(분). 길이를 모르면 `None`(판정 불가)."""
    try:
        dur = float(duration_sec)
    except (TypeError, ValueError):
        return None
    if dur <= 0:
        return None
    chars = sum(len(re.sub(r"\s+", "", text)) for _, _, text in su.parse_srt(srt_text or ""))
    return chars / (dur / 60.0)


def is_sparse_auto(channel: str, st: dict) -> bool:
    """빈약 자동 자막 판정(FR42.17ⓐ, DQ-83) — `sub_type=auto`이고 밀도 < `SPARSE_AUTO_CPM`.

    언어 오인식(한국어 영상에 영어 몇 줄)·0바이트 자막을 잡는다. **언어는 보지 않는다** —
    채널 `lang`은 거의 전부 `ko`인데 정상 영어 영상이 수백 편이라 언어 불일치는 신호가 못 된다.
    meta·`duration`·원본 srt 중 하나라도 없으면 `False`(판정 불가 = 기존 동작).
    """
    st = st or {}
    basename = st.get("basename")
    if st.get("sub_type") != "auto" or not basename:
        return False
    dirs = config.channel_subdirs(channel)
    srt_path = dirs["srt"] / f"{basename}.srt"
    try:
        meta = json.loads((dirs["meta"] / f"{basename}.json").read_text(encoding="utf-8"))
        srt_text = srt_path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False
    cpm = caption_cpm(srt_text, (meta or {}).get("duration") if isinstance(meta, dict) else None)
    return cpm is not None and cpm < config.SPARSE_AUTO_CPM


def turbo_root() -> Path:
    return config.OUTPUT_BASE / TURBO_DIRNAME


def new_run_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _slim_info(info: dict) -> dict:
    """info.json에 남길 것만 — formats·thumbnails·캡션 트랙은 크고 쓸모없다."""
    drop = {"formats", "thumbnails", "automatic_captions", "subtitles", "heatmap",
            "requested_formats", "requested_downloads", "http_headers", "url"}
    return {k: v for k, v in (info or {}).items() if k not in drop}


def select_targets(channel_cfg: dict, limit: int = DEFAULT_LIMIT, videos=None) -> list:
    """대상 선정(FR42.2) — `[{vid, basename|None, mode}]`.

    ⓐ state `sub_type=none` → `primary`(무자막: 전사가 1차 자막이 된다)
       단 이전 전사가 반복 환각으로 거부된 영상은 뺀다(FR42.19 — `videos` 명시는 건너뛴다)
    ⓐ′ `sub_type=auto`인데 **빈약 자동 자막**(`is_sparse_auto`) → `primary`(FR42.17) — basename 유지
       단 원본이 표식 위주이거나 신선한 거부 기록이 있으면 **대상에서 뺀다**(FR42.18 — 병합으로도 안 보낸다).
       `videos`(명시)는 이 제외를 건너뛰지만 저장 직전 반복 환각 관문은 그대로 받는다
    ⓑ meta/state `sub_type ∈ MERGE_SUB_TYPES` 중 신선한 병합본(또는 거부 기록)이 없는 것 → `merge`
    최신순(`upload_date`·`extracted_at`), `limit` 적용. `manual`은 제외하되 `videos`(명시)면 포함.
    """
    import merger
    name = channel_cfg["name"]
    state = StateManager(name).state
    mstate = merger.load_state(name)
    rejects = load_rejects(name)
    out = []
    if videos:
        for vid in videos:
            st = state.get(vid)
            if not st:
                log.warning(f"  ⚠️ {vid}: state에 없는 영상 — 건너뜀(먼저 추출하세요)")
                continue
            mode = ("primary" if st.get("sub_type") == "none" or is_sparse_auto(name, st)
                    else "merge")
            out.append({"vid": vid, "basename": st.get("basename") or None, "mode": mode})
        return out
    rows = sorted(state.items(),
                  key=lambda kv: ((kv[1] or {}).get("upload_date") or "", (kv[1] or {}).get("extracted_at") or ""),
                  reverse=True)
    for vid, st in rows:
        st = st or {}
        sub = st.get("sub_type")
        if sub == "none":
            if has_none_reject(rejects, vid):
                log.info(f"  ⏭ {vid}: 무자막이지만 대상 제외(rejected) — 이전 전사가 반복 환각")
                continue
            out.append({"vid": vid, "basename": None, "mode": "primary"})
        elif sub in MERGE_SUB_TYPES and st.get("basename"):
            if is_sparse_auto(name, st):
                why = turbo_skip_reason(name, st["basename"], rejects=rejects)
                if why:
                    log.info(f"  ⏭ {vid}: 빈약 자동 자막이지만 대상 제외({why}) — {st['basename'][:40]}")
                    continue
                out.append({"vid": vid, "basename": st["basename"], "mode": "primary"})
            elif merger.has_fresh_merge(name, st["basename"], state=mstate):
                pass
            else:
                out.append({"vid": vid, "basename": st["basename"], "mode": "merge"})
        if limit and len(out) >= limit:
            break
    return out


def _to_wav16k(src: Path, dst: Path):
    """whisper-cli는 flac·mp3·ogg·wav만 읽는다(실측) → 16kHz mono PCM WAV로 변환."""
    cmd = ["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), "-vn",
           "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(dst)]
    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0 or not dst.exists():
        raise RuntimeError(f"ffmpeg 변환 실패: {(proc.stderr or '')[-200:]}")


def prepare_run(reg, channels: list, limit: int = DEFAULT_LIMIT, videos=None,
                run_id: str = None, prompt_terms=None) -> dict:
    """① prepare — 대상 선정 → 오디오 다운로드 → WAV 변환 → manifest. 네트워크는 이 단뿐."""
    import corrector, glossary
    run_id = run_id or new_run_id()
    run_dir = turbo_root() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = {"run_id": run_id, "engine": "turbo", "created_at": datetime.now().isoformat(timespec="seconds"),
                "items": []}
    for name in channels:
        cfg = reg.get(name)
        targets = select_targets(cfg, limit=limit, videos=videos)
        if not targets:
            log.info(f"━━━ {name}: 턴보 전사 대상 없음 ━━━")
            continue
        t = Transcriber(cfg)
        rules = glossary.load(glossary.resolve(name))
        prompt = ", ".join(prompt_terms if prompt_terms is not None else corrector.fixed_terms(rules))
        log.info(f"━━━ 턴보 prepare: {name} — 대상 {len(targets)}개 ━━━")
        for i, tg in enumerate(targets, 1):
            vid = tg["vid"]
            tmpdir = tempfile.mkdtemp(prefix="ytsub_turbo_")
            try:
                audio_path, info = t._download_audio(vid, tmpdir)
                wav = run_dir / f"{vid}.wav"
                _to_wav16k(audio_path, wav)
                (run_dir / f"{vid}.info.json").write_text(
                    json.dumps(_slim_info(info), ensure_ascii=False), encoding="utf-8")
                manifest["items"].append({"vid": vid, "channel": name, "basename": tg["basename"],
                                          "lang": t.lang, "mode": tg["mode"], "wav": wav.name,
                                          "info": f"{vid}.info.json", "prompt": prompt})
                log.info(f"  [{i}/{len(targets)}] 🎧 {vid} ({tg['mode']}) wav 준비")
            except Exception as exc:
                msg = str(exc)
                log.error(f"  ✗ 오디오 준비 실패 {vid}: {msg[:80]}")
                if Extractor._is_429(msg):
                    log.warning("  ⛔ 429 차단 — prepare를 중단합니다. 나중에 다시 시도하세요.")
                    break
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)
            if i < len(targets):
                time.sleep(5)      # 영상 간 소휴식 (FR30.2와 동일)
    (run_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                           encoding="utf-8")
    log.info(f"▢ prepare 완료: {len(manifest['items'])}편 → {run_dir}")
    return {"run_id": run_id, "run_dir": run_dir, "items": len(manifest["items"])}


def ingest_run(reg, run_id: str, use_llm: bool = True, keep_run: bool = False) -> dict:
    """③ ingest — 호스트 결과(`<vid>.srt`)를 받아 primary 저장 또는 병합(FR42.5)."""
    import merger, glossary
    run_dir = turbo_root() / run_id
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"run을 찾을 수 없습니다: {run_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    host = {}
    if (run_dir / "host_result.json").exists():
        host = json.loads((run_dir / "host_result.json").read_text(encoding="utf-8"))
    stats = {"primary": 0, "merged": 0, "rejected": 0, "skipped": 0, "error": 0,
             "total": len(manifest.get("items") or [])}
    if use_llm and not merger.llm_available():
        log.warning("  ⚠️ ANTHROPIC_API_KEY가 없어 LLM 판정 없이 **규칙 선별만**으로 병합합니다 (FR42.9)")
        use_llm = False
    model_name = ""
    cache = {}
    for it in manifest.get("items") or []:
        vid, name = it["vid"], it["channel"]
        srt_path = run_dir / f"{vid}.srt"
        hres = host.get(vid) or {}
        if not srt_path.exists() or (hres and not hres.get("ok", True)):
            stats["skipped"] += 1
            log.warning(f"  ⏭ {vid}: 호스트 전사 결과 없음 — 건너뜀")
            continue
        turbo_srt = srt_path.read_text(encoding="utf-8")
        if not model_name and (run_dir / f"{vid}.json").exists():
            try:                      # whisper-cli -oj: params.model = 모델 파일 경로
                wj = json.loads((run_dir / f"{vid}.json").read_text(encoding="utf-8"))
                model_name = Path((wj.get("params") or {}).get("model") or "").stem
            except Exception:
                model_name = ""
        try:
            if name not in cache:
                cfg = reg.get(name)
                cache[name] = (Transcriber(cfg), glossary.load(glossary.resolve(name)))
            t, rules = cache[name]
            if it["mode"] == "primary":
                info = json.loads((run_dir / it["info"]).read_text(encoding="utf-8"))
                # 빈약 자동 자막 교체는 기존 basename을 지킨다(무자막은 None → 제목에서 생성)
                try:
                    t._save_primary(vid, info, turbo_srt, basename=it.get("basename") or None,
                                    engine="turbo")
                    stats["primary"] += 1
                except TurboRejected as rej:
                    stats["rejected"] += 1
                    log.warning(f"  ↩️ {vid}: {rej}")
            else:
                entry = merger.merge_video(name, it["basename"], turbo_srt, rules=rules,
                                           use_llm=use_llm, model_name=model_name or "large-v3-turbo")
                stats["rejected" if entry.get("rejected") else "merged"] += 1
                t.ext._log_row([vid, it.get("basename") or "-", "-", "merge:turbo", "merge",
                                "rejected" if entry.get("rejected") else "ok", it["basename"]])
        except Exception as exc:
            stats["error"] += 1
            log.error(f"  ✗ ingest 실패 {vid}: {str(exc)[:100]}")
    for t, _ in cache.values():
        t.ext.state.save()
    log.info(f"▢ ingest 완료: 1차 자막 {stats['primary']} · 병합 {stats['merged']} · 거부 {stats['rejected']} · "
             f"건너뜀 {stats['skipped']} · 오류 {stats['error']} / {stats['total']}")
    if not keep_run and stats["error"] == 0 and stats["skipped"] == 0:
        shutil.rmtree(run_dir, ignore_errors=True)
        log.info(f"  🧹 run 디렉터리 삭제: {run_dir.name}")
    else:
        log.info(f"  📁 run 디렉터리 유지: {run_dir} (재개: --run {run_id})")
    return stats
