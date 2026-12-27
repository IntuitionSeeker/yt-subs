"""유튜브 자막 ↔ 턴보 전사 비교 병합. FR42.6~42.11·42.13·42.15 (v5.17)

골격은 **지금 사용자가 보는 자막**(`corrector.pick_source` — 신선한 교정본 우선)이고
큐 수·타임스탬프는 불변, 본문만 바뀐다(DQ-77). 비교 단위는 **시간 동기 스팬**(DQ-78),
LLM은 규칙 선별 뒤 남은 스팬만 보고 숫자 충돌은 LLM 밖에서 결정적으로 양쪽 표기한다(DQ-79).
산출물은 채널 안 `merge/` 하나이며 **열람 전용**이다(DQ-80) — 인덱싱·`get_full`은 건드리지 않는다.

이 모듈은 잎(leaf)이다: `config`·`subtitle_utils`·`corrector`·`glossary`만 임포트한다.
`anthropic`은 LLM 판정이 실제로 필요한 순간에만 임포트한다(키 없음 = 호출 0회).
"""
import os
import re
import json
import difflib
import hashlib
import logging
from datetime import datetime
from pathlib import Path

import config
import glossary
import corrector
import subtitle_utils as su

log = logging.getLogger("merger")

ENGINE = "turbo"
SYNC_TOL = 0.5                 # 스팬 닫기 — 골격·전사 끝 시각 차 허용(초) (FR42.7)
SPAN_MAX_CUES = 8              # 스팬 상한(큐) — LLM 입력 단위를 문장 수준으로 묶는다
SIM_KEEP = 0.92                # 정규화 유사도 ≥ 이면 동일 취급 → kept
LLM_BATCH = 20                 # LLM 1호출당 스팬 수 (FR42.9)
LLM_SPAN_CAP = 400             # 영상당 LLM 스팬 상한 — 초과는 kept + unjudged
COVERAGE_MIN = 0.4             # 전사 커버리지 미만이면 병합 거부 (FR42.11)
REVERTED_RATIO_MAX = 0.30      # 원복 큐 비율 초과면 병합 거부
LEN_MIN_RATIO, LEN_MAX_RATIO, LEN_MAX_PAD = 0.5, 2.0, 10   # 줄 길이 허용 [0.5×, 2×+10]
NUM_MARK_OPEN, NUM_MARK_CLOSE = " ⟦전사: ", "⟧"            # 숫자 충돌 양쪽 표기 (FR42.10)
LLM_MODEL = os.environ.get("MERGE_LLM_MODEL", "claude-sonnet-5-5")

_NUM_TOKEN_RE = re.compile(r"\d[\d,.:%]*")
_STRIP_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_TIME_RE = re.compile(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")


class MergeError(Exception):
    pass


# ─── 경로·상태 (FR42.13 — `channel_subdirs` 무확장, 생성은 쓸 때만) ───────────
def merge_dirs(channel: str) -> dict:
    base = config.channel_dir(channel) / "merge"
    return {"base": base, "srt": base / "srt", "txt": base / "txt",
            "changes": base / "changes", "turbo": base / "turbo",
            "state": base / "state.json"}


_state_cache: dict = {}


def _invalidate_state_cache():
    _state_cache.clear()


def _read_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:                               # pragma: no cover - 손상 방어
        log.warning(f"⚠️ 병합 상태 파일을 읽지 못했습니다: {path}")
        return {}


def _write_state(path: Path, state: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    _invalidate_state_cache()


def load_state(channel: str) -> dict:
    """`merge/state.json` — mtime 캐시(`GET /videos`가 채널마다 부른다)."""
    path = merge_dirs(channel)["state"]
    try:
        st = path.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        _state_cache.pop(str(path), None)
        return {}
    hit = _state_cache.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    data = _read_state(path)
    _state_cache[str(path)] = (key, data)
    return data


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def base_source(channel: str, basename: str):
    """골격 선택(FR42.6) — `(경로, variant)`. 신선한 교정본이면 `fix`, 아니면 `src`."""
    path = corrector.pick_source(channel, basename, kind="srt")
    orig = config.channel_subdirs(channel)["srt"] / f"{basename}.srt"
    return path, ("src" if path == orig else "fix")


def is_stale(channel: str, basename: str, state=None) -> bool:
    """골격 sha가 기록과 다르면 stale — **폴백하지 않고** 배지만(DQ-81)."""
    st = (state if state is not None else load_state(channel)).get(basename) or {}
    if not st or st.get("rejected"):
        return False
    path, _ = base_source(channel, basename)
    if not path.exists():
        return True
    return st.get("base_sha") != sha256_text(path.read_text(encoding="utf-8"))


def pick_merge(channel: str, basename: str, kind: str = "txt", state=None):
    """병합본 경로(없으면 `None`). stale이어도 돌려준다(DQ-81)."""
    if kind not in ("srt", "txt"):
        raise ValueError(f"kind는 'srt'|'txt'여야 합니다: {kind!r}")
    st = (state if state is not None else load_state(channel)).get(basename) or {}
    if not st or st.get("rejected"):
        return None
    path = merge_dirs(channel)[kind] / f"{basename}.{kind}"
    return path if path.exists() else None


def video_status(channel: str) -> dict:
    """`{basename: {merged, changes, stale}}` — `GET /videos`용(FR42.14). 없으면 빈 맵."""
    state = load_state(channel)
    if not state:
        return {}
    out = {}
    for basename, st in state.items():
        if not isinstance(st, dict) or st.get("rejected"):
            continue
        changes = int(st.get("rule", 0)) + int(st.get("llm", 0)) + int(st.get("both", 0))
        out[basename] = {"merged": True, "changes": changes,
                         "stale": is_stale(channel, basename, state=state)}
    return out


def has_fresh_merge(channel: str, basename: str, state=None) -> bool:
    """대상 선정용(FR42.2) — 병합본(또는 거부 기록)이 있고 stale이 아니면 True."""
    st = (state if state is not None else load_state(channel)).get(basename)
    if not st:
        return False
    if st.get("rejected"):
        return True                      # 거부 기록도 "다시 대상이 되지 않는다"(§5.13)
    return not is_stale(channel, basename, state=state)


def forget_video(channel: str, basename: str) -> int:
    """영상 삭제 경로용(FR42.15) — `merge/` 4파일 + state 항목."""
    md = merge_dirs(channel)
    n = 0
    for key, ext in (("srt", "srt"), ("txt", "txt"), ("changes", "json"), ("turbo", "srt")):
        p = md[key] / f"{basename}.{ext}"
        if p.exists():
            p.unlink()
            n += 1
    state = _read_state(md["state"])
    if state.pop(basename, None) is not None:
        _write_state(md["state"], state)
    return n


# ─── 전사 입력 · 정규화 ───────────────────────────────────────────────────────
def _ts_sec(ts: str) -> float:
    m = _TIME_RE.search(ts)
    if not m:
        return 0.0
    h, mi, s, ms = (int(x) for x in m.groups())
    return h * 3600 + mi * 60 + s + ms / 1000


def cue_span(cue) -> tuple:
    """`corrector.Cue` 시각 줄 → (start, end) 초."""
    left, _, right = cue.time.partition("-->")
    return _ts_sec(left), _ts_sec(right)


def parse_turbo_srt(srt_text: str) -> list:
    """전사 SRT → `[{start, end, text}]`(빈 본문 제외, 시간순)."""
    segs = [{"start": s, "end": e, "text": t.strip()}
            for s, e, t in su.parse_srt(srt_text) if t and t.strip()]
    segs.sort(key=lambda x: (x["start"], x["end"]))
    return segs


def norm_text(text: str) -> str:
    """비교용 정규화 — A 화이트리스트(FR40.7) + 공백·문장부호 제거 + casefold."""
    cue = corrector.Cue(1, "1", "00:00:00,000 --> 00:00:00,000", text)
    normalized, _ = corrector.normalize([cue])
    return _STRIP_RE.sub("", normalized[0].text).casefold()


def similar(a: str, b: str) -> float:
    na, nb = norm_text(a), norm_text(b)
    if not na and not nb:
        return 1.0
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb, autojunk=False).ratio()


def num_tokens(text: str) -> list:
    """숫자 토큰(정렬·중복 제거) — `1,000`·`3.5`·`12:30`·`5%` 를 한 토큰으로 본다."""
    return sorted({t.strip(",.:") for t in _NUM_TOKEN_RE.findall(text) if t.strip(",.:")})


# ─── 시간 동기 스팬 (FR42.7, DQ-78) ───────────────────────────────────────────
def align_spans(base_cues, turbo_segs, tol: float = SYNC_TOL,
                max_cues: int = SPAN_MAX_CUES) -> list:
    """골격 큐 ↔ 전사 세그먼트 두 포인터 시간 동기.

    규칙: 큐 하나를 스팬에 넣은 뒤, 그 스팬의 끝 시각(큐 끝)보다 **중점이 앞서는** 전사
    세그먼트를 전부 흡수한다. 흡수한 마지막 세그먼트 끝과 큐 끝의 차가 `tol` 이내면 스팬을
    닫는다(둘 다 비어 있지 않을 때). 상한 큐 수에 닿으면 강제로 닫는다. 세그먼트는 정확히
    한 스팬에 들어가고(중복 없음), 큐 끝 뒤로 남은 세그먼트는 다음 스팬으로 넘어간다.
    """
    spans, j, n = [], 0, len(turbo_segs)
    cur = None
    for i, cue in enumerate(base_cues):
        s, e = cue_span(cue)
        if cur is None:
            cur = {"cues": [], "start": s, "end": e, "segs": []}
        cur["cues"].append(i)
        cur["end"] = max(cur["end"], e)
        while j < n:
            seg = turbo_segs[j]
            mid = (seg["start"] + seg["end"]) / 2
            if mid <= cur["end"] + tol:
                cur["segs"].append(seg)
                j += 1
            else:
                break
        seg_end = cur["segs"][-1]["end"] if cur["segs"] else None
        synced = seg_end is not None and abs(seg_end - cur["end"]) <= tol
        if synced or len(cur["cues"]) >= max_cues or i == len(base_cues) - 1:
            spans.append(_close_span(cur, base_cues))
            cur = None
    if cur is not None:                                  # pragma: no cover - 방어
        spans.append(_close_span(cur, base_cues))
    # 마지막 스팬 뒤로 남은 세그먼트(골격 끝 이후 발화)는 증거로 쓸 큐가 없다 → 버린다
    return spans


def _close_span(cur: dict, base_cues) -> dict:
    return {"cues": cur["cues"], "start": cur["start"], "end": cur["end"],
            "base": [base_cues[i].text for i in cur["cues"]],
            "turbo": " ".join(seg["text"] for seg in cur["segs"]),
            "turbo_dur": sum(max(0.0, seg["end"] - seg["start"]) for seg in cur["segs"])}


def coverage(spans) -> float:
    """전사 세그먼트 시간 합 / 골격 시간 합 — 오디오 불일치 신호(FR42.11)."""
    base = sum(max(0.0, sp["end"] - sp["start"]) for sp in spans)
    if base <= 0:
        return 0.0
    return min(1.0, sum(sp["turbo_dur"] for sp in spans) / base)


# ─── 규칙 선별 (FR42.8) ───────────────────────────────────────────────────────
def _rule_lines(span: dict, rules) -> tuple:
    """사전 규칙 치환이 나고 그 canonical이 전사에 있으면 적용(`rule`). 아니면 None."""
    if not rules:
        return None, []
    cues = [corrector.Cue(k + 1, str(k + 1), "00:00:00,000 --> 00:00:00,000", t)
            for k, t in enumerate(span["base"])]
    new, changes, _stats = corrector.apply_rules(cues, rules)
    applied = [c for c in changes if c.get("status") == "applied"]
    if not applied:
        return None, []
    turbo_norm = norm_text(span["turbo"])
    canon = {c["rule"].split("/", 1)[1] for c in applied}
    if not all(norm_text(c) in turbo_norm for c in canon):
        return None, []
    return [c.text for c in new], applied


def prefilter(span: dict, rules) -> dict:
    """결정적 선별 — `decision ∈ {kept, rule, llm}` + `lines`(rule일 때)."""
    base_text = " ".join(span["base"])
    if not span["turbo"].strip():
        return {"decision": "kept", "reason": "no_turbo"}
    if similar(base_text, span["turbo"]) >= SIM_KEEP:
        return {"decision": "kept", "reason": "similar"}
    lines, applied = _rule_lines(span, rules)
    if lines is not None:
        return {"decision": "rule", "lines": lines,
                "rules": sorted({c["rule"] for c in applied})}
    return {"decision": "llm"}


# ─── LLM 판정 (FR42.9, DQ-79) ─────────────────────────────────────────────────
_SYSTEM = (
    "너는 한국어 유튜브 자동 자막의 음성 인식(STT) 오류를 고치는 편집자다. "
    "각 스팬마다 '자막'(큐 줄 배열)과 같은 구간의 '전사'(더 정확한 모델의 출력)를 준다. "
    "규칙: (1) 전사를 근거로 자막의 **명백한 오인식**(잘못 들린 단어·고유명사·용어)만 고친다. "
    "(2) 어휘·어순·말투는 자막을 유지하고 내용을 추가하거나 요약하지 않는다. "
    "(3) 줄 수는 입력 큐 수와 **정확히 같아야** 하고 각 줄은 같은 시간 구간의 내용이어야 한다. "
    "(4) 전사가 틀렸을 수도 있다 — 확신이 없으면 자막 줄을 그대로 둔다. "
    "(5) 숫자는 바꾸지 않는다(숫자 충돌은 별도 처리). "
    "출력은 JSON 스키마대로만 한다."
)
_SCHEMA = {
    "type": "object",
    "properties": {
        "spans": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "lines": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "lines"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["spans"],
    "additionalProperties": False,
}


def llm_available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def _batch_prompt(items: list, context: dict) -> str:
    parts = []
    for it in items:
        ctx_before = context.get(it["id"], ("", ""))[0]
        ctx_after = context.get(it["id"], ("", ""))[1]
        lines = "\n".join(f"  {k + 1}. {t}" for k, t in enumerate(it["base"]))
        parts.append(
            f"### 스팬 {it['id']} (큐 {len(it['base'])}줄)\n"
            f"앞 문맥: {ctx_before or '(없음)'}\n"
            f"자막:\n{lines}\n"
            f"전사: {it['turbo']}\n"
            f"뒤 문맥: {ctx_after or '(없음)'}")
    return ("아래 스팬들을 규칙대로 판정해 `{\"spans\":[{\"id\":…,\"lines\":[…]}]}` 로 답하라. "
            "줄 수는 입력 큐 수와 같아야 한다.\n\n" + "\n\n".join(parts))


def _call_llm(client, prompt: str, model: str) -> dict:
    """Anthropic Messages 1회 — JSON 스키마 출력 + 서버측 fallbacks(기본)."""
    kwargs = dict(model=model, max_tokens=8000, system=_SYSTEM,
                  messages=[{"role": "user", "content": prompt}],
                  output_config={"effort": "medium",
                                 "format": {"type": "json_schema", "schema": _SCHEMA}})
    try:
        resp = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                           fallbacks="default", **kwargs)
    except TypeError:                                   # 구형 SDK — fallbacks 미지원
        resp = client.messages.create(**kwargs)
    if getattr(resp, "stop_reason", None) == "refusal":
        return {"spans": [], "_refusal": True}
    text = next((b.text for b in resp.content if getattr(b, "type", "") == "text"), "")
    return json.loads(text)


def judge_llm(candidates: list, context: dict, model: str = None, client=None,
              batch: int = LLM_BATCH) -> dict:
    """선별된 스팬 → `{id: lines}`. 줄 수 불일치·refusal·파싱 실패는 **그 스팬 누락**(= kept)."""
    if not candidates:
        return {}
    model = model or LLM_MODEL
    if client is None:
        import anthropic
        client = anthropic.Anthropic()
    out = {}
    for k in range(0, len(candidates), batch):
        items = candidates[k:k + batch]
        want = {it["id"]: len(it["base"]) for it in items}
        try:
            data = _call_llm(client, _batch_prompt(items, context), model)
        except Exception as exc:                       # 네트워크·API 오류 — 배치 통째 kept
            log.warning(f"  ⚠️ LLM 판정 실패(배치 {k // batch + 1}): {str(exc)[:80]}")
            continue
        for sp in data.get("spans") or []:
            sid = sp.get("id")
            lines = sp.get("lines")
            if sid in want and isinstance(lines, list) and len(lines) == want[sid] \
                    and all(isinstance(l, str) for l in lines):
                out[sid] = [l.strip() for l in lines]
    return out


# ─── 숫자 · 검증 (FR42.10~42.11) ──────────────────────────────────────────────
def apply_numbers(span: dict, lines: list) -> tuple:
    """숫자 토큰 집합이 골격 ≠ 전사면 골격 줄 유지 + 양쪽 표기(`both`). 아니면 그대로."""
    base_nums = set(num_tokens(" ".join(span["base"])))
    # 전사에만 있는 숫자 토큰만 보여 준다(카나리아 실측: "3D"처럼 양쪽에 같은 숫자가 있으면 나열하지
    # 않는다). 전사에 숫자가 없거나(한글 수사 "세 가지") 전사 숫자가 골격의 부분집합이면 판정하지
    # 않는다 — 정밀도 우선(DQ-53 정신)
    diff = sorted(set(num_tokens(span["turbo"])) - base_nums)
    if not diff:
        return lines, False
    mark = NUM_MARK_OPEN + ", ".join(diff) + NUM_MARK_CLOSE
    out = list(span["base"])
    out[-1] = out[-1] + mark
    return out, True


def _line_violation(old: str, new: str, turbo: str) -> str:
    core = new.split(NUM_MARK_OPEN)[0]            # 양쪽 표기 마커는 길이·URL 검사에서 제외
    lo, hi = len(old) * LEN_MIN_RATIO, len(old) * LEN_MAX_RATIO + LEN_MAX_PAD
    if not (lo <= len(core) <= hi):
        return "length"
    allowed = set(num_tokens(old)) | set(num_tokens(turbo))
    if not set(num_tokens(new.replace(NUM_MARK_OPEN, " ").replace(NUM_MARK_CLOSE, " "))) <= allowed:
        return "digits_added"
    if corrector._URL_RE.findall(old) != corrector._URL_RE.findall(core):
        return "url_changed"
    if corrector._TIMECODE_RE.findall(old) != corrector._TIMECODE_RE.findall(core):
        return "timecode_changed"
    return ""


def verify(base_cues, new_cues, span_log: list) -> int:
    """위반 큐 원복(`reverted`). 큐 수·타임스탬프 불일치는 구조 파괴 → `MergeError`."""
    if len(base_cues) != len(new_cues):
        raise MergeError(f"큐 수가 달라졌습니다: {len(base_cues)} → {len(new_cues)}")
    turbo_by_cue = {}
    log_by_cue = {}
    for sp in span_log:
        for i in sp["cues"]:
            turbo_by_cue[i] = sp["turbo"]
            log_by_cue[i] = sp
    reverted = 0
    for i, (old, new) in enumerate(zip(base_cues, new_cues)):
        if old.time != new.time or old.num_raw != new.num_raw:
            raise MergeError(f"큐 {old.number}의 타임스탬프가 변했습니다.")
        if old.text == new.text:
            continue
        reason = _line_violation(old.text, new.text, turbo_by_cue.get(i, ""))
        if not reason:
            continue
        new.text = old.text
        reverted += 1
        sp = log_by_cue.get(i)
        if sp is not None:
            sp["decision"] = "reverted"
            sp["reason"] = reason
            sp["result"] = [base_cues[k].text for k in sp["cues"]]
    return reverted


# ─── 영상 1편 병합 (FR42.6~42.13) ─────────────────────────────────────────────
def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def merge_text(base_srt: str, turbo_srt: str, rules=(), use_llm: bool = True,
               llm_client=None, llm_model: str = None) -> dict:
    """순수 함수 — 파일을 읽고 쓰지 않는다. 반환: `{srt, spans, summary, rejected}`."""
    base_cues = corrector.parse_cues(base_srt)
    if not base_cues:
        raise MergeError("골격 SRT에 큐가 없습니다.")
    segs = parse_turbo_srt(turbo_srt)
    spans = align_spans(base_cues, segs)
    cov = coverage(spans)
    summary = {"spans": len(spans), "kept": 0, "rule": 0, "llm": 0, "both": 0,
               "reverted": 0, "unjudged": 0, "coverage": round(cov, 3)}
    if cov < COVERAGE_MIN:
        return {"srt": None, "spans": [], "summary": summary,
                "rejected": f"coverage {cov:.2f} < {COVERAGE_MIN}"}

    # 1) 결정적 선별
    pre = [prefilter(sp, rules) for sp in spans]
    for sp, p in zip(spans, pre):
        sp["decision"] = p["decision"]
        sp["result"] = list(p.get("lines") or sp["base"])
        if p.get("rules"):
            sp["rules"] = p["rules"]
    cand_ids = [i for i, p in enumerate(pre) if p["decision"] == "llm"]

    # 2) LLM — 상한·키 유무
    llm_ids = cand_ids[:LLM_SPAN_CAP]
    for i in cand_ids[LLM_SPAN_CAP:]:
        spans[i]["decision"] = "kept"; spans[i]["reason"] = "cap"
        summary["unjudged"] += 1
    judged = {}
    if llm_ids and use_llm and (llm_client is not None or llm_available()):
        context = {}
        for i in llm_ids:
            prev = " ".join(spans[i - 1]["base"]) if i > 0 else ""
            nxt = " ".join(spans[i + 1]["base"]) if i + 1 < len(spans) else ""
            context[i] = (prev[-120:], nxt[:120])
        cands = [{"id": i, "base": spans[i]["base"], "turbo": spans[i]["turbo"]} for i in llm_ids]
        judged = judge_llm(cands, context, model=llm_model, client=llm_client)
    elif llm_ids:
        summary["unjudged"] += len(llm_ids)
        for i in llm_ids:
            spans[i]["decision"] = "kept"; spans[i]["reason"] = "no_llm"
    for i in llm_ids:
        if i in judged:
            spans[i]["decision"] = "llm"
            spans[i]["result"] = judged[i]
        elif spans[i]["decision"] == "llm":
            spans[i]["decision"] = "kept"; spans[i]["reason"] = "llm_unanswered"

    # 3) 숫자 충돌 — 결정적 양쪽 표기 (LLM 결과를 덮는다). kept도 숫자가 다르면 both.
    for sp in spans:
        if sp["decision"] in ("kept", "llm", "rule") and sp.get("reason") != "no_turbo":
            lines, both = apply_numbers(sp, sp["result"])
            if both:
                sp["result"] = lines
                sp["decision"] = "both"

    # 4) 조립 + 검증
    new_cues = [c.clone() for c in base_cues]
    for sp in spans:
        if sp["decision"] in ("rule", "llm", "both"):
            for k, i in enumerate(sp["cues"]):
                new_cues[i].text = sp["result"][k] if k < len(sp["result"]) else base_cues[i].text
    summary["reverted"] = verify(base_cues, new_cues, spans)      # reverted는 여기서 이미 센다
    for sp in spans:
        if sp["decision"] in ("kept", "rule", "llm", "both"):
            summary[sp["decision"]] += 1
    # 변경 없는 llm/rule 스팬은 kept로 센다(본문이 같으면 변경이 아니다)
    for sp in spans:
        if sp["decision"] in ("rule", "llm") and sp["result"] == sp["base"]:
            summary[sp["decision"]] -= 1; summary["kept"] += 1
            sp["decision"] = "kept"; sp["reason"] = "unchanged"
    changed = summary["rule"] + summary["llm"] + summary["both"]
    if len(base_cues) and summary["reverted"] / len(base_cues) > REVERTED_RATIO_MAX:
        return {"srt": None, "spans": spans, "summary": summary,
                "rejected": f"reverted {summary['reverted']}/{len(base_cues)} > {REVERTED_RATIO_MAX}"}
    summary["changed"] = changed
    return {"srt": corrector.render_cues(new_cues), "spans": spans,
            "summary": summary, "rejected": None}


def merge_video(channel: str, basename: str, turbo_srt: str, *, rules=None,
                use_llm: bool = True, model_name: str = "", llm_client=None,
                llm_model: str = None) -> dict:
    """영상 1편 — 골격 선택 → `merge_text` → `merge/` 5종 기록 + state. 원본·교정본 불변."""
    base_path, variant = base_source(channel, basename)
    if not base_path.exists():
        raise MergeError(f"골격 자막이 없습니다: {base_path}")
    base_srt = base_path.read_text(encoding="utf-8")
    if rules is None:
        rules = glossary.load(glossary.resolve(channel))
    res = merge_text(base_srt, turbo_srt, rules=rules, use_llm=use_llm,
                     llm_client=llm_client, llm_model=llm_model)
    md = merge_dirs(channel)
    state = _read_state(md["state"])
    entry = {"engine": ENGINE, "model": model_name,
             "llm_model": (llm_model or LLM_MODEL) if (use_llm and res["summary"].get("llm", 0)) else None,
             "base_variant": variant, "base_sha": sha256_text(base_srt),
             "turbo_sha": sha256_text(turbo_srt), "created_at": _now(), **res["summary"]}
    if res["rejected"]:
        # 거부 — 산출물은 지우고(이전 것이 남아 있으면 혼동) 사유만 기록
        for key, ext in (("srt", "srt"), ("txt", "txt"), ("changes", "json"), ("turbo", "srt")):
            (md[key] / f"{basename}.{ext}").unlink(missing_ok=True)
        entry["rejected"] = res["rejected"]
        state[basename] = entry
        _write_state(md["state"], state)
        log.warning(f"  ⛔ 병합 거부 {basename}: {res['rejected']}")
        return entry
    for key in ("srt", "txt", "changes", "turbo"):
        md[key].mkdir(parents=True, exist_ok=True)
    (md["srt"] / f"{basename}.srt").write_text(res["srt"], encoding="utf-8")
    (md["txt"] / f"{basename}.txt").write_text(su.srt_to_txt(res["srt"]), encoding="utf-8")
    (md["turbo"] / f"{basename}.srt").write_text(turbo_srt, encoding="utf-8")
    changes = [{k: v for k, v in sp.items() if k != "turbo_dur"} for sp in res["spans"]]
    (md["changes"] / f"{basename}.json").write_text(
        json.dumps(changes, ensure_ascii=False, indent=1), encoding="utf-8")
    state[basename] = entry
    _write_state(md["state"], state)
    s = res["summary"]
    log.info(f"  🔀 병합 {basename}: 스팬 {s['spans']} · 유지 {s['kept']} · 규칙 {s['rule']} · "
             f"LLM {s['llm']} · 숫자양쪽 {s['both']} · 원복 {s['reverted']} · 미판정 {s['unjudged']}")
    return entry
