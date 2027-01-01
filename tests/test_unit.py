"""단위 검증 — V-U1~V-U11. 외부 네트워크 불필요."""
import os
import re
import sys
import json
import shutil
import hashlib
import subprocess
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "dashboard"))

import unittest.mock as mock

import pytest
import yaml

import config
import subtitle_utils as su
from channel_registry import ChannelRegistry
from state_manager import StateManager
import quality_checker as qc


# ─── V-U1: 파일명 형식·srt/txt 동일성 ────────────────────────────────────────
def test_make_basename():
    name = su.make_basename("20240315", "오늘의 분석!")
    assert name.startswith("20240315_")
    assert "/" not in name and ":" not in name
    # srt·txt 동일 베이스명 보장
    assert name == su.make_basename("20240315", "오늘의 분석!")


def test_sanitize_special_chars():
    out = su.sanitize("채널명/특수:문자*테스트?")
    assert all(c not in out for c in '/\\:*?"<>|')


# ─── V-U2: VTT → SRT 변환 ────────────────────────────────────────────────────
def test_vtt_to_srt():
    vtt = """WEBVTT

00:00:01.000 --> 00:00:03.000
첫 번째 자막

00:00:03.000 --> 00:00:05.000
두 번째 자막
"""
    srt = su.vtt_to_srt(vtt)
    assert "1\n" in srt
    assert "00:00:01,000 --> 00:00:03,000" in srt
    assert "첫 번째 자막" in srt


def test_vtt_dedup():
    """자동생성 누적 중복 제거."""
    vtt = """WEBVTT

00:00:01.000 --> 00:00:03.000
안녕

00:00:01.500 --> 00:00:03.500
안녕 반갑습니다
"""
    srt = su.vtt_to_srt(vtt)
    # "안녕"만 있는 불완전 블록은 제거되어야 함
    assert "안녕 반갑습니다" in srt


def test_vtt_dedup_sliding():
    """슬라이딩 롤링 캡션(F-7): 블록 꼬리 줄 == 다음 블록 머리 줄 → 각 줄이 한 번만 남는다."""
    vtt = """WEBVTT

00:00:03.280 --> 00:00:06.030
분석실입니다. 오늘은 클로드 코드에서
히든 세팅이라고 해서 얼마만큼 내가

00:00:06.040 --> 00:00:08.230
히든 세팅이라고 해서 얼마만큼 내가
지금 토큰을 사용하고 어떤

00:00:08.240 --> 00:00:10.030
지금 토큰을 사용하고 어떤
프로젝트인지 모델은 어떤 걸
"""
    txt = su.srt_to_txt(su.vtt_to_srt(vtt))
    # 슬라이딩 겹침 줄이 한 번씩만 남고 (F-7), 문장 단위로 재배치된다 (FR23)
    assert txt.count("히든 세팅이라고 해서 얼마만큼 내가") == 1
    assert txt.count("지금 토큰을 사용하고 어떤") == 1
    assert txt.splitlines()[0] == "분석실입니다."


def test_srt_to_txt():
    srt = "1\n00:00:01,000 --> 00:00:03,000\n자막 내용\n"
    txt = su.srt_to_txt(srt)
    assert txt == "자막 내용"
    assert "00:00" not in txt


# ─── FR23: 문장 단위 줄바꿈 (reflow) ─────────────────────────────────────────
def test_reflow_korean():
    """한국어: 문장 중간 줄바꿈 제거, 문장부호 뒤에서만 개행."""
    srt = ("1\n00:00:01,000 --> 00:00:03,000\n안녕하세요. 오늘은 클로드\n"
           "\n2\n00:00:03,000 --> 00:00:05,000\n코드에서 히든 세팅을 살펴봅니다. 시작하죠!\n")
    txt = su.srt_to_txt(srt)
    assert txt.splitlines() == [
        "안녕하세요.",
        "오늘은 클로드 코드에서 히든 세팅을 살펴봅니다.",
        "시작하죠!",
    ]


def test_reflow_english():
    """영어: 마침표·물음표 뒤 개행, 문장 중간 줄바꿈 제거."""
    srt = ("1\n00:00:01,000 --> 00:00:03,000\nWelcome back. Today we\n"
           "\n2\n00:00:03,000 --> 00:00:05,000\nlook at hidden settings. Ready?\n")
    txt = su.srt_to_txt(srt)
    assert txt.splitlines() == [
        "Welcome back.",
        "Today we look at hidden settings.",
        "Ready?",
    ]


def test_reflow_edge_cases():
    """무공백 한글 연결은 개행, 소수점·버전 표기는 보존."""
    assert su.reflow_sentences("소개하겠습니다.이 기능은 좋아요") == \
        "소개하겠습니다.\n이 기능은 좋아요"
    assert su.reflow_sentences("오퍼스 4.5 모델이 3.5배 빠릅니다") == \
        "오퍼스 4.5 모델이 3.5배 빠릅니다"


# ─── V-U6: SRT 120초 윈도우 청킹 ─────────────────────────────────────────────
def test_chunk_by_srt():
    srt = """1
00:00:00,000 --> 00:00:30,000
구간 A

2
00:01:00,000 --> 00:01:30,000
구간 B

3
00:02:30,000 --> 00:03:00,000
구간 C
"""
    chunks = su.chunk_by_srt(srt, window_sec=120)
    assert len(chunks) >= 2
    assert chunks[0]["start_sec"] == 0
    # start_seconds가 URL 링크 생성에 쓰임
    assert all("start_sec" in c for c in chunks)


def test_chunk_text():
    text = "첫 문장입니다. 두 번째 문장. 세 번째 문장."
    chunks = su.chunk_text(text, max_chars=1000)
    assert len(chunks) == 1
    assert "첫 문장" in chunks[0]


# ─── V-U7: URL → 채널명 추출 ─────────────────────────────────────────────────
def test_extract_handle():
    assert ChannelRegistry.extract_handle("https://youtube.com/@두두감자") == "두두감자"
    assert ChannelRegistry.extract_handle("https://youtube.com/@handle/videos") == "handle"


def test_extract_handle_encoded():
    # %EB%91%90%EB%91%90%EA%B0%90%EC%9E%90 = 두두감자
    url = "https://www.youtube.com/@%EB%91%90%EB%91%90%EA%B0%90%EC%9E%90"
    assert ChannelRegistry.extract_handle(url) == "두두감자"


def test_normalize_url():
    assert ChannelRegistry.normalize_url("https://youtube.com/@ch").endswith("/videos")
    assert ChannelRegistry.normalize_url("https://youtube.com/@ch/videos").endswith("/videos")


# ─── V-U4: 수정 감지 (mock state) ────────────────────────────────────────────
def test_is_updated(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "OUTPUT_BASE", tmp_path)
    sm = StateManager("testch")
    sm.mark_done("vid1", {"upload_date": "20240101", "modified_date": "20240101",
                          "sub_type": "manual", "basename": "x"})
    # 동일 → skip
    assert sm.decide("vid1", "20240101", "20240101") == "skip"
    # 수정됨 → updated
    assert sm.decide("vid1", "20240202", "20240101") == "updated"
    # 신규 → new
    assert sm.decide("vid2", "20240101", "20240101") == "new"


# ─── FR16.5: 진행 중 라이브 가드 (단일 URL 경로) ─────────────────────────────
def test_live_in_progress_guard(tmp_path, monkeypatch):
    """진행/예약 라이브는 live_wait 반환 + state 미기록 → 종료 후 재추출 가능."""
    import sys
    import unittest.mock as mock
    import config
    monkeypatch.setattr(config, "OUTPUT_BASE", tmp_path)
    monkeypatch.setitem(sys.modules, "yt_dlp", mock.MagicMock())
    from extractor import Extractor

    ext = Extractor({"name": "livech", "url": "https://www.youtube.com/@livech/videos"})
    for status in ("is_live", "is_upcoming"):
        result = ext.process_video("LIVEVID0001", "new",
                                   info={"id": "LIVEVID0001", "title": "진행중 라이브",
                                         "live_status": status})
        assert result == "live_wait"
        assert "LIVEVID0001" not in ext.state.state   # 기록 없음 → 다음에 new로 재시도
    # 종료된 라이브(was_live)는 정상 경로로 진행되어야 함 — 자막 없음이면 no_sub
    result = ext.process_video("LIVEVID0001", "new",
                               info={"id": "LIVEVID0001", "title": "끝난 라이브",
                                     "live_status": "was_live", "upload_date": "20260101"})
    assert result == "no_sub"
    assert ext.state.state["LIVEVID0001"]["sub_type"] == "none"


# ─── V-U10: 멤버십 재시도 (FR19.1, DQ-10) ────────────────────────────────────
def test_members_only_retry(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "OUTPUT_BASE", tmp_path)
    cookie = tmp_path / "cookies.txt"
    monkeypatch.setattr(config, "COOKIE_FILE", cookie)
    ff_dir = tmp_path / "firefox_profile"
    monkeypatch.setattr(config, "FIREFOX_PROFILE", ff_dir)

    sm = StateManager("testch")
    sm.state["m1"] = {"upload_date": "00000000", "modified_date": "members_only",
                      "sub_type": "members_only", "extracted_at": "", "basename": ""}
    sm.mark_done("v1", {"upload_date": "20240101", "modified_date": "20240101",
                        "sub_type": "auto", "basename": "x"})

    # 인증 수단 없음 → 기존대로 skip
    assert sm.decide("m1", None, None) == "skip"
    # 쿠키 파일 있음 → 매 run 재시도
    cookie.write_text("# netscape\n", encoding="utf-8")
    assert sm.decide("m1", None, None) == "updated"
    # 일반 항목은 영향 없음
    assert sm.decide("v1", None, None) == "skip"
    # 쿠키 파일 대신 Firefox 프로필만 있어도 재시도 (FR13.6 → FR19.1)
    cookie.unlink()
    assert sm.decide("m1", None, None) == "skip"
    ff_dir.mkdir()
    (ff_dir / "cookies.sqlite").write_bytes(b"")
    assert sm.decide("m1", None, None) == "updated"


# ─── FR13.6: Firefox 쿠키 직접 읽기 ──────────────────────────────────────────
def test_ydl_opts_firefox_priority(tmp_path, monkeypatch):
    """Firefox 프로필이 있으면 cookiesfrombrowser 사용, 없으면 cookiefile 폴백."""
    import sys
    import unittest.mock as mock
    import config
    monkeypatch.setattr(config, "OUTPUT_BASE", tmp_path)
    monkeypatch.setitem(sys.modules, "yt_dlp", mock.MagicMock())
    ff_dir = tmp_path / "firefox_profile"
    monkeypatch.setattr(config, "FIREFOX_PROFILE", ff_dir)
    cookie = tmp_path / "cookies.txt"
    cookie.write_text("# netscape\n", encoding="utf-8")
    monkeypatch.setattr(config, "COOKIE_FILE", cookie)
    monkeypatch.setattr(config, "COOKIE_WORKFILE", tmp_path / "work.txt")
    from extractor import Extractor

    ext = Extractor({"name": "ffch", "url": "https://www.youtube.com/@ffch/videos"})
    # Firefox 없음 → cookiefile 폴백
    opts = ext._ydl_opts(skip_download=True)
    assert "cookiesfrombrowser" not in opts and "cookiefile" in opts
    # Firefox 프로필 존재 → cookiesfrombrowser 우선, cookiefile 미사용
    ff_dir.mkdir()
    (ff_dir / "cookies.sqlite").write_bytes(b"")
    opts = ext._ydl_opts(skip_download=True)
    assert opts["cookiesfrombrowser"] == ("firefox", str(ff_dir), None, None)
    assert "cookiefile" not in opts


# ─── FR32.1: 제목 언어 고정 (DQ-20) ──────────────────────────────────────────
def test_ydl_opts_pins_title_language(tmp_path, monkeypatch):
    """채널 lang을 extractor_args.youtube.lang으로 고정 — 스캔·추출 제목 언어 일치."""
    import sys
    import unittest.mock as mock
    import config
    monkeypatch.setattr(config, "OUTPUT_BASE", tmp_path)
    monkeypatch.setattr(config, "FIREFOX_PROFILE", tmp_path / "no_ff")
    monkeypatch.setattr(config, "COOKIE_FILE", tmp_path / "no_cookie.txt")
    monkeypatch.setitem(sys.modules, "yt_dlp", mock.MagicMock())
    from extractor import Extractor

    ext = Extractor({"name": "langch", "url": "https://www.youtube.com/@langch/videos",
                     "lang": "ja"})
    assert ext._ydl_opts(extract_flat=True)["extractor_args"]["youtube"]["lang"] == ["ja"]
    # 채널 lang 미지정 → 기본 언어
    ext2 = Extractor({"name": "langch2", "url": "https://www.youtube.com/@langch2/videos"})
    assert (ext2._ydl_opts()["extractor_args"]["youtube"]["lang"]
            == [config.DEFAULT_LANG])
    # self 없는 호출 경로(jobs._probe_opts)도 기본 언어로 동작
    opts = Extractor._ydl_opts(None, skip_download=True)
    assert opts["extractor_args"]["youtube"]["lang"] == [config.DEFAULT_LANG]
    # 공유 상수를 오염시키지 않는다
    assert "extractor_args" not in config.YTDLP_COMMON


# ─── FR32.2: URL → 등록 채널명 역조회 (DQ-19) ────────────────────────────────
def test_resolve_name_prefers_registry(tmp_path):
    """등록명≠URL핸들이어도 등록명을 돌려준다 — 없는 폴더 조회·중복 추출 방지."""
    yml = tmp_path / "channels.yaml"
    reg = ChannelRegistry(yaml_path=yml)
    reg.data = {"channels": {
        "소수몽키": {"url": "https://www.youtube.com/@sosumonkey/videos", "lang": "ko"},
        "호두감자": {"url": "https://youtube.com/@두두감자/videos", "lang": "ko"},
    }}
    # 등록된 URL의 핸들로 조회 → 등록명
    assert reg.resolve_name("https://www.youtube.com/@sosumonkey/streams/videos") == "소수몽키"
    assert reg.resolve_name("https://youtube.com/@두두감자") == "호두감자"
    # 등록명 자체로 조회해도 등록명 (대소문자 무시)
    assert reg.resolve_name("https://www.youtube.com/@소수몽키") == "소수몽키"
    # 미등록 채널 → 기존 규칙(핸들) 폴백
    assert reg.resolve_name("https://www.youtube.com/@신규채널/videos") == "신규채널"
    # 핸들 추출 불가 URL은 기존대로 ValueError
    with pytest.raises(ValueError):
        reg.resolve_name("https://example.com/foo")


# ─── FR33.1~33.2: 증분 인덱싱 판정 (DQ-21) ───────────────────────────────────
class _FakeCol:
    """col.get(where=, include=)만 흉내내는 최소 스텁."""
    def __init__(self, rows):        # rows: {id: (doc, meta)}
        self.rows = rows
    def get(self, where=None, include=None):
        vid = (where or {}).get("video_id")
        items = [(i, d, m) for i, (d, m) in self.rows.items()
                 if m.get("video_id") == vid]
        return {"ids": [i for i, _, _ in items],
                "documents": [d for _, d, _ in items],
                "metadatas": [m for _, _, m in items]}


def test_unchanged_detects_identical_and_changes():
    from kl_indexer import KLIndexer
    ids = ["v1_0", "v1_1"]
    docs = ["첫 청크", "둘째 청크"]
    metas = [{"video_id": "v1", "title": "제목", "chunk_index": 0},
             {"video_id": "v1", "title": "제목", "chunk_index": 1}]
    same = _FakeCol({i: (d, m) for i, d, m in zip(ids, docs, metas)})
    assert KLIndexer._unchanged(same, "v1", ids, docs, metas) is True

    # 본문이 바뀌면 재임베딩 (청크 수가 같아도 잡아낸다)
    moved = _FakeCol({"v1_0": ("첫 청크", metas[0]),
                      "v1_1": ("다른 내용", metas[1])})
    assert KLIndexer._unchanged(moved, "v1", ids, docs, metas) is False

    # 메타(제목·카테고리)가 바뀌면 재임베딩 — 이름 변경 반영
    retitled = _FakeCol({"v1_0": (docs[0], {**metas[0], "title": "새 제목"}),
                         "v1_1": (docs[1], metas[1])})
    assert KLIndexer._unchanged(retitled, "v1", ids, docs, metas) is False

    # 청크 수가 다르면 재임베딩
    partial = _FakeCol({"v1_0": (docs[0], metas[0])})
    assert KLIndexer._unchanged(partial, "v1", ids, docs, metas) is False

    # 미인덱싱(빈 컬렉션) → 재임베딩
    assert KLIndexer._unchanged(_FakeCol({}), "v1", ids, docs, metas) is False

    # 조회 실패는 보수적으로 "변경됨"
    class Boom:
        def get(self, **kw): raise RuntimeError("chroma 손상")
    assert KLIndexer._unchanged(Boom(), "v1", ids, docs, metas) is False


# ─── V-U5: 품질 규칙 검토 ────────────────────────────────────────────────────
def test_quality_normal():
    text = "오늘은 삼성전자 주가 전망에 대해 분석해보겠습니다. " * 10
    verdict, reason, metrics = qc.check_rules(text)
    assert verdict == "OK"


def test_quality_too_short():
    verdict, reason, _ = qc.check_rules("짧은 자막")
    assert verdict == "SUSPECT"
    assert "단어수" in reason


def test_quality_repeated():
    text = "\n".join(["같은 문장입니다"] * 20)
    verdict, reason, _ = qc.check_rules(text)
    assert verdict == "SUSPECT"
    assert "반복" in reason


def test_korean_ratio():
    assert qc.korean_ratio("안녕하세요") > 0.9
    assert qc.korean_ratio("hello world") < 0.1


# ─── V-U32: 종목 추출 — 문맥 근거 (FR12.2 · DQ-43) ──────────────────────────
# 실측 오탐(_workspace/34_ticker_bug.md: 26/441건 = 100% 오탐)을 그대로 고정한다.
@pytest.mark.parametrize("text", [
    # ① 제목 앞머리 날짜 YYMMDD — 오탐 22종의 실제 문자열
    "[주식] 260819 코스닥 - 코스피 - 다시 코스닥으로",
    "[주식]  260703 슈퍼 변동성 시장, 들고 갈 것들",
    "[주식] 260706 핵심만 빠르게 / 다른 건 필요 없다",
    # ② 설명란 계좌번호 — 숫자 나열 인접
    "🎁 후원 계좌 : 우리은행 /1002 763 241686 / 박 * *",
    "사업자 등록번호 안내 : 123-45-67890",
    "문의 010-1234-5678",
    # ③ URL 안의 숫자 조각
    "https://blog.naver.com/supersell201/221927411687",
    "https://contents.premium.naver.com/kiwoom/thestock/contents/220531171207062rn",
    # ④ 근거 없는 맨 6자리 (구 규칙이 채택하던 형태)
    "삼성전자 005930 와 분석",
    "조회수 123456 돌파",
    # ⑤ 종목과 무관한 라벨 · 약한 근거 + 날짜
    "쿠폰코드 123456 입력하세요",
    "인증코드: 260819",
    "(260819) 방송분",
])
def test_extract_tickers_rejects_noise(text):
    """근거 없는 6자리는 채택하지 않는다 — 빈 값이 정확한 결과다 (FR12.2)."""
    from meta_collector import extract_tickers
    assert extract_tickers(text) == []


@pytest.mark.parametrize("text,expected", [
    ("종목코드: 005930 삼성전자 분석", ["005930"]),          # 강한 라벨
    ("단축코드 035720", ["035720"]),
    ("티커 373220 LG에너지솔루션", ["373220"]),
    ("종목코드는 010130 고려아연", ["010130"]),              # 날짜형이어도 강한 라벨이면 채택
    ("KRX:005930 vs $AAPL", ["005930", "AAPL"]),
    ("005930.KS 차트", ["005930"]),
    ("삼성전자(005930) 목표가 상향", ["005930"]),            # 괄호 단독 표기
    ("코드: 042700 한미반도체", ["042700"]),
    ("종목코드 005930, 000660 두 종목", ["005930", "000660"]),  # 나열 이어받기
    ("$TSLA $NVDA 실적", ["TSLA", "NVDA"]),                  # 미국 티커는 $ 접두가 근거
])
def test_extract_tickers_accepts_with_context(text, expected):
    from meta_collector import extract_tickers
    assert extract_tickers(text) == expected


def test_backfill_tickers_dry_run_then_apply(tmp_path, monkeypatch):
    """백필은 기본 dry-run(쓰기 없음), --apply에서만 meta를 갱신한다 (FR12.2)."""
    import json as _json
    import config as cfg
    import meta_collector
    monkeypatch.setattr(cfg, "OUTPUT_BASE", tmp_path)
    monkeypatch.setattr(cfg, "CHANNELS_YAML", tmp_path / "channels.yaml")
    dirs = cfg.channel_subdirs("테스트채널")
    dirs["meta"].mkdir(parents=True); dirs["desc"].mkdir(parents=True)
    meta = {"id": "v1", "title": "[주식] 260819 코스닥", "tags": [],
            "tickers": ["260819"]}
    mp = dirs["meta"] / "20260819_test.json"
    mp.write_text(_json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    (dirs["desc"] / "20260819_test.txt").write_text(
        "🎁 후원 계좌 : 우리은행 /1002 763 241686 / 박 * *", encoding="utf-8")

    dry = meta_collector.backfill_tickers("테스트채널")
    assert dry["scanned"] == 1 and dry["changed"] == 1 and dry["removed"] == 1
    assert _json.loads(mp.read_text(encoding="utf-8"))["tickers"] == ["260819"]  # 미기록

    applied = meta_collector.backfill_tickers("테스트채널", apply=True)
    assert applied["changed"] == 1
    assert _json.loads(mp.read_text(encoding="utf-8"))["tickers"] == []
    # 멱등: 두 번째 호출은 변경 0
    assert meta_collector.backfill_tickers("테스트채널", apply=True)["changed"] == 0


# ─── V-U11: URL 분류 (FR17.1) ────────────────────────────────────────────────
@pytest.mark.parametrize("url,kind,ident", [
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "video", "dQw4w9WgXcQ"),
    ("https://youtu.be/dQw4w9WgXcQ", "video", "dQw4w9WgXcQ"),
    ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "video", "dQw4w9WgXcQ"),
    ("https://www.youtube.com/live/dQw4w9WgXcQ", "video", "dQw4w9WgXcQ"),
])
def test_classify_url_video(url, kind, ident):
    from jobs import classify_url
    assert classify_url(url) == (kind, ident)


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/@두두감자",
    "https://www.youtube.com/@handle/videos",
    "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv",
])
def test_classify_url_channel(url):
    from jobs import classify_url
    kind, value = classify_url(url)
    assert kind == "channel"
    assert value == url


def test_classify_url_invalid():
    from jobs import classify_url
    with pytest.raises(ValueError):
        classify_url("https://example.com/videos")


# ─── V-U11b: 재생목록 URL 분류 (FR24.1) ─────────────────────────────────────
def test_classify_url_playlist():
    from jobs import classify_url
    url = "https://www.youtube.com/playlist?list=PLnDn1H0jzj2irPsp9sy5HJZ-435yMOXy_"
    assert classify_url(url) == ("playlist", url)


def test_classify_url_watch_with_list_is_video():
    """watch?v=…&list=…는 재생목록이 아니라 단일 영상으로 처리한다 (FR24.1)."""
    from jobs import classify_url
    assert classify_url(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLxyz"
    ) == ("video", "dQw4w9WgXcQ")


# ─── V-U16: 이름 변경 (FR31) ────────────────────────────────────────────────
def test_registry_rename(tmp_path):
    reg = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    reg.add("https://youtube.com/@옛채널")
    reg.set_group("옛채널", "폴더A")
    reg.rename("옛채널", "새채널")
    reg2 = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    assert "옛채널" not in reg2.names()
    assert reg2.get("새채널")["group"] == "폴더A", "설정 보존"
    with pytest.raises(KeyError):
        reg2.rename("없는채널", "x")
    reg2.add("https://youtube.com/@다른채널")
    with pytest.raises(ValueError):
        reg2.rename("다른채널", "새채널")     # 중복 금지


def test_rename_channel_moves_folder(tmp_path, monkeypatch):
    import config as cfg
    monkeypatch.setattr(cfg, "OUTPUT_BASE", tmp_path / "out")
    monkeypatch.setattr(cfg, "CHANNELS_YAML", tmp_path / "channels.yaml")
    import renamer
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@무브채널")
    old_dir = cfg.channel_dir("무브채널")
    (old_dir / "txt").mkdir(parents=True)
    (old_dir / "txt" / "a.txt").write_text("자막", encoding="utf-8")
    renamer.rename_channel("무브채널", "이동됨")
    assert not old_dir.exists()
    assert (cfg.channel_dir("이동됨") / "txt" / "a.txt").read_text(encoding="utf-8") == "자막"


def test_rename_video_and_category(tmp_path, monkeypatch):
    import json as _json
    import config as cfg
    monkeypatch.setattr(cfg, "OUTPUT_BASE", tmp_path / "out")
    import renamer
    monkeypatch.setattr(renamer, "_indexer",
                        lambda ch: type("Idx", (), {
                            "update_video_metadata": staticmethod(lambda vid, f: 3)})())
    meta_dir = cfg.channel_subdirs("ch1")["meta"]
    meta_dir.mkdir(parents=True)
    (meta_dir / "v.json").write_text(_json.dumps(
        {"id": "vid1", "title": "옛제목", "playlists": ["옛카테고리", "유지"]},
        ensure_ascii=False), encoding="utf-8")
    (cfg.channel_dir("ch1") / "playlists.json").write_text(
        _json.dumps({"vid1": ["옛카테고리", "유지"]}, ensure_ascii=False), encoding="utf-8")
    # 영상 제목
    res = renamer.rename_video_title("ch1", "v", "새제목")
    assert res == {"title": "새제목", "chunks": 3}
    meta = _json.loads((meta_dir / "v.json").read_text(encoding="utf-8"))
    assert meta["title"] == "새제목"
    # 카테고리 (다른 태그는 유지)
    res2 = renamer.rename_category(["ch1"], "옛카테고리", "새카테고리")
    assert res2["videos"] == 1
    meta = _json.loads((meta_dir / "v.json").read_text(encoding="utf-8"))
    assert meta["playlists"] == ["새카테고리", "유지"]
    pl = _json.loads((cfg.channel_dir("ch1") / "playlists.json").read_text(encoding="utf-8"))
    assert pl["vid1"] == ["새카테고리", "유지"]


# ─── V-U13: 챕터 정규화 (FR27.1) ────────────────────────────────────────────
def test_normalize_chapters():
    from meta_collector import MetaCollector
    raw = [{"start_time": 0.0, "end_time": 62.5, "title": "인트로"},
           {"start_time": 62.5, "end_time": 300, "title": " 본론 "},
           {"start_time": None, "end_time": None, "title": "무시안됨"},
           "깨진 항목"]
    got = MetaCollector._normalize_chapters(raw)
    assert got[0] == {"start": 0, "end": 62, "title": "인트로"}
    assert got[1] == {"start": 62, "end": 300, "title": "본론"}
    assert got[2] == {"start": 0, "end": 0, "title": "무시안됨"}
    assert len(got) == 3                       # dict 아닌 항목만 걸러짐
    assert MetaCollector._normalize_chapters(None) == []


# ─── V-U14: Whisper SRT 조립 (FR30.2) ───────────────────────────────────────
def test_segments_to_srt():
    from transcriber import segments_to_srt, _srt_ts
    assert _srt_ts(0) == "00:00:00,000"
    assert _srt_ts(3661.5) == "01:01:01,500"
    segs = [{"start": 0.0, "end": 2.5, "text": " 안녕하세요 "},
            {"start": 2.5, "end": 5.0, "text": ""},          # 빈 텍스트 제외
            {"start": 5.0, "end": 8.0, "text": "본문입니다"}]
    srt = segments_to_srt(segs)
    blocks = [b for b in srt.split("\n\n") if b.strip()]
    assert len(blocks) == 2
    assert "00:00:00,000 --> 00:00:02,500" in blocks[0]
    assert "안녕하세요" in blocks[0] and "본문입니다" in blocks[1]


# ─── V-U17: Whisper 전사 진행률 (FR30.6) ────────────────────────────────────
def test_transcribe_progress_percent():
    from transcriber import progress_percent
    assert progress_percent(30, 60) == 50
    assert progress_percent(60, 60) == 100
    assert progress_percent(90, 60) == 100          # 상한 클램프
    assert progress_percent(10, 0) == 0             # duration 미상 → 0 (나눗셈 금지)
    assert progress_percent(None, 60) == 0
    assert progress_percent("x", 60) == 0


def test_transcribe_progress_stream():
    """진행률을 내면서도 SRT 조립이 그대로 되는지 (세그먼트 1회 소비)."""
    from transcriber import with_progress, segments_to_srt
    segs = [{"start": 0.0, "end": 30.0, "text": "앞부분"},
            {"start": 30.0, "end": 60.0, "text": "뒷부분"}]

    seen = []
    srt = segments_to_srt(with_progress(segs, 60.0, seen.append))
    assert seen == [50, 100]
    assert "앞부분" in srt and "뒷부분" in srt

    # duration 미상이어도 전사는 정상 진행 (콜백은 0, 로그만 생략)
    seen2 = []
    srt2 = segments_to_srt(with_progress(segs, 0, seen2.append))
    assert seen2 == [0, 0]
    assert "앞부분" in srt2


def test_transcribe_progress_consumes_generator_once():
    """faster-whisper 세그먼트는 지연 생성자 — 1회 소비가 계약이다 (두 번 돌면 재전사)."""
    from transcriber import with_progress
    consumed = []

    def lazy():
        for end in (10.0, 20.0):
            consumed.append(end)
            yield {"start": end - 10, "end": end, "text": f"seg{end}"}

    out = list(with_progress(lazy(), 20.0))
    assert len(out) == 2
    assert consumed == [10.0, 20.0]


# ─── V-U15: RSS 피드 파싱 (FR29.2) ──────────────────────────────────────────
def test_rss_fetch_feed(monkeypatch):
    import rss_monitor
    xml = """<?xml version="1.0"?>
    <feed xmlns="http://www.w3.org/2005/Atom"
          xmlns:yt="http://www.youtube.com/xml/schemas/2015">
      <entry><yt:videoId>abc123def45</yt:videoId>
        <title>새 영상</title><published>2026-08-22T01:00:00+00:00</published></entry>
      <entry><yt:videoId>xyz987uvw65</yt:videoId>
        <title>둘째 영상</title><published>2026-08-21T01:00:00+00:00</published></entry>
    </feed>"""
    monkeypatch.setattr(rss_monitor, "_http_get", lambda url: xml)
    got = rss_monitor.fetch_feed("UCxxxx")
    assert got == [
        {"id": "abc123def45", "title": "새 영상", "published": "2026-08-22"},
        {"id": "xyz987uvw65", "title": "둘째 영상", "published": "2026-08-21"},
    ]


def test_rss_resolve_channel_id(monkeypatch):
    import rss_monitor
    # /channel/UC… URL은 요청 없이 즉시
    assert rss_monitor.resolve_channel_id(
        "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv/videos"
    ) == "UCabcdefghijklmnopqrstuv"
    # @핸들은 HTML에서 해석
    monkeypatch.setattr(rss_monitor, "_http_get",
                        lambda url: '..."channelId":"UCzzzzzzzzzzzzzzzzzzzzzz"...')
    assert rss_monitor.resolve_channel_id(
        "https://www.youtube.com/@handle/videos") == "UCzzzzzzzzzzzzzzzzzzzzzz"


# ─── V-U12: 채널 폴더 (FR25.1) ──────────────────────────────────────────────
def test_registry_set_group(tmp_path):
    reg = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    reg.add("https://youtube.com/@폴더채널")
    # 지정 → yaml 재로드해도 유지
    assert reg.set_group("폴더채널", "AI 강의") == "AI 강의"
    reg2 = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    assert reg2.get("폴더채널")["group"] == "AI 강의"
    # 빈 값 → 해제 (필드 제거)
    assert reg2.set_group("폴더채널", "  ") == ""
    reg3 = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    assert "group" not in reg3.get("폴더채널")
    # 미등록 채널 → KeyError
    with pytest.raises(KeyError):
        reg3.set_group("없는채널", "x")


# ─── V-U18: 검색 스캔 조립·필터 (FR34.1~34.4) ───────────────────────────────
def test_classify_url_search():
    """검색 결과 URL은 search로, 순수 텍스트는 계속 ValueError (DQ-27)."""
    from jobs import classify_url, search_query_from_url
    url = "https://www.youtube.com/results?search_query=AI+%EC%97%90%EC%9D%B4%EC%A0%84%ED%8A%B8"
    assert classify_url(url) == ("search", url)
    assert search_query_from_url(url) == "AI 에이전트"
    # 검색어가 @핸들이어도 채널로 오분류하지 않는다 (우선순위: …→검색→채널)
    assert classify_url(
        "https://www.youtube.com/results?search_query=@두두감자")[0] == "search"
    # 순수 텍스트는 검색으로 승격하지 않는다
    for bad in ("AI 에이전트", "그냥 검색어", "https://example.com/results"):
        with pytest.raises(ValueError):
            classify_url(bad)


def test_build_search_url_sp_presets():
    """sp 프리셋 매핑(6종 실측값) + quote_plus + 미지 period는 all 폴백 (FR34.4)."""
    from jobs import _build_search_url, SP_PRESETS
    assert SP_PRESETS == {"all": "EgIQAQ", "hour": "EgQIARAB", "today": "EgQIAhAB",
                          "week": "EgQIAxAB", "month": "EgQIBBAB", "year": "EgQIBRAB"}
    u = _build_search_url("AI 에이전트", "month")
    assert u == ("https://www.youtube.com/results"
                 "?search_query=AI+%EC%97%90%EC%9D%B4%EC%A0%84%ED%8A%B8&sp=EgQIBBAB")
    # 미지 값·None → all 폴백 (400이 아니다)
    assert _build_search_url("q", "지난주").endswith("sp=EgIQAQ")
    assert _build_search_url("q", None).endswith("sp=EgIQAQ")


def test_search_opts_and_params(monkeypatch):
    """playlist_items 상한 + _flat_opts 경유(lang 유지) + 조건 검증 (FR34.2·34.6)."""
    import jobs
    monkeypatch.setattr(jobs, "_flat_opts",
                        lambda: {"extract_flat": True,
                                 "extractor_args": {"youtube": {"lang": ["ko"]}}})
    opts = jobs._search_opts(7)
    assert opts["playlist_items"] == "1-7"
    assert opts["extract_flat"] is True
    assert opts["extractor_args"]["youtube"]["lang"] == ["ko"]   # DQ-20 유지

    # 기본값·폴더 기본값(=검색어)
    p = jobs.normalize_search_params(None, None, None, None, q="AI")
    assert p == {"limit": 20, "min_duration": 180, "period": "all", "folder": "AI"}
    assert jobs.normalize_search_params(5, 0, "year", " 강의 ", q="AI")["folder"] == "강의"
    for bad in ((0, None), (51, None), (None, -1)):
        with pytest.raises(ValueError):
            jobs.normalize_search_params(bad[0], bad[1], "all", None, q="AI")


def test_search_duration_filter(tmp_path, monkeypatch):
    """ⓑ N초 미만 제외 — 미만 제외 / 이상 통과 / **결측 통과** (FR34.3·DQ-23)."""
    import config
    import jobs
    monkeypatch.setattr(config, "OUTPUT_BASE", tmp_path)
    monkeypatch.setattr(jobs, "ChannelRegistry",
                        lambda *a, **k: ChannelRegistry(yaml_path=tmp_path / "c.yaml"))
    entries = [
        {"id": "s1", "title": "짧은 영상", "uploader_id": "@chanA", "duration": 60},
        {"id": "s2", "title": "긴 영상", "uploader_id": "@chanA", "duration": 600},
        {"id": "s3", "title": "길이 없음", "uploader_id": "@chanA"},
        {"id": "s4", "title": "경계값", "uploader_id": "@chanA", "duration": 180},
    ]
    view, by_ch = jobs._group_flat_entries(entries, min_duration=180)
    assert [v["id"] for v in view] == ["s2", "s3", "s4"], "60초만 제외, 결측·경계는 통과"
    assert view[0]["duration"] == 600 and view[1]["duration"] is None
    assert view[0]["channel"] == "chanA" and view[0]["extracted"] is False
    # 임계 0(끔)이면 전량 통과
    assert len(jobs._group_flat_entries(entries, min_duration=0)[0]) == 4
    assert set(by_ch) == {"chanA"}


# ─── V-U19: auto_run 플래그 (FR34.7) ────────────────────────────────────────
def test_registry_auto_run(tmp_path):
    """False는 기록·True는 필드 제거·부재는 True 간주 + names() 회귀 (DQ-25)."""
    reg = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    reg.add("https://youtube.com/@검색유입")
    reg.add("https://youtube.com/@평범채널")
    assert "auto_run" not in reg.get("검색유입"), "기본은 필드 없음"

    assert reg.set_auto_run("검색유입", False) is False
    reg2 = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    assert reg2.get("검색유입")["auto_run"] is False
    # names()의 기본 동작은 불변 (jobs.py 등록 여부 확인이 이 계약에 의존)
    assert reg2.names() == ["검색유입", "평범채널"]
    assert reg2.names(auto_only=True) == ["평범채널"]

    # True → 필드 제거 (기본값을 yaml에 남기지 않는다)
    assert reg2.set_auto_run("검색유입", True) is True
    reg3 = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    assert "auto_run" not in reg3.get("검색유입")
    assert reg3.names(auto_only=True) == ["검색유입", "평범채널"]
    with pytest.raises(KeyError):
        reg3.set_auto_run("없는채널", False)


def test_registry_rename_keeps_auto_run(tmp_path):
    """이름 변경이 auto_run을 잃어버리면 검색 유입 채널이 run 순회로 복귀한다 (FR31.1)."""
    reg = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    reg.add("https://youtube.com/@old")
    reg.set_group("old", "검색묶음")
    reg.set_auto_run("old", False)
    reg.rename("old", "new")
    reg2 = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    assert reg2.get("new")["auto_run"] is False
    assert reg2.get("new")["group"] == "검색묶음"


def test_cmd_run_targets(tmp_path):
    """대상 산출: 인자 없으면 제외 / 채널 명시하면 포함. run·transcribe 공용 (FR34.7)."""
    import main
    reg = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    reg.add("https://youtube.com/@검색유입")
    reg.add("https://youtube.com/@평범채널")
    reg.set_auto_run("검색유입", False)
    assert main.bulk_targets(reg, None) == ["평범채널"]
    assert main.bulk_targets(reg, "검색유입") == ["검색유입"], "명시 지정은 플래그 무시"


# ─── V-U20: 영상 길이 노출 (FR20.5~20.6) ────────────────────────────────────
def test_list_videos_exposes_duration(tmp_path, monkeypatch):
    """meta의 duration/duration_string 통과 · 키 없으면 None/""(0 아님, DQ-29)."""
    import json
    import config
    from kl_query import KLQuery
    monkeypatch.setattr(config, "OUTPUT_BASE", tmp_path)
    meta_dir = config.channel_subdirs("ch")["meta"]
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "a.json").write_text(json.dumps(
        {"id": "v1", "title": "길이 있음", "upload_date": "20260102",
         "duration": 610, "duration_string": "10:10"}), encoding="utf-8")
    (meta_dir / "b.json").write_text(json.dumps(
        {"id": "v2", "title": "옛 meta", "upload_date": "20260101"}), encoding="utf-8")
    mtimes = {p.name: p.stat().st_mtime_ns for p in meta_dir.glob("*.json")}

    vids = {v["video_id"]: v for v in KLQuery("ch").list_videos()}
    assert vids["v1"]["duration"] == 610 and vids["v1"]["duration_string"] == "10:10"
    assert vids["v2"]["duration"] is None, "결측을 0으로 채우면 0초 영상과 구분 불가"
    assert vids["v2"]["duration_string"] == ""
    # 백필·재기록이 일어나지 않는다 (DQ-29, V-D16 전제)
    assert {p.name: p.stat().st_mtime_ns for p in meta_dir.glob("*.json")} == mtimes


# 프론트 fmtDuration의 케이스표 — (duration, duration_string, 기대 출력).
# 기대값은 node로 실제 JS를 실행해 확정한 값이다(아래 두 테스트가 각각 지킨다).
FMT_DURATION_CASES = [
    (0, None, "0:00"), (5, None, "0:05"), (61, None, "1:01"), (610, None, "10:10"),
    (3600, None, "1:00:00"), (3725, None, "1:02:05"), (86399, None, "23:59:59"),
    (None, None, ""), ("", None, ""), (-1, None, ""),
    (999, "12:34", "12:34"), (None, "1:02:03", "1:02:03"),
]

# index.html의 fmtDuration 고정 사본. 프론트가 드리프트하면 아래 테스트가 깨지고,
# 그때 node 교차 실행 테스트로 케이스표를 다시 확정해야 한다 (자기 검증 방지).
FMT_DURATION_SRC = """function fmtDuration(sec, str) {
  if (str) return String(str);
  if (sec === null || sec === undefined || sec === "") return "";
  const s = Math.floor(Number(sec));
  if (!isFinite(s) || s < 0) return "";
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), ss = s % 60;
  const p = n => String(n).padStart(2, "0");
  return h ? `${h}:${p(m)}:${p(ss)}` : `${m}:${p(ss)}`;
}"""


def _fmt_duration_source() -> str:
    """index.html에서 실제 fmtDuration 정의를 그대로 떼어 온다."""
    html = (Path(__file__).parent.parent / "dashboard" / "index.html").read_text(
        encoding="utf-8")
    m = re.search(r"^function fmtDuration\(.*?^\}", html, re.S | re.M)
    assert m, "index.html에서 fmtDuration 정의를 찾지 못했다"
    return m.group(0)


def test_fmt_duration_frontend_pinned():
    """프론트 구현이 케이스표가 검증한 바로 그 코드인지 고정 (FR20.6).

    파이썬 참조 구현을 테스트 안에 다시 쓰면 자기 자신을 검증할 뿐 index.html의
    드리프트를 못 잡는다 → 실제 원문을 읽어 대조한다.
    """
    assert _fmt_duration_source() == FMT_DURATION_SRC, (
        "index.html의 fmtDuration이 바뀌었다. "
        "test_fmt_duration_runs_in_node(node 필요)로 케이스표를 재확정한 뒤 갱신하라.")


def test_fmt_duration_runs_in_node():
    """실제 JS를 실행해 케이스표와 대조 (node 없는 이미지에서는 위 고정 테스트가 가드)."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node 미설치 — test_fmt_duration_frontend_pinned가 드리프트를 막는다")
    script = (_fmt_duration_source() +
              "\nconst cs = JSON.parse(process.argv[1]);"
              "\nconsole.log(JSON.stringify(cs.map(c => fmtDuration(c[0], c[1]))));")
    args = json.dumps([[c[0], c[1]] for c in FMT_DURATION_CASES])
    out = subprocess.run([node, "-e", script, args],
                         capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == [c[2] for c in FMT_DURATION_CASES], out.stdout


# ─── V-U21: 배치 휴식 상태 공유 (FR14.2) ────────────────────────────────────
def _batch_rest(monkeypatch, tmp_path):
    """extractor 모듈을 yt_dlp 스텁으로 로드."""
    monkeypatch.setattr(config, "OUTPUT_BASE", tmp_path)
    monkeypatch.setitem(sys.modules, "yt_dlp", mock.MagicMock())
    import extractor as ex
    return ex


def test_batch_rest_randomizes_every_time(tmp_path, monkeypatch):
    """배치 크기·휴식 시간을 매번 재추첨한다 — 고정 주기는 차단 탐지의 기계 서명."""
    ex = _batch_rest(monkeypatch, tmp_path)
    slept = []
    monkeypatch.setattr(ex.time, "sleep", lambda s: slept.append(s))
    r = ex.BatchRest()
    assert config.BATCH_SIZE_RANGE[0] <= r.size <= config.BATCH_SIZE_RANGE[1]
    sizes = set()
    for _ in range(30):
        while not r.due():
            r.count()
        assert r.since == r.size
        r.take()
        assert r.since == 0, "휴식 후 카운터 리셋"
        sizes.add(r.size)
    rests = set(slept)
    assert len(slept) == 30 and len(rests) > 1, "휴식 시간이 고정됐다"
    assert all(config.BATCH_REST_RANGE[0] <= s <= config.BATCH_REST_RANGE[1] for s in rests)
    assert len(sizes) > 1, "배치 크기가 고정됐다"
    assert r.rests == 30


def test_batch_rest_cancel_interrupts_sleep(tmp_path, monkeypatch):
    """취소 중에는 남은 휴식을 끊는다 (FR18.2 응답성). CLI 기본값은 단일 sleep."""
    ex = _batch_rest(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "BATCH_REST_RANGE", (60, 60))
    slept = []
    monkeypatch.setattr(ex.time, "sleep", lambda s: slept.append(s))

    # cancel_check 없음(CLI) → 기존과 동일하게 한 번에 60초
    ex.BatchRest().take()
    assert slept == [60], slept

    slept.clear()
    ticks = {"n": 0}

    def cancel_after_3():
        ticks["n"] += 1
        return ticks["n"] > 3          # 3틱 뒤 취소

    assert ex.BatchRest(cancel_check=cancel_after_3).take() == 3
    assert slept == [1, 1, 1], slept


def test_rest_state_accumulates_across_run_calls(tmp_path, monkeypatch):
    """그룹마다 run()을 새로 불러도 휴식 카운터가 누적된다 (FR14.2 · 검색 추출).

    run() 지역 변수로 두면 '영상 1개 = 채널 1개'인 검색 결과에서 배치 크기에
    영영 도달하지 못해 배치 휴식이 통째로 사라진다.
    """
    ex = _batch_rest(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "BATCH_SIZE_RANGE", (3, 3))
    monkeypatch.setattr(config, "BATCH_REST_RANGE", (45, 45))
    monkeypatch.setattr(ex.Extractor, "process_video",
                        lambda self, vid, action="new", **kw: "ok")
    slept = []
    monkeypatch.setattr(ex.time, "sleep", lambda s: slept.append(s))

    def run_group(i, rest_state):
        ex.Extractor({"name": f"ch{i}",
                      "url": f"https://www.youtube.com/@ch{i}/videos"}).run(
            entries=[{"id": f"v{i}", "title": f"영상{i}"}], pl_map={},
            rest_state=rest_state)

    shared = ex.BatchRest()
    for i in range(9):
        run_group(i, shared)
    assert slept == [45, 45], f"9영상·배치 3 → 휴식 2회: {slept}"
    assert shared.rests == 2

    # 대조군(공유 없음) = 결함 상태: 휴식이 한 번도 오지 않는다
    slept.clear()
    for i in range(100, 109):
        run_group(i, None)
    assert slept == [], f"비공유 경로는 휴식 0회(결함 재현): {slept}"


def test_run_without_rest_state_keeps_cli_behaviour(tmp_path, monkeypatch):
    """단일 채널 CLI 경로는 기존과 동일 — 배치 크기 도달 시 한 번에 휴식 (FR18.1)."""
    ex = _batch_rest(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "BATCH_SIZE_RANGE", (3, 3))
    monkeypatch.setattr(config, "BATCH_REST_RANGE", (45, 45))
    monkeypatch.setattr(ex.Extractor, "process_video",
                        lambda self, vid, action="new", **kw: "ok")
    slept = []
    monkeypatch.setattr(ex.time, "sleep", lambda s: slept.append(s))
    entries = [{"id": f"c{i}", "title": f"영상{i}"} for i in range(9)]
    stats = ex.Extractor({"name": "clich",
                          "url": "https://www.youtube.com/@clich/videos"}).run(
        entries=entries, pl_map={})
    assert stats["new"] == 9
    assert slept == [45, 45], f"쪼개지 않은 단일 sleep 2회여야 한다: {slept}"


# ════════════════════════════════════════════════════════════════════════════
# FR35 — 폴더(그룹)의 실제 디렉터리 승격 (V-U22~V-U27)
# ════════════════════════════════════════════════════════════════════════════
def _isolate(tmp_path, monkeypatch):
    """config 경로를 tmp로 격리 — 실데이터(output/·channels.yaml)를 절대 건드리지 않는다."""
    out = tmp_path / "output"
    out.mkdir(exist_ok=True)
    monkeypatch.setattr(config, "OUTPUT_BASE", out)
    monkeypatch.setattr(config, "CHANNELS_YAML", tmp_path / "channels.yaml")
    config.invalidate_group_cache()
    return out


def _mkchannel(base: Path, *parts, files=("state.json",)) -> Path:
    d = base.joinpath(*parts)
    d.mkdir(parents=True, exist_ok=True)
    for f in files:
        (d / f).write_text("{}", encoding="utf-8")
    (d / "srt").mkdir(exist_ok=True)
    (d / "srt" / "a.srt").write_text("자막", encoding="utf-8")
    return d


# ─── V-U22: channel_dir 그룹 해석·캐시 (FR35.1~35.3, DQ-32) ──────────────────
def test_channel_dir_resolves_group(tmp_path, monkeypatch):
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@chanA")
    reg.add("https://youtube.com/@chanB")
    # 그룹 없음 → 평면
    assert config.channel_dir("chanA") == out / "chanA"
    # 그룹 지정 → 1단계 중첩, _save()가 캐시를 즉시 무효화한다 (2차 안전망)
    reg.set_group("chanA", "역배열1")
    assert config.channel_dir("chanA") == out / "역배열1" / "chanA"
    assert config.channel_dir("chanB") == out / "chanB"
    # 하위 구조는 전혀 바뀌지 않는다
    assert config.channel_subdirs("chanA")["srt"] == out / "역배열1" / "chanA" / "srt"
    # 미등록 채널 → 평면
    assert config.channel_dir("미등록채널") == out / "미등록채널"
    # yaml 부재 → 빈 맵 폴백 (예외 없음)
    (tmp_path / "channels.yaml").unlink()
    config.invalidate_group_cache()
    assert config.channel_dir("chanA") == out / "chanA"


def test_group_cache_follows_yaml_mtime(tmp_path, monkeypatch):
    """1차 무효화는 mtime+size 자동 감지 — CLI와 serve가 별개 프로세스라 필수 (DQ-32)."""
    out = _isolate(tmp_path, monkeypatch)
    yml = tmp_path / "channels.yaml"
    yml.write_text("channels:\n  chanA:\n    group: 폴더하나\n", encoding="utf-8")
    assert config.channel_dir("chanA") == out / "폴더하나" / "chanA"
    # invalidate_group_cache()를 호출하지 않고 외부에서 yaml을 바꾼다 (다른 프로세스 모사)
    yml.write_text("channels:\n  chanA:\n    group: 폴더둘둘둘\n", encoding="utf-8")
    import os as _os
    st = yml.stat()                       # 저해상도 mtime FS에서도 결정적이도록 1초 전진
    _os.utime(yml, (st.st_atime + 1, st.st_mtime + 1))
    assert config.channel_dir("chanA") == out / "폴더둘둘둘" / "chanA", "mtime 자동 감지 실패"


def test_group_cache_hit_does_not_reparse(tmp_path, monkeypatch):
    """캐시 히트 경로의 I/O는 stat() 1회 — 호출마다 yaml 파싱 금지 (FR35.3)."""
    import yaml as _yaml
    _isolate(tmp_path, monkeypatch)
    (tmp_path / "channels.yaml").write_text("channels:\n  c:\n    group: G\n",
                                            encoding="utf-8")
    calls = []
    orig = _yaml.safe_load
    monkeypatch.setattr(_yaml, "safe_load", lambda *a, **k: (calls.append(1), orig(*a, **k))[1])
    for _ in range(5):
        config.channel_dir("c")
    assert len(calls) == 1, f"yaml 재파싱 {len(calls)}회 — 캐시가 동작하지 않는다"


def test_channel_dir_bad_group_falls_back_flat(tmp_path, monkeypatch):
    """읽기 경로에서 불량 group은 예외가 아니라 평면 폴백 — 라이브러리가 죽으면 안 된다 (FR35.5)."""
    out = _isolate(tmp_path, monkeypatch)
    (tmp_path / "channels.yaml").write_text(
        'channels:\n  chanA:\n    group: "../탈출"\n', encoding="utf-8")
    assert config.channel_dir("chanA") == out / "chanA"
    # 채널 세그먼트는 폴백할 곳이 없으므로 ValueError (FR7.9가 선행 차단하는 백스톱)
    with pytest.raises(ValueError):
        config.channel_dir("../탈출")


# ─── V-U23: validate_path_segment 거부표 (FR35.4·FR7.9, DQ-33) ───────────────
@pytest.mark.parametrize("bad", [
    "", "   ", ".", "..", "../탈출", "a/b", "a\\b", "/절대경로", "C:", "C:\\temp",
    "\\\\서버\\공유", ".숨김", "끝점.", "제어\x00문자", "탭\t포함", "벨\x07",
    "삭제\x7f", "x" * 65, "CON", "con", "com1", "LPT9", "NUL", "aux",
])
def test_validate_path_segment_rejects(bad):
    with pytest.raises(ValueError):
        config.validate_path_segment(bad)


def test_validate_path_segment_accepts_and_normalizes():
    assert config.validate_path_segment("  역배열1  ") == "역배열1"
    assert config.validate_path_segment("AI LLM Wiki") == "AI LLM Wiki"
    assert config.validate_path_segment("김민겸(퀀트)") == "김민겸(퀀트)"
    assert config.validate_path_segment("CONNECT-AI-LAB") == "CONNECT-AI-LAB"
    assert config.validate_path_segment("a.b.c") == "a.b.c"      # 중간 점은 허용
    # NFC 정규화 — NFD 입력도 같은 값으로 수렴한다 (디스크 1:1 불변식)
    import unicodedata
    nfd = unicodedata.normalize("NFD", "역배열")
    assert nfd != "역배열"
    assert config.validate_path_segment(nfd) == "역배열"


def test_rejected_group_creates_nothing_on_disk(tmp_path, monkeypatch):
    """거부 시 디스크에 아무것도 만들지 않는다 (FR35.4) — output/ 밖도 안도."""
    import folder_ops
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@chanA")
    _mkchannel(out, "chanA")
    before = sorted(p.name for p in out.iterdir())
    outside_before = sorted(p.name for p in tmp_path.iterdir())
    for bad in ("../탈출", "/etc", "a/b", ".숨김", "CON", "제어\x01문자"):
        with pytest.raises(ValueError):
            folder_ops.set_channel_group("chanA", bad)
    assert sorted(p.name for p in out.iterdir()) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == outside_before
    assert "group" not in reg.get("chanA") if "chanA" in reg.names() else True


# ─── V-U24: 최상위 이름공간 유일성 (FR35.6, DQ-34) ───────────────────────────
def test_check_namespace_four_directions(tmp_path, monkeypatch):
    import folder_ops
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@평면채널")
    reg.add("https://youtube.com/@그룹채널")
    reg.set_group("그룹채널", "묶음")
    # ⓐ 새 그룹명 ∩ 미지정 채널명 → 충돌
    with pytest.raises(folder_ops.ConflictError):
        folder_ops.check_namespace(new_group="평면채널")
    # ⓒ 새 채널명 ∩ 기존 그룹명 → 충돌
    with pytest.raises(folder_ops.ConflictError):
        folder_ops.check_namespace(new_channel="묶음")
    # ⓐ 동명 최상위 디렉터리가 채널형(state.json/srt/meta)이면 충돌 (미등록 잔존 폴더)
    _mkchannel(out, "잔존폴더")
    with pytest.raises(folder_ops.ConflictError):
        folder_ops.check_namespace(new_group="잔존폴더")
    # 채널형이 아닌 빈 디렉터리는 그룹명으로 허용
    (out / "빈폴더").mkdir()
    folder_ops.check_namespace(new_group="빈폴더")
    # 충돌 없음
    folder_ops.check_namespace(new_group="새묶음")
    folder_ops.check_namespace(new_channel="새채널")


def test_check_namespace_casefold_and_nfc(tmp_path, monkeypatch):
    """APFS는 대소문자·정규화 비민감 — yaml엔 둘, 디스크엔 하나인 상태를 막는다 (U-2)."""
    import unicodedata
    import folder_ops
    _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@abc")
    reg.add("https://youtube.com/@other")
    reg.set_group("other", "역배열1")
    with pytest.raises(folder_ops.ConflictError):
        folder_ops.check_namespace(new_group="ABC")          # casefold 충돌
    with pytest.raises(folder_ops.ConflictError):
        folder_ops.check_namespace(new_group="AbC")
    with pytest.raises(folder_ops.ConflictError):            # NFD 충돌
        folder_ops.check_namespace(new_channel=unicodedata.normalize("NFD", "역배열1"))


def test_group_same_name_as_member_channel_allowed(tmp_path, monkeypatch):
    """ⓓ output/G/G — 중첩 레벨이 달라 실제 충돌이 아니다 (FR35.6ⓓ)."""
    import folder_ops
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@AILLMWiki")
    reg.add("https://youtube.com/@other")
    reg.set_group("other", "AILLMWiki")                      # 그룹 AILLMWiki 생성
    reg.set_group("AILLMWiki", "임시")                        # 동명 채널을 다른 그룹에
    _mkchannel(out, "임시", "AILLMWiki")
    res = folder_ops.set_channel_group("AILLMWiki", "AILLMWiki")
    assert res["moved"] is True
    assert (out / "AILLMWiki" / "AILLMWiki" / "state.json").exists()
    assert not (out / "임시").exists(), "비워진 원본 그룹 폴더는 rmdir"


# ─── V-U25: 이동 원자성·보상 롤백 (FR35.7~35.8, DQ-35) ───────────────────────
def test_move_channel_dir_rejects_existing_dst(tmp_path, monkeypatch):
    """POSIX rename은 빈 디렉터리를 무음 교체한다 → 목적지 존재 시 시도조차 하지 않는다."""
    import folder_ops
    out = _isolate(tmp_path, monkeypatch)
    src = _mkchannel(out, "chanA")
    dst = out / "G" / "chanA"
    dst.mkdir(parents=True)
    with pytest.raises(folder_ops.ConflictError):
        folder_ops.move_channel_dir(src, dst)
    assert (src / "state.json").exists(), "원본 무변경"


def test_move_channel_dir_rejects_exdev(tmp_path, monkeypatch):
    """파일시스템 경계(EXDEV)는 복사 폴백 없이 실패 — 반쯤 옮긴 상태가 최악이다."""
    import folder_ops
    out = _isolate(tmp_path, monkeypatch)
    src = _mkchannel(out, "chanA")
    monkeypatch.setattr(folder_ops, "_dev",
                        lambda p: 1 if Path(p) == src else 2)
    with pytest.raises(folder_ops.MoveError):
        folder_ops.move_channel_dir(src, out / "G" / "chanA")
    assert (src / "state.json").exists() and not (out / "G").exists()


def test_move_channel_dir_no_op_when_missing(tmp_path, monkeypatch):
    import folder_ops
    out = _isolate(tmp_path, monkeypatch)
    assert folder_ops.move_channel_dir(out / "없음", out / "G" / "없음") is False
    assert not (out / "G").exists()


def test_set_channel_group_moves_and_releases(tmp_path, monkeypatch):
    import folder_ops
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@chanA")
    _mkchannel(out, "chanA")
    # 지정
    res = folder_ops.set_channel_group("chanA", "역배열1")
    assert res["moved"] is True
    assert (out / "역배열1" / "chanA" / "srt" / "a.srt").read_text(encoding="utf-8") == "자막"
    assert not (out / "chanA").exists()
    assert config.channel_dir("chanA") == out / "역배열1" / "chanA"
    # 변경
    folder_ops.set_channel_group("chanA", "새폴더")
    assert (out / "새폴더" / "chanA" / "state.json").exists()
    assert not (out / "역배열1").exists(), "비워진 원본 그룹 폴더만 rmdir"
    # 해제
    res = folder_ops.set_channel_group("chanA", "")
    assert res["moved"] is True and res["group"] == ""
    assert (out / "chanA" / "state.json").exists() and not (out / "새폴더").exists()
    assert "group" not in ChannelRegistry().get("chanA")
    # 미추출 채널 → 이동 no-op, yaml만 기록
    reg2 = ChannelRegistry()
    reg2.add("https://youtube.com/@미추출")
    res = folder_ops.set_channel_group("미추출", "폴더X")
    assert res["moved"] is False
    assert ChannelRegistry().get("미추출")["group"] == "폴더X"
    with pytest.raises(KeyError):
        folder_ops.set_channel_group("없는채널", "폴더X")


def test_set_channel_group_compensating_rollback(tmp_path, monkeypatch):
    """yaml 기록이 실패하면 역방향 rename으로 원상 복구한다 (DQ-35)."""
    import folder_ops
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@chanA")
    _mkchannel(out, "chanA")

    def boom(self, name, group=None):
        raise RuntimeError("yaml 기록 실패 주입")
    monkeypatch.setattr(ChannelRegistry, "set_group", boom)
    with pytest.raises(RuntimeError):
        folder_ops.set_channel_group("chanA", "역배열1")
    assert (out / "chanA" / "srt" / "a.srt").exists(), "보상 롤백으로 원상 복구"
    assert not (out / "역배열1").exists()


def test_set_channel_group_conflict_and_skip(tmp_path, monkeypatch):
    """자동 폴더 지정 경로는 거부 대신 건너뛴다 (FR35.13)."""
    import folder_ops
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@평면채널")
    reg.add("https://youtube.com/@chanB")
    _mkchannel(out, "chanB")
    with pytest.raises(folder_ops.ConflictError):
        folder_ops.set_channel_group("chanB", "평면채널")
    res = folder_ops.set_channel_group("chanB", "평면채널", on_conflict="skip")
    assert res["skipped"] and res["moved"] is False
    assert (out / "chanB" / "state.json").exists(), "건너뛴 채널은 최상위에 남는다"


def test_rename_group_single_rename(tmp_path, monkeypatch):
    import folder_ops
    import renamer
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    for n in ("c1", "c2"):
        reg.add(f"https://youtube.com/@{n}")
        reg.set_group(n, "옛폴더")
        _mkchannel(out, "옛폴더", n)
    (out / "옛폴더" / "미등록잔존").mkdir()          # 같은 폴더이므로 함께 따라간다
    assert renamer.rename_folder("옛폴더", "새폴더") == 2
    assert not (out / "옛폴더").exists()
    assert (out / "새폴더" / "c1" / "state.json").exists()
    assert (out / "새폴더" / "미등록잔존").exists()
    assert ChannelRegistry().get("c2")["group"] == "새폴더"
    assert config.channel_dir("c1") == out / "새폴더" / "c1"
    with pytest.raises(ValueError):
        renamer.rename_folder("새폴더", "../탈출")


def test_rename_channel_stays_inside_group(tmp_path, monkeypatch):
    """개명 목적지는 old_dir.parent/new — channel_dir(new)는 평면 경로다 (FR35.9 함정)."""
    import renamer
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@옛이름")
    reg.set_group("옛이름", "역배열1")
    _mkchannel(out, "역배열1", "옛이름")
    renamer.rename_channel("옛이름", "새이름")
    assert (out / "역배열1" / "새이름" / "srt" / "a.srt").exists()
    assert not (out / "새이름").exists(), "그룹 밖으로 튀어나가면 안 된다"
    assert config.channel_dir("새이름") == out / "역배열1" / "새이름"


def test_rename_channel_rejects_group_name(tmp_path, monkeypatch):
    """ⓒ 그룹 미지정 채널의 새 이름이 기존 그룹명과 충돌 → ConflictError (FR35.6ⓒ)."""
    import folder_ops
    import renamer
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@평면채널")
    reg.add("https://youtube.com/@그룹채널")
    reg.set_group("그룹채널", "역배열1")
    _mkchannel(out, "평면채널")
    with pytest.raises(folder_ops.ConflictError):
        renamer.rename_channel("평면채널", "역배열1")
    assert (out / "평면채널" / "state.json").exists()
    assert "평면채널" in ChannelRegistry().names()


# ─── V-U26: add() upsert (FR7.7~7.9, DQ-37) ──────────────────────────────────
def test_add_upsert_preserves_settings(tmp_path):
    reg = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    reg.add("https://youtube.com/@업서트", lang="ko", note="메모")
    reg.set_group("업서트", "역배열1")
    reg.set_auto_run("업서트", False)
    reg.set_channel_id("업서트", "UCabcdefghijklmnopqrstu")
    added_at = reg.get("업서트")["added_at"]

    reg2 = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    name = reg2.add("https://youtube.com/@업서트/videos", lang="en")
    assert name == "업서트"
    ch = ChannelRegistry(yaml_path=tmp_path / "channels.yaml").get("업서트")
    assert ch["group"] == "역배열1", "group 소실 = 채널 디스크 경로가 바뀌는 사고 (FR35)"
    assert ch["auto_run"] is False and ch["channel_id"] == "UCabcdefghijklmnopqrstu"
    assert ch["added_at"] == added_at and ch["note"] == "메모", "빈 note는 덮지 않는다"
    assert ch["lang"] == "en" and ch["url"].endswith("/videos")


def test_add_uses_resolve_name_for_renamed_channel(tmp_path):
    """등록명≠URL핸들 채널을 다시 add해도 두 번째 항목이 생기지 않는다 (FR7.8)."""
    reg = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    reg.add("https://youtube.com/@oldhandle")
    reg.rename("oldhandle", "표시이름")
    before = len(reg.names())
    name = ChannelRegistry(yaml_path=tmp_path / "channels.yaml").add(
        "https://youtube.com/@oldhandle")
    assert name == "표시이름"
    reg2 = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    assert len(reg2.names()) == before and "oldhandle" not in reg2.names()


def test_add_and_rename_reject_bad_names(tmp_path):
    reg = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    reg.add("https://youtube.com/@정상채널")
    with pytest.raises(ValueError):
        reg.add("https://youtube.com/@..")               # 경로 탈출 핸들 (FR7.9)
    with pytest.raises(ValueError):
        reg.rename("정상채널", "../탈출")
    assert ChannelRegistry(yaml_path=tmp_path / "channels.yaml").names() == ["정상채널"]


def test_add_new_channel_creates_all_fields(tmp_path):
    reg = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    reg.add("https://youtube.com/@신규", lang="ko", note="비고")
    ch = reg.get("신규")
    assert set(ch) == {"name", "url", "lang", "added_at", "note"}
    assert ch["note"] == "비고"


# ─── V-U27: 마이그레이션 저널·롤백·락 (FR35.11~35.12, DQ-36) ─────────────────
def _migration_fixture(tmp_path, monkeypatch):
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    for n, g in (("c1", "역배열1"), ("c2", "역배열1"), ("c3", "AI LLM Wiki")):
        reg.add(f"https://youtube.com/@{n}")
        reg.set_group(n, g)
        _mkchannel(out, n)                       # 평면 구조 (마이그레이션 전)
    reg.add("https://youtube.com/@평면")          # 그룹 미지정 → 유지
    _mkchannel(out, "평면")
    reg.add("https://youtube.com/@미추출")         # 출력 폴더 없음
    reg.set_group("미추출", "역배열1")
    _mkchannel(out, "잔존")                       # 미등록 잔존 폴더 → 보고만
    (out / ".cookie_status.json").write_text("{}", encoding="utf-8")
    return out, reg


def test_plan_migration_is_read_only(tmp_path, monkeypatch):
    import folder_ops
    out, reg = _migration_fixture(tmp_path, monkeypatch)
    snapshot = sorted(p.name for p in out.iterdir())
    yaml_bytes = (tmp_path / "channels.yaml").read_bytes()
    plan = folder_ops.plan_migration(reg)
    assert sorted(m["channel"] for m in plan["moves"]) == ["c1", "c2", "c3"]
    assert plan["unregistered"] == ["잔존"]
    reasons = {s["channel"]: s["reason"] for s in plan["skipped"]}
    assert "평면" in reasons and "미추출" in reasons
    # dry-run은 아무것도 옮기지 않는다
    assert sorted(p.name for p in out.iterdir()) == snapshot
    assert (tmp_path / "channels.yaml").read_bytes() == yaml_bytes


def test_apply_migration_and_idempotent(tmp_path, monkeypatch):
    import folder_ops
    out, reg = _migration_fixture(tmp_path, monkeypatch)
    yaml_bytes = (tmp_path / "channels.yaml").read_bytes()
    result = folder_ops.apply_migration(folder_ops.plan_migration(reg), reg)
    assert result["moved"] == 3
    assert (out / "역배열1" / "c1" / "srt" / "a.srt").read_text(encoding="utf-8") == "자막"
    assert (out / "AI LLM Wiki" / "c3" / "state.json").exists()
    assert (out / "평면" / "state.json").exists(), "미지정 채널은 최상위 그대로"
    assert (out / "잔존" / "state.json").exists(), "미등록 잔존 폴더는 건드리지 않는다"
    assert (out / ".cookie_status.json").exists()
    assert (tmp_path / "channels.yaml").read_bytes() == yaml_bytes, "yaml 바이트 불변"
    assert not folder_ops.is_locked() and not folder_ops.has_pending_journal()
    assert config.channel_dir("c1") == out / "역배열1" / "c1"
    # 재실행 멱등 — 이동 0
    assert folder_ops.plan_migration(ChannelRegistry())["moves"] == []


def test_apply_migration_rolls_back_on_failure(tmp_path, monkeypatch):
    """중간 실패 → 저널 역순 전량 원복 (FR35.12)."""
    import folder_ops
    out, reg = _migration_fixture(tmp_path, monkeypatch)
    before = {p.name for p in out.iterdir()}
    real = folder_ops.move_channel_dir
    calls = []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) == 3:
            raise OSError("이동 실패 주입")
        return real(src, dst)
    monkeypatch.setattr(folder_ops, "move_channel_dir", flaky)
    with pytest.raises(OSError):
        folder_ops.apply_migration(folder_ops.plan_migration(reg), reg)
    assert {p.name for p in out.iterdir()} == before, "전량 원복"
    assert (out / "c1" / "srt" / "a.srt").exists()
    assert not folder_ops.has_pending_journal() and not folder_ops.is_locked()


def test_rollback_migration_restores_flat(tmp_path, monkeypatch):
    import folder_ops
    out, reg = _migration_fixture(tmp_path, monkeypatch)
    before = {p.name for p in out.iterdir()}
    folder_ops.apply_migration(folder_ops.plan_migration(reg), reg)
    # pending 저널 경로(중단된 마이그레이션) — 완료분(.done.json) 경로는 V-U28에서 별도 검증
    import shutil as _sh
    _sh.copy(out / ".migration_journal.done.json", out / ".migration_journal.json")
    result = folder_ops.rollback_migration()
    assert result["restored"] == 3
    names = {p.name for p in out.iterdir()}
    assert names >= before and not (out / "역배열1").exists()
    assert (out / "c1" / "srt" / "a.srt").exists()


def test_migration_blocked_by_lock_and_journal(tmp_path, monkeypatch):
    import folder_ops
    out, reg = _migration_fixture(tmp_path, monkeypatch)
    plan = folder_ops.plan_migration(reg)
    folder_ops.lock()
    with pytest.raises(folder_ops.ConflictError):
        folder_ops.apply_migration(plan, reg)
    assert (out / "c1" / "state.json").exists(), "사전 검증 실패 → 이동 0"
    folder_ops.unlock()
    (out / ".migration_journal.json").write_text("[]", encoding="utf-8")
    with pytest.raises(folder_ops.ConflictError):
        folder_ops.apply_migration(plan, reg)
    (out / ".migration_journal.json").unlink()


def test_migration_lock_stale_after_6h(tmp_path, monkeypatch):
    """stale 락(6시간 초과)은 무시하되 경고 — 수동 --unlock 안내 (FR35.10)."""
    import os as _os
    import time as _time
    import folder_ops
    out, _ = _migration_fixture(tmp_path, monkeypatch)
    folder_ops.lock()
    assert folder_ops.is_locked() is True
    old = _time.time() - (folder_ops.STALE_LOCK_SEC + 60)
    _os.utime(out / ".migration.lock", (old, old))
    assert folder_ops.is_locked() is False
    assert folder_ops.unlock() is True and folder_ops.unlock() is False


def test_migration_precheck_rejects_namespace_conflict(tmp_path, monkeypatch):
    import folder_ops
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@역배열1")        # 미지정 채널명 == 그룹명
    _mkchannel(out, "역배열1")
    reg.add("https://youtube.com/@c1")
    reg.set_group("c1", "역배열1")
    _mkchannel(out, "c1")
    with pytest.raises(folder_ops.ConflictError):
        folder_ops.apply_migration(folder_ops.plan_migration(reg), reg)
    assert (out / "c1" / "state.json").exists(), "한 건도 옮기지 않는다"


def test_job_is_busy_ors_migration_lock(tmp_path, monkeypatch):
    """마이그레이션 중에는 대시보드 추출·삭제·이름 변경이 모두 409 (FR35.10)."""
    import folder_ops
    from jobs import JobManager
    _isolate(tmp_path, monkeypatch)
    mgr = JobManager()
    assert mgr.is_busy() is False
    folder_ops.lock()
    try:
        assert mgr.is_busy() is True
    finally:
        folder_ops.unlock()
    assert mgr.is_busy() is False


def test_prune_empty_group_dir_after_purge(tmp_path, monkeypatch):
    """purge 후 남은 빈 그룹 폴더는 **빈 경우만** rmdir — rmtree는 이 경로에 없다 (U-3)."""
    import folder_ops
    out = _isolate(tmp_path, monkeypatch)
    _mkchannel(out, "G", "c1")
    _mkchannel(out, "G2", "c1")
    _mkchannel(out, "G2", "c2")
    import shutil as _sh
    _sh.rmtree(out / "G" / "c1")
    assert folder_ops.prune_empty_group_dir(out / "G") is True
    assert not (out / "G").exists()
    _sh.rmtree(out / "G2" / "c1")
    assert folder_ops.prune_empty_group_dir(out / "G2") is False
    assert (out / "G2" / "c2" / "state.json").exists(), "비어 있지 않으면 남긴다"
    # OUTPUT_BASE 자신은 절대 건드리지 않는다
    assert folder_ops.prune_empty_group_dir(out) is False and out.exists()


# ─── V-U28: FR35 QA 결함 회귀 (F-1~F-6, `_workspace/28_fr35_qa.md`) ──────────
def test_rollback_after_completed_migration(tmp_path, monkeypatch):
    """
    F-1 — **완료된** 마이그레이션도 `--rollback`으로 되돌아간다.

    예전에는 성공 시 저널이 `.done.json`이 되는데 롤백이 pending만 읽어
    `restored: 0`이면서 "롤백 완료"를 출력했다(조용한 실패).
    """
    import folder_ops
    out, reg = _migration_fixture(tmp_path, monkeypatch)
    before = {p.name for p in out.iterdir()}
    folder_ops.apply_migration(folder_ops.plan_migration(reg), reg)
    assert (out / ".migration_journal.done.json").exists()
    result = folder_ops.rollback_migration()          # 수동 개명 없이 그대로
    assert result["restored"] == 3 and result["source"] == "done"
    assert result["remaining"] is False
    assert (out / "c1" / "srt" / "a.srt").read_text(encoding="utf-8") == "자막"
    assert not (out / "역배열1").exists() and not (out / "AI LLM Wiki").exists()
    assert {p.name for p in out.iterdir()} >= before
    # 저널은 소비됐다 → 다음 --apply가 "미완료 감지"로 막히지 않는다
    assert not (out / ".migration_journal.done.json").exists()
    assert not folder_ops.is_locked()


def test_rollback_reports_nothing_to_restore(tmp_path, monkeypatch):
    """F-1 — 되돌릴 저널이 없으면 restored 0 + 사유. 성공이라고 말하지 않는다."""
    import folder_ops
    _isolate(tmp_path, monkeypatch)
    result = folder_ops.rollback_migration()
    assert result["restored"] == 0 and result["source"] is None
    assert result["detail"]


def test_rollback_prefers_pending_journal_over_done(tmp_path, monkeypatch):
    """
    F-1 — pending·done이 둘 다 있으면 **pending(최근 중단분)을 먼저** 되돌리고
    남은 저널을 `remaining`으로 알린다. 두 번째 호출이 done을 처리한다.
    """
    import folder_ops
    out, reg = _migration_fixture(tmp_path, monkeypatch)
    folder_ops.apply_migration(folder_ops.plan_migration(reg), reg)   # done 저널 생성
    # 이후 별도 이동 1건을 pending 저널로 남긴 채 "급사"한 상황을 모사
    _mkchannel(out, "새채널")
    (out / "G9").mkdir()
    (out / "새채널").rename(out / "G9" / "새채널")
    (out / ".migration_journal.json").write_text(json.dumps(
        [{"src": str(out / "새채널"), "dst": str(out / "G9" / "새채널"), "at": "x"}]),
        encoding="utf-8")
    first = folder_ops.rollback_migration()
    assert first["source"] == "pending" and first["restored"] == 1
    assert first["remaining"] is True
    assert (out / "새채널" / "state.json").exists()
    assert (out / "역배열1" / "c1").exists(), "done 저널분은 아직 그대로"
    second = folder_ops.rollback_migration()
    assert second["source"] == "done" and second["restored"] == 3
    assert (out / "c1" / "state.json").exists()


def test_rollback_under_live_lock_requires_takeover(tmp_path, monkeypatch):
    """
    F-2 — 락이 살아 있어도 롤백은 **가능해야** 한다(락 상황의 복구 수단이므로).
    다만 무단 탈취는 막고 `takeover=True`(CLI `--yes`/대화형 y)로만 진행한다.
    """
    import folder_ops
    out, reg = _migration_fixture(tmp_path, monkeypatch)
    folder_ops.apply_migration(folder_ops.plan_migration(reg), reg)
    folder_ops.lock()                                  # 급사한 마이그레이션의 잔존 락
    with pytest.raises(folder_ops.ConflictError):
        folder_ops.rollback_migration()
    assert (out / "역배열1" / "c1").exists(), "거부 시 한 건도 움직이지 않는다"
    result = folder_ops.rollback_migration(takeover=True)
    assert result["restored"] == 3
    assert (out / "c1" / "state.json").exists()
    assert not folder_ops.is_locked(), "롤백 종료 시 락 해제"


def test_acquire_blocked_by_migration_lock(tmp_path, monkeypatch):
    """F-5 — 마이그레이션 락 중에는 스캔·추출 진입점(`_acquire`)도 409."""
    import folder_ops
    from jobs import JobManager, JobBusyError
    _isolate(tmp_path, monkeypatch)
    mgr = JobManager()
    mgr._acquire(); mgr._release()                     # 락 없으면 정상 취득
    folder_ops.lock()
    try:
        with pytest.raises(JobBusyError):
            mgr._acquire()
        with pytest.raises(JobBusyError):              # 스캔 진입점 (네트워크 도달 전)
            mgr.scan("https://www.youtube.com/@ch/videos")
    finally:
        folder_ops.unlock()
    mgr._acquire(); mgr._release()


def test_group_flat_entries_skips_unusable_channel_name(tmp_path, monkeypatch):
    """
    F-6 — 예약어 핸들(`@con`) 한 건이 섞여도 스캔 전체를 죽이지 않고
    **그 채널만** 제외한다 (채널 불명 → 제외와 같은 패턴).
    """
    import jobs
    _isolate(tmp_path, monkeypatch)
    entries = [
        {"id": "v1", "title": "정상", "uploader_id": "@good"},
        {"id": "v2", "title": "예약어", "uploader_id": "@con"},
        {"id": "v3", "title": "예약어2", "uploader_id": "@con"},
    ]
    videos, by_channel = jobs._group_flat_entries(entries)
    assert [v["id"] for v in videos] == ["v1"]
    assert list(by_channel) == ["good"]


def test_delete_channel_purges_grouped_dir(tmp_path, monkeypatch):
    """
    F-3 — 그룹 지정 채널의 `purge=true`가 **실제로** `output/<G>/<C>/`를 지운다.
    회귀 원인: `reg.remove()`로 group을 지운 뒤 경로를 계산해 평면 경로가 나왔다.
    """
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import folder_ops                                   # noqa: F401 (경로 가드 동반 확인)
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@ch1")
    reg.set_group("ch1", "묶음")
    config.invalidate_group_cache()
    _mkchannel(out, "묶음", "ch1")
    import server
    client = TestClient(server.app)
    r = client.post("/channels/delete", json={"channel": "ch1", "purge": True})
    assert r.status_code == 200
    assert r.json() == {"deleted": True, "purged": True}
    assert not (out / "묶음" / "ch1").exists()
    assert not (out / "묶음").exists(), "빈 그룹 폴더는 rmdir (U-3)"
    assert "ch1" not in ChannelRegistry().list()


def test_rename_channel_validation_is_400(tmp_path, monkeypatch):
    """F-4 — 이름 검증 실패는 409가 아니라 400 (`/channels/group`·`/folders/rename`과 동일)."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@베타")
    _mkchannel(out, "베타")
    import server
    client = TestClient(server.app)
    r = client.post("/channels/rename", json={"channel": "베타", "new_name": "CON"})
    assert r.status_code == 400
    assert (out / "베타" / "state.json").exists(), "거부 시 디스크 무변경"


def test_rollback_aborts_when_restore_target_occupied(tmp_path, monkeypatch):
    """
    F-1 보강 — 마이그레이션 뒤 그 자리에 다른 폴더가 생겼다면 롤백은
    **한 건도 움직이지 않고** 중단한다(절반만 되돌리는 것이 최악).
    """
    import folder_ops
    out, reg = _migration_fixture(tmp_path, monkeypatch)
    folder_ops.apply_migration(folder_ops.plan_migration(reg), reg)
    _mkchannel(out, "c1")                              # 평면 자리를 누군가 다시 점유
    with pytest.raises(folder_ops.MoveError):
        folder_ops.rollback_migration()
    assert (out / "역배열1" / "c2" / "state.json").exists(), "한 건도 되돌리지 않는다"
    assert not folder_ops.is_locked()


# ════════════════════════════════════════════════════════════════════════════
# V-U29 — 멤버십 감지 언어 비의존 (FR13·FR17.6·FR19.1, DQ-38)
#   `_workspace/30_members_detect_bug.md` 실측 회귀:
#   DQ-20(`extractor_args.youtube.lang=ko`)이 YouTube가 주는 reason 문구까지
#   한국어로 바꿔, 영어 전용 키워드 판정이 멤버십 영상을 전부 "오류"로 분류했다.
# ════════════════════════════════════════════════════════════════════════════
# 실측 문구 (2026-09-24, 같은 영상 aetOCkgzurM)
MSG_KO = ("ERROR: [youtube] aetOCkgzurM: 이 동영상은 변곡점주식VIP 회원 등급 이상의 "
          "채널 회원에게 제공됩니다. 채널에 가입하여 혜택을 누려보세요.")
MSG_EN = ("ERROR: [youtube] aetOCkgzurM: This video is available to this channel's "
          "members on level: VIP. Join this channel to get access to members-only "
          "content and other exclusive perks.")


def test_members_message_ko_and_en():
    """한국어·영어 실측 문구 둘 다 판정 — 과잉 확장(오탐)은 없어야 한다."""
    import video_access as va
    assert va.is_members_message(MSG_KO), "lang=ko 실측 문구를 놓쳤다 (회귀)"
    assert va.is_members_message(MSG_EN)
    assert va.is_members_message("이 콘텐츠는 회원 전용입니다")
    assert va.is_members_message("멤버십 전용 콘텐츠입니다")
    # 오탐 방지 — `회원` 단독·일반 오류는 멤버십이 아니다
    for benign in ("HTTP Error 403: Forbidden",
                   "HTTP Error 429: Too Many Requests",
                   "ERROR: [youtube] xxx: Private video. Sign in if you've been granted access",
                   "이 동영상은 비공개 동영상입니다",
                   "회원님의 요청을 처리할 수 없습니다",
                   "", None):
        assert not va.is_members_message(benign), benign


def test_members_availability_is_language_independent():
    """1차 신호는 구조화 필드 — 로케일과 무관하다 (FR17.6)."""
    import video_access as va
    for av in ("subscriber_only", "needs_auth", "premium_only"):
        assert va.is_members_availability(av)
        assert va.is_members_only("HTTP Error 403: Forbidden", av), "1차 신호 무시됨"
    for av in ("public", "unlisted", "private", "", None):
        assert not va.is_members_availability(av), av
    assert va.is_members_only(MSG_KO, None), "availability 없으면 메시지 폴백"
    assert not va.is_members_only("HTTP Error 403: Forbidden", "public")


def test_members_rule_is_shared_by_jobs_and_extractor(tmp_path, monkeypatch):
    """대시보드 스캔과 추출이 **같은 규칙**을 쓴다 — 중복 정의는 드리프트를 만든다."""
    import video_access as va
    import jobs
    ex = _batch_rest(monkeypatch, tmp_path)
    assert jobs._MEMBERS_AVAILABILITY is va.MEMBERS_AVAILABILITY
    assert jobs._is_members_availability("subscriber_only") is True
    assert jobs._is_members_availability("public") is False
    assert ex.Extractor._is_members_only(MSG_KO) is True
    assert ex.Extractor._is_members_only("HTTP Error 403: Forbidden",
                                         "subscriber_only") is True


def _run_one(ex, monkeypatch, name, entry, exc_msg):
    """process_video가 exc_msg로 실패하는 run() 1영상 실행 → (stats, state)."""
    def boom(self, vid, action="new", **kw):
        raise Exception(exc_msg)
    monkeypatch.setattr(ex.Extractor, "process_video", boom)
    e = ex.Extractor({"name": name, "url": f"https://www.youtube.com/@{name}/videos"})
    stats = e.run(entries=[dict(entry)], pl_map={})
    return stats, e.state.state


def test_run_classifies_members_by_availability_and_ko_message(tmp_path, monkeypatch):
    """추출 경로 회귀 — availability 1차·한국어 메시지 2차 모두 members_only."""
    ex = _batch_rest(monkeypatch, tmp_path)
    # ⓐ availability 있음 + 메시지는 한국어(영어 키워드 없음)
    stats, state = _run_one(ex, monkeypatch, "mem_av",
                            {"id": "a1", "title": "멤버십영상",
                             "availability": "subscriber_only"}, MSG_KO)
    assert stats["members_only"] == 1 and stats["error"] == 0, stats
    assert state["a1"]["sub_type"] == "members_only", "FR19.1 재시도 대상 기록 누락"
    # ⓑ availability 없음(단일영상·검색 경로) → 한국어 메시지 폴백
    stats, state = _run_one(ex, monkeypatch, "mem_msg",
                            {"id": "b1", "title": "멤버십영상"}, MSG_KO)
    assert stats["members_only"] == 1 and stats["error"] == 0, stats
    assert state["b1"]["sub_type"] == "members_only"
    # ⓒ 영어 문구도 그대로 동작 (lang 미지정 경로 회귀)
    stats, _ = _run_one(ex, monkeypatch, "mem_en",
                        {"id": "c1", "title": "members video"}, MSG_EN)
    assert stats["members_only"] == 1, stats


def test_429_takes_precedence_over_members_availability(tmp_path, monkeypatch):
    """멤버십 영상의 429는 429다 — 멤버십으로 오분류하면 영구 스킵된다 (FR14.3)."""
    ex = _batch_rest(monkeypatch, tmp_path)
    monkeypatch.setattr(ex.time, "sleep", lambda s: None)
    stats, state = _run_one(ex, monkeypatch, "mem_429",
                            {"id": "d1", "title": "멤버십영상",
                             "availability": "subscriber_only"},
                            "ERROR: unable to download: HTTP Error 429: Too Many Requests")
    assert stats["members_only"] == 0 and stats["error"] == 1, stats
    assert "d1" not in state, "429는 state에 기록하지 않는다 — 다음 run에서 재시도"


# ════════════════════════════════════════════════════════════════════════════
# V-U30 — 채널 메모 계약 (FR36.1~36.2, DQ-39)
#   `note`는 `add()`가 쓰기만 하고 읽는 곳이 0이던 필드다. `set_note` 하나를
#   쓰기 통로로 삼고, 빈 값도 **필드를 지우지 않고** `note: ""`로 남긴다.
# ════════════════════════════════════════════════════════════════════════════
def _reg(tmp_path) -> ChannelRegistry:
    """tmp yaml 격리 레지스트리 — 실 channels.yaml을 절대 건드리지 않는다."""
    reg = ChannelRegistry(yaml_path=tmp_path / "channels.yaml")
    reg.add("https://youtube.com/@메모채널")
    return reg


def test_set_note_normalizes_control_chars_and_trims(tmp_path):
    """제어문자(개행·탭·U+007F)는 공백 치환 후 트림 — 카드 1행 표시가 계약이다."""
    reg = _reg(tmp_path)
    got = reg.set_note("메모채널", "  장투 관점\n요약\t위주\x7f  ")
    assert got == "장투 관점 요약 위주", got
    assert "\n" not in got and "\t" not in got
    # 반환값 = 저장값 (API가 그대로 응답 → 프론트 표시 불일치 차단)
    assert ChannelRegistry(yaml_path=tmp_path / "channels.yaml").get("메모채널")["note"] == got


def test_set_note_length_limit_rejects_not_truncates(tmp_path):
    """200자 통과 · 201자는 `ValueError` — 조용한 절삭은 사용자 텍스트 소실이다."""
    from channel_registry import NOTE_MAX_LEN
    assert NOTE_MAX_LEN == 200
    reg = _reg(tmp_path)
    assert reg.set_note("메모채널", "가" * 200) == "가" * 200
    with pytest.raises(ValueError):
        reg.set_note("메모채널", "가" * 201)
    # 거부 시 기존 값 유지 (부분 반영 없음)
    assert reg.get("메모채널")["note"] == "가" * 200
    # 트림 후 길이로 판정한다 — 공백 패딩만으로 400이 나지 않는다
    assert reg.set_note("메모채널", "  " + "나" * 200 + "  ") == "나" * 200


def test_set_note_empty_keeps_field_as_empty_string(tmp_path):
    """빈 값은 **필드 제거가 아니라 `note: ""`** — group·auto_run식 pop을 쓰지 않는다."""
    reg = _reg(tmp_path)
    reg.set_note("메모채널", "지울 메모")
    assert reg.set_note("메모채널", "   ") == ""
    raw = yaml.safe_load((tmp_path / "channels.yaml").read_text(encoding="utf-8"))
    assert "note" in raw["channels"]["메모채널"], "필드를 pop하면 yaml이 불균일해진다"
    assert raw["channels"]["메모채널"]["note"] == ""


def test_set_note_unknown_channel(tmp_path):
    reg = _reg(tmp_path)
    with pytest.raises(KeyError):
        reg.set_note("없는채널", "메모")


def test_note_survives_add_upsert_and_rename(tmp_path):
    """회귀 — `add()` 재등록이 note를 보존하고(FR7.7) `rename()`이 note를 옮긴다."""
    reg = _reg(tmp_path)
    reg.set_note("메모채널", "보존되어야 함")
    reg.add("https://youtube.com/@메모채널", lang="en")        # note 인자 없음 = 보존
    assert reg.get("메모채널")["note"] == "보존되어야 함"
    assert reg.get("메모채널")["lang"] == "en", "url·lang은 갱신된다"
    reg.rename("메모채널", "새메모채널")
    assert reg.get("새메모채널")["note"] == "보존되어야 함"


def test_channels_note_api_contract(tmp_path, monkeypatch):
    """
    `POST /channels/note` + `GET /channels/stats.note` 응답 shape (FR36.3~36.4·36.11).

    프론트는 `{ok, channel, note}`의 **서버 정규화 값**을 그대로 렌더하고,
    카드는 `/channels/stats` 한 곳에서만 메모를 읽는다.
    """
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    _isolate(tmp_path, monkeypatch)
    ChannelRegistry().add("https://youtube.com/@메모채널")
    import server
    import jobs
    client = TestClient(server.app)

    r = client.post("/channels/note", json={"channel": "메모채널", "note": " 첫 메모\n둘째 "})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "channel": "메모채널", "note": "첫 메모 둘째"}

    stats = {c["name"]: c for c in client.get("/channels/stats").json()["channels"]}
    assert stats["메모채널"]["note"] == "첫 메모 둘째", "카드는 stats 하나만 읽는다 (FR36.3)"

    assert client.post("/channels/note",
                       json={"channel": "없는채널", "note": "x"}).status_code == 404
    assert client.post("/channels/note",
                       json={"channel": "메모채널", "note": "가" * 201}).status_code == 400
    assert client.post("/channels/note",
                       json={"channel": "../etc", "note": "x"}).status_code == 400
    # note 생략 = 삭제 (필드는 남는다)
    assert client.post("/channels/note", json={"channel": "메모채널"}).json()["note"] == ""
    assert ChannelRegistry().get("메모채널")["note"] == ""

    # 작업 중에는 409 — 파일 경합이 아니라 channels.yaml lost update 때문이다 (DQ-42)
    jobs.MANAGER._busy = True
    try:
        assert client.post("/channels/note",
                           json={"channel": "메모채널", "note": "x"}).status_code == 409
    finally:
        jobs.MANAGER._busy = False


# ════════════════════════════════════════════════════════════════════════════
# V-U31 — 스캔 캐시 무효화 (FR36.8, DQ-41)
#   캐시에 박힌 **스캔 시점 채널명**을 `_run_channel`이 끝까지 쓴다. 이름 변경·삭제
#   뒤 옛 scan_id로 추출하면 유령 폴더(`output/<옛이름>/`)가 생기거나 삭제한 채널이
#   되살아난다 → 캐시를 고쳐 쓰지 않고 **폐기**해 기존 400에 착지시킨다.
# ════════════════════════════════════════════════════════════════════════════
def _mkscan(mgr, sid: str, *, channel: str = None, by_channel: list = None):
    """스캔 캐시 항목 주입 — 채널 스캔(channel)·재생목록/검색 스캔(by_channel)."""
    import time as _t
    entry = {"scan_id": sid, "channel": channel, "url": "https://youtube.com/@x/videos",
             "videos_view": [], "entries": [], "pl_map": {}, "created_at": _t.time()}
    if by_channel is not None:
        entry["kind"] = "playlist"
        entry["by_channel"] = {n: {"url": "", "entries": []} for n in by_channel}
    mgr._scans[sid] = entry
    return sid


def test_invalidate_scans_targets_only_referencing_entries(tmp_path, monkeypatch):
    """대상 채널을 참조하는 항목만 삭제 — 다른 채널 캐시는 남는다."""
    _isolate(tmp_path, monkeypatch)
    import jobs
    mgr = jobs.JobManager()
    _mkscan(mgr, "s_ch", channel="대상")                        # 채널 스캔
    _mkscan(mgr, "s_pl", channel="재생목록제목", by_channel=["대상", "다른채널"])
    _mkscan(mgr, "s_other", channel="다른채널")
    _mkscan(mgr, "s_other_pl", channel="검색어", by_channel=["다른채널"])
    assert mgr.invalidate_scans(channel="대상") == 2
    assert set(mgr._scans) == {"s_other", "s_other_pl"}
    # 정확 일치 — 부분 문자열로 남의 캐시를 지우지 않는다
    assert mgr.invalidate_scans(channel="다른") == 0
    assert set(mgr._scans) == {"s_other", "s_other_pl"}
    assert mgr.invalidate_scans() == 2, "channel=None이면 전체 비움"
    assert mgr._scans == {}


def test_rename_invalidates_scan_and_extract_is_400(tmp_path, monkeypatch):
    """`POST /channels/rename` 성공 → 캐시 폐기 → 옛 scan_id는 **기존 400**(신규 코드 없음)."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@옛이름")
    _mkchannel(out, "옛이름")
    import server
    import jobs
    jobs.MANAGER._scans.clear()
    try:
        _mkscan(jobs.MANAGER, "stale", channel="옛이름")
        _mkscan(jobs.MANAGER, "keep", channel="남는채널")
        client = TestClient(server.app)
        r = client.post("/channels/rename", json={"channel": "옛이름", "new_name": "새이름"})
        assert r.status_code == 200, r.text
        assert set(jobs.MANAGER._scans) == {"keep"}, "대상 캐시만 폐기"
        r = client.post("/extract", json={"scan_id": "stale"})
        assert r.status_code == 400
        assert "만료" in r.json()["detail"], r.json()
    finally:
        jobs.MANAGER._scans.clear()


def test_rename_failure_keeps_scan_cache(tmp_path, monkeypatch):
    """400/409면 캐시를 건드리지 않는다 — 무효화는 **성공 후에만**."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@옛이름")
    _mkchannel(out, "옛이름")
    import server
    import jobs
    jobs.MANAGER._scans.clear()
    try:
        _mkscan(jobs.MANAGER, "stale", channel="옛이름")
        client = TestClient(server.app)
        r = client.post("/channels/rename", json={"channel": "옛이름", "new_name": "CON"})
        assert r.status_code == 400, r.text
        assert set(jobs.MANAGER._scans) == {"stale"}, "거부 시 캐시 무변경"
    finally:
        jobs.MANAGER._scans.clear()


def test_delete_channel_invalidates_scan_cache(tmp_path, monkeypatch):
    """삭제도 같은 계열의 구멍 — 옛 scan_id로 추출하면 `reg.add()`가 채널을 되살린다."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@지울채널")
    _mkchannel(out, "지울채널")
    import server
    import jobs
    jobs.MANAGER._scans.clear()
    try:
        _mkscan(jobs.MANAGER, "gone", channel="지울채널")
        _mkscan(jobs.MANAGER, "keep", channel="남는채널")
        client = TestClient(server.app)
        r = client.post("/channels/delete", json={"channel": "지울채널"})
        assert r.status_code == 200, r.text
        assert set(jobs.MANAGER._scans) == {"keep"}
        r = client.post("/extract", json={"scan_id": "gone"})
        assert r.status_code == 400 and "만료" in r.json()["detail"]
        assert "지울채널" not in ChannelRegistry().list(), "되살아나지 않는다"
    finally:
        jobs.MANAGER._scans.clear()


def test_stale_scan_cache_targets_ghost_dir_without_invalidation(tmp_path, monkeypatch):
    """
    **결함 재현 대조군** — 무효화가 없으면 `_run_channel`은 옛 이름을 끝까지 쓴다.

    `reg.add()`는 `resolve_name`으로 새 이름을 돌려주지만 워커가 반환값을 받지
    않으므로 지역 변수는 옛 이름 그대로 → `reg.get(옛이름)` KeyError → 폴백 cfg →
    `config.channel_dir(옛이름)` = 그룹 밖 **평면 유령 경로**.
    """
    import types
    out = _isolate(tmp_path, monkeypatch)
    import jobs
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@옛이름")
    reg.set_group("옛이름", "묶음")
    reg.rename("옛이름", "새이름")                 # 레지스트리만 변경(폴더 이동은 renamer)
    config.invalidate_group_cache()

    captured = {}

    class FakeExtractor:
        def __init__(self, cfg):
            captured["cfg"] = cfg

        def run(self, **kw):
            return {"new": 0}

    monkeypatch.setattr(jobs, "_app_extractor",
                        lambda: types.SimpleNamespace(
                            Extractor=FakeExtractor,
                            BatchRest=lambda **kw: None))
    mgr = jobs.JobManager()
    entry = {"channel": "옛이름", "url": "https://youtube.com/@옛이름/videos",
             "videos_view": [{"id": "v1", "title": "영상"}],
             "entries": [{"id": "v1"}], "pl_map": {}}
    job = mgr._new_job("channel_run", "옛이름", entry["url"])
    mgr._job = job
    mgr._cancel.clear()
    mgr._run_channel(job, entry, {"include_members": True}, False)

    assert captured["cfg"]["name"] == "옛이름", "워커는 캐시의 옛 이름을 끝까지 쓴다"
    assert config.channel_dir("옛이름") == out / "옛이름", "레지스트리에 없는 평면 유령 경로"
    assert config.channel_dir("새이름") == out / "묶음" / "새이름", "실제 채널은 그룹 안"
    # 그래서 폐기가 유일한 해 — 폐기하면 이 경로에 애초에 도달하지 않는다
    mgr._scans["stale"] = {"channel": "옛이름", "created_at": 0}
    assert mgr.invalidate_scans(channel="옛이름") == 1


# ════════════════════════════════════════════════════════════════════════════
# V-U33 — 주기 자동 추출: 판정·계획·상태 파일 (FR37.1~37.16, DQ-44~50)
#
# 일 단위 동작을 초 단위로 검증하려면 판정이 순수 함수여야 한다 — `decide_cycle`은
# 시계·busy·쿠키를 전부 인자로 받는다(DESIGN §2.13). 네트워크 0.
# ════════════════════════════════════════════════════════════════════════════
def _sched(tmp_path, monkeypatch):
    """scheduler를 tmp로 격리 — 실 output/·channels.yaml을 절대 건드리지 않는다."""
    out = _isolate(tmp_path, monkeypatch)
    import scheduler
    return out, scheduler


def _now():
    import datetime
    return datetime.datetime(2026, 9, 24, 12, 0, 0)


def _ago(days=0, minutes=0):
    import datetime
    return (_now() - datetime.timedelta(days=days, minutes=minutes)).isoformat(
        timespec="seconds")


def test_schedule_defaults_and_corrupt_state_fallback(tmp_path, monkeypatch):
    """기본값 = 꺼짐·3일·30 (FR37.1·37.3·37.8). 손상 파일은 기본값 폴백 (FR37.13)."""
    out, sch = _sched(tmp_path, monkeypatch)
    st = sch.load_state()
    assert st["enabled"] is False and st["interval_days"] == 3
    assert st["max_videos_per_cycle"] == 30 and st["skip_cycles"] == 0

    sch.state_file().write_text("{깨진 JSON", encoding="utf-8")
    assert sch.load_state()["interval_days"] == 3, "손상 시 기본값 폴백 (죽지 않는다)"
    sch.state_file().write_text('{"interval_days": 5, "max_videos_per_cycle": 9999}',
                                encoding="utf-8")
    st = sch.load_state()
    assert st["interval_days"] == 3, "허용 집합 밖 값은 기본값으로 교정"
    assert st["max_videos_per_cycle"] == sch.BUDGET_MAX


def test_schedule_save_is_atomic_and_leaves_no_tmp(tmp_path, monkeypatch):
    """`.tmp` + os.replace 원자 교체 — 임시 파일이 남지 않는다 (FR37.13)."""
    out, sch = _sched(tmp_path, monkeypatch)
    st = sch.load_state()
    st["enabled"] = True
    sch.save_state(st)
    assert sch.state_file().exists()
    assert not list(out.glob(".scheduler.json.tmp")), "임시 파일 잔재 없음"
    assert sch.load_state()["enabled"] is True
    assert "next_due_at" not in json.loads(sch.state_file().read_text()), \
        "파생값은 저장하지 않는다"


def test_schedule_toggle_does_not_run_immediately(tmp_path, monkeypatch):
    """
    `enabled`를 처음 켜면 `last_run_at`을 now로 채운다 (FR37.2·DESIGN §2.13).

    비워 두면 "간격 경과"가 즉시 참이 되어 **토글하자마자 전 채널 추출**이 시작된다.
    """
    out, sch = _sched(tmp_path, monkeypatch)
    view = sch.update(enabled=True)
    assert view["enabled"] is True and view["last_run_at"], "켤 때 기준 시각을 박는다"
    st = sch.load_state()
    import datetime
    action, reason, _ = sch.decide_cycle(
        st, datetime.datetime.now(), busy=False, cookie_warning=False,
        started_at=datetime.datetime.now() - datetime.timedelta(hours=1))
    assert (action, reason) == ("idle", "not_due"), "토글 직후에는 돌지 않는다"


def test_schedule_overdue_runs_once_not_per_missed_cycle(tmp_path, monkeypatch):
    """밀린 주기는 1회만 — `last_run_at = now`(cron식 += interval 누적 금지, DQ-45)."""
    out, sch = _sched(tmp_path, monkeypatch)
    st = dict(sch.load_state(), enabled=True, last_run_at=_ago(days=30))
    sch.save_state(st)          # 마감은 파일을 다시 읽는다(F1) — 사용자 설정은 파일이 정본
    started = _now() - __import__("datetime").timedelta(hours=1)
    action, reason, st2 = sch.decide_cycle(st, _now(), busy=False,
                                           cookie_warning=False, started_at=started)
    assert (action, reason) == ("run", "due")
    st3 = sch._finish_cycle(sch._empty_result(_now(), "done"), aborted=False)
    action2, reason2, _ = sch.decide_cycle(st3, _now(), busy=False,
                                           cookie_warning=False, started_at=started)
    assert action2 == "idle" and reason2 == "not_due", "30일치를 10번 돌지 않는다"


def test_schedule_startup_grace(tmp_path, monkeypatch):
    """기동 후 5분은 돌지 않는다 — 절전 복귀 직후 DNS 미비 (FR37.2)."""
    out, sch = _sched(tmp_path, monkeypatch)
    st = dict(sch.load_state(), enabled=True, last_run_at=_ago(days=10))
    import datetime
    action, reason, _ = sch.decide_cycle(
        st, _now(), busy=False, cookie_warning=False,
        started_at=_now() - datetime.timedelta(seconds=10))
    assert (action, reason) == ("idle", "startup_grace")


def test_schedule_busy_and_cookie_keep_last_run_at(tmp_path, monkeypatch):
    """
    busy·쿠키 경고는 **`last_run_at`을 갱신하지 않는다** (FR37.11·37.12).

    갱신하면 사용자 작업 때문에 한 주기를 통째로 잃고, 쿠키 자가 치유도 깨진다.
    """
    out, sch = _sched(tmp_path, monkeypatch)
    import datetime
    started = _now() - datetime.timedelta(hours=1)
    st = dict(sch.load_state(), enabled=True, last_run_at=_ago(days=10))

    action, reason, st_busy = sch.decide_cycle(st, _now(), busy=True,
                                               cookie_warning=False, started_at=started)
    assert (action, reason) == ("idle", "busy")
    assert st_busy["last_run_at"] == st["last_run_at"], "도래 상태 유지 → 60초 뒤 재시도"

    action, reason, st_ck = sch.decide_cycle(st, _now(), busy=False,
                                             cookie_warning=True, started_at=started)
    assert (action, reason) == ("idle", "cookie")
    assert st_ck["paused_reason"] == "cookie"
    assert st_ck["last_run_at"] == st["last_run_at"], "쿠키를 고치면 다음 틱에 재개"
    assert st_ck["enabled"] is True, "기계는 사용자 설정을 되돌려 쓰지 않는다 (DQ-49)"
    # 쿠키가 나으면 paused_reason은 스스로 사라진다
    action, reason, st_ok = sch.decide_cycle(st_ck, _now(), busy=False,
                                             cookie_warning=False, started_at=started)
    assert action == "run" and st_ok["paused_reason"] is None


def test_schedule_backoff_is_consumed_before_cookie_and_busy(tmp_path, monkeypatch):
    """
    판정 순서 계약: skip_cycles 감소가 쿠키·busy보다 **먼저**다 (DESIGN §2.13).

    뒤에 두면 쿠키가 만료된 기간 동안 백오프가 소모되지 않아 차단 회복 후에도 쉰다.
    """
    out, sch = _sched(tmp_path, monkeypatch)
    import datetime
    started = _now() - datetime.timedelta(hours=1)
    st = dict(sch.load_state(), enabled=True, last_run_at=_ago(days=10), skip_cycles=2)
    action, reason, st2 = sch.decide_cycle(st, _now(), busy=True, cookie_warning=True,
                                           started_at=started)
    assert (action, reason) == ("skip", "backoff")
    assert st2["skip_cycles"] == 1
    assert st2["last_run_at"] == sch._iso(_now()), "건너뛴 주기도 시계는 전진 (요청 0)"


def test_schedule_backoff_resets_only_on_clean_cycle(tmp_path, monkeypatch):
    """
    429로 끝난 주기 → 1→2→4(상한 4). 리셋은 **429 없이 끝난 주기**에만 (FR37.10).

    취소·429 중단으로 끝난 주기도 `last_run_at`은 갱신한다 (FR37.12).
    """
    out, sch = _sched(tmp_path, monkeypatch)
    st = dict(sch.load_state(), enabled=True, last_run_at=_ago(days=10), skip_cycles=0)
    sch.save_state(st)
    for expected in (1, 2, 4, 4):
        st = sch._finish_cycle(sch._empty_result(_now(), "aborted_429"), aborted=True)
        assert st["skip_cycles"] == expected
    assert st["last_run_at"], "429 중단 주기도 last_run_at 갱신 (사용자와 싸우지 않는다)"
    assert st["enabled"] is True, "마감이 사용자 설정을 되돌려 쓰지 않는다 (DQ-49)"
    st = sch._finish_cycle(sch._empty_result(_now(), "done"), aborted=False)
    assert st["skip_cycles"] == 0, "'한 번 쉬었으니 괜찮다'를 가정하지 않는다 (DQ-48)"


def test_schedule_update_validation(tmp_path, monkeypatch):
    """`interval_days ∈ {3,7,14,28}` · 예산 1~200 — 위반은 ValueError(→400). FR37.3·37.8"""
    out, sch = _sched(tmp_path, monkeypatch)
    for bad in (1, 2, 5, 30, 0, -3):
        with pytest.raises(ValueError):
            sch.update(interval_days=bad)
    for bad in (0, 201, -1):
        with pytest.raises(ValueError):
            sch.update(max_videos_per_cycle=bad)
    view = sch.update(interval_days=7, max_videos_per_cycle=50)
    assert view["interval_days"] == 7 and view["max_videos_per_cycle"] == 50
    assert sch.load_state()["enabled"] is False, "검증 대상 외 필드는 건드리지 않는다"


def test_schedule_request_now_makes_due_without_consuming_backoff(tmp_path, monkeypatch):
    """`run-now` = 지금 도래시키기. 백오프는 그대로 둔다 (FR37.15·DQ-50)."""
    out, sch = _sched(tmp_path, monkeypatch)
    sch.save_state(dict(sch.load_state(), enabled=True, skip_cycles=3,
                        last_run_at=_ago(minutes=1)))
    view = sch.request_now()
    assert view["skip_cycles"] == 3, "사용자가 눌러도 백오프는 소모하지 않는다"
    import datetime
    st = sch.load_state()
    action, reason, st2 = sch.decide_cycle(
        st, datetime.datetime.now(), busy=False, cookie_warning=False,
        started_at=datetime.datetime.now() - datetime.timedelta(hours=1))
    assert action == "skip", "도래는 했고, 안전장치(백오프)는 한 벌 그대로 탄다"
    assert st2["skip_cycles"] == 2


def test_schedule_build_plan_budget_cursor_and_truncated(tmp_path, monkeypatch):
    """예산 절단 · 커서 회전(기아 방지) · RSS 15개 상한 노출 (FR37.6·37.8·DQ-47)."""
    out, sch = _sched(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    for n in ("aa", "bb", "cc"):
        reg.add(f"https://youtube.com/@{n}")
    reg.add("https://youtube.com/@zz")
    reg.set_auto_run("zz", False)                    # 검색 유입 채널은 제외 (FR37.5)
    reg = ChannelRegistry()

    new = {n: [{"id": f"{n}{i}", "title": f"{n} 영상{i}", "published": "2026-09-20"}
               for i in range(4)] for n in ("aa", "bb", "cc")}
    new["zz"] = [{"id": "zz0", "title": "검색 유입", "published": "2026-09-20"}]

    st = dict(sch.load_state(), max_videos_per_cycle=6)
    plan = sch.build_plan(new, st, reg)
    assert plan["planned"] == 6, "예산 초과분은 계획 단계에서 절단"
    assert list(plan["by_channel"]) == ["aa", "bb"]
    assert "zz" not in plan["by_channel"], "auto_run:false 채널은 스케줄 대상이 아니다"
    assert plan["cursor"] == "cc", "다음 주기는 담지 못한 채널부터 (기아 방지)"
    entry = plan["by_channel"]["aa"]["entries"][0]
    assert set(entry) == {"id", "title"}, "published를 upload_date로 넘기지 않는다"
    view = plan["videos_view"][0]
    assert view["members_only"] is False and view["playlists"] == []
    assert view["content_type"] == "video" and view["channel"] == "aa"

    # 다음 주기는 cursor부터 회전 → 굶주리던 cc가 먼저
    plan2 = sch.build_plan(new, dict(st, cursor=plan["cursor"]), reg)
    assert list(plan2["by_channel"]) == ["cc", "aa"]

    # RSS 상한 도달 감지 (무시하되 노출)
    big = {"aa": [{"id": f"x{i}", "title": "t"} for i in range(sch.RSS_FEED_LIMIT)]}
    assert sch.build_plan(big, st, reg)["truncated"] == ["aa"]


def test_schedule_run_cycle_no_new_makes_no_job(tmp_path, monkeypatch):
    """새 영상 0이면 job을 만들지 않고 주기를 끝낸다 — 요청 0 (FR37.4)."""
    out, sch = _sched(tmp_path, monkeypatch)
    ChannelRegistry().add("https://youtube.com/@aa")
    import rss_monitor
    seen = {}

    def fake_check(names=None):
        seen["names"] = names
        return {"channels": {}, "errors": {"aa": "RSS 조회 실패: timeout"}}

    monkeypatch.setattr(rss_monitor, "check_new_videos", fake_check)

    class NoManager:
        def is_busy(self): return False
        def status(self): return {}
        def start_schedule(self, plan): raise AssertionError("job을 만들면 안 된다")

    result = sch.run_cycle(NoManager(), sch.load_state())
    assert seen["names"] == ["aa"], "대상 채널만 RSS 조회 (FR37.4)"
    assert result["outcome"] == "no_new" and result["rss_errors"]
    assert sch.load_state()["last_run_at"], "무동작 주기도 시계는 전진"


def test_schedule_run_cycle_records_result_and_backoff(tmp_path, monkeypatch):
    """주기 결과 기록 + 429면 백오프 승급, busy 경합은 삼키고 미룬다 (FR37.10·37.12)."""
    out, sch = _sched(tmp_path, monkeypatch)
    ChannelRegistry().add("https://youtube.com/@aa")
    import rss_monitor
    monkeypatch.setattr(rss_monitor, "check_new_videos",
                        lambda names=None: {"channels": {
                            "aa": [{"id": "v1", "title": "새 영상"}]}, "errors": {}})

    class FakeManager:
        def __init__(self, snap, busy_error=False):
            self.snap, self.busy_error, self.plans = snap, busy_error, []

        def is_busy(self): return False

        def status(self): return self.snap

        def start_schedule(self, plan):
            if self.busy_error:
                raise RuntimeError("이미 실행 중인 작업이 있습니다.")
            self.plans.append(plan)
            return {"job_id": "J1"}

    snap = {"job_id": "J1", "status": "done", "done": 1, "aborted_429": True,
            "stats": {"new": 0, "error": 5}}
    st0 = dict(sch.load_state(), enabled=True)
    result = sch.run_cycle(FakeManager(snap), st0)
    assert result["outcome"] == "aborted_429" and result["videos_planned"] == 1
    assert sch.load_state()["skip_cycles"] == 1, "429로 끝난 주기 → 백오프 승급"

    # 점유 실패는 삼키고 last_run_at을 갱신하지 않는다 (다음 틱 재시도)
    before = sch.load_state()
    assert sch.run_cycle(FakeManager(snap, busy_error=True), before) is None
    assert sch.load_state()["last_run_at"] == before["last_run_at"]


def test_schedule_api_contract(tmp_path, monkeypatch):
    """`GET/POST /schedule` · `POST /schedule/run-now` 응답 shape·400 (FR37.14)."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    monkeypatch.setenv("SCHEDULER_DISABLED", "1")     # 테스트가 스레드를 띄우지 않는다
    out, sch = _sched(tmp_path, monkeypatch)
    import server
    client = TestClient(server.app)

    body = client.get("/schedule").json()
    for key in ("enabled", "interval_days", "max_videos_per_cycle", "last_run_at",
                "next_due_at", "skip_cycles", "paused_reason", "running", "last_result",
                "last_skip_at"):
        assert key in body, f"index.html이 읽는 필드 누락: {key}"
    assert body["enabled"] is False and body["interval_days"] == 3

    r = client.post("/schedule", json={"interval_days": 5})
    assert r.status_code == 400 and "주기" in r.json()["detail"]
    r = client.post("/schedule", json={"max_videos_per_cycle": 0})
    assert r.status_code == 400

    r = client.post("/schedule", json={"enabled": True, "interval_days": 7})
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True and body["interval_days"] == 7
    assert body["last_run_at"], "켜는 순간 폭주하지 않도록 기준 시각을 박는다"
    assert body["next_due_at"] > body["last_run_at"]

    r = client.post("/schedule/run-now")
    assert r.status_code == 202
    assert r.json()["last_run_at"] < body["last_run_at"], "간격만큼 과거로 당긴다"
    # 설정 API는 작업 중에도 409를 내지 않는다 (전용 상태 파일 하나만 쓴다)
    import jobs
    jobs.MANAGER._busy = True
    try:
        assert client.get("/schedule").status_code == 200
        assert client.post("/schedule", json={"enabled": False}).status_code == 200
    finally:
        jobs.MANAGER._busy = False


def test_schedule_cycle_never_reverts_user_settings(tmp_path, monkeypatch):
    """
    **주기 도중 바꾼 설정이 마감으로 원복되면 안 된다** (NFR3 ⓓ·DQ-49·DQ-46).

    주기는 수십 분이 걸릴 수 있고, 사용자가 "끄기"를 누르는 순간은 대개
    "지금 뭔가 잘못 돌고 있다"는 순간이다 — 그때 비상 정지가 조용히 무효가 된다.
    원복 방향도 하필 *더 자주·더 많이* 도는 쪽이었다(28일→3일, 5개→30개).
    """
    out, sch = _sched(tmp_path, monkeypatch)
    assert not (set(sch.USER_FIELDS) & set(sch.SCHEDULER_FIELDS)), "소유가 겹치면 안 된다"
    assert set(sch.USER_FIELDS) | set(sch.SCHEDULER_FIELDS) == set(sch.DEFAULTS), \
        "모든 필드는 사용자 소유/스케줄러 소유 중 하나여야 한다 (새 필드 추가 시 분류 필수)"

    ChannelRegistry().add("https://youtube.com/@aa")
    import rss_monitor
    monkeypatch.setattr(rss_monitor, "check_new_videos",
                        lambda names=None: {"channels": {
                            "aa": [{"id": "v1", "title": "새 영상"}]}, "errors": {}})
    sch.update(enabled=True)
    st0 = sch.load_state()           # 틱이 주기 시작 시점에 들고 가는 스냅샷

    class MidCycleManager:
        """주기가 도는 동안 사용자가 `POST /schedule`로 끄고 값을 줄인다."""

        def is_busy(self): return False

        def status(self):
            return {"job_id": "J1", "status": "done", "done": 1, "stats": {"new": 1}}

        def start_schedule(self, plan):
            sch.update(enabled=False, interval_days=28, max_videos_per_cycle=5)
            return {"job_id": "J1"}

    result = sch.run_cycle(MidCycleManager(), st0)
    st = sch.load_state()
    assert st["enabled"] is False, "마감이 '끄기'를 덮으면 비상 정지가 실패한다"
    assert st["interval_days"] == 28 and st["max_videos_per_cycle"] == 5, \
        "주기·예산도 스냅샷으로 되돌아가면 안 된다"
    # 스케줄러 소유 필드는 정상 기록된다 (병합이 기록을 빠뜨리지 않는지)
    assert result["outcome"] == "done" and st["last_result"]["outcome"] == "done"
    assert st["last_run_at"] >= st0["last_run_at"] and st["skip_cycles"] == 0
    assert st["cursor"] == "aa", "커서(스케줄러 소유)는 병합 저장으로 기록된다"


def test_schedule_backoff_skip_keeps_last_result(tmp_path, monkeypatch):
    """
    백오프로 건너뛴 주기는 `last_result`를 **덮지 않는다**.

    덮이는 값은 십중팔구 이 백오프를 유발한 `aborted_429` 기록이다(백오프는 429로만
    생긴다). 사용자가 "왜 멈췄나"를 봐야 하는 3~12일 동안 증거가 0으로 채워진
    레코드로 교체됐다. "건너뜀"은 `skip_cycles` 배너가 더 정확히 말한다.
    """
    import datetime
    out, sch = _sched(tmp_path, monkeypatch)
    prev = dict(sch._empty_result(_now(), "aborted_429"), aborted_429=True,
                channels_with_new=4, videos_planned=12, videos_done=5,
                stats={"new": 5, "error": 5}, truncated_channels=["aa"])
    sch.save_state(dict(sch.load_state(), enabled=True, last_run_at=_ago(days=10),
                        skip_cycles=2, last_result=prev))
    monkeypatch.setattr(sch, "_cookie_warning", lambda: False)

    class IdleManager:
        def is_busy(self): return False

        def status(self): return {}

        def start_schedule(self, plan):
            raise AssertionError("백오프 주기는 요청을 내지 않는다")

    th = sch.SchedulerThread(IdleManager())
    th.started_at = datetime.datetime.now() - datetime.timedelta(hours=1)
    th.tick()

    st = sch.load_state()
    assert st["skip_cycles"] == 1, "건너뛰며 백오프를 소모한다"
    assert st["last_result"] == prev, "429 증거를 지우면 사후 확인이 불가능하다"
    assert st["last_skip_at"], "건너뜀 사실은 별도 필드에 남긴다"
    assert st["enabled"] is True, "틱의 저장 경로도 사용자 설정을 쓰지 않는다"


def test_schedule_re_enable_resets_the_clock(tmp_path, monkeypatch):
    """껐다가 한참 뒤 다시 켜도 **켜자마자 돌지 않는다** (FR37.2 옵트인 취지)."""
    import datetime
    out, sch = _sched(tmp_path, monkeypatch)
    sch.update(enabled=True)
    sch.save_state(dict(sch.load_state(), enabled=False, last_run_at=_ago(days=40)))

    view = sch.update(enabled=True)      # 40일 만에 다시 켠다
    assert view["last_run_at"] > _ago(days=1), "켤 때마다 기준 시각을 박는다"
    action, reason, _ = sch.decide_cycle(
        sch.load_state(), datetime.datetime.now(), busy=False, cookie_warning=False,
        started_at=datetime.datetime.now() - datetime.timedelta(hours=1))
    assert (action, reason) == ("idle", "not_due"), "다시 켠 직후에도 폭주하지 않는다"


def test_schedule_sanitize_guards_enabled_and_last_run_at(tmp_path, monkeypatch):
    """
    손상 값 교정 — `enabled`는 JSON 불리언만, 깨진 `last_run_at`은 "즉시 도래"가 아니다.

    `bool("no")`는 True이고, `last_run_at`이 읽히지 않으면 `next_due_at=None`(즉시)이라
    손상 파일 하나가 무인 전체 추출을 촉발할 수 있다 — 양쪽 다 보수적으로 막는다.
    """
    import datetime
    out, sch = _sched(tmp_path, monkeypatch)
    sch.state_file().write_text(json.dumps(
        {"enabled": "yes", "last_run_at": "언젠가", "cursor": 5,
         "last_result": "망가짐", "skip_cycles": "x"}), encoding="utf-8")
    st = sch.load_state()
    assert st["enabled"] is False, "문자열은 '켜짐'이 아니다 (모호하면 꺼짐)"
    assert sch._parse(st["last_run_at"]) is not None, "깨진 시각은 지금으로 교정"
    assert st["cursor"] is None and st["last_result"] is None and st["skip_cycles"] == 0

    action, reason, _ = sch.decide_cycle(
        dict(st, enabled=True), datetime.datetime.now(), busy=False,
        cookie_warning=False, started_at=datetime.datetime.now()
        - datetime.timedelta(hours=1))
    assert (action, reason) == ("idle", "not_due"), "손상 파일이 즉시 실행을 부르면 안 된다"


def test_schedule_cycle_is_finished_even_if_wait_raises(tmp_path, monkeypatch):
    """
    작업 대기 중 예외가 나도 **마감(`last_run_at` 갱신)은 한다**.

    마감을 못 하면 도래 상태가 그대로라 다음 틱이 같은 주기를 다시 돌린다 — 무인이라
    아무도 보지 못한 채 요청이 두 배가 된다.
    """
    import datetime
    out, sch = _sched(tmp_path, monkeypatch)
    ChannelRegistry().add("https://youtube.com/@aa")
    import rss_monitor
    monkeypatch.setattr(rss_monitor, "check_new_videos",
                        lambda names=None: {"channels": {
                            "aa": [{"id": "v1", "title": "새 영상"}]}, "errors": {}})
    sch.update(enabled=True)
    st0 = dict(sch.load_state(), last_run_at=_ago(days=10))
    sch.save_state(st0)

    class BoomManager:
        def is_busy(self): return False

        def status(self): raise RuntimeError("도커 소켓이 끊겼다")

        def start_schedule(self, plan): return {"job_id": "J1"}

    result = sch.run_cycle(BoomManager(), st0)
    assert result["outcome"] == "error", "실패를 done으로 보고하지 않는다"
    st = sch.load_state()
    assert st["last_result"]["outcome"] == "error"
    action, reason, _ = sch.decide_cycle(
        st, datetime.datetime.now(), busy=False, cookie_warning=False,
        started_at=datetime.datetime.now() - datetime.timedelta(hours=1))
    assert (action, reason) == ("idle", "not_due"), "같은 주기를 한 번 더 돌지 않는다"


# ════════════════════════════════════════════════════════════════════════════
# V-U34 — 429 회로차단 전파 (FR37.9, DQ-48)
#
# `run()`이 연속 429로 중단해도 호출자가 그 사실을 **구별할 수 없어서**
# `_run_grouped`가 다음 채널로 넘어가 계속 두드리던 기존 결함의 회귀 시험이다
# (재생목록 FR24·검색 FR34에도 있던 결함 — 스케줄러 이전의 문제).
# ════════════════════════════════════════════════════════════════════════════
def test_run_flags_aborted_429_without_touching_stat_keys(tmp_path, monkeypatch):
    """연속 429 중단 → `stats["aborted_429"]`. 카운터(_STAT_KEYS)에는 넣지 않는다."""
    _isolate(tmp_path, monkeypatch)
    sys.modules.setdefault("yt_dlp", mock.MagicMock())
    import extractor as ext_mod
    import jobs

    ext = ext_mod.Extractor({"name": "ch429",
                             "url": "https://www.youtube.com/@ch429/videos"})
    entries = [{"id": f"v{i}", "title": f"영상{i}"} for i in range(5)]

    def always_429(self, vid, action="new", **kw):
        raise Exception("HTTP Error 429: Too Many Requests")

    with mock.patch.object(ext_mod.Extractor, "process_video", always_429), \
            mock.patch("extractor.time.sleep"):
        stats = ext.run(entries=entries, pl_map={})

    assert stats.get("aborted_429") is True, "호출자가 구별할 수 있어야 한다"
    assert "cancelled" not in stats, "사용자 취소가 아니다"
    assert "aborted_429" not in jobs._STAT_KEYS, \
        "카운터에 섞으면 job stats 등식(V-D11: 미리보기 수 = 처리 수)이 깨진다"


def _grouped_fixture(tmp_path, monkeypatch, abort_on=None):
    """채널 3개 그룹 추출 — `abort_on` 채널에서 429 중단 표식을 낸다."""
    import types
    _isolate(tmp_path, monkeypatch)
    import jobs
    reg = ChannelRegistry()
    for n in ("c1", "c2", "c3"):
        reg.add(f"https://youtube.com/@{n}")
    called = []

    class FakeExtractor:
        def __init__(self, cfg):
            self.name = cfg["name"]

        def run(self, **kw):
            called.append(self.name)
            base = {"new": 1, "updated": 0, "skip": 0, "no_sub": 0,
                    "members_only": 0, "error": 0, "date_skip": 0, "live_wait": 0}
            if self.name == abort_on:
                base["error"] = 1
                base["aborted_429"] = True
            return base

    monkeypatch.setattr(jobs, "_app_extractor",
                        lambda: types.SimpleNamespace(
                            Extractor=FakeExtractor, BatchRest=lambda **kw: None))
    entry = {"channel": "", "url": "",
             "by_channel": {n: {"url": f"https://youtube.com/@{n}/videos",
                                "entries": [{"id": f"{n}v", "title": "t"}]}
                            for n in ("c1", "c2", "c3")},
             "videos_view": [{"id": f"{n}v", "title": "t", "channel": n,
                              "content_type": "video", "playlists": [],
                              "members_only": False, "extracted": False}
                             for n in ("c1", "c2", "c3")]}
    mgr = jobs.JobManager()
    job = mgr._new_job("schedule_run", "자동 추출", "")
    mgr._job = job
    mgr._cancel.clear()
    mgr._run_grouped(job, entry, {"include_members": True}, False,
                     group_title=None, merge_categories=False, auto_run=True)
    return job, called


def test_aborted_429_breaks_group_loop(tmp_path, monkeypatch):
    """
    429 중단 표식을 보면 **남은 채널을 돌지 않는다** — 작업은 `done`, 사유는 경고.

    대조군: 표식이 없으면 세 채널을 전부 호출한다(= 수정 전의 동작).
    """
    job, called = _grouped_fixture(tmp_path, monkeypatch, abort_on="c1")
    assert called == ["c1"], f"차단 뒤에도 계속 두드리면 안 된다: {called}"
    assert job["status"] == "done", "사용자가 취소한 게 아니다 (cancelled 아님)"
    assert job["aborted_429"] is True
    assert any("429" in w and "2개" in w for w in job["warnings"]), job["warnings"]

    job2, called2 = _grouped_fixture(tmp_path, monkeypatch, abort_on=None)
    assert called2 == ["c1", "c2", "c3"], "정상 주기는 전 채널 순회 (회귀 방지)"
    assert job2["aborted_429"] is False and job2["status"] == "done"
    assert job2["stats"]["new"] == 3


def test_start_schedule_fixed_arguments(tmp_path, monkeypatch):
    """스케줄 워커 고정 인자 — include_members·group_title=None·index (FR37.7)."""
    import time as _time
    _isolate(tmp_path, monkeypatch)
    import jobs
    mgr = jobs.JobManager()
    captured = {}

    def fake_grouped(job, entry, filters, index, group_title=None,
                     merge_categories=True, auto_run=True, origin=None):
        captured.update(filters=filters, index=index, group_title=group_title,
                        merge_categories=merge_categories, entry=entry, job=job,
                        origin=origin)

    mgr._run_grouped = fake_grouped
    plan = {"by_channel": {"c1": {"url": "u", "entries": [{"id": "v1", "title": "t"}]}},
            "videos_view": [{"id": "v1", "title": "t"}]}
    job = mgr.start_schedule(plan)
    for _ in range(100):
        if not mgr.is_busy():
            break
        _time.sleep(0.02)
    assert job["kind"] == "schedule_run"
    assert captured["filters"] == {"include_members": True}, \
        "빼면 apply_filters 기본값이 멤버십 영상을 조용히 지운다"
    assert captured["index"] is True and captured["group_title"] is None
    assert captured["merge_categories"] is False
    assert captured["entry"]["by_channel"] == plan["by_channel"]
    assert captured["origin"] == {"kind": "scheduler"}, "무인 유입도 출처를 남긴다 (FR39.2)"


# ════════════════════════════════════════════════════════════════════════════
# V-U35 — `audit` 검사 계약 (FR38.1~38.12, DQ-52~54)
#
# 합성 문서 픽스처(tmp에 REQUIREMENTS/DESIGN/CLAUDE/qa-verifier/SKILL/테스트 축소판)로
# **양성·음성 양쪽**을 고정한다. "검사가 있다"가 아니라 "그 이상을 실제로 잡고,
# 정상 상태를 오탐하지 않는다"를 증명해야 한다 — 시제품이 스코프 없이 냈던
# 허위 15건(FR 중복)·6건(DQ 중복)·140건(토큰 잡음)의 회귀 시험이 여기 들어 있다.
# ════════════════════════════════════════════════════════════════════════════
import selfcheck

_AUDIT_BASELINE = "10 passed / 1 skipped"


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _audit_fixture(tmp_path: Path) -> Path:
    """감사가 **0건**을 내는 정상 저장소 축소판. 음성 대조군의 기준선이다."""
    root = tmp_path / "repo"
    _write(root / "REQUIREMENTS.md", """# REQUIREMENTS

> **버전:** v1.0
> **연계 문서:** DESIGN.md v1.0

## 3. 기능 요구사항 (FR)

| ID | 요구사항 | 우선순위 |
|---|---|---|
| FR1.1 | 가 | 필수 |
| FR1.2 | 나 | 필수 |
| FR2.1 | 다 | 필수 |

## 4. 비기능 요구사항 (NFR)

## 5. 사용자 명령어 (CLI 사양)

| 명령 | 동작 | 비고 |
|---|---|---|
| `./yt.sh add URL` | 등록 | FR1.1 |
| `./yt.sh audit` | 감사 | FR2.1 |

## 6. 트레이서빌리티 매트릭스

| FR | 구현 컴포넌트 | 출력 아티팩트 |
|---|---|---|
| FR1.1~1.2 | `Extractor` · `alpha.py` · `.chan-card` · `""` · `.scheduler.json` · `cp -a` | srt/ |
| FR2.1 | `helper_fn` · `GET /ping` | (API) |

## 7. 검증 방법

기준선 `./yt.sh test` = **10 passed / 1 skipped**

## 8. 설계 결정 사항 (확정)

| ID | 결정 |
|---|---|
| DQ-1 | 가 |
""")
    _write(root / "DESIGN.md", """# DESIGN

> **버전:** v1.0
> **연계 문서:** REQUIREMENTS.md v1.0 (FR1~FR2)

## 8. 실행 방법

```bash
./yt.sh add https://youtube.com/@채널
./yt.sh audit
```

## 9. 검증 설계 (Verification Design)

### 9.1 단위 검증 (V-U)

> 다음 신규 번호는 **V-U3**이다.

#### 9.1a 번호 부여 항목 (V-U1~V-U2)

| ID | 대상 | FR·DQ | 위치 |
|---|---|---|---|
| V-U1 | 가 | FR1.1 | `tests/test_unit.py` §V-U1 |
| V-U2 | 나 | FR1.2 | `mock_scan_test.py` ① (pytest 아님) |

기준선: `./yt.sh test` = **10 passed / 1 skipped**

#### 9.1b 번호 미부여 항목

### 9.2 통합 테스트 (네트워크 필요)

V-I1 등록 · V-I2 스킵

### 9.3 대시보드·기능 검증 (V-D)

| ID | 절차 |
|---|---|
| V-D1 | 가 |

## 10. 설계 결정 사항

| ID | 결정 | 근거 |
|---|---|---|
| DQ-1 | 가 | 나 |

## 11. 개발 하네스
""")
    # CLAUDE.md — 이력 표에는 **과거 값이 정당하게** 남는다(5→8). 마지막 행 오른쪽만 본다.
    _write(root / "CLAUDE.md", """# CLAUDE

| 날짜 | 변경 내용 | 대상 | 사유 |
|------|----------|------|------|
| 2026-01-01 | 초기 · pytest 기준선 5→8 | 전체 | 가 |
| 2026-01-02 | 다음 · pytest 기준선 8→**10 passed / 1 skipped** | 전체 | 나 |
""")
    _write(root / ".claude/agents/qa-verifier.md",
           "단위 테스트 기준선은 **10 passed / 1 skipped**이다.\n")
    _write(root / ".claude/skills/pipeline-verify/SKILL.md",
           "- `./yt.sh test`(pytest **10 passed / 1 skipped**)도 병행\n")
    _write(root / ".claude/skills/pipeline-verify/scripts/mock_scan_test.py", "# mock\n")
    _write(root / ".claude/skills/spec-sync/SKILL.md",
           "- 다음 번호: **V-U3** · V-I3 · **V-D2**. "
           "DQ 다음 번호는 **DQ-2**이다\n")
    _write(root / "tests/test_unit.py", "# ─── V-U1: 가 ───\ndef test_a(): pass\n")
    _write(root / "main.py",
           'sub.add_parser("add")\nsub.add_parser("audit")\n')
    _write(root / "alpha.py", "class Extractor: pass\n\n\ndef helper_fn(): pass\n")
    _write(root / "dashboard/server.py", '@app.get("/ping")\ndef ping(): pass\n')
    return root


def _audit_run(root, baseline=None, strict=False, waivers=None, only=None):
    ctx = selfcheck.AuditContext(root=root, baseline=baseline)
    return selfcheck.run("audit", ctx, only=only, strict=strict,
                         waivers=waivers if waivers is not None else [])


def _snapshot(root: Path) -> dict:
    """전체 파일의 바이트·mtime_ns — 읽기 전용 실증용 (FR38.3)."""
    snap = {}
    for p in sorted(root.rglob("*")):
        st = p.stat()
        snap[str(p.relative_to(root))] = (p.is_dir(), st.st_size, st.st_mtime_ns)
    return snap


def _codes(result, check=None):
    return sorted((f.check, f.target, f.severity) for f in result["findings"]
                  if check is None or f.check == check)


def test_audit_clean_fixture_is_silent(tmp_path):
    """ⓐ음성 대조군 — 정상 저장소에서는 **0건·종료코드 0**이고 요약 1줄만 낸다."""
    root = _audit_fixture(tmp_path)
    r = _audit_run(root, baseline=_AUDIT_BASELINE)
    assert r["findings"] == [], f"오탐: {_codes(r)}"
    assert r["exit_code"] == 0
    text = selfcheck.render_text("audit", r["findings"], r["waived"], r["checks_run"],
                                 r["skipped"], r["elapsed"], r["exit_code"])
    assert text.count("\n") == 0 and text.startswith("검사 8개 · 오류 0")


def test_audit_is_read_only(tmp_path):
    """ⓜ 실행 전후 픽스처 전체 바이트·mtime **불변**(디렉터리 생성 포함 금지, FR38.3)."""
    root = _audit_fixture(tmp_path)
    before = _snapshot(root)
    _audit_run(root, baseline=_AUDIT_BASELINE)
    assert _snapshot(root) == before


def test_audit_pytest_baseline_catches_one_stale_place(tmp_path):
    """ⓐ 5곳 중 1곳만 낡아도 오류 — 이 프로젝트가 한 세션에 4번 겪은 어긋남이다."""
    root = _audit_fixture(tmp_path)
    p = root / ".claude/agents/qa-verifier.md"
    p.write_text(p.read_text(encoding="utf-8").replace("10 passed", "9 passed"),
                 encoding="utf-8")
    r = _audit_run(root, only=["audit.pytest-baseline"])
    assert r["exit_code"] == 2
    assert {f.severity for f in r["findings"]} == {"error"}
    assert len(r["findings"]) == 5, "불일치한 5곳을 모두 보여준다"


def test_audit_pytest_baseline_vs_measured(tmp_path):
    """ⓐ `--baseline` 실측값과 다르면 오류. 같으면 조용하다."""
    root = _audit_fixture(tmp_path)
    r = _audit_run(root, baseline="11 passed / 1 skipped",
                   only=["audit.pytest-baseline"])
    assert _codes(r) == [("audit.pytest-baseline", "--baseline", "error")]
    assert _audit_run(root, baseline=_AUDIT_BASELINE,
                      only=["audit.pytest-baseline"])["findings"] == []


def test_audit_pytest_baseline_ignores_claude_history(tmp_path):
    """ⓑ `CLAUDE.md` 이력의 과거 값(5→8)은 **오탐이 되지 않는다** — 마지막 행 오른쪽만 본다."""
    root = _audit_fixture(tmp_path)
    claude = root / "CLAUDE.md"
    claude.write_text(claude.read_text(encoding="utf-8") +
                      "| 2026-01-03 | 또 · pytest 기준선 10→**12 passed / 1 skipped** | 전체 | 다 |\n",
                      encoding="utf-8")
    r = _audit_run(root, only=["audit.pytest-baseline"])
    targets = [f.target for f in r["findings"]]
    assert any("CLAUDE.md" in t for t in targets), "마지막 행이 달라지면 잡아야 한다"
    assert all("5→8" not in str(f.evidence) for f in r["findings"])


def test_audit_vu_numbers_ghost_and_missing(tmp_path):
    """ⓒ 유령 V-U(문서에만)·누락 V-U(테스트에만) 각각 오류. 정본은 테스트 코드다."""
    root = _audit_fixture(tmp_path)
    d = root / "DESIGN.md"
    d.write_text(d.read_text(encoding="utf-8").replace(
        "| V-U2 | 나 | FR1.2 | `mock_scan_test.py` ① (pytest 아님) |",
        "| V-U2 | 나 | FR1.2 | `mock_scan_test.py` ① (pytest 아님) |\n"
        "| V-U3 | 유령 | FR2.1 | `tests/test_unit.py` §V-U3 |"), encoding="utf-8")
    t = root / "tests/test_unit.py"
    t.write_text(t.read_text(encoding="utf-8") + "# ─── V-U9: 코드에만 ───\n",
                 encoding="utf-8")
    r = _audit_run(root, only=["audit.vu-numbers"])
    assert _codes(r) == [("audit.vu-numbers", "V-U3", "error"),
                         ("audit.vu-numbers", "V-U9", "error")]


def test_audit_vu_numbers_exemptions(tmp_path):
    """ⓒ `**테스트 미구현**`(V-U3 = 정상 상태)와 **mock 위치 항목**(V-U2)은 면제된다."""
    root = _audit_fixture(tmp_path)
    d = root / "DESIGN.md"
    d.write_text(d.read_text(encoding="utf-8").replace(
        "#### 9.1b",
        "| V-U3 | 미구현 | FR2.1 | **테스트 미구현** (검증 의도만 보존) |\n\n#### 9.1b"),
        encoding="utf-8")
    sync = root / ".claude/skills/spec-sync/SKILL.md"
    sync.write_text(sync.read_text(encoding="utf-8").replace("V-U3", "V-U4"),
                    encoding="utf-8")
    d.write_text(d.read_text(encoding="utf-8").replace(
        "다음 신규 번호는 **V-U3**", "다음 신규 번호는 **V-U4**"), encoding="utf-8")
    r = _audit_run(root, only=["audit.vu-numbers", "audit.next-pointers"])
    assert r["findings"] == [], f"정상 상태를 오탐했다: {_codes(r)}"
    # 위치 열의 파일이 실제로 없으면 그때는 오류다
    (root / ".claude/skills/pipeline-verify/scripts/mock_scan_test.py").unlink()
    r = _audit_run(root, only=["audit.vu-numbers"])
    assert _codes(r) == [("audit.vu-numbers", "V-U2", "error")]


def test_audit_next_pointers_four_families(tmp_path):
    """ⓓ V-U·V-I·V-D·DQ 포인터가 정본 최대값+1과 다르면 오류(손으로 든 값은 어긋난다)."""
    root = _audit_fixture(tmp_path)
    sync = root / ".claude/skills/spec-sync/SKILL.md"
    sync.write_text("- 다음 번호: **V-U9** · V-I9 · **V-D9**. "
                    "DQ 다음 번호는 **DQ-9**이다\n", encoding="utf-8")
    r = _audit_run(root, only=["audit.next-pointers"])
    got = {f.target.split()[-1] for f in r["findings"]}
    assert got == {"V-U", "V-I", "V-D", "DQ"}
    assert all(f.severity == "error" for f in r["findings"])
    # 선점(문서 선행)은 정상 — 문서에만 있는 V-U 번호도 최대값에 포함된다
    assert _audit_run(root, only=["audit.next-pointers"])["exit_code"] == 2


def test_audit_fr_numbers_scope_and_duplicates(tmp_path):
    """ⓔ 중복 = 오류 · 결번 = 경고. **§6 행이 §3 정의로 세어지지 않는다**(허위 15건 회귀)."""
    root = _audit_fixture(tmp_path)
    assert _audit_run(root, only=["audit.fr-numbers"])["findings"] == []
    req = root / "REQUIREMENTS.md"
    req.write_text(req.read_text(encoding="utf-8").replace(
        "| FR2.1 | 다 | 필수 |", "| FR2.1 | 다 | 필수 |\n| FR2.1 | 또 다 | 필수 |\n"
                                 "| FR2.4 | 결번 뒤 | 필수 |"), encoding="utf-8")
    r = _audit_run(root, only=["audit.fr-numbers"])
    assert ("audit.fr-numbers", "FR2.1", "error") in _codes(r)
    assert ("audit.fr-numbers", "FR2.2", "warn") in _codes(r)
    assert ("audit.fr-numbers", "FR2.3", "warn") in _codes(r)


def test_audit_dq_numbers_excludes_requirements_history(tmp_path):
    """ⓕ 중복 판정에서 **REQUIREMENTS §8 역사 표 제외**(허위 6건 회귀) · 미존재 참조는 오류."""
    root = _audit_fixture(tmp_path)
    assert _audit_run(root, only=["audit.dq-numbers"])["findings"] == []
    req = root / "REQUIREMENTS.md"
    req.write_text(req.read_text(encoding="utf-8").replace(
        "| DQ-1 | 가 |", "| DQ-1 | 가 |\n| DQ-7 | §10에 없는 결정 |"), encoding="utf-8")
    r = _audit_run(root, only=["audit.dq-numbers"])
    assert _codes(r) == [("audit.dq-numbers", "DQ-7", "error")]


def test_audit_traceability_token_classification(tmp_path):
    """ⓖ 없는 파일·식별자·라우트는 오류 · **CSS 선택자·`""`·런타임 경로는 침묵**(잡음 140건 회귀)."""
    root = _audit_fixture(tmp_path)
    assert [f for f in _audit_run(root, only=["audit.traceability"])["findings"]
            if f.severity == "error"] == []
    req = root / "REQUIREMENTS.md"
    req.write_text(req.read_text(encoding="utf-8").replace(
        "| FR2.1 | `helper_fn` · `GET /ping` | (API) |",
        "| FR2.1 | `helper_fn` · `GET /ping` · `ghost.py` · `noSuchFn` · `GET /nope` | (API) |"),
        encoding="utf-8")
    r = _audit_run(root, only=["audit.traceability"])
    errs = sorted(f.target for f in r["findings"] if f.severity == "error")
    assert errs == ["GET /nope", "ghost.py", "noSuchFn"], f"분류 실패: {_codes(r)}"


def test_audit_traceability_fr_coverage_warns(tmp_path):
    """§3에 있으나 §6에 없는 FR = **경고**(조치 방향은 사람이 정한다)."""
    root = _audit_fixture(tmp_path)
    req = root / "REQUIREMENTS.md"
    req.write_text(req.read_text(encoding="utf-8").replace(
        "| FR2.1 | 다 | 필수 |", "| FR2.1 | 다 | 필수 |\n| FR2.2 | §6에 없다 | 필수 |"),
        encoding="utf-8")
    r = _audit_run(root, only=["audit.traceability"])
    assert ("audit.traceability", "FR2.2", "warn") in _codes(r)


def test_audit_planned_marker_exempts_absence(tmp_path):
    """ⓗ `(구현 예정)` 표기 행은 CLI·트레이서빌리티 부재를 **정보**로 낮춘다(문서 선행 = 정상)."""
    root = _audit_fixture(tmp_path)
    req = root / "REQUIREMENTS.md"
    req.write_text(req.read_text(encoding="utf-8")
                   .replace("| `./yt.sh audit` | 감사 | FR2.1 |",
                            "| `./yt.sh audit` | 감사 | FR2.1 |\n"
                            "| `./yt.sh doctor` | 점검 | FR2.1 **(구현 예정)** |")
                   .replace("| FR2.1 | `helper_fn` · `GET /ping` | (API) |",
                            "| FR2.1 | `helper_fn` · `GET /ping` · `future.py` | "
                            "(API) **(구현 예정)** |"), encoding="utf-8")
    r = _audit_run(root, only=["audit.cli-commands", "audit.traceability"])
    assert r["exit_code"] == 0
    assert ("audit.cli-commands", "doctor", "info") in _codes(r)
    assert ("audit.traceability", "future.py", "info") in _codes(r)


def test_audit_cli_commands_both_directions(tmp_path):
    """문서 정본은 **§5 ∪ DESIGN §8**이다 — 한쪽만 보면 오탐이 난다. 양방향 오류."""
    root = _audit_fixture(tmp_path)
    # DESIGN §8에만 있는 명령은 오탐이 아니다(합집합)
    d = root / "DESIGN.md"
    d.write_text(d.read_text(encoding="utf-8").replace("./yt.sh audit",
                                                       "./yt.sh audit\n./yt.sh serve"),
                 encoding="utf-8")
    m = root / "main.py"
    m.write_text(m.read_text(encoding="utf-8") + 'sub.add_parser("serve")\n',
                 encoding="utf-8")
    assert _audit_run(root, only=["audit.cli-commands"])["findings"] == []
    # 코드에만 있는 명령 · 문서에만 있는 명령 양쪽
    m.write_text(m.read_text(encoding="utf-8") + 'sub.add_parser("secret")\n',
                 encoding="utf-8")
    d.write_text(d.read_text(encoding="utf-8").replace("./yt.sh serve",
                                                       "./yt.sh serve\n./yt.sh ghostcmd"),
                 encoding="utf-8")
    r = _audit_run(root, only=["audit.cli-commands"])
    assert _codes(r) == [("audit.cli-commands", "ghostcmd", "error"),
                         ("audit.cli-commands", "secret", "error")]


def test_audit_doc_version_header_sync(tmp_path):
    """버전 헤더 3곳 ↔ `(FR1~FRn)` ↔ 실제 최대 FR."""
    root = _audit_fixture(tmp_path)
    assert _audit_run(root, only=["audit.doc-version"])["findings"] == []
    d = root / "DESIGN.md"
    d.write_text(d.read_text(encoding="utf-8")
                 .replace("**버전:** v1.0", "**버전:** v1.1")
                 .replace("(FR1~FR2)", "(FR1~FR9)"), encoding="utf-8")
    r = _audit_run(root, only=["audit.doc-version"])
    assert any(f.target == "DESIGN.md (FR1~FRn)" for f in r["findings"])
    assert sum(1 for f in r["findings"] if "버전" in f.target) >= 2
    assert all(f.severity == "error" for f in r["findings"])


def test_audit_waivers_exact_match_and_wildcard(tmp_path):
    """ⓘ 정확 일치 면제 → 종료코드 0 + `waived` 집계 · **와일드카드는 무효**(면제되지 않는다)."""
    root = _audit_fixture(tmp_path)
    req = root / "REQUIREMENTS.md"
    req.write_text(req.read_text(encoding="utf-8").replace(
        "`helper_fn`", "`helper_fn` · `Reprocessor`"), encoding="utf-8")
    exact = [{"check": "audit.traceability", "target": "Reprocessor",
              "reason": "개념명", "added": "2026-09-26", "expires": None, "invalid": None}]
    r = _audit_run(root, only=["audit.traceability"], waivers=exact)
    assert r["exit_code"] == 0 and len(r["waived"]) == 1
    assert [f.target for f, _ in r["waived"]] == ["Reprocessor"]
    wild = [{"check": "audit.traceability", "target": "*", "reason": "은폐",
             "added": "2026-09-26", "expires": None,
             "invalid": "와일드카드·정규식을 쓸 수 없다(정확 일치만)"}]
    r = _audit_run(root, only=["audit.traceability"], waivers=wild)
    assert r["waived"] == [], "와일드카드로 면제되면 안 된다"
    assert ("audit.traceability", "Reprocessor", "error") in _codes(r)
    assert any(f.check == "waiver.invalid" for f in r["findings"])


def test_audit_waiver_stale_and_expired(tmp_path):
    """ⓙ 대응 발견 없는 waiver = `waiver.stale` 경고 · 만료된 waiver는 원래 심각도로 돌아온다."""
    root = _audit_fixture(tmp_path)
    stale = [{"check": "audit.traceability", "target": "없는대상", "reason": "옛 예외",
              "added": "2026-01-01", "expires": None, "invalid": None}]
    r = _audit_run(root, only=["audit.traceability"], waivers=stale)
    assert _codes(r) == [("waiver.stale", "audit.traceability/없는대상", "warn")]
    assert r["exit_code"] == 1
    # 만료 — `expires`는 선택 필드이며 지난 날짜면 면제하지 않는다
    req = root / "REQUIREMENTS.md"
    req.write_text(req.read_text(encoding="utf-8").replace(
        "`helper_fn`", "`helper_fn` · `Reprocessor`"), encoding="utf-8")
    expired = [{"check": "audit.traceability", "target": "Reprocessor", "reason": "개념명",
                "added": "2026-01-01", "expires": "2026-01-02", "invalid": None}]
    r = _audit_run(root, only=["audit.traceability"], waivers=expired)
    assert r["waived"] == []
    assert ("audit.traceability", "Reprocessor", "error") in _codes(r)


def test_audit_waiver_file_parses_without_pyyaml(tmp_path, monkeypatch):
    """실제 `audit_waivers.yaml`이 PyYAML **없이도** 읽힌다(audit은 의존성 없이 성립한다)."""
    real = selfcheck.load_waivers()
    assert {(w["check"], w["target"]) for w in real} >= {
        ("audit.traceability", "Reprocessor"),
        ("doctor.meta-fields", "tickers/all-empty")}
    assert all(not w.get("invalid") for w in real), "정본 waiver 파일이 규약 위반이면 안 된다"
    import builtins
    orig = builtins.__import__

    def no_yaml(name, *a, **kw):
        if name == "yaml":
            raise ImportError("no yaml")
        return orig(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_yaml)
    fallback = selfcheck.load_waivers()
    assert [(w["check"], w["target"]) for w in fallback] == \
           [(w["check"], w["target"]) for w in real]


def test_audit_missing_document_is_exit_3(tmp_path):
    """ⓚ 문서 부재·파싱 불가는 **3**이다 — "이상 없음"(0)이라고 말하지 않는다."""
    root = _audit_fixture(tmp_path)
    (root / "DESIGN.md").unlink()
    with pytest.raises(selfcheck.CheckFailure):
        _audit_run(root)
    # 알 수 없는 검사 ID도 점검 실패다(조용히 건너뛰면 "이상 없음"으로 읽힌다)
    root2 = _audit_fixture(tmp_path / "b")
    with pytest.raises(selfcheck.CheckFailure):
        _audit_run(root2, only=["audit.no-such-check"])


def test_audit_json_schema_and_strict(tmp_path):
    """ⓛ `--json` 계약 3필드 + `summary.exit_code` · ⓖ `--strict`가 경고를 실패로 승격."""
    root = _audit_fixture(tmp_path)
    req = root / "REQUIREMENTS.md"
    req.write_text(req.read_text(encoding="utf-8").replace(
        "| FR2.1 | 다 | 필수 |", "| FR2.1 | 다 | 필수 |\n| FR2.2 | §6에 없다 | 필수 |"),
        encoding="utf-8")
    r = _audit_run(root, only=["audit.traceability"])
    assert r["exit_code"] == 1
    payload = json.loads(selfcheck.render_json(
        "audit", r["findings"], r["waived"], r["checks_run"], r["skipped"],
        r["elapsed"], r["exit_code"], stale=r["stale"]))
    assert payload["command"] == "audit"
    assert payload["summary"]["exit_code"] == 1
    assert payload["checks_run"] == ["audit.traceability"]
    for item in payload["findings"]:
        assert {"check", "target", "severity"} <= set(item)
    # 사람용 출력과 **같은 발견 집합**이어야 한다(형식만 다르다)
    assert len(payload["findings"]) == len(r["findings"])
    rs = _audit_run(root, only=["audit.traceability"], strict=True)
    assert rs["exit_code"] == 2 and len(rs["findings"]) == len(r["findings"])


# ════════════════════════════════════════════════════════════════════════════
# V-U36 — `doctor` 검사 계약 (FR38.13~38.15, DQ-55~56)
#
# 합성 `output/` 픽스처(채널 2개·그룹 1개·state·txt·meta·extract_log·가짜 chroma.sqlite3).
# **실데이터는 절대 건드리지 않는다** — `_isolate`로 config 경로를 tmp에 묶고,
# 실행 전후 픽스처 바이트·mtime 불변을 함께 고정한다(FR38.3 · DQ-55의 `mkdir` 부작용 금지).
# ════════════════════════════════════════════════════════════════════════════
def _fake_chroma(chroma_dir: Path, video_ids, *, broken=False):
    """`chroma.sqlite3` 축소판. chromadb를 쓰지 않고 우리가 읽는 스키마만 만든다."""
    import sqlite3 as _sq
    chroma_dir.mkdir(parents=True, exist_ok=True)
    con = _sq.connect(chroma_dir / "chroma.sqlite3")
    if broken:                      # 테이블 이름이 다르면 "건너뜀(정보)"이어야 한다
        con.execute("CREATE TABLE other_table (a TEXT)")
    else:
        con.execute("CREATE TABLE IF NOT EXISTS embedding_metadata "
                    "(id INTEGER, key TEXT, string_value TEXT)")
        for i, vid in enumerate(video_ids):
            con.execute("INSERT INTO embedding_metadata VALUES (?,?,?)", (i, "video_id", vid))
    con.commit()
    con.close()


def _mkvideo(cd: Path, vid, base, *, upload="20260101", duration=100, sub_type="auto",
             extra=None):
    for sub in ("txt", "meta", "srt", "desc"):
        (cd / sub).mkdir(parents=True, exist_ok=True)
    (cd / "txt" / f"{base}.txt").write_text("본문", encoding="utf-8")
    # `tickers: []`·`modified_date: None`은 실데이터의 모양이다(전 코퍼스가 빈 값) —
    # `meta-fields` ⓐ가 그것을 잡고 waiver가 침묵시키는 경로를 함께 고정한다
    meta = {"id": vid, "title": base, "upload_date": upload, "duration": duration,
            "sub_type": sub_type, "content_type": "video", "tickers": [],
            "modified_date": None}
    meta.update(extra or {})
    (cd / "meta" / f"{base}.json").write_text(json.dumps(meta, ensure_ascii=False),
                                              encoding="utf-8")
    return {"upload_date": upload, "modified_date": None, "sub_type": sub_type,
            "extracted_at": "2026-09-01T00:00:00", "basename": base}


def _write_log(cd: Path, rows, *, header=None, bom=True, mid_bom=False):
    cols = header or ["video_id", "upload_date", "title", "action", "sub_type",
                      "status", "basename"]
    body = ",".join(cols) + "\n" + "".join(",".join(r) + "\n" for r in rows)
    data = ("﻿" if bom else "") + body
    raw = data.encode("utf-8")
    if mid_bom:
        raw = raw + "﻿".encode("utf-8") + b"x,y,z,w,v,u,t\n"
    (cd / "extract_log.csv").write_bytes(raw)


def _doctor_fixture(tmp_path, monkeypatch):
    """발견 **0건**인 정상 `output/`. 모든 음성 대조군의 기준선이다."""
    out = _isolate(tmp_path, monkeypatch)
    import cookie_health
    monkeypatch.setattr(config, "COOKIE_FILE", tmp_path / "cookies.txt")
    monkeypatch.setattr(config, "FIREFOX_PROFILE", tmp_path / "ff")
    monkeypatch.setattr(cookie_health, "STATUS_FILE", out / ".cookie_status.json")

    reg = ChannelRegistry()
    reg.add("https://youtube.com/@ch1")
    reg.add("https://youtube.com/@ch2")
    reg.set_group("ch2", "G1")

    ch1 = out / "ch1"
    st1 = {"v1": _mkvideo(ch1, "v1", "20260101_가"),
           "v2": _mkvideo(ch1, "v2", "20260102_나", upload="20260102", duration=200)}
    (ch1 / "state.json").write_text(json.dumps(st1, ensure_ascii=False), encoding="utf-8")
    _write_log(ch1, [["v1", "20260101", "가", "new", "auto", "ok", "20260101_가"],
                     ["v2", "20260102", "나", "new", "auto", "ok", "20260102_나"]])
    _fake_chroma(ch1 / "chroma", ["v1", "v2"])

    ch2 = out / "G1" / "ch2"
    st2 = {"v3": _mkvideo(ch2, "v3", "20260103_다", upload="20260103", duration=300),
           "v4": _mkvideo(ch2, "v4", "20260104_라", upload="20260104", duration=400,
                          sub_type="manual")}
    (ch2 / "state.json").write_text(json.dumps(st2, ensure_ascii=False), encoding="utf-8")
    _write_log(ch2, [["v3", "20260103", "다", "new", "auto", "ok", "20260103_다"]])
    _fake_chroma(ch2 / "chroma", ["v3", "v4"])
    return out


_TICKER_WAIVER = [{"check": "doctor.meta-fields", "target": "tickers/all-empty",
                   "reason": "DQ-43", "added": "2026-09-26", "expires": None,
                   "invalid": None},
                  {"check": "doctor.meta-fields", "target": "modified_date/all-empty",
                   "reason": "FR2.6", "added": "2026-09-26", "expires": None,
                   "invalid": None}]


def _doctor_run(only=None, channel=None, strict=False, now=None, waivers=None,
                grace=7):
    ctx = selfcheck.DoctorContext(channel=channel, now=now, cookie_grace_days=grace)
    return selfcheck.run("doctor", ctx, only=only, strict=strict,
                         waivers=_TICKER_WAIVER if waivers is None else waivers)


def test_doctor_clean_fixture_is_silent(tmp_path, monkeypatch):
    """음성 대조군 — 정상 `output/`에서는 0건·종료코드 0(waiver 2건은 세어서 노출)."""
    _doctor_fixture(tmp_path, monkeypatch)
    r = _doctor_run()
    assert r["findings"] == [], f"오탐: {_codes(r)}"
    assert r["exit_code"] == 0 and len(r["waived"]) == 2


def test_doctor_is_read_only(tmp_path, monkeypatch):
    """ⓝ 실행 전후 픽스처 전체 바이트·mtime 불변 · **디렉터리도 만들지 않는다**.

    `chroma/`를 `chromadb.PersistentClient`나 `KLIndexer`로 열면 이 시험이 깨진다
    (`_get_client()`가 `mkdir(parents=True, exist_ok=True)`를 한다 — DQ-55).
    """
    out = _doctor_fixture(tmp_path, monkeypatch)
    ch3 = out / "G1" / "ch3-no-chroma"        # chroma/가 없는 채널 (실측 6채널의 모양)
    (ch3 / "txt").mkdir(parents=True)
    (ch3 / "state.json").write_text("{}", encoding="utf-8")
    before = _snapshot(out)
    _doctor_run()
    after = _snapshot(out)
    assert after == before, "읽기 전용 위반"
    assert not (ch3 / "chroma").exists(), "chroma/ 디렉터리를 만들면 안 된다"


def test_doctor_state_files_both_directions(tmp_path, monkeypatch):
    """ⓐ 레코드 있고 txt 없음 / txt 있고 레코드 없음 — **양방향 오류**."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    (out / "ch1" / "txt" / "20260101_가.txt").unlink()
    (out / "ch1" / "txt" / "떠돌이.txt").write_text("x", encoding="utf-8")
    r = _doctor_run(only=["doctor.state-files"])
    assert _codes(r) == [("doctor.state-files", "ch1/txt/떠돌이", "error"),
                         ("doctor.state-files", "ch1/v1", "error")]
    assert r["exit_code"] == 2


def test_doctor_basename_collision(tmp_path, monkeypatch):
    """ⓑ 같은 basename을 두 video_id가 쓰면 srt·txt·meta가 조용히 덮어써진다 → 오류."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    st = json.loads((out / "ch1" / "state.json").read_text(encoding="utf-8"))
    st["v2"]["basename"] = st["v1"]["basename"]
    (out / "ch1" / "state.json").write_text(json.dumps(st, ensure_ascii=False),
                                            encoding="utf-8")
    r = _doctor_run(only=["doctor.basename-collision"])
    assert _codes(r) == [("doctor.basename-collision", "ch1/20260101_가", "error")]


def test_doctor_orphan_dirs_and_unextracted(tmp_path, monkeypatch):
    """ⓒ 미등록 채널형 폴더 = 경고(지울지 등록할지는 사람) · 등록됐지만 미추출 = 정보."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    (out / "G1" / "잔존채널" / "srt").mkdir(parents=True)
    ChannelRegistry().add("https://youtube.com/@ch9")
    r = _doctor_run(only=["doctor.orphan-dirs", "doctor.registry-paths"])
    assert ("doctor.orphan-dirs", "output/G1/잔존채널", "warn") in _codes(r)
    assert ("doctor.registry-paths", "ch9", "info") in _codes(r)
    assert r["exit_code"] == 1, "미등록 폴더는 경고 상한이다"


def test_doctor_registry_paths_flat_leftover_is_error(tmp_path, monkeypatch):
    """ⓓ 그룹 지정 채널이 평면 위치에 남아 있으면 **오류** — 대시보드에 빈 채널로 보이고
    전량 재추출로 이어진 FR35 런북의 사고다."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    shutil.move(str(out / "G1" / "ch2"), str(out / "ch2"))
    r = _doctor_run(only=["doctor.registry-paths"])
    assert _codes(r) == [("doctor.registry-paths", "ch2", "error")]
    assert r["findings"][0].evidence["기대"] == "G1/ch2"


def test_doctor_index_coverage_missing_and_orphan(tmp_path, monkeypatch):
    """ⓔ 자막이 chroma에 없으면 경고(자막은 있으니 **검색에서만 조용히 빠진다**) ·
    인덱스에만 있어도 경고."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    shutil.rmtree(out / "ch1" / "chroma")                    # chroma/ 자체가 없는 채널
    _fake_chroma(out / "G1" / "ch2" / "chroma", ["v3", "v4", "유령"])
    r = _doctor_run(only=["doctor.index-coverage"])
    codes = _codes(r)
    assert ("doctor.index-coverage", "ch1", "warn") in codes
    assert ("doctor.index-coverage", "ch2/index-orphan", "warn") in codes
    ev = [f.evidence for f in r["findings"] if f.target == "ch1"][0]
    assert ev == {"subtitled": 2, "indexed": 0, "missing": 2, "ids": "v1,v2"}
    assert "chroma/ 미생성" in [f.message for f in r["findings"] if f.target == "ch1"][0]


def test_doctor_index_coverage_schema_mismatch_is_skip(tmp_path, monkeypatch):
    """ⓕ `embedding_metadata`가 없으면 **오류가 아니라 건너뜀(정보)** 이고 파일을 만들지 않는다
    — 라이브러리 업그레이드가 감사 실패로 나타나면 도구가 신뢰를 잃는다(DQ-55)."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    shutil.rmtree(out / "ch1" / "chroma")
    _fake_chroma(out / "ch1" / "chroma", [], broken=True)
    before = _snapshot(out)
    r = _doctor_run(only=["doctor.index-coverage"])
    assert _codes(r) == [("doctor.index-coverage", "ch1", "info")]
    assert r["exit_code"] == 0
    assert r["skipped"] and r["skipped"][0]["check"] == "doctor.index-coverage"
    assert _snapshot(out) == before


def test_doctor_extract_log_hygiene(tmp_path, monkeypatch):
    """ⓖ 완전 동일 행 = **정보**(append-only 정상) · **선두 BOM은 정상 파싱하고 침묵** · 열 수 불일치 = 오류."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    row = ["v1", "20260101", "가", "new", "auto", "ok", "20260101_가"]
    _write_log(out / "ch1", [row, row, row], bom=True)       # BOM + 중복 2건
    r = _doctor_run(only=["doctor.extract-log"])
    assert _codes(r) == [("doctor.extract-log", "ch1/duplicate-rows", "info")], \
        "선두 BOM(utf-8-sig)은 extractor가 의도적으로 쓴다 — 경고로 올리면 98/98 파일이 시끄럽다"
    assert r["exit_code"] == 0, "설계상 정상인 중복이 종료코드를 올리면 상시 빨간 게이트가 된다"
    assert r["findings"][0].evidence["duplicate_rows"] == 2
    # 열 수 불일치·헤더 손상은 오류
    _write_log(out / "ch1", [row[:3]], header=["a", "b", "c", "d", "e", "f", "g"])
    r = _doctor_run(only=["doctor.extract-log"])
    sev = {f.target: f.severity for f in r["findings"]}
    assert sev["ch1/header"] == "error" and sev["ch1/columns"] == "error"


def test_doctor_extract_log_mid_file_bom_is_warn(tmp_path, monkeypatch):
    """중간 BOM(append 경로 손상)만 경고다 — 정상과 이상을 구분한다."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    _write_log(out / "ch1", [["v1", "20260101", "가", "new", "auto", "ok", "20260101_가"]],
               bom=True, mid_bom=True)
    r = _doctor_run(only=["doctor.extract-log"])
    assert ("doctor.extract-log", "ch1/bom", "warn") in _codes(r)


def test_doctor_detector_fossils_reappraises_reasons(tmp_path, monkeypatch):
    """ⓗ 한국어·영어 멤버십 문구 양쪽이 오류 · `429`는 정보 · **무관한 오류 사유는 침묵**.

    시계열이 아니라 **같은 데이터 안의 모순**을 본다(로그에 timestamp 열이 없고
    `members_only` 레코드의 `extracted_at`이 비어 있다 — DQ-56).
    """
    out = _doctor_fixture(tmp_path, monkeypatch)
    ko = "ERROR: [youtube] aetOCkgzurM: 이 동영상은 변곡점주식VIP 회원 등급 이상의 채널 회"
    en = "ERROR: [youtube] xx: Join this channel to get access to members-only content"
    _write_log(out / "ch1", [
        ["aetOCkgzurM", "0", "화석ko", "new", "none", "error:" + ko, ""],
        ["xx", "0", "화석en", "new", "none", "error:" + en, ""],
        ["yy", "0", "차단", "new", "none", "error:HTTP Error 429: Too Many Requests", ""],
        ["zz", "0", "무관", "new", "none", "error:ERROR: unable to download webpage", ""],
    ])
    r = _doctor_run(only=["doctor.detector-fossils"])
    codes = _codes(r)
    assert ("doctor.detector-fossils", "ch1/aetOCkgzurM", "error") in codes
    assert ("doctor.detector-fossils", "ch1/xx", "error") in codes
    assert ("doctor.detector-fossils", "error:429", "info") in codes
    assert not any(t == "ch1/zz" for _, t, _ in codes), "멤버십과 무관한 사유는 침묵해야 한다"
    assert [f.evidence["rows"] for f in r["findings"] if f.target == "error:429"] == [1]


def test_doctor_meta_fields_generalized_signals(tmp_path, monkeypatch):
    """ⓘ "값이 있는데 distinct 1"·전량 빈 값 = 경고 · 열거형 면제 · `tickers`는 waiver로 침묵."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    # 전 코퍼스가 같은 값 = 기록 경로 고장·상수 오염 신호 (필드 이름을 하드코딩하지 않는다)
    for ch, names in ((out / "ch1", ["20260101_가", "20260102_나"]),
                      (out / "G1" / "ch2", ["20260103_다", "20260104_라"])):
        for n in names:
            p = ch / "meta" / f"{n}.json"
            d = json.loads(p.read_text(encoding="utf-8"))
            d["uploader"] = "같은값"
            p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    r = _doctor_run(only=["doctor.meta-fields"])
    assert ("doctor.meta-fields", "uploader/single-value", "warn") in _codes(r)
    # `sub_type`은 열거형이라 distinct 1이 정상 → 면제되어야 한다
    assert not any("sub_type" in t for _, t, _ in _codes(r))
    # `tickers` 전량 빈 값은 waiver로 침묵하고 **세어서** 노출된다
    assert ("doctor.meta-fields", "tickers/all-empty") in \
           {(f.check, f.target) for f, _ in r["waived"]}


def test_doctor_meta_fields_format_contract(tmp_path, monkeypatch):
    """ⓘ `upload_date == "00000000"`은 정보(FR2.6) · 다른 비8자리·음수 duration은 오류."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    p = out / "ch1" / "meta" / "20260101_가.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d["upload_date"] = "00000000"
    p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    p2 = out / "ch1" / "meta" / "20260102_나.json"
    d2 = json.loads(p2.read_text(encoding="utf-8"))
    d2["upload_date"] = "2026-01-02"
    d2["duration"] = -5
    d2["chapters"] = [{"start": 0, "title": "가"}, {"start": 10}]
    p2.write_text(json.dumps(d2, ensure_ascii=False), encoding="utf-8")
    r = _doctor_run(only=["doctor.meta-fields"])
    sev = {}
    for f in r["findings"]:
        sev.setdefault(f.target, []).append(f.severity)
    assert sev["upload_date/00000000"] == ["info"]
    assert sev["ch1/20260102_나"].count("error") == 3


def test_doctor_scheduler_states(tmp_path, monkeypatch):
    """ⓙ 적체·백오프 = 경고 · 열거 밖 = 오류 · **기본 상태(`enabled:false`)에서는 0건**.

    열거 위반은 `load_state()`의 `_sanitize`가 조용히 교정하므로 **원본 파일**과
    대조해야만 보인다 — 교정된 값만 보면 영원히 잡히지 않는다.
    """
    out = _doctor_fixture(tmp_path, monkeypatch)
    assert _doctor_run(only=["doctor.scheduler"])["findings"] == []
    path = out / ".scheduler.json"
    now = __import__("datetime").datetime(2026, 9, 26, 12, 0, 0)
    path.write_text(json.dumps({"enabled": True, "interval_days": 5,
                                "max_videos_per_cycle": 9999,
                                "last_run_at": "2026-08-01T00:00:00",
                                "skip_cycles": 2, "paused_reason": "cookie"}),
                    encoding="utf-8")
    r = _doctor_run(only=["doctor.scheduler"], now=now)
    got = {f.target: f.severity for f in r["findings"]}
    assert got == {"interval_days": "error", "max_videos_per_cycle": "error",
                   "paused_reason": "warn", "skip_cycles": "warn",
                   "last_run_at": "warn"}
    # 껐으면 적체·백오프는 정상 상태다(상시 빨간 게이트는 꺼진 게이트다)
    path.write_text(json.dumps({"enabled": False, "interval_days": 3,
                                "last_run_at": "2026-01-01T00:00:00",
                                "skip_cycles": 3}), encoding="utf-8")
    assert _doctor_run(only=["doctor.scheduler"], now=now)["findings"] == []


def test_doctor_cookie_status_uses_get_status(tmp_path, monkeypatch):
    """ⓚ N일 방치 경고(가짜 시계) · **쿠키 갱신으로 자동 해제된 경고는 오탐이 되지 않는다**.

    상태 파일의 `invalid: true`를 직접 읽으면 이미 해소된 경고를 "48일 방치"로 보고한다
    — 실측으로 확인된 오탐이며 `cookie_health.get_status()`(FR19.3) 경유가 유일한 정답이다.
    """
    out = _doctor_fixture(tmp_path, monkeypatch)
    import cookie_health
    now = __import__("datetime").datetime(2026, 9, 26, 12, 0, 0)
    ck = tmp_path / "cookies.txt"
    ck.write_text("# cookies", encoding="utf-8")
    os.utime(ck, (1754600000, 1754600000))          # 2026-08-08 이전
    (out / ".cookie_status.json").write_text(json.dumps(
        {"invalid": True, "message": "no longer valid",
         "detected_at": "2026-08-08T08:11:05"}), encoding="utf-8")
    r = _doctor_run(only=["doctor.cookie-status"], now=now)
    assert _codes(r) == [("doctor.cookie-status", "cookie", "warn")]
    assert r["findings"][0].evidence["days"] == 49
    # 유예 기간 안이면 침묵
    assert _doctor_run(only=["doctor.cookie-status"], now=now, grace=90)["findings"] == []
    # 쿠키를 경고 이후에 갱신 → get_status()가 자동 해제 → **0건**
    os.utime(ck, None)
    assert _doctor_run(only=["doctor.cookie-status"], now=now)["findings"] == []


def test_doctor_channel_scope_and_missing_output(tmp_path, monkeypatch):
    """ⓜ 채널 인자로 범위 한정 · ⓛ `output/` 부재·미등록 채널은 **종료코드 3**."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    shutil.rmtree(out / "ch1" / "chroma")
    assert [f.target for f in _doctor_run(only=["doctor.index-coverage"])["findings"]] == ["ch1"]
    r = _doctor_run(only=["doctor.index-coverage"], channel="ch2")
    assert r["findings"] == [], "다른 채널의 이상은 범위 밖이다"
    with pytest.raises(selfcheck.CheckFailure):
        _doctor_run(channel="없는채널")
    shutil.rmtree(out)
    with pytest.raises(selfcheck.CheckFailure):
        _doctor_run()


def test_doctor_registry_and_state_parse_failure_is_exit_3(tmp_path, monkeypatch):
    """손상된 `state.json`은 **확인 못 함(3)** 이다 — 0건("이상 없음")으로 넘기지 않는다."""
    out = _doctor_fixture(tmp_path, monkeypatch)
    (out / "ch1" / "state.json").write_text("{깨진 JSON", encoding="utf-8")
    with pytest.raises(selfcheck.CheckFailure):
        _doctor_run()


def test_doctor_channel_scope_skips_corpus_signal(tmp_path, monkeypatch):
    """채널 1개 범위에서는 `meta-fields` **코퍼스 신호를 건너뛴다**(채널 안의 균일함은 정상).

    실측 회귀: `./yt.sh doctor 호두감자`가 `categories/single-value`·`tags/all-empty`를
    오탐 2건으로 냈다 — 한 채널의 58편이 같은 카테고리인 것은 정상이다.
    건너뛴 검사의 waiver는 **stale로 올리지 않는다**(돌지 않은 검사로 예외를 썩었다고 하면 그것도 오탐).
    """
    out = _doctor_fixture(tmp_path, monkeypatch)
    for ch, names in ((out / "ch1", ["20260101_가", "20260102_나"]),
                      (out / "G1" / "ch2", ["20260103_다", "20260104_라"])):
        for base in names:
            p = ch / "meta" / f"{base}.json"
            d = json.loads(p.read_text(encoding="utf-8"))
            d["categories"] = ["주식"]                  # 채널 안에서 균일 = 정상
            p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    full = _doctor_run(only=["doctor.meta-fields"])
    assert any(f.target == "categories/single-value" for f in full["findings"]), \
        "채널을 가로지르면 신호가 살아 있어야 한다"
    one = _doctor_run(only=["doctor.meta-fields"], channel="ch1")
    assert [f.target for f in one["findings"]] == [selfcheck.WHOLE_CHECK]
    assert one["findings"][0].severity == "info" and one["exit_code"] == 0
    assert one["skipped"] and one["skipped"][0]["target"] == selfcheck.WHOLE_CHECK
    assert not any(f.check == "waiver.stale" for f in one["findings"])


# ── doctor 기준선 0 유지 장치 (FR38.7 심각도 정정 · FR38.10 waiver) ──────────
# 상시 오류·경고가 깔린 점검은 **꺼진 점검과 같다**(DQ-53 — `audit`에서 방금 없앤 그 문제).
# 그래서 두 가지만 조정했다: ⓐ **설계상 정상**인 것(append-only 중복 행)은 정보로 내리고
# ⓑ **해소된 과거 사건**(2026-09-24 FR13.7·DQ-38 이전의 멤버십 감지 화석)은 심각도를 그대로
# 두고 `audit_waivers.yaml`에 **그 1건만** 등재한다.
# 아래 4개는 그 조정이 **진짜 신호를 묻지 않는지**를 고정한다 — 특히 ⓑ에서 새 화석은
# 여전히 오류여야 한다(규칙이 또 뚫렸다는 신호이므로 그것이 이 검사의 존재 이유다).
_FOSSIL_KO = "ERROR: [youtube] aetOCkgzurM: 이 동영상은 변곡점주식VIP 회원 등급 이상의 채널 회"


def _fossil_row(vid, msg):
    return [vid, "0", "화석", "new", "none", "error:" + msg, ""]


def _fossil_waiver(target):
    return [{"check": "doctor.detector-fossils", "target": target,
             "reason": "2026-09-24 FR13.7·DQ-38 이전의 화석", "added": "2026-09-26",
             "expires": None, "invalid": None}]


def test_doctor_extract_log_duplicate_downgrade_keeps_real_anomalies(tmp_path, monkeypatch):
    """중복 행 **정보 강등이 다른 `extract-log` 이상을 묻지 않는다** — 양성·음성 쌍.

    중복은 append-only 시도 기록의 정상 귀결이라 고칠 수단이 없다(기록을 지우는 것 말고는).
    반면 열 수 불일치·헤더 계약 위반은 **파싱이 깨졌다**는 뜻이고, 중간 BOM은 append 경로
    손상이다 — 전부 사람의 조치가 가능하므로 오류·경고를 유지한다.
    """
    out = _doctor_fixture(tmp_path, monkeypatch)
    row = ["v1", "20260101", "가", "new", "auto", "ok", "20260101_가"]
    # 한 파일에 세 종류를 섞는다: 중복(정보) · 열 수 불일치(오류) · 중간 BOM(경고)
    _write_log(out / "ch1", [row, row, row[:4]], bom=True, mid_bom=True)
    r = _doctor_run(only=["doctor.extract-log"])
    sev = {t: s for _, t, s in _codes(r)}
    assert sev["ch1/duplicate-rows"] == "info", "설계상 정상인 것을 경고로 두면 영원히 사라지지 않는다"
    assert sev["ch1/columns"] == "error" and sev["ch1/bom"] == "warn", \
        "강등은 중복에만 적용된다 — 구조 손상까지 묻으면 검사 자체가 죽는다"
    assert r["exit_code"] == 2
    # 헤더 계약 위반도 그대로 오류
    _write_log(out / "ch1", [row], header=["a", "b", "c", "d", "e", "f", "g"])
    assert ("doctor.extract-log", "ch1/header", "error") in _codes(r := _doctor_run(
        only=["doctor.extract-log"]))
    assert r["exit_code"] == 2
    # 음성 대조군 — 중복만 있으면 종료코드 0 (기준선을 빨갛게 만들지 않는다)
    _write_log(out / "ch1", [row, row])
    clean = _doctor_run(only=["doctor.extract-log"])
    assert [s for _, _, s in _codes(clean)] == ["info"] and clean["exit_code"] == 0


def test_doctor_fossil_waiver_exempts_only_the_declared_row(tmp_path, monkeypatch):
    """**이번 작업의 핵심 회귀** — waiver는 등재된 1행만 면제하고 **새 화석은 오류다**.

    심각도를 내리지 않은 이유가 여기 있다: 새 화석이 생기면 그것은 감지 규칙이 또 뚫렸다는
    진짜 신호다(2026-09-09 사고의 재발). waiver는 `채널/video_id`까지 정확히 특정한다.
    """
    out = _doctor_fixture(tmp_path, monkeypatch)
    waiver = _fossil_waiver("ch1/aetOCkgzurM")
    # ⓐ 등재된 화석만 있으면 → 발견 0 · 예외적용 1 · 종료코드 0
    _write_log(out / "ch1", [_fossil_row("aetOCkgzurM", _FOSSIL_KO)])
    r = _doctor_run(only=["doctor.detector-fossils"], waivers=waiver)
    assert r["findings"] == [] and r["exit_code"] == 0
    assert [(f.check, f.target) for f, _ in r["waived"]] == \
           [("doctor.detector-fossils", "ch1/aetOCkgzurM")], "면제도 세어서 보여준다(FR38.10ⓑ)"
    # ⓑ 같은 채널의 **새 화석**은 여전히 오류 — 한 건도 통과하지 못한다
    new_ko = _FOSSIL_KO.replace("aetOCkgzurM", "NEWvid00000")
    en = "ERROR: [youtube] ENvid: Join this channel to get access to members-only content"
    _write_log(out / "ch1", [_fossil_row("aetOCkgzurM", _FOSSIL_KO),
                             _fossil_row("NEWvid00000", new_ko),
                             _fossil_row("ENvid", en)])
    r = _doctor_run(only=["doctor.detector-fossils"], waivers=waiver)
    assert _codes(r) == [("doctor.detector-fossils", "ch1/ENvid", "error"),
                         ("doctor.detector-fossils", "ch1/NEWvid00000", "error")]
    assert r["exit_code"] == 2 and len(r["waived"]) == 1
    # ⓒ **같은 video_id가 다른 채널**에 나타나도 면제되지 않는다(와일드카드가 아니다)
    _write_log(out / "G1" / "ch2", [_fossil_row("aetOCkgzurM", _FOSSIL_KO)])
    r = _doctor_run(only=["doctor.detector-fossils"], waivers=waiver)
    assert ("doctor.detector-fossils", "ch2/aetOCkgzurM", "error") in _codes(r)
    # ⓓ 검사 전체를 끄는 형태(와일드카드)는 **무효**로 보고되고 면제하지 않는다
    bad = [{"check": "doctor.detector-fossils", "target": "*", "reason": "x",
            "added": "2026-09-26", "expires": None,
            "invalid": "와일드카드·정규식을 쓸 수 없다(정확 일치만)"}]
    r = _doctor_run(only=["doctor.detector-fossils"], waivers=bad)
    codes = _codes(r)
    assert ("waiver.invalid", "doctor.detector-fossils/*", "error") in codes
    assert any(t == "ch1/aetOCkgzurM" for _, t, _ in codes), "무효 waiver는 아무것도 면제하지 않는다"


def test_real_waiver_file_pins_the_known_fossil_narrowly():
    """정본 `audit_waivers.yaml`의 화석 예외가 **넓어지지 않는지** 고정한다.

    waiver는 "귀찮은 것 치우는 수단"이 아니다 — 근거(FR13.7·DQ-38·해소 날짜)를 파일에
    남기는 것이 이 예외가 정당한 유일한 이유이고, 그 근거 문구도 함께 고정한다.
    """
    ws = selfcheck.load_waivers()
    foss = [w for w in ws if w["check"] == "doctor.detector-fossils"]
    assert len(foss) == 1, "화석 예외가 늘어나면 그것은 은폐의 시작이다 — 새 화석은 고쳐야 한다"
    w = foss[0]
    assert w["target"] == "변곡점주식/aetOCkgzurM", "target은 채널/영상까지 특정한다"
    assert "*" not in w["target"] and "?" not in w["target"] and "/" in w["target"]
    assert not w["invalid"] and w["added"]
    for token in ("FR13.7", "DQ-38", "2026-09-24", "append-only"):
        assert token in w["reason"], f"근거 {token}이 사라지면 다음 세션이 이유를 모른다"
    assert all(x["target"] != selfcheck.WHOLE_CHECK for x in ws), \
        "검사 전체를 끄는 예외는 정본에 두지 않는다"


def test_doctor_channel_scope_does_not_stale_other_channel_waiver(tmp_path, monkeypatch):
    """채널 한정 실행이 **다른 채널의 waiver를 stale로 오탐하지 않는다**(전수는 stale을 유지).

    `doctor <채널>`은 다른 채널의 발견을 보지 못한다 — 그 상태로 "대응 발견이 없다"고 하면
    전수 실행에서 0인 기준선이 채널 실행에서만 빨개진다(FR38.8).
    """
    out = _doctor_fixture(tmp_path, monkeypatch)
    waiver = _fossil_waiver("ch2/aetOCkgzurM")
    _write_log(out / "G1" / "ch2", [_fossil_row("aetOCkgzurM", _FOSSIL_KO)])
    full = _doctor_run(only=["doctor.detector-fossils"], waivers=waiver)
    assert full["findings"] == [] and len(full["waived"]) == 1 and full["exit_code"] == 0
    one = _doctor_run(only=["doctor.detector-fossils"], channel="ch1", waivers=waiver)
    assert not any(f.check == "waiver.stale" for f in one["findings"]), \
        "부분 범위는 예외의 수명을 판정할 근거가 없다"
    assert one["exit_code"] == 0
    # 양성 대조군 — 전수 실행에서 화석이 사라지면 stale 경고가 **올라온다**(예외의 자기 신고)
    _write_log(out / "G1" / "ch2", [["v3", "20260103", "다", "new", "auto", "ok", "20260103_다"]])
    gone = _doctor_run(only=["doctor.detector-fossils"], waivers=waiver)
    assert ("waiver.stale", "doctor.detector-fossils/ch2/aetOCkgzurM", "warn") in _codes(gone)


# ════════════════════════════════════════════════════════════════════════════
# V-U37 — `origin` 병합 규칙 (FR39.1~39.4, DQ-60)
#
# `_merge_origin`은 **순수 함수**이고, "추가할지 보존할지"를 정하는 유일한 지점이다.
# 핵심은 ⓒ다 — 검색으로 들어온 영상이 채널 run에 재취득될 때(FR2.2 수정 감지 ·
# FR19.1 멤버십 매 run 재시도) `channel` 원소가 덧붙으면 출처가 희석된다.
# ════════════════════════════════════════════════════════════════════════════
_ISO_SEC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")


def test_merge_origin_records_once_when_empty():
    """ⓐ 기존 없음(키 부재·`[]` 양쪽) + 서술자 → 원소 1개 · `at`은 ISO 초 (FR39.4ⓐ)."""
    import meta_collector as mc
    entry = {"kind": "search", "query": "역배열", "folder": "역배열1"}
    for prev in (None, []):                     # 키 부재 == 빈 리스트
        got = mc._merge_origin(prev, entry, at="2026-09-27T10:11:12")
        assert got == [{"kind": "search", "at": "2026-09-27T10:11:12",
                        "query": "역배열", "folder": "역배열1"}], got
    # `at`을 주지 않으면 저장 계층 시계로 채운다 — `extracted_at`과 **같은 형식**
    auto = mc._merge_origin([], {"kind": "video"})[0]
    assert _ISO_SEC_RE.match(auto["at"]), auto
    assert set(auto) == {"kind", "at"}, "부가 키 없는 kind는 kind·at만 남는다"


def test_merge_origin_keeps_existing_entry():
    """ⓑⓒ 원소가 있으면 **같은 kind든 다른 kind든** 그대로 — `at`도 불변 (DQ-60)."""
    import meta_collector as mc
    first = [{"kind": "search", "at": "2026-09-20T09:00:00", "query": "역배열"}]
    # ⓑ 같은 kind 재취득
    assert mc._merge_origin(first, {"kind": "search", "query": "역배열"},
                            at="2026-09-27T10:00:00") == first
    # ⓒ 다른 kind 재취득(채널 run·스케줄러) — 이 케이스가 규칙의 핵심이다
    for later in ({"kind": "channel", "via": "cli"},
                  {"kind": "channel", "via": "dashboard"},
                  {"kind": "scheduler"}, {"kind": "playlist",
                                          "playlist_title": "역배열 모음"}):
        got = mc._merge_origin(first, later, at="2026-09-27T10:00:00")
        assert got == first, f"{later} 재취득이 출처를 희석했다: {got}"
    # 음성 대조군 — 비어 있을 때는 **같은 입력이 기록된다**(규칙이 kind가 아니라
    # "기존이 비었는가"로 판정한다는 증거)
    assert mc._merge_origin([], {"kind": "scheduler"},
                            at="2026-09-27T10:00:00") == [
        {"kind": "scheduler", "at": "2026-09-27T10:00:00"}]


def test_merge_origin_none_descriptor_preserves_only():
    """ⓓ 서술자 None(재추출·백필 경로) → 보존만. 빈 값은 빈 값으로 남는다 (FR39.4ⓒ)."""
    import meta_collector as mc
    first = [{"kind": "playlist", "at": "2026-09-20T09:00:00",
              "playlist_title": "역배열 모음"}]
    assert mc._merge_origin(first, None) == first
    assert mc._merge_origin(first, {}) == first
    assert mc._merge_origin([], None) == []          # 없는 것을 만들지 않는다
    assert mc._merge_origin(None, None) == []


def test_merge_origin_rejects_unlisted_kind():
    """ⓔ 미열거 kind는 `ValueError` — 오타 라벨이 섞이면 필터가 침묵으로 틀린다."""
    import meta_collector as mc
    assert mc.ORIGIN_KINDS == ("channel", "playlist", "search", "video",
                               "scheduler", "transcribe")
    for bad in ({"kind": "Channel"}, {"kind": "검색"}, {"kind": "reextract"},
                {"kind": ""}, {"kind": None}, {"query": "kind 없음"}):
        with pytest.raises(ValueError):
            mc._merge_origin([], bad)
    # 양성 대조군 — 열거된 6종은 전부 통과한다
    for kind in mc.ORIGIN_KINDS:
        assert mc._merge_origin([], {"kind": kind})[0]["kind"] == kind


def test_merge_origin_drops_keys_outside_kind_enum():
    """ⓕ kind별 허용 부가 키만 저장 — 잡동사니는 코퍼스에 남지 않는다."""
    import meta_collector as mc
    got = mc._merge_origin([], {"kind": "search", "query": "역배열",
                                "playlist_title": "엉뚱", "via": "dashboard",
                                "scan_id": "abc", "at": "1999-01-01T00:00:00"},
                           at="2026-09-27T10:00:00")[0]
    assert got == {"kind": "search", "at": "2026-09-27T10:00:00", "query": "역배열"}, got
    # 빈 문자열·None 부가 키는 **키를 만들지 않는다**(P3 — "얻어지면 싣는다")
    pl = mc._merge_origin([], {"kind": "playlist", "playlist_title": "모음",
                               "playlist_id": ""}, at="2026-09-27T10:00:00")[0]
    assert "playlist_id" not in pl and pl["playlist_title"] == "모음"
    # 양성 대조군 — id가 있으면 싣는다
    pl2 = mc._merge_origin([], {"kind": "playlist", "playlist_title": "모음",
                                "playlist_id": "PLabc"})[0]
    assert pl2["playlist_id"] == "PLabc"


def test_merge_origin_cap_and_corrupt_values():
    """ⓖ 상한 10 ⓗ 손상 값(리스트 아님·dict 아닌 원소)에도 예외 없이 보수적 처리."""
    import meta_collector as mc
    assert mc.ORIGIN_MAX == 10
    many = [{"kind": "channel", "at": f"2026-09-{i + 1:02d}T00:00:00"} for i in range(14)]
    capped = mc._merge_origin(many, {"kind": "search", "query": "x"})
    assert len(capped) == 10 and capped == many[:10]
    for junk in ("문자열", 42, {"kind": "channel"}, True):
        assert mc._merge_origin(junk, None) == [], f"손상 값: {junk!r}"
        assert mc._merge_origin(junk, {"kind": "video"},
                                at="2026-09-27T10:00:00") == [
            {"kind": "video", "at": "2026-09-27T10:00:00"}]
    mixed = mc._merge_origin(["문자열", None, {"kind": "search", "at": "t"}], None)
    assert mixed == [{"kind": "search", "at": "t"}], "dict 아닌 원소만 버린다"


# ════════════════════════════════════════════════════════════════════════════
# V-U38 — 재추출 보존 회귀 + 진입점 전수 매핑 (FR39.5~39.7·39.15, DQ-59)
#
# **이번 변경의 핵심 회귀**다. `MetaCollector.save()`는 meta를 매번 새로 조립하는데
# `StateManager.decide()`는 수정 감지(FR2.2)·멤버십 매 run 재시도(FR19.1)로 `updated`를
# 상시 낸다 — 보존이 없으면 `origin`은 첫 재추출에 사라진다. 그래서 두 재추출 경로를
# **실제로 태워서** 확인하고, 음성 대조군(보존 장치를 끄면 사라진다)을 함께 고정한다.
# ════════════════════════════════════════════════════════════════════════════
_ORIGIN_INFO = {
    "id": "ORIGINVID01", "title": "출처 테스트 영상", "upload_date": "20260101",
    "description": "설명 본문", "tags": [], "categories": ["Education"],
    "duration": 600, "duration_string": "10:00", "view_count": 10,
    "webpage_url": "https://www.youtube.com/watch?v=ORIGINVID01",
    "channel": "출처채널", "thumbnail": "t.jpg",
}
_ORIGIN_VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n안녕하세요\n"


def _origin_ext(tmp_path, monkeypatch, name="출처채널", info=None):
    """실제 `save()`까지 도는 Extractor — 네트워크 대신 고정 info·VTT를 쓴다."""
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "yt_dlp", mock.MagicMock())
    import extractor as ex
    monkeypatch.setattr(ex.Extractor, "_pick_subtitle",
                        lambda self, i: ("https://sub", "manual"))
    monkeypatch.setattr(ex.Extractor, "_fetch_vtt", lambda self, u: _ORIGIN_VTT)
    monkeypatch.setattr(ex.time, "sleep", lambda s: None)
    fake = mock.MagicMock()
    fake.YoutubeDL.return_value.__enter__.return_value.extract_info.return_value = \
        dict(info or _ORIGIN_INFO)
    monkeypatch.setattr(ex, "yt_dlp", fake)
    return ex, ex.Extractor({"name": name,
                             "url": f"https://www.youtube.com/@{name}/videos"})


def _origin_meta_path(name="출처채널", info=None):
    info = info or _ORIGIN_INFO
    basename = su.make_basename(info["upload_date"], info["title"])
    return config.channel_subdirs(name)["meta"] / f"{basename}.json"


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_save_writes_exactly_meta_schema(tmp_path, monkeypatch):
    """저장 키 = `META_SCHEMA` 전체. `save()`에 분류 없는 필드를 늘리면 여기서 걸린다."""
    import meta_collector as mc
    ex, ext = _origin_ext(tmp_path, monkeypatch)
    assert ext.run(entries=[{"id": "ORIGINVID01", "title": "출처 테스트 영상"}],
                   pl_map={}, origin={"kind": "search", "query": "역배열"})["new"] == 1
    meta = _read(_origin_meta_path())
    assert set(meta) == set(mc.META_SCHEMA), \
        f"누락 {set(mc.META_SCHEMA) - set(meta)} · 여분 {set(meta) - set(mc.META_SCHEMA)}"
    assert meta["origin"] == [{"kind": "search", "at": meta["extracted_at"],
                               "query": "역배열"}], "at은 extracted_at과 같은 값이다"


@pytest.mark.parametrize("scenario", ["members_retry", "modified"])
def test_reextract_preserves_origin(tmp_path, monkeypatch, scenario):
    """ⓐ 재추출(멤버십 매 run 재시도 · 수정 감지)이 `origin`을 지우지 못한다.

    `decide()`가 실제로 `updated`를 내는 것까지 확인한다 — 경로를 태우지 않으면
    "보존된다"가 아니라 "재추출이 일어나지 않았다"를 검증하게 된다.
    """
    import meta_collector as mc
    ex, ext = _origin_ext(tmp_path, monkeypatch)
    entries = [{"id": "ORIGINVID01", "title": "출처 테스트 영상"}]
    ext.run(entries=entries, pl_map={}, origin={"kind": "search", "query": "역배열"})
    path = _origin_meta_path()
    first = _read(path)
    assert first["origin"][0]["kind"] == "search"

    if scenario == "members_retry":                 # FR19.1 · DQ-10
        cookie = tmp_path / "cookies.txt"
        cookie.write_text("# cookies", encoding="utf-8")
        monkeypatch.setattr(config, "COOKIE_FILE", cookie)
        monkeypatch.setattr(config, "FIREFOX_PROFILE", tmp_path / "없는프로필")

        def trigger():
            """멤버십으로 스킵된 상태 → 인증이 있으면 매 run 재시도(updated)."""
            ext.state.state["ORIGINVID01"]["sub_type"] = "members_only"
            assert ext.state.decide("ORIGINVID01", None, None) == "updated"
            return entries
    else:                                           # FR2.2 수정 감지
        def trigger():
            ext.state.state["ORIGINVID01"]["modified_date"] = "20260101"
            assert ext.state.decide("ORIGINVID01", "20260202", None) == "updated"
            return [dict(entries[0], modified_date="20260202")]

    stats = ext.run(entries=trigger(), pl_map={},
                    origin={"kind": "channel", "via": "dashboard"})
    assert stats["updated"] == 1, f"재추출 경로를 타지 않았다: {stats}"
    second = _read(path)
    assert second["origin"] == first["origin"], "재추출이 origin을 덮었다 (FR39.5)"
    assert second["origin"][0]["at"] == first["origin"][0]["at"], "at도 불변이다"
    assert second["title"] == first["title"]

    # 음성 대조군 — 보존 장치(PRESERVED_FIELDS)를 끄면 **같은 run이 origin을 갈아버린다**
    monkeypatch.setattr(mc, "PRESERVED_FIELDS", ())
    stats_ctl = ext.run(entries=trigger(), pl_map={},
                        origin={"kind": "channel", "via": "dashboard"})
    assert stats_ctl["updated"] == 1, "대조군도 같은 재추출 경로를 타야 한다"
    lost = _read(path)
    assert lost["origin"] != first["origin"], \
        "대조군이 통과하면 이 테스트는 보존을 검증하지 못한다"


def test_field_ownership_invariant_breaks_import(tmp_path):
    """ⓑ 분류 없는 필드를 추가하면 **모듈 임포트가 실패한다** (FR39.6·DQ-59).

    좋았던 이유는 소유를 *적어 두는* 것이 아니라 **적지 않으면 돌지 않는** 것이다
    (FR37 QA F1 선례). 그래서 불변식 자체를 주입해 시험한다.
    """
    import meta_collector as mc
    assert set(mc.DERIVED_FIELDS) | set(mc.PRESERVED_FIELDS) == set(mc.META_SCHEMA)
    assert not set(mc.DERIVED_FIELDS) & set(mc.PRESERVED_FIELDS)
    assert mc.PRESERVED_FIELDS == ("origin",)
    assert mc._check_field_ownership(mc.META_SCHEMA, mc.DERIVED_FIELDS,
                                     mc.PRESERVED_FIELDS) is True
    # 분류 누락·중복 분류·유령 분류 3종 모두 AssertionError
    for schema, derived, preserved in (
            (mc.META_SCHEMA + ("note",), mc.DERIVED_FIELDS, mc.PRESERVED_FIELDS),
            (mc.META_SCHEMA, mc.DERIVED_FIELDS + ("origin",), mc.PRESERVED_FIELDS),
            (mc.META_SCHEMA, mc.DERIVED_FIELDS, mc.PRESERVED_FIELDS + ("ghost",))):
        with pytest.raises(AssertionError):
            mc._check_field_ownership(schema, derived, preserved)

    src = (Path(__file__).parent.parent / "meta_collector.py").read_text(encoding="utf-8")
    assert re.search(r"(?m)^assert _check_field_ownership\(", src), \
        "임포트 시점에 호출하지 않으면 장치가 아니다 — 정의만 남기지 말 것"
    anchor = '"extracted_at", "origin",'
    assert src.count(anchor) == 1
    mutated = src.replace(anchor, '"extracted_at", "origin", "note",', 1)
    with pytest.raises(AssertionError):            # = ImportError 경로
        exec(compile(mutated, "meta_collector_mutated", "exec"), {"__name__": "mc_probe"})


def test_entrypoints_map_to_expected_origin_kind(tmp_path, monkeypatch):
    """ⓒ 진입점 7종이 기대한 `kind`를 저장 계층 경계까지 전달 (FR39.2 매핑표 전수).

    ①~⑥은 `Extractor.run/process_video`가 **실제로 받은 값**을 수집하고,
    ⑦ 전사는 `MetaCollector.save()`를 실제로 태워 meta 파일까지 확인한다.
    """
    import argparse
    out = _isolate(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "yt_dlp", mock.MagicMock())
    import extractor as ex
    import jobs
    import main

    seen = []
    _zero = {k: 0 for k in ("new", "updated", "skip", "no_sub", "members_only",
                            "error", "date_skip", "live_wait")}

    def fake_run(self, *a, **kw):
        seen.append(kw.get("origin"))
        return dict(_zero)

    def fake_pv(self, vid, action="new", **kw):
        seen.append(kw.get("origin"))
        return "ok"

    monkeypatch.setattr(ex.Extractor, "run", fake_run)
    monkeypatch.setattr(ex.Extractor, "process_video", fake_pv)

    reg = ChannelRegistry()
    for handle in ("cli채널", "chanA"):
        reg.add(f"https://www.youtube.com/@{handle}")

    # ① CLI `add` · ② CLI `run` → channel/cli
    main.cmd_add(argparse.Namespace(url="https://www.youtube.com/@cli채널", lang="ko"))
    main.cmd_run(argparse.Namespace(channel="cli채널", limit=None))
    assert seen == [{"kind": "channel", "via": "cli"}] * 2, seen

    mgr = jobs.JobManager()
    entry_ch = {"channel": "chanA", "url": "https://www.youtube.com/@chanA",
                "videos_view": [{"id": "v1", "title": "영상1", "playlists": [],
                                 "members_only": False, "extracted": False,
                                 "content_type": "video"}],
                "entries": [{"id": "v1", "title": "영상1"}], "pl_map": {}}
    by_channel = {"chanA": {"url": "https://www.youtube.com/@chanA",
                            "entries": [{"id": "v1", "title": "영상1"}]}}
    grouped = dict(entry_ch, by_channel=by_channel)

    def _worker(fn, *args):
        seen.clear()
        job = mgr._new_job("channel_run", "chanA", "u")
        mgr._job = job
        mgr._cancel.clear()
        fn(job, *args)
        assert job["status"] == "done", job.get("error")
        return seen[-1]

    # ③ 대시보드 채널 → channel/dashboard
    assert _worker(mgr._run_channel, entry_ch, {"include_members": True}, False) == \
        {"kind": "channel", "via": "dashboard"}
    # ④ 재생목록 → playlist + playlist_title(+ playlist_id)
    pl_entry = dict(grouped, playlist_title="역배열 모음",
                    url="https://www.youtube.com/playlist?list=PLorigin001")
    assert _worker(mgr._run_playlist, pl_entry, {"include_members": True}, False) == \
        {"kind": "playlist", "playlist_title": "역배열 모음",
         "playlist_id": "PLorigin001"}
    # `list=`가 없으면 키를 만들지 않는다 (P3 — 빈 문자열 금지)
    assert "playlist_id" not in _worker(
        mgr._run_playlist, dict(pl_entry, url="https://www.youtube.com/@chanA"),
        {"include_members": True}, False)
    # ⑤ 검색 → search + query (folder는 검색어와 다를 때만)
    assert _worker(mgr._run_search, dict(grouped, query="역배열", folder="역배열"),
                   {"include_members": True}, False) == \
        {"kind": "search", "query": "역배열"}
    assert _worker(mgr._run_search, dict(grouped, query="역배열", folder="역배열1"),
                   {"include_members": True}, False) == \
        {"kind": "search", "query": "역배열", "folder": "역배열1"}
    # ⑥ 주기 자동 추출 → scheduler
    assert _worker(mgr._run_schedule, grouped) == {"kind": "scheduler"}

    # ⑦ 단일 URL → video
    info = dict(_ORIGIN_INFO, id="SINGLEVID01", channel_url="https://www.youtube.com/@chanA")
    fake_ydl = mock.MagicMock()
    fake_ydl.return_value.__enter__.return_value.extract_info.return_value = info
    monkeypatch.setitem(sys.modules, "yt_dlp", mock.MagicMock(YoutubeDL=fake_ydl))
    seen.clear()
    job = mgr._new_job("single_video", "", "https://youtu.be/SINGLEVID01")
    mgr._job = job
    mgr._cancel.clear()
    mgr._run_single(job, "https://youtu.be/SINGLEVID01", "SINGLEVID01", False)
    assert seen == [{"kind": "video"}], seen

    # ⑧ Whisper 전사 → transcribe (meta 파일까지 실측 — 무자막 영상의 meta는 이때 생긴다)
    import transcriber as tr
    audio = tmp_path / "a.m4a"
    audio.write_bytes(b"x")
    tinfo = dict(_ORIGIN_INFO, id="WHISPERVID1", title="무자막 영상")
    monkeypatch.setattr(tr.Transcriber, "_download_audio",
                        lambda self, vid, tmpdir: (audio, tinfo))
    seg = mock.MagicMock(start=0.0, end=2.0, text="전사 문장")
    model = mock.MagicMock()
    model.transcribe.return_value = ([seg], mock.MagicMock(duration=2.0))
    monkeypatch.setattr(tr.Transcriber, "_load_model", lambda self: model)
    t = tr.Transcriber({"name": "chanA", "url": "https://www.youtube.com/@chanA",
                        "lang": "ko"})
    assert t.transcribe_video("WHISPERVID1") == "ok"
    wmeta = _read(config.channel_subdirs("chanA")["meta"] /
                  f"{su.make_basename('20260101', '무자막 영상')}.json")
    assert wmeta["origin"] == [{"kind": "transcribe", "at": wmeta["extracted_at"]}]
    assert wmeta["sub_type"] == "whisper"
    assert out.exists()


def test_reextract_backfill_rename_keep_origin(tmp_path, monkeypatch):
    """ⓓ `reextract`·`backfill_tickers`·`renamer`는 `origin`을 건드리지 않는다 (FR39.7)."""
    import meta_collector as mc
    root = Path(__file__).parent.parent

    # `reextract`는 서술자를 주지 않는다 — 원천에서 고정(경로가 늘면 여기서 걸린다)
    body = root.joinpath("main.py").read_text(encoding="utf-8") \
               .split("def cmd_reextract")[1].split("\ndef ")[0]
    assert 'process_video(vid, action="updated")' in body
    assert "origin" not in body, "재처리는 유입이 아니다 (FR39.4ⓒ)"

    # 실동작 — 서술자 없는 재처리로 `origin`이 보존된다
    ex, ext = _origin_ext(tmp_path, monkeypatch)
    ext.run(entries=[{"id": "ORIGINVID01", "title": "출처 테스트 영상"}], pl_map={},
            origin={"kind": "playlist", "playlist_title": "역배열 모음"})
    path = _origin_meta_path()
    want = _read(path)["origin"]
    assert want[0]["playlist_title"] == "역배열 모음"
    ext.state.remove("ORIGINVID01")                      # cmd_reextract와 같은 순서
    assert ext.process_video("ORIGINVID01", action="updated") == "ok"
    assert _read(path)["origin"] == want, "재처리가 origin을 지웠다"

    # `tickers` 백필 — 기존 dict를 수정해 쓰므로 보존된다
    mc.backfill_tickers("출처채널", apply=True)
    assert _read(path)["origin"] == want

    # `playlists`·`content_type` 백필(FR15.5)도 같은 경로다 — FR39.7 열거에는 없지만
    # 재생목록 병합 run마다 돌므로 함께 고정한다(스펙 보강 필요 항목)
    assert ext._backfill_meta({"ORIGINVID01": ["새카테고리"]}) == 1
    after = _read(path)
    assert after["playlists"] == ["새카테고리"] and after["origin"] == want

    # 이름 변경(영상 제목·카테고리) — 같은 경로
    import renamer
    monkeypatch.setattr(renamer, "_indexer",
                        lambda ch: type("Idx", (), {
                            "update_video_metadata": staticmethod(lambda vid, f: 0)})())
    renamer.rename_video_title("출처채널", path.stem, "새 제목")
    assert _read(path)["title"] == "새 제목" and _read(path)["origin"] == want
    renamer.rename_category(["출처채널"], "없는카테고리", "새카테고리")
    assert _read(path)["origin"] == want


def test_cli_run_unaffected_except_one_meta_key(tmp_path, monkeypatch):
    """ⓔ CLI 무영향(FR18.1·FR39.15) — 변하는 것은 meta의 키 1개뿐이다."""
    import meta_collector as mc
    ex, ext_a = _origin_ext(tmp_path, monkeypatch, name="무출처채널")
    entries = [{"id": "ORIGINVID01", "title": "출처 테스트 영상"}]
    stats_a = ext_a.run(entries=entries, pl_map={})               # origin 미전달
    ext_b = ex.Extractor({"name": "출처있는채널",
                          "url": "https://www.youtube.com/@출처있는채널/videos"})
    stats_b = ext_b.run(entries=entries, pl_map={},
                        origin={"kind": "channel", "via": "cli"})
    assert stats_a == stats_b, "반환 stats 키·값이 달라졌다"

    a = _read(_origin_meta_path("무출처채널"))
    b = _read(_origin_meta_path("출처있는채널"))
    assert set(a) == set(b) == set(mc.META_SCHEMA)
    skip = ("origin", "extracted_at")
    assert {k: v for k, v in a.items() if k not in skip} == \
           {k: v for k, v in b.items() if k not in skip}
    assert a["origin"] == [] and b["origin"][0]["kind"] == "channel"
    # 파일 구조도 불변 — srt/txt/desc가 양쪽 모두 같은 이름으로 생긴다
    for ch in ("무출처채널", "출처있는채널"):
        d = config.channel_subdirs(ch)
        assert (d["srt"] / f"{_origin_meta_path(ch).stem}.srt").exists()
        assert (d["txt"] / f"{_origin_meta_path(ch).stem}.txt").exists()
        assert (d["desc"] / f"{_origin_meta_path(ch).stem}.txt").exists()


def test_save_survives_corrupt_existing_meta(tmp_path, monkeypatch, caplog):
    """ⓕ 기존 meta가 손상돼 읽히지 않으면 **경고 후 보존 없이 진행**한다.

    추출이 실패로 뒤집히면 손상 파일 1개가 그 영상을 영구히 못 받게 만든다.
    """
    ex, ext = _origin_ext(tmp_path, monkeypatch)
    path = _origin_meta_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{깨진 JSON", encoding="utf-8")
    with caplog.at_level("WARNING"):
        stats = ext.run(entries=[{"id": "ORIGINVID01", "title": "출처 테스트 영상"}],
                        pl_map={}, origin={"kind": "video"})
    assert stats["new"] == 1 and not stats["error"]
    assert _read(path)["origin"][0]["kind"] == "video", "보존값 없이 새로 기록한다"
    assert any("meta 읽기 실패" in r.message for r in caplog.records), caplog.text
    # 리스트가 아닌 손상 origin도 예외 없이 지나간다
    path.write_text(json.dumps({"origin": "문자열"}, ensure_ascii=False), encoding="utf-8")
    ext.state.remove("ORIGINVID01")
    assert ext.process_video("ORIGINVID01", origin={"kind": "video"}) == "ok"
    assert _read(path)["origin"][0]["kind"] == "video"


def test_list_videos_passes_origin_through(tmp_path, monkeypatch):
    """`GET /videos` 계약 — `origin` 통과, 부재는 `[]`(null 아님) (FR39.8)."""
    _isolate(tmp_path, monkeypatch)
    from kl_query import KLQuery
    meta_dir = config.channel_subdirs("출처채널")["meta"]
    meta_dir.mkdir(parents=True)
    (meta_dir / "20260101_있음.json").write_text(json.dumps(
        {"id": "v1", "title": "있음", "upload_date": "20260101",
         "origin": [{"kind": "search", "at": "2026-09-27T10:00:00", "query": "역배열"}]},
        ensure_ascii=False), encoding="utf-8")
    (meta_dir / "20251231_없음.json").write_text(json.dumps(
        {"id": "v0", "title": "없음", "upload_date": "20251231"},
        ensure_ascii=False), encoding="utf-8")
    vids = {v["title"]: v for v in KLQuery("출처채널").list_videos()}
    assert vids["있음"]["origin"] == [{"kind": "search", "at": "2026-09-27T10:00:00",
                                     "query": "역배열"}]
    assert vids["없음"]["origin"] == [], "과거 meta는 [] — 프론트가 분기 없이 순회한다"


def test_frontend_consumes_origin_shape(tmp_path):
    """프론트가 `GET /videos`의 `origin` 모양을 실제로 읽는지 (DQ-62 — 죽은 필드 금지).

    이 프로젝트에서 반복된 실패 유형이 "응답 shape ↔ 프론트 파싱 불일치"다.
    """
    html = (Path(__file__).parent.parent / "dashboard" / "index.html").read_text(
        encoding="utf-8")
    for token in ('id="libOriginSel"', "function fmtOrigin", "function originKey",
                  "buildOriginOptions", "originSelPass", "출처 없음", "전체 출처"):
        assert token in html, f"소비 UI 조각 누락: {token}"
    # 배지·필터가 `renderLibList`와 폴더 전체 보기 양쪽에 걸려 있다 (FR39.9ⓒ)
    render = html.split("function renderLibList")[1].split("\nfunction ")[0]
    assert "originSelPass(v)" in render and "fmtOrigin(v.origin)" in render
    group = html.split("async function libSelectGroup")[1].split("\n/* ═══")[0]
    assert "buildOriginOptions(all)" in group, "폴더 전체 보기에서 동작해야 한다"
    # 서버 응답 키와 프론트가 읽는 키가 같다
    kl = (Path(__file__).parent.parent / "kl_query.py").read_text(encoding="utf-8")
    assert '"origin": meta.get("origin") or []' in kl
    for key in ("o.query", "o.playlist_title", "o.kind", "o.at"):
        assert key in html, f"프론트가 읽지 않는 키가 있다: {key}"


def _origin_js_source() -> str:
    """index.html의 출처 배지·필터 블록을 **원문 그대로** 떼어 온다 (자기 검증 방지)."""
    html = (Path(__file__).parent.parent / "dashboard" / "index.html").read_text(
        encoding="utf-8")
    m = re.search(r"/\* ═══ 출처 배지·필터.*?^function originSelPass\(.*?^\}",
                  html, re.S | re.M)
    assert m, "index.html에서 출처 필터 블록을 찾지 못했다"
    return m.group(0)


def test_origin_filter_runs_in_node():
    """출처 배지·필터를 **실제 JS로 실행**해 고정 (FR39.9 · P2 옵션 2층).

    소비 UI가 이 FR의 완료 조건이므로(DQ-62) 토큰 존재 확인만으로는 부족하다 —
    ⓐ 배지 문구 ⓑ kind 전체 옵션 + 하위 옵션 상한 ⓒ 상한에 걸린 값도 kind 옵션이
    받는다(조용히 사라지는 영상 없음) ⓓ `출처 없음` ⓔ 폴더 병합 목록에서도 같은 필터.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node 미설치 — test_frontend_consumes_origin_shape가 배선을 가드한다")
    script = """
const _sel = { innerHTML: "", value: "" };
const document = { getElementById: () => _sel };
const esc = s => String(s);
""" + _origin_js_source() + """
const out = {};
const V = (id, origin) => ({ id, origin: origin || [] });
// 검색어 25종(상한 20 초과) + 재생목록 + 채널 + 출처 없음
const vids = [];
for (let i = 0; i < 25; i++)
  vids.push(V("s" + i, [{ kind: "search", query: "검색" + i,
                          at: `2026-09-${String(i + 1).padStart(2, "0")}T00:00:00` }]));
vids.push(V("p1", [{ kind: "playlist", playlist_title: "퀀트 강의",
                     at: "2026-09-26T00:00:00", playlist_id: "PLx" }]));
vids.push(V("c1", [{ kind: "channel", via: "dashboard", at: "2026-09-26T00:00:00" }]));
vids.push(V("n1", []));
out.badges = [fmtOrigin(vids[0].origin), fmtOrigin(vids[25].origin),
              fmtOrigin(vids[26].origin), fmtOrigin(vids[27].origin)];
out.title = originTitle(vids[26].origin);
buildOriginOptions(vids);
out.html_has_none = _sel.innerHTML.includes("출처 없음");
out.opts = libOriginOpts.map(o => o.kind + "|" + o.key);
const pick = (kind, key) => String(libOriginOpts.findIndex(
  o => o.kind === kind && o.key === (key || "")));
const ids = sel => { _sel.value = sel; return vids.filter(originSelPass).map(v => v.id); };
out.all = ids("").length;
out.none = ids("none");
out.kind_search = ids(pick("search")).length;          // 25편 전부 (상한과 무관)
out.one_query = ids(pick("search", "검색24"));          // 최근 검색어 하위 옵션
out.capped_query_index = pick("search", "검색0");       // 상한 밖 → -1
out.kind_channel = ids(pick("channel"));
out.kind_playlist = ids(pick("playlist"));
console.log(JSON.stringify(out));
"""
    r = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    assert got["badges"] == ["검색: 검색0", "재생목록: 퀀트 강의", "채널", ""], got["badges"]
    assert "채널" in got["title"] and "2026-09-26T00:00:00" in got["title"]
    assert got["html_has_none"] is True
    # 옵션 2층: kind 전체 3개 + 검색 하위 20(상한) + 재생목록 하위 1 = 24
    assert got["opts"][0] == "search|" and "playlist|" in got["opts"]
    assert len([o for o in got["opts"] if o.startswith("search|") and o != "search|"]) == 20
    assert len(got["opts"]) == 3 + 20 + 1, got["opts"]
    assert got["all"] == 28
    assert got["none"] == ["n1"], "출처 없는 영상만 (561편 과거 데이터의 화면)"
    assert got["kind_search"] == 25, "하위 옵션 상한에 걸린 값도 kind 옵션이 받는다"
    assert got["one_query"] == ["s24"]
    assert got["capped_query_index"] == "-1", "상한 밖 검색어는 하위 옵션이 없다"
    assert got["kind_channel"] == ["c1"] and got["kind_playlist"] == ["p1"]


# ════════════════════════════════════════════════════════════════════════════
# V-U39 — ⚠ 오적용 방어 골든 샘플 (FR40.5·40.8~40.10·40.20, DQ-64~DQ-66)
#
# **이 절이 FR40의 안전장치 그 자체다.** 교정은 자막 본문을 바꾸고 그 위에서 검색·분석이
# 돈다 — `tickers`는 빈 필드라 무시하면 그만이었지만 틀린 교정은 조용히 코퍼스를 망친다.
# 케이스는 전부 561편 실측(2026-09-27)에서 왔다: `디어` 617건/192편 **전량 오탐**
# (`아이디어` 377·`소셜 미디어`·`드디어`·`옵시디어`) · `레그` 249건 중 **152건이
# `텔레그램`** · 어원 문맥 "하네스는"(큐 808) / "강아지 용품에서 온 말"(큐 809)이
# **큐 경계로 분리**. 지표는 정밀도 우선이다 — **오적용 1건이 미교정 100건보다 나쁘다**.
# ════════════════════════════════════════════════════════════════════════════
_FIX_DIR = Path(__file__).parent / "fixtures" / "correction"


def _test_rules(monkeypatch, domain="ai-test", where=None):
    """픽스처 사전 로드 — `glossary/`의 실제 내용과 **무관하게** 엔진을 고정한다."""
    import glossary
    monkeypatch.setattr(glossary, "GLOSSARY_DIR", where or _FIX_DIR)
    glossary._profile_cache_key = None
    return glossary.load([domain])


def _cue_text(srt: str, number: int) -> str:
    import corrector
    return next(c.text for c in corrector.parse_cues(srt) if c.number == number)


def test_correction_golden_sample_bytes(monkeypatch):
    """골든 샘플 입출력이 **바이트 단위로** 고정된다 (FR40.20).

    사람이 확정한 입력 SRT + 기대 출력 쌍이 `tests/fixtures/correction/`에 있고,
    이 단정이 깨지면 교정 엔진의 동작이 바뀐 것이다(의도한 변경이면 픽스처를 같은
    커밋에서 갱신하고 근거를 남긴다).
    """
    import corrector
    rules = _test_rules(monkeypatch)
    src = (_FIX_DIR / "sample.srt").read_text(encoding="utf-8")
    want = (_FIX_DIR / "sample.expected.srt").read_text(encoding="utf-8")
    res = corrector.correct_text(src, rules, fixed=corrector.fixed_terms(rules))
    assert res["srt"] == want, "골든 샘플 불일치 — 교정 결과가 바뀌었다"
    # ⓔ 큐 수·번호·타임스탬프 **문자열**이 동일하다
    o, n = corrector.parse_cues(src), corrector.parse_cues(res["srt"])
    assert len(o) == len(n) == 11
    assert [c.time for c in o] == [c.time for c in n], "타임스탬프가 흔들렸다"
    assert [c.num_raw for c in o] == [c.num_raw for c in n]
    assert res["reverted"] == 0 and res["held"] is False


def test_correction_false_positives_stay_untouched(monkeypatch):
    """ⓐ `디어` 규칙이 사전에 있어도 `아이디어`·`소셜 미디어`·`드디어`·`옵시디어`가
    변하지 않는다 (실측 617건/192편 전량 오탐 — DQ-64)."""
    import corrector
    rules = _test_rules(monkeypatch)
    src = (_FIX_DIR / "sample.srt").read_text(encoding="utf-8")
    res = corrector.correct_text(src, rules, fixed=corrector.fixed_terms(rules))
    got = _cue_text(res["srt"], 2)
    for word in ("아이디어", "소셜 미디어", "드디어", "옵시디어"):
        assert word in got, f"{word}가 변했다 — 무방비 치환 회귀"
    assert "DEER" not in got
    # 배제는 기록된다(침묵하지 않는다) — 이유 문자열은 `changes.jsonl`의 계약이다
    reasons = {c["reason"] for c in res["changes"]
               if c["cue"] == 2 and c["status"] == "excluded"}
    assert reasons == {"word_exact:left"}, reasons
    # 음성 대조군 — 같은 규칙이 조건을 만족하는 큐에서는 **적용된다**(규칙이 죽지 않았다)
    assert _cue_text(res["srt"], 10).startswith("DEER 벤치마크")


def test_correction_left_exclude_and_josa(monkeypatch):
    """ⓑⓓ `텔레그램`은 불변이고 `에이전틱 레그를` → `에이전틱 RAG를`. 조사가 보존된다."""
    import corrector
    rules = _test_rules(monkeypatch)
    src = (_FIX_DIR / "sample.srt").read_text(encoding="utf-8")
    res = corrector.correct_text(src, rules, fixed=corrector.fixed_terms(rules))
    cue3 = _cue_text(res["srt"], 3)
    assert "텔레그램으로" in cue3, "실측 152건 오탐이 되살아났다"
    assert "에이전틱 RAG를" in cue3
    # 조사 결합 3종이 전부 보존된다 (`\\b`로는 이 셋을 함께 잃는다 — DQ-65)
    assert _cue_text(res["srt"], 4) == "RAG에 넣은 문서와 RAG는 검색이고 RAG 시스템을 만들었어요"
    excl = [c for c in res["changes"] if c["status"] == "excluded" and c["cue"] == 3]
    assert excl and excl[0]["reason"] == "left_exclude:텔"


def test_correction_window_exclude_crosses_cue_boundary(monkeypatch):
    """ⓒ **큐 경계를 넘는 배제 문맥** — 창 없이 큐만 보면 이 케이스는 반드시 실패한다.

    실측: "하네스는"(큐 n) / "강아지 용품에서 온 말"(큐 n+1). 같은 규칙이 배제 문맥이
    없는 큐(9번)에서는 적용되므로, 통과의 이유가 "규칙이 죽어서"가 아니다.
    """
    import corrector
    rules = _test_rules(monkeypatch)
    src = (_FIX_DIR / "sample.srt").read_text(encoding="utf-8")
    res = corrector.correct_text(src, rules, fixed=corrector.fixed_terms(rules))
    assert _cue_text(res["srt"], 5) == "하네스는", "어원 문맥에서 오적용됐다"
    assert "Harness를" in _cue_text(res["srt"], 9), "배제 문맥이 없는 큐에서도 안 걸렸다"
    # 창이 실제로 큐를 넘는다 — 큐 5의 창에 큐 6의 단어가 들어 있다
    cues = corrector.parse_cues(src)
    wins = corrector.windows(cues)
    assert "강아지" in wins[4] and "강아지" not in cues[4].text
    assert "강아지" not in wins[8], "9번 큐 창에는 배제 문맥이 없어야 한다"
    # 큐 단위 판정이면 오적용된다(음성 대조군 = 창이 필수라는 증거)
    ok, _ = corrector.judge("하네스는", "하네스는", rules[1].variants[0], 0, 3)
    assert ok is True, "창이 없으면 통과한다 — 그래서 판정 단위가 창이다(DQ-66)"


def test_correction_confidence_high_only(monkeypatch):
    """`confidence: medium` 항목은 적용되지 않는다 (후보 리포트 소관 — FR40.9·40.19)."""
    import corrector
    rules = _test_rules(monkeypatch)
    assert [r.confidence for r in rules if r.canonical == "Learnback"] == ["medium"]
    src = (_FIX_DIR / "sample.srt").read_text(encoding="utf-8")
    res = corrector.correct_text(src, rules, fixed=corrector.fixed_terms(rules))
    assert "런백은" in _cue_text(res["srt"], 10) and "Learnback" not in res["srt"]


def test_correction_normalize_whitelist(monkeypatch):
    """A 정규화는 **열거된 것만** 손댄다 — 임의 `[...]` 제거 금지 (FR40.7).

    실측 근거: 대괄호가 있는 파일이 171편이고 그중에 발화 내용·자막 제작자 주석이
    섞여 있다. `[음악]`은 지우고 `[자료 출처]`는 남는 것이 이 검사의 핵심이다.
    """
    import corrector
    src = ("1\n00:00:01,000 --> 00:00:05,000\n"
           "&gt;&gt; [음악] 여기는 [자료 출처] 라는 표기가 그대로 남아야 하고 "
           "나머지 노이즈만 걷어내야 하는 충분히 긴 문장입니다\n")
    res = corrector.correct_text(src, [], fixed=())
    got = _cue_text(res["srt"], 1)
    assert got == ("여기는 [자료 출처] 라는 표기가 그대로 남아야 하고 "
                   "나머지 노이즈만 걷어내야 하는 충분히 긴 문장입니다"), got
    rules_used = [c["rule"] for c in res["changes"]]
    assert rules_used == ["normalize/entity", "normalize/speaker", "normalize/soundtag"]
    assert all(c["stage"] == "A" for c in res["changes"])
    # 짧은 큐에서 노이즈 3종을 한꺼번에 걷어내도 **원복되지 않는다**(v5.14, DQ-73) — 길이·숫자·URL
    # 검사(FR40.10ⓑ~ⓓ)는 C 치환에만 적용한다. A는 열거 토큰의 삭제·복원뿐이라 그 검사는 오탐만
    # 냈다(실측 원복 1,008큐 중 1,003큐가 A — `<b>` 영상은 408/408큐가 전부 원복돼 교정 0이었다).
    short = "1\n00:00:01,000 --> 00:00:03,000\n[음악]\n&gt;&gt; 어서 오세요.\n"
    res_short = corrector.correct_text(short, [], fixed=())
    assert res_short["changed"] == 1 and res_short["reverted"] == 0
    assert _cue_text(res_short["srt"], 1) == "어서 오세요."
    # 같은 큐에서 C 치환이 길이 상한을 넘으면 **C만** 물러나고 A 결과는 남는다
    import glossary
    long_rule = glossary.Rule(canonical="A" * 60, domain="t",
                              variants=(glossary.Variant(text="레그", word_exact=True),))
    both = "1\n00:00:01,000 --> 00:00:03,000\n&gt;&gt; 레그 이야기를 합니다.\n"
    res_both = corrector.correct_text(both, [long_rule], fixed=())
    assert _cue_text(res_both["srt"], 1) == "레그 이야기를 합니다." and res_both["reverted"] == 1
    assert {(c["stage"], c["status"]) for c in res_both["changes"]} \
        == {("A", "applied"), ("C", "reverted")}
    assert res_both["changed_a"] == 1 and res_both["changed_c"] == 0
    # 큐가 사라지거나 병합되지 않는다 · 결과가 빈 문자열이 되는 큐는 **원본을 유지**한다
    only_tag = "1\n00:00:01,000 --> 00:00:02,000\n[음악]\n"
    res2 = corrector.correct_text(only_tag, [], fixed=())
    assert _cue_text(res2["srt"], 1) == "[음악]" and res2["changed"] == 0
    # ⓓ 인라인 서식 태그(v5.14, FR40.7ⓓ) — 열거된 `<b>`·`<font>`만 지우고 열거 밖 `<주식>`·`<br>`은 남는다.
    # 실측: thoughtsbrewingllc 1편이 408/408큐 `&lt;b&gt;…&lt;/b&gt;`였고 `parse_srt`는 태그를 벗기지
    # 않아 복원만 하면 `<b>`가 인덱스 청크에 실린다. 엔티티 복원 **직후**에 돌아야 한다.
    pad = " 이 문장은 길이 변화율 상한에 걸리지 않도록 충분히 길게 이어 쓴 설명문입니다" * 2
    tagged = ("1\n00:00:01,000 --> 00:00:05,000\n"
              "&lt;b&gt;굵게 적힌 문장이고&lt;/b&gt; <font color=\"#fff\">색이 있는 말</font> "
              "그리고 <주식> 표기와 <br> 토큰은 그대로" + pad + "\n")
    res3 = corrector.correct_text(tagged, [], fixed=())
    assert _cue_text(res3["srt"], 1) == ("굵게 적힌 문장이고 색이 있는 말 그리고 <주식> 표기와 "
                                         "<br> 토큰은 그대로" + pad), _cue_text(res3["srt"], 1)
    assert [c["rule"] for c in res3["changes"]] == ["normalize/entity", "normalize/tag"]
    assert res3["changed"] == 1 and res3["changed_a"] == 1 and res3["changed_c"] == 0


def test_correction_reverts_forbidden_changes(monkeypatch):
    """ⓔ 숫자·URL·타임코드가 바뀌거나 길이 변화율 상한을 넘은 **큐는 원복**된다.

    원복은 조용하지 않다 — 로그가 `status:"reverted"` + 사유를 남긴다(FR40.10).
    """
    import corrector, glossary
    url_rule = glossary.Rule(canonical="RAG", domain="t",
                             variants=(glossary.Variant(text="레그", word_exact=True),))
    src = ("1\n00:00:01,000 --> 00:00:05,000\n"
           "참고 자료는 https://example.com/레그 문서에 정리돼 있습니다\n")
    res = corrector.correct_text(src, [url_rule], fixed=())
    assert "https://example.com/레그" in res["srt"], "URL이 바뀌었다"
    assert res["reverted"] == 1
    rec = [c for c in res["changes"] if c["status"] == "reverted"]
    assert rec and rec[0]["reason"] == "url_changed", rec

    # 길이 변화율 — canonical이 과도하게 길면 그 큐는 원복된다
    long_rule = glossary.Rule(canonical="A" * 60, domain="t",
                              variants=(glossary.Variant(text="레그", word_exact=True),))
    src2 = "1\n00:00:01,000 --> 00:00:05,000\n여기에 레그 하나만 있는 짧은 큐입니다\n"
    res2 = corrector.correct_text(src2, [long_rule], fixed=())
    assert _cue_text(res2["srt"], 1) == "여기에 레그 하나만 있는 짧은 큐입니다"
    assert [c["reason"] for c in res2["changes"] if c["status"] == "reverted"] \
        == [f"length_delta>{corrector.MAX_LEN_DELTA}"]
    # 숫자 변경 금지 — 규칙이 숫자를 삼키면 원복
    num_rule = glossary.Rule(canonical="다섯", domain="t",
                             variants=(glossary.Variant(text="5", right_exclude=["%"]),))
    src3 = "1\n00:00:01,000 --> 00:00:05,000\n오늘은 5번째 발표이고 자료는 여기 있습니다\n"
    res3 = corrector.correct_text(src3, [num_rule], fixed=())
    assert "5번째" in res3["srt"] and res3["reverted"] == 1
    assert [c["reason"] for c in res3["changes"] if c["status"] == "reverted"] \
        == ["digit_changed"]


def test_correction_protects_fixed_terms(monkeypatch):
    """ⓓ `fixed`(확정 고유명사 = 사전의 `canonical`) 미변경 — 이미 올바른 표기를
    다른 규칙이 먹어 치우면 원복한다 (FR40.10ⓓ)."""
    import corrector, glossary
    eater = glossary.Rule(canonical="레그", domain="t",
                          variants=(glossary.Variant(text="RAG", word_exact=True),))
    src = "1\n00:00:01,000 --> 00:00:05,000\n이미 올바르게 적힌 RAG 표기가 있는 긴 문장\n"
    res = corrector.correct_text(src, [eater], fixed=("RAG",))
    assert "RAG" in res["srt"] and res["reverted"] == 1
    assert [c["reason"] for c in res["changes"] if c["status"] == "reverted"] \
        == ["fixed_changed:RAG"]


def test_correction_file_circuit_breaker(monkeypatch, tmp_path):
    """ⓖ 파일 회로차단 — 변경 비율 상한 초과 시 **교정본을 쓰지 않는다**.

    잘못된 광역 규칙 하나가 코퍼스를 한 번에 망치는 것을 막는 장치이며
    FR13.5(연속 429 중단)·FR37.9(429 회로차단)와 같은 계열이다.
    """
    import corrector, glossary
    rule = glossary.Rule(canonical="RAG", domain="t",
                         variants=(glossary.Variant(text="레그", word_exact=True),))
    cues = []
    for i in range(1, 41):                         # 40큐 전부에 후보가 있다
        cues.append(f"{i}\n00:00:{i:02d},000 --> 00:00:{i + 1:02d},000\n"
                    f"{i}번째 큐이고 레그 이야기를 계속 합니다\n")
    res = corrector.correct_text("\n".join(cues), [rule], fixed=())
    assert res["held"] is True and "회로차단" in res["reason"]
    assert res["changed"] == 40 and corrector._change_limit(40) == 10
    # 상한 이하로 줄이면 hold가 풀린다(임계가 실제로 판정에 쓰인다는 음성 대조군)
    few = cues[:5] + [c.replace("레그", "얘기") for c in cues[5:]]
    assert corrector.correct_text("\n".join(few), [rule], fixed=())["held"] is False

    # 회로차단 파일은 `--apply`에서도 산출물이 생기지 않는다
    out = _isolate(tmp_path, monkeypatch)
    ch = out / "회로차단채널"
    (ch / "srt").mkdir(parents=True)
    (ch / "srt" / "hold1.srt").write_text("\n".join(cues), encoding="utf-8")
    plan = corrector.correct_channel("회로차단채널", apply=True, rules=[rule])
    assert plan["totals"]["held"] == 1 and plan["totals"]["corrected"] == 0
    assert not (ch / "fix").exists(), "hold인데 교정본을 썼다"


def test_correction_circuit_breaker_counts_c_only(monkeypatch, tmp_path):
    """ⓖ' 회로차단은 **C 변경 큐만** 센다 — A 정규화만으로 큐 전부가 바뀐 파일은 hold가 아니다
    (FR40.10·DQ-73, v5.14).

    실측 2026-10-31(`_workspace/48`): hold 34편 중 31편이 `&gt;&gt;` 화자 마커·`[음악]`만으로
    5% 상한을 넘었고, 그 파일들이 바로 `txt/`·청크에 `&gt;&gt;` 리터럴을 싣고 있던 파일이다 —
    회로차단이 정규화가 가장 필요한 파일을 골라 막는 역선택이었다.
    """
    import corrector, glossary
    rule = glossary.Rule(canonical="RAG", domain="t",
                         variants=(glossary.Variant(text="레그", word_exact=True),))

    def cue(i, text):
        return f"{i}\n00:00:{i:02d},000 --> 00:00:{i + 1:02d},000\n{text}\n"

    # 40큐 전부에 화자 마커 — A 변경 40 · C 변경 0 → hold 아님 (구 규칙에서는 40 > 10 으로 hold)
    a_only = "\n".join(cue(i, f"&gt;&gt; {i}번째 큐이고 평범한 이야기를 계속 합니다")
                       for i in range(1, 41))
    res = corrector.correct_text(a_only, [rule], fixed=())
    assert res["held"] is False and res["changed"] == 40
    assert res["changed_a"] == 40 and res["changed_c"] == 0

    # 같은 파일에서 C 변경 10큐(= 상한)는 통과, 11큐는 hold — A 40큐는 계수에 들지 않는다
    def mixed(n_c):
        return "\n".join(cue(i, f"&gt;&gt; {i}번째 큐이고 {'레그' if i <= n_c else '얘기'} "
                                 f"이야기를 계속 합니다") for i in range(1, 41))
    ok = corrector.correct_text(mixed(10), [rule], fixed=())
    assert ok["held"] is False and ok["changed_c"] == 10 and ok["changed_a"] == 40
    bad = corrector.correct_text(mixed(11), [rule], fixed=())
    assert bad["held"] is True and bad["changed_c"] == 11
    assert "C 변경 큐 11개" in bad["reason"] and "A 변경 40개" in bad["reason"]

    # 임계 — 비율 10% · 바닥 10 · 절대 200 (값은 corrector 상단 상수 1곳)
    assert corrector._change_limit(40) == 10 and corrector._change_limit(200) == 20
    assert corrector._change_limit(10_000) == 200

    # A만 바뀐 파일은 `--apply`에서 교정본이 **생긴다** (hold가 아니므로)
    out = _isolate(tmp_path, monkeypatch)
    ch = out / "뉴스형채널"
    (ch / "srt").mkdir(parents=True)
    (ch / "srt" / "news1.srt").write_text(a_only, encoding="utf-8")
    plan = corrector.correct_channel("뉴스형채널", apply=True, rules=[rule])
    assert plan["totals"]["held"] == 0 and plan["totals"]["corrected"] == 1
    assert plan["files"][0]["changed_a"] == 40 and plan["files"][0]["changed_c"] == 0
    assert "&gt;&gt;" not in (ch / "fix" / "srt" / "news1.srt").read_text(encoding="utf-8")


def test_correction_is_deterministic(monkeypatch):
    """ⓗ 결정성 — 같은 입력·같은 사전을 2회 돌려 **바이트 동일**(LLM·난수·시각 없음)."""
    import corrector
    rules = _test_rules(monkeypatch)
    src = (_FIX_DIR / "sample.srt").read_text(encoding="utf-8")
    a = corrector.correct_text(src, rules, fixed=corrector.fixed_terms(rules))
    b = corrector.correct_text(src, rules, fixed=corrector.fixed_terms(rules))
    assert a["srt"] == b["srt"] and a["changes"] == b["changes"]
    # 멱등 — 교정본을 다시 교정해도 더 바뀌지 않는다
    again = corrector.correct_text(a["srt"], rules, fixed=corrector.fixed_terms(rules))
    assert again["changed"] == 0, "교정이 멱등하지 않다"


def test_glossary_rejects_unguarded_variant(monkeypatch, tmp_path):
    """ⓕ **사전 스키마 위반은 로드 단계에서 `ValueError`** (FR40.5·DQ-65).

    이것이 이 기능의 1차 방어선이다 — 문서로 권고하면 지켜지지 않는다(FR39.6 `assert`
    선례: "문서는 안 읽어도 되지만 로드 실패는 무시할 수 없다"). 조건 없는 `변형`은
    실측에서 `디어` 617건 전량 오탐을 냈다.
    """
    import glossary
    monkeypatch.setattr(glossary, "GLOSSARY_DIR", _FIX_DIR)
    with pytest.raises(ValueError) as exc:
        glossary.load(["unguarded"])
    assert "조건이 하나도 없습니다" in str(exc.value)

    g = tmp_path / "glossary"
    g.mkdir()
    monkeypatch.setattr(glossary, "GLOSSARY_DIR", g)

    def bad(text: str):
        (g / "x.yaml").write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            glossary.load(["x"])

    bad("- canonical: RAG\n  variants: [{text: 레그}]\n")            # 조건 없음
    bad("- canonical: RAG\n  variants: [레그]\n")                    # 축약 표기도 조건 없음
    bad("- canonical: RAG\n  variants: [{text: 레그, window_exclude: [텔]}]\n")
    bad("- canonical: ''\n  variants: [{text: 레그, word_exact: true}]\n")
    bad("- canonical: RAG\n  variants: [{text: 레그, word_exact: true}]\n"
        "  confidence: 확실\n")                                      # 열거 밖
    bad("- canonical: RAG\n  variants: [{text: 레그, word_exact: true}]\n"
        "  domain: 다른도메인\n")                                     # 파일 도메인 불일치
    bad("- canonical: RAG\n  variants: [{text: 레그, word_exac: true}]\n")   # 오타 키
    bad("- canonical: RAG\n  variants: [{text: 레그, word_exact: true}]\n"
        "- canonical: GraphRAG\n  variants: [{text: 레그, word_exact: true}]\n")  # 중복
    bad("- canonical: RAG\n  variants: []\n")
    bad("- canonical: RAG\n  variants: [{text: 레그, left_exclude: 3}]\n")
    # 양성 대조군 — 조건이 하나라도 있으면 로드된다(검사가 전부를 막지 않는다)
    for guard in ("word_exact: true", "left_exclude: [텔]",
                  "right_exclude: [램]", "require: [검색]"):
        (g / "x.yaml").write_text(f"- canonical: RAG\n  variants: [{{text: 레그, {guard}}}]\n",
                                  encoding="utf-8")
        assert len(glossary.load(["x"])) == 1, guard
    # 주석만 있는 파일·없는 파일은 **빈 사전**이다(로드 실패가 아니다 — FR40.6)
    (g / "empty.yaml").write_text("# 아직 비어 있다\n", encoding="utf-8")
    assert glossary.load(["empty"]) == [] and glossary.load(["없는도메인"]) == []


def test_glossary_rules_hash_tracks_conditions(monkeypatch, tmp_path):
    """`rules_hash`는 **조건까지** 반영한다 — 조건만 고쳐도 교정본이 stale이 된다."""
    import glossary
    g = tmp_path / "glossary"
    g.mkdir()
    monkeypatch.setattr(glossary, "GLOSSARY_DIR", g)
    base = "- canonical: RAG\n  variants: [{text: 레그, word_exact: true%s}]\n"
    (g / "x.yaml").write_text(base % "", encoding="utf-8")
    h1 = glossary.rules_hash(glossary.load(["x"]))
    (g / "x.yaml").write_text(base % ", left_exclude: [텔]", encoding="utf-8")
    h2 = glossary.rules_hash(glossary.load(["x"]))
    assert h1 != h2
    # `note`·`source`·`measured`는 결과에 영향이 없으므로 해시를 바꾸지 않는다
    (g / "x.yaml").write_text((base % ", left_exclude: [텔]") +
                              "  note: 설명만 추가\n  source: corpus\n", encoding="utf-8")
    assert glossary.rules_hash(glossary.load(["x"])) == h2


def test_glossary_survey_measures_false_positives(monkeypatch, tmp_path):
    """`terms`의 계량이 **오탐의 직접 증거**를 낸다 (FR40.18).

    실측 재현: `디어` → 어절 분포 `아이디어`가 압도 → `verdict: reject` ·
    `레그` → 좌측 문맥 `텔`이 최상위(= `left_exclude` 후보).
    """
    import glossary
    out = _isolate(tmp_path, monkeypatch)
    ch = out / "계량채널"
    (ch / "srt").mkdir(parents=True)
    (ch / "srt" / "v1.srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,000\n좋은 아이디어와 아이디어를 드디어\n\n"
        "2\n00:00:03,000 --> 00:00:05,000\n텔레그램으로 보내고 레그를 씁니다\n",
        encoding="utf-8")
    rows = glossary.survey(["계량채널"], glossary.parse_candidates("디어 -> DEER\n레그\n"))
    by = {r["candidate"]: r for r in rows}
    assert by["디어"]["hits"] == 3 and by["디어"]["exact"] == 0
    assert by["디어"]["verdict"] == "reject" and by["디어"]["suggest"] == "DEER"
    assert by["디어"]["tokens"][0]["token"] in ("아이디어를", "아이디어와", "드디어")
    assert by["레그"]["hits"] == 2 and by["레그"]["exact"] == 1
    assert by["레그"]["left_context"][0]["text"] == "텔"
    assert by["레그"]["samples"] and by["레그"]["samples"][0]["cue"] == 2
    # 후보 파일 파싱 — 주석·빈 줄·구분자
    cands = glossary.parse_candidates("# 주석\n\n레그 -> RAG\n하네스\n레그\n")
    assert [c["text"] for c in cands] == ["레그", "하네스"]
    # 리포트는 상한을 지킨다(무한 목록은 읽히지 않는다 — DQ-71)
    report = glossary.hold_report("ai-test", rows, limit=1)
    assert report.count("\n## ") == 1 and "reject" in report


# ════════════════════════════════════════════════════════════════════════════
# V-U40 — 원본 불변 · 소스 선택 · stale (FR40.3~40.4·40.6·40.11~40.15, DQ-67~DQ-70)
#
# ⓐ가 이 절의 존재 이유다 — **원본 불변은 선언이 아니라 관찰로 확인한다**(sha256·mtime).
# 이 항목이 깨지면 기능을 내지 않는다. 나머지는 "교정본이 낡았을 때 조용히 원본으로
# 돌아가는가"를 고정한다: 재추출(FR2.2·FR19.1 멤버십 매 run·`reextract`)은 정상 운영이고
# FR37 스케줄러를 켜면 **무인으로** 일어난다.
# ════════════════════════════════════════════════════════════════════════════
def _tmp_glossary(tmp_path, monkeypatch, domains=("ai-test",), profiles=None):
    """픽스처 사전을 tmp로 복사해 **고칠 수 있는** 사전 디렉터리를 만든다."""
    import glossary
    g = tmp_path / "glossary"
    g.mkdir(exist_ok=True)
    for dom in domains:
        shutil.copy(_FIX_DIR / f"{dom}.yaml", g / f"{dom}.yaml")
    if profiles is not None:
        (g / "profiles.yaml").write_text(profiles, encoding="utf-8")
    monkeypatch.setattr(glossary, "GLOSSARY_DIR", g)
    glossary._profile_cache_key = None
    return g


def _fix_channel(tmp_path, monkeypatch, name="교정채널", basenames=("V1",)):
    """원본 `srt/`·`txt/`·`meta/`를 가진 임시 채널."""
    import corrector
    out = _isolate(tmp_path, monkeypatch)
    corrector._invalidate_state_cache()
    corrector._rules_cache.clear()
    ch = out / name
    for sub in ("srt", "txt", "meta"):
        (ch / sub).mkdir(parents=True, exist_ok=True)
    src = (_FIX_DIR / "sample.srt").read_text(encoding="utf-8")
    for basename in basenames:
        (ch / "srt" / f"{basename}.srt").write_text(src, encoding="utf-8")
        (ch / "txt" / f"{basename}.txt").write_text(su.srt_to_txt(src), encoding="utf-8")
        (ch / "meta" / f"{basename}.json").write_text(
            json.dumps({"id": f"vid_{basename}", "title": basename,
                        "upload_date": "20260101"}, ensure_ascii=False),
            encoding="utf-8")
    return out, ch


def _digest(paths) -> dict:
    return {str(p): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in paths}


def test_correction_never_touches_originals(tmp_path, monkeypatch):
    """ⓐ **원본 `srt/`·`txt/`의 sha256·mtime이 교정 전후 동일** — 선언이 아니라 관찰.

    이 단정이 깨지면 기능을 내지 않는다(FR40.3). 되돌리기가 `fix/` 삭제로 완결되는
    것도 이 불변식 위에 서 있다(DQ-67).
    """
    import corrector
    out, ch = _fix_channel(tmp_path, monkeypatch, basenames=("V1", "V2"))
    rules = _test_rules(monkeypatch)
    originals = sorted((ch / "srt").glob("*.srt")) + sorted((ch / "txt").glob("*.txt"))
    before = _digest(originals)
    plan = corrector.correct_channel("교정채널", apply=True, rules=rules)
    assert plan["totals"]["corrected"] == 2 and plan["totals"]["changes"] == 9 * 2
    assert _digest(originals) == before, "원본이 바뀌었다 — 이 기능을 내지 마라"
    # 산출물은 `fix/` 하위뿐이다 (채널 디렉터리 안 · 다른 어디에도 쓰지 않는다)
    written = {p.relative_to(ch).parts[0] for p in ch.rglob("*") if p.is_file()}
    assert written == {"srt", "txt", "meta", "fix"}, written
    # 되돌리기 = 디렉터리 삭제 (복원 절차·백업이 없다)
    shutil.rmtree(ch / "fix")
    assert corrector.pick_source("교정채널", "V1") == ch / "srt" / "V1.srt"


def test_correction_dry_run_writes_nothing(tmp_path, monkeypatch):
    """ⓑ `apply=False`(**기본**)는 한 바이트도 쓰지 않는다 (`migrate-groups` 선례)."""
    import corrector
    out, ch = _fix_channel(tmp_path, monkeypatch)
    rules = _test_rules(monkeypatch)
    before = _digest([p for p in ch.rglob("*") if p.is_file()])
    plan = corrector.correct_channel("교정채널", rules=rules)          # apply 기본값
    assert plan["applied"] is False and plan["totals"]["corrected"] == 1
    assert not (ch / "fix").exists(), "dry-run이 파일을 만들었다"
    assert _digest([p for p in ch.rglob("*") if p.is_file()]) == before
    # 계획에 재임베딩 예고가 실려 있다 (예고 없이 겪으면 사고로 보인다 — FR40.14)
    assert corrector.reembed_estimate(plan) == plan["totals"]["chunks"] > 0


def test_correction_outputs_and_change_log(tmp_path, monkeypatch):
    """ⓒⓓ `fix/txt` == `srt_to_txt(fix/srt)` · `changes.jsonl` 3상태 + `stage` A/C."""
    import corrector
    out, ch = _fix_channel(tmp_path, monkeypatch)
    rules = _test_rules(monkeypatch)
    corrector.correct_channel("교정채널", apply=True, rules=rules)
    fx = corrector.fix_dirs("교정채널")
    fixed_srt = (fx["srt"] / "V1.srt").read_text(encoding="utf-8")
    assert fixed_srt == (_FIX_DIR / "sample.expected.srt").read_text(encoding="utf-8")
    # TXT는 교정 SRT에서 **같은 함수로** 파생된다 (FR23 규칙 중복 금지 — FR40.12)
    assert (fx["txt"] / "V1.txt").read_text(encoding="utf-8") == su.srt_to_txt(fixed_srt)
    recs = [json.loads(l) for l in
            (fx["changes"] / "V1.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r["stage"] for r in recs} == {"A", "C"}
    assert {r["status"] for r in recs} == {"applied", "excluded"}
    for r in recs:
        assert set(r) >= {"cue", "stage", "from", "to", "rule", "status"}
        if r["status"] == "excluded":
            assert r["reason"] and r["from"] == r["to"]
    # `stage`는 D(LLM 문맥 교정)가 나중에 끼워질 **자리**다 — 지금 값은 A/C뿐이다
    assert not any(r["stage"] == "D" for r in recs)
    # state.json 스키마 (stale 판정의 정본)
    state = json.loads(fx["state"].read_text(encoding="utf-8"))
    assert set(state) == {"V1"}
    assert set(state["V1"]) == {"src_sha256", "rules_sha256", "engine_version",
                                "applied_at", "changes", "reverted", "excluded"}
    assert state["V1"]["changes"] == 9 and state["V1"]["engine_version"] == corrector.ENGINE_VERSION
    # `meta/*.json`·`state.json`(추출 상태)은 손대지 않는다 (FR40.24ⓔ)
    meta = json.loads((ch / "meta" / "V1.json").read_text(encoding="utf-8"))
    assert set(meta) == {"id", "title", "upload_date"}


def test_pick_source_falls_back_on_stale(tmp_path, monkeypatch):
    """ⓔ `pick_source` — 없음 → 원본 · 신선 → 교정본 · **원본 재추출/사전 변경 → 원본**.

    "조용히 낡은 본문이 인덱싱되는 것"이 이 기능의 최악 결과이므로 폴백이 기본값이다
    (DQ-69). 소비 측(인덱서·`/subtitle`·`/export/markdown`)은 이 함수 하나만 쓴다.
    """
    import corrector
    out, ch = _fix_channel(tmp_path, monkeypatch)
    g = _tmp_glossary(tmp_path, monkeypatch, profiles="default: [ai-test]\n")
    import glossary
    rules = glossary.load(["ai-test"])

    orig = ch / "srt" / "V1.srt"
    # ① 교정본 없음 → 원본
    assert corrector.pick_source("교정채널", "V1") == orig
    assert corrector.video_status("교정채널") == {}

    # ② 신선한 교정본 → 교정본
    corrector.correct_channel("교정채널", apply=True, rules=rules)
    fx = corrector.fix_dirs("교정채널")
    assert corrector.pick_source("교정채널", "V1") == fx["srt"] / "V1.srt"
    assert corrector.pick_source("교정채널", "V1", kind="txt") == fx["txt"] / "V1.txt"
    st = corrector.video_status("교정채널")["V1"]
    assert st == {"corrected": True, "corrections": 9, "stale": False}

    # ③ 원본 재추출(내용 변경) → 원본 폴백
    src = orig.read_text(encoding="utf-8")
    orig.write_text(src.replace("훨씬 좋습니다", "정말 좋습니다"), encoding="utf-8")
    corrector._invalidate_state_cache()
    assert corrector.pick_source("교정채널", "V1") == orig
    assert corrector.video_status("교정채널")["V1"]["stale"] is True
    orig.write_text(src, encoding="utf-8")                  # 되돌리면 다시 신선해진다
    corrector._invalidate_state_cache()
    assert corrector.pick_source("교정채널", "V1") == fx["srt"] / "V1.srt"

    # ④ 사전 변경(`rules_sha256` 불일치) → 원본 폴백
    (g / "ai-test.yaml").write_text(
        (g / "ai-test.yaml").read_text(encoding="utf-8") +
        "\n- canonical: Ingest\n  variants: [{text: 인제스트, word_exact: true}]\n"
        "  domain: ai-test\n  confidence: high\n", encoding="utf-8")
    corrector._rules_cache.clear()
    assert corrector.pick_source("교정채널", "V1") == orig
    assert corrector.video_status("교정채널")["V1"]["stale"] is True

    # ⑤ 엔진 버전이 올라가도 낡은 교정본은 쓰이지 않는다
    monkeypatch.setattr(corrector, "ENGINE_VERSION", corrector.ENGINE_VERSION + 1)
    corrector._rules_cache.clear()
    assert corrector.pick_source("교정채널", "V1") == orig


def test_indexer_reads_corrected_body_but_globs_originals(tmp_path, monkeypatch):
    """인덱서의 **글롭은 원본**이고 본문만 교정본에서 온다 (FR40.13·DQ-68).

    교정본 디렉터리를 순회하면 미교정 영상이 색인에서 사라지고
    `doctor.index-coverage`가 그 수만큼 경고로 터진다(실측 504편 = 꺼진 게이트).
    **청크 메타에 교정 표식이 없다**는 것도 함께 고정한다 — 넣으면 FR33 `_unchanged`가
    전부 불일치로 보고 전량 재임베딩이 발생한다.
    """
    import corrector
    from kl_indexer import KLIndexer
    out, ch = _fix_channel(tmp_path, monkeypatch, basenames=("V1", "V2"))
    rules = _test_rules(monkeypatch)
    # V1만 교정본을 갖게 한다 (V2는 미교정 — 그래도 색인에 남아야 한다)
    plan = corrector.correct_channel("교정채널", apply=True, rules=rules)
    fx = corrector.fix_dirs("교정채널")
    for key, ext in (("srt", "srt"), ("txt", "txt"), ("changes", "jsonl")):
        (fx[key] / f"V2.{ext}").unlink()
    state = json.loads(fx["state"].read_text(encoding="utf-8"))
    del state["V2"]
    fx["state"].write_text(json.dumps(state), encoding="utf-8")
    corrector._invalidate_state_cache()

    seen = {}
    idx = KLIndexer("교정채널")
    monkeypatch.setattr(idx, "_collection", lambda name: mock.MagicMock())
    monkeypatch.setattr(idx, "embed", lambda docs: [[0.0] for _ in docs])
    monkeypatch.setattr(KLIndexer, "_unchanged", staticmethod(lambda *a: False))
    col = mock.MagicMock()
    monkeypatch.setattr(idx, "_collection", lambda name: col)
    idx.index_subtitles()
    for call in col.upsert.call_args_list:
        seen[call.kwargs["metadatas"][0]["video_id"]] = " ".join(call.kwargs["documents"])
    assert set(seen) == {"vid_V1", "vid_V2"}, "미교정 영상이 색인에서 사라졌다"
    assert "RAG를" in seen["vid_V1"] and "레그를" not in seen["vid_V1"]
    assert "레그를" in seen["vid_V2"], "미교정 영상은 원본 본문이다"
    metas = col.upsert.call_args_list[0].kwargs["metadatas"][0]
    assert not any("correct" in k or "fix" in k for k in metas), \
        "청크 메타에 교정 표식이 들어갔다 — 전량 재임베딩이 발생한다(DQ-68)"


def test_glossary_resolve_three_layers(tmp_path, monkeypatch):
    """ⓕ `resolve` 3층 — `channels`가 `groups`를 **덮고**, 둘 다 없으면 `default`.

    실측 근거: 영향 영상 57편 중 **38편이 무그룹 채널 23개**에 있어 폴더만으로는
    2/3가 사전을 못 받는다. `역배열1`처럼 `common`만인 것이 정상 상태다(빈 사전).
    """
    import glossary
    out = _isolate(tmp_path, monkeypatch)
    reg = ChannelRegistry()
    reg.add("https://youtube.com/@폴더채널")
    reg.set_group("폴더채널", "AI LLM Wiki")
    reg.add("https://youtube.com/@무그룹채널")
    reg.add("https://youtube.com/@주식채널")
    reg.set_group("주식채널", "역배열1")
    reg.add("https://youtube.com/@덮어쓰기채널")
    reg.set_group("덮어쓰기채널", "역배열1")
    _tmp_glossary(tmp_path, monkeypatch, profiles=(
        "default: [common]\n"
        "groups:\n  AI LLM Wiki: [common, ai-llm]\n  역배열1: [common]\n"
        "channels:\n  무그룹채널: [common, ai-llm]\n  덮어쓰기채널: [common, ai-llm]\n"))
    assert glossary.resolve("폴더채널") == ["common", "ai-llm"]      # 폴더 층
    assert glossary.resolve("무그룹채널") == ["common", "ai-llm"]    # 채널 층(무그룹)
    assert glossary.resolve("주식채널") == ["common"]                # 후보 0건 = 빈 사전
    assert glossary.resolve("덮어쓰기채널") == ["common", "ai-llm"]  # 채널이 폴더를 덮는다
    assert glossary.resolve("등록안된채널") == ["common"]            # default
    # `channels.yaml`은 읽기만 한다 — 교정 매핑이 경로 정본을 오염시키지 않는다(DQ-70)
    raw = (tmp_path / "channels.yaml").read_text(encoding="utf-8")
    assert "glossary" not in raw and "ai-llm" not in raw
    # profiles.yaml이 없어도 동작한다 (기본값 `common`)
    (tmp_path / "glossary" / "profiles.yaml").unlink()
    glossary._profile_cache_key = None
    assert glossary.resolve("폴더채널") == ["common"]


def test_channel_subdirs_has_no_fix_key():
    """ⓖ `config.channel_subdirs()`에 `fix` 계열 키가 **없다** (FR40.4·DQ-67 회귀).

    `Extractor.__init__`이 그 딕셔너리를 통째로 `mkdir` 순회하므로(`extractor.py`)
    키를 추가하면 교정과 무관한 116채널 전부에 빈 `fix/`가 생긴다.
    """
    keys = set(config.channel_subdirs("아무채널"))
    assert keys == {"srt", "txt", "desc", "meta", "chroma"}, keys
    ext_src = (Path(__file__).parent.parent / "extractor.py").read_text(encoding="utf-8")
    assert "channel_subdirs" in ext_src and "mkdir" in ext_src
    # 경로 조립은 corrector가 따로 한다 (채널 디렉터리 **안**이므로 FR35 이동에 무영향)
    import corrector
    fx = corrector.fix_dirs("아무채널")
    base = config.channel_dir("아무채널")
    assert fx["base"] == base / "fix"
    assert all(str(p).startswith(str(base)) for p in fx.values())


def test_correction_status_reports_stale_orphan_dead(tmp_path, monkeypatch):
    """ⓗ `status()` — stale · **고아 교정본**(원본 없음) · 죽은 규칙(적용 0건).

    `doctor` 검사를 지금 만들지 않는 대신(FR40.22·DQ-72 — 교정본 0편이라 발견 0건)
    같은 판정을 교정 CLI 안에 둔다.
    """
    import corrector
    out, ch = _fix_channel(tmp_path, monkeypatch, basenames=("V1", "V2"))
    g = _tmp_glossary(tmp_path, monkeypatch, profiles="default: [ai-test]\n")
    import glossary
    corrector.correct_channel("교정채널", apply=True, rules=glossary.load(["ai-test"]))

    st = corrector.status(["교정채널"])
    assert st["corrected"] == 2 and st["stale"] == [] and st["orphans"] == []
    # 죽은 규칙 — `Learnback`은 medium이라 적용 0건이다(적용된 3규칙은 나오지 않는다)
    assert st["dead_rules"] == ["ai-test/Learnback"], st["dead_rules"]

    # 고아 — 원본 삭제 경로가 `fix/`를 지우지 않으면 이렇게 남는다(FR40.17ⓐ의 근거)
    (ch / "srt" / "V2.srt").unlink()
    corrector._invalidate_state_cache()
    st2 = corrector.status(["교정채널"])
    assert [o["basename"] for o in st2["orphans"]] == ["V2"]
    assert st2["corrected"] == 1

    # stale — 원본 재추출
    p = ch / "srt" / "V1.srt"
    p.write_text(p.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    corrector._invalidate_state_cache()
    st3 = corrector.status(["교정채널"])
    assert [s["basename"] for s in st3["stale"]] == ["V1"]
    assert st3["stale"][0]["reason"] == "원본 재추출"

    # `forget_video`(영상 삭제 경로)는 산출물 3종 + 상태 항목을 함께 지운다
    assert corrector.forget_video("교정채널", "V2") == 3
    corrector._invalidate_state_cache()
    assert [o["basename"] for o in corrector.status(["교정채널"])["orphans"]] == []


def test_delete_video_removes_fix_outputs(tmp_path, monkeypatch):
    """FR40.17ⓐ — 영상 삭제(FR21.1)의 파일 열거에 `fix/` 산출물 3종이 들어 있다.

    빠뜨리면 삭제된 영상의 교정본이 **원본 없는 고아**로 남는다. 열거는 서버 코드에
    있으므로(`dashboard/server.py`) 그 경로를 실제로 태워서 확인한다.
    """
    import corrector
    out, ch = _fix_channel(tmp_path, monkeypatch)
    rules = _test_rules(monkeypatch)
    corrector.correct_channel("교정채널", apply=True, rules=rules)
    fx = corrector.fix_dirs("교정채널")
    assert (fx["srt"] / "V1.srt").exists()

    import server
    monkeypatch.setattr(server.MANAGER, "is_busy", lambda: False)
    monkeypatch.setattr(server, "KLIndexer", mock.MagicMock(), raising=False)
    with mock.patch.object(server, "StateManager") as sm:
        sm.return_value = mock.MagicMock()
        with mock.patch("kl_indexer.KLIndexer") as ki:
            ki.return_value = mock.MagicMock()
            res = server.delete_video(server.VideoDeleteRequest(
                channel="교정채널", basename="V1"))
    assert res["deleted"] is True
    for key, ext in (("srt", "srt"), ("txt", "txt"), ("changes", "jsonl")):
        assert not (fx[key] / f"V1.{ext}").exists(), f"고아 {key} 산출물이 남았다"
    assert json.loads(fx["state"].read_text(encoding="utf-8")) == {}


def test_subtitle_endpoint_variant_toggle(tmp_path, monkeypatch):
    """`GET /subtitle?variant=` — 기본 `fix`, `src`로 원본 (FR40.16).

    이 토글은 장식이 아니라 **사람이 오적용을 보는 유일한 창**이다(DQ-62 전례).
    `/export/markdown`이 같은 선택 규칙을 쓰는 것도 함께 고정한다(규칙이 두 곳에
    있으면 한쪽이 stale을 쓴다).
    """
    import corrector
    out, ch = _fix_channel(tmp_path, monkeypatch)
    rules = _test_rules(monkeypatch)
    import server

    got = server.subtitle(channel="교정채널", basename="V1")     # 교정본 없음 → 원본
    assert got["variant"] == "src" and "레그를" in got["text"]

    corrector.correct_channel("교정채널", apply=True, rules=rules)
    fix = server.subtitle(channel="교정채널", basename="V1")
    assert fix["variant"] == "fix" and fix["corrections"] == 9
    assert "RAG를" in fix["text"] and "레그를" not in fix["text"]
    src = server.subtitle(channel="교정채널", basename="V1", variant="src")
    assert src["variant"] == "src" and "레그를" in src["text"]
    # Markdown 내보내기도 같은 규칙을 따른다 (C5 — 기본이 교정본이다)
    md = server.export_markdown(channel="교정채널", basename="V1")
    assert "RAG를" in md["markdown"]
    md_src = server.export_markdown(channel="교정채널", basename="V1", variant="src")
    assert "레그를" in md_src["markdown"]
    # `/videos`가 배지 필드를 싣는다 (meta 스키마 변경 없이 fix/state.json에서 읽는다)
    vids = server.videos(channel="교정채널")["videos"]
    assert vids[0]["corrected"] is True and vids[0]["corrections"] == 9
    assert vids[0]["correction_stale"] is False


def test_frontend_consumes_correction_shape():
    """프론트가 서버 응답 키를 실제로 읽는가 (FR40.16 — 배지·토글).

    `note`·`tickers`·`modified_date`가 "읽는 곳이 없어 죽은 필드"였던 전례(DQ-62)
    때문에 소비 UI가 없으면 기능이 아니다.
    """
    html = (Path(__file__).parent.parent / "dashboard" / "index.html").read_text(
        encoding="utf-8")
    for token in ("fmtCorrection(v)", "correctionTitle(v)", "v.corrected",
                  "v.corrections", "v.correction_stale", "libDetailVariant",
                  "variant=${libDetailVariant}", "class=\"fixmark"):
        assert token in html, f"소비 UI 조각 누락: {token}"
    render = html.split("function renderLibList")[1].split("\nfunction ")[0]
    assert "fmtCorrection(v)" in render, "라이브러리 행에 교정 배지가 없다"
    kl = (Path(__file__).parent.parent / "kl_query.py").read_text(encoding="utf-8")
    for key in ('"corrected"', '"corrections"', '"correction_stale"'):
        assert key in kl, f"서버 응답 키 누락: {key}"


# ════════════════════════════════════════════════════════════════════════════
# V-U41 — 자동 자막 원어 트랙(`-orig`) 우선 (FR13.8 · FR1.2, DQ-75)
#
# 2026-12-12 실측: yt-dlp가 `automatic_captions["ko"]`에 **번역 트랙**(`tlang=ko`)을,
# 원본은 `ko-orig`에 둔다. YouTube는 번역 트랙 요청에만 즉시 429를 내므로(yt-dlp#13831)
# 한국어 영상인데도 매 요청이 429였다 — 같은 쿠키·IP로 `ko-orig`는 200. 이 절은 그 선택
# 순서를 고정한다: 수동(lang→en) → `<lang>-orig`(ko→en) → 어느 `*-orig` → 번역(최후).
# ════════════════════════════════════════════════════════════════════════════
def _pick(info, lang="ko"):
    import extractor as ex
    stub = ex.Extractor.__new__(ex.Extractor)   # __init__ 생략(디렉터리·레지스트리 불필요)
    stub.lang = lang
    return stub._pick_subtitle(info)


def _track(url):
    return [{"ext": "json3", "url": url + "&fmt=json3"}, {"ext": "vtt", "url": url + "&fmt=vtt"}]


_TRANSLATED_KO = "https://yt/api/timedtext?v=x&lang=en&tlang=ko"
_ORIG_KO = "https://yt/api/timedtext?v=x&lang=ko&kind=asr"
_ORIG_EN = "https://yt/api/timedtext?v=x&lang=en&kind=asr"
_ORIG_JA = "https://yt/api/timedtext?v=x&lang=ja&kind=asr"


def test_pick_subtitle_prefers_orig_over_translated_same_lang():
    """ⓐ `ko`·`ko-orig`가 함께 있으면 **원본**(`tlang` 없음)을 고른다 — 이 항목이 결함의 재현이다."""
    info = {"subtitles": {}, "automatic_captions": {
        "ko": _track(_TRANSLATED_KO), "ko-orig": _track(_ORIG_KO), "en": _track("https://yt/x?tlang=en")}}
    url, kind = _pick(info)
    assert kind == "auto" and url == _ORIG_KO + "&fmt=vtt"
    assert "tlang=" not in url


def test_pick_subtitle_manual_still_first():
    """ⓑ 수동 자막 우선 규칙(FR1.2)은 그대로 — 원본 자동 자막이 있어도 수동이 이긴다."""
    info = {"subtitles": {"ko": _track("https://yt/manual-ko")},
            "automatic_captions": {"ko-orig": _track(_ORIG_KO), "ko": _track(_TRANSLATED_KO)}}
    assert _pick(info) == ("https://yt/manual-ko&fmt=vtt", "manual")
    # 수동 폴백 언어(en)도 원본 자동 자막보다 먼저
    info["subtitles"] = {"en": _track("https://yt/manual-en")}
    assert _pick(info) == ("https://yt/manual-en&fmt=vtt", "manual")


def test_pick_subtitle_fallback_lang_orig_before_other_orig():
    """ⓒ `ko-orig`가 없으면 `en-orig`, 그것도 없으면 **어느 원어든** 원본(결정적 순서)."""
    info = {"subtitles": {}, "automatic_captions": {
        "ja-orig": _track(_ORIG_JA), "en-orig": _track(_ORIG_EN), "ko": _track(_TRANSLATED_KO)}}
    assert _pick(info) == (_ORIG_EN + "&fmt=vtt", "auto")
    del info["automatic_captions"]["en-orig"]
    assert _pick(info) == (_ORIG_JA + "&fmt=vtt", "auto"), "원어 불문 원본이 번역보다 먼저(DQ-75)"


def test_pick_subtitle_translated_is_last_resort_and_none():
    """ⓓ `-orig` 키가 전혀 없는 응답(구형 yt-dlp)은 기존처럼 `ko`→`en` — 호환 유지. 아무것도 없으면 none."""
    info = {"subtitles": {}, "automatic_captions": {"en": _track("https://yt/en-only")}}
    assert _pick(info) == ("https://yt/en-only&fmt=vtt", "auto")
    assert _pick({"subtitles": {}, "automatic_captions": {}}) == (None, "none")
    assert _pick({}) == (None, "none"), "키 자체가 없어도(None 포함) 예외 없이 none"
    assert _pick({"subtitles": None, "automatic_captions": None}) == (None, "none")


def test_pick_subtitle_live_shape_from_measurement():
    """ⓔ 실측 응답 모양 고정 — `ko` URL에는 `tlang=`이 있고 `ko-orig`에는 없다는 전제를 테스트가 들고 있는다.

    이 전제가 깨지면(yt-dlp가 키 규약을 또 바꾸면) 선택 규칙도 다시 봐야 하므로, 전제를 코드가 아니라
    테스트에 적는다. `docs: _workspace/55_fr13_8_spec.md`.
    """
    assert "tlang=ko" in _TRANSLATED_KO and "tlang=" not in _ORIG_KO


# ════════════════════════════════════════════════════════════════════════════
# V-U42 — 턴보 전사 병합 핵심 결정성 (FR42.6~42.11·42.13, DQ-77~79·81)
#
# LLM은 mock이다 — 결정적 부분(정렬·선별·숫자·검증·회로차단·상태)이 이 테스트의 대상이고
# LLM 응답은 "줄 수가 맞는 문자열 배열"이라는 계약만 지키면 된다(어긋나면 kept).
# ════════════════════════════════════════════════════════════════════════════
def _srt(cues):
    """[(start, end, text)] → SRT (초 단위)."""
    import transcriber as tr
    return "\n".join(f"{i}\n{tr._srt_ts(s)} --> {tr._srt_ts(e)}\n{t}\n"
                     for i, (s, e, t) in enumerate(cues, 1))


class _FakeLLM:
    """`client.beta.messages.create` 흉내 — `answer(items)`로 스팬별 줄 배열을 돌려준다."""
    def __init__(self, answer, refusal=False):
        self.calls = []
        self._answer, self._refusal = answer, refusal
        self.beta = mock.MagicMock()
        self.beta.messages.create.side_effect = self._create
        self.messages = self.beta.messages

    def _create(self, **kw):
        self.calls.append(kw)
        prompt = kw["messages"][0]["content"]
        ids = [int(x) for x in re.findall(r"### 스팬 (\d+)", prompt)]
        resp = mock.MagicMock()
        resp.stop_reason = "refusal" if self._refusal else "end_turn"
        body = {"spans": [{"id": i, "lines": self._answer(i)} for i in ids if self._answer(i) is not None]}
        resp.content = [mock.MagicMock(type="text", text=json.dumps(body, ensure_ascii=False))]
        return resp


def test_merge_align_spans_sync_cap_and_coverage():
    """ⓐ 시간 동기 스팬 — 세그먼트는 정확히 한 스팬에, 끝 시각 동기에서 닫히고, 상한 8큐에서 강제로 닫힌다."""
    import merger, corrector
    base = corrector.parse_cues(_srt([(i * 2, i * 2 + 2, f"큐{i}") for i in range(12)]))   # 0~24초
    # 전사: 0~4 / 4~6 / 6~24(긴 세그먼트 1개 — 동기 불가 → 상한에서 강제 종료)
    segs = [{"start": 0.0, "end": 4.0, "text": "A"}, {"start": 4.0, "end": 6.0, "text": "B"},
            {"start": 6.0, "end": 24.0, "text": "C"}]
    spans = merger.align_spans(base, segs)
    assert spans[0]["cues"] == [0, 1] and spans[0]["turbo"] == "A", "0~4초 동기"
    assert spans[1]["cues"] == [2] and spans[1]["turbo"] == "B"
    # 긴 세그먼트는 중점(15초)이 지나는 스팬에 1회만 들어간다
    turbo_texts = [sp["turbo"] for sp in spans]
    assert turbo_texts.count("C") == 1 and sum(1 for t in turbo_texts if "C" in t) == 1
    assert all(len(sp["cues"]) <= merger.SPAN_MAX_CUES for sp in spans)
    assert sorted(i for sp in spans for i in sp["cues"]) == list(range(12)), "모든 큐가 정확히 한 스팬에"
    assert 0.99 <= merger.coverage(spans) <= 1.0
    # 커버리지 — 전사가 거의 없으면 낮다
    assert merger.coverage(merger.align_spans(base, segs[:1])) < merger.COVERAGE_MIN


def test_merge_prefilter_kept_rule_llm(monkeypatch):
    """ⓑ 동일·유사·공백부호 차이는 kept ⓒ 사전 규칙 + 전사에 canonical → rule(조사 보존) · 나머지 llm."""
    import merger
    rules = _test_rules(monkeypatch)
    mk = lambda base, turbo: {"cues": [0], "start": 0, "end": 2, "base": [base], "turbo": turbo, "turbo_dur": 2}
    assert merger.prefilter(mk("안녕하세요 오늘은", "안녕하세요, 오늘은."), rules)["decision"] == "kept"
    assert merger.prefilter(mk("&gt;&gt; 텔레그램으로 보냈어요", "텔레그램으로 보냈어요"), rules)["decision"] == "kept"
    assert merger.prefilter(mk("아무 말", ""), rules) == {"decision": "kept", "reason": "no_turbo"}
    r = merger.prefilter(mk("에이전틱 레그를 쓰면 좋습니다", "에이전틱 RAG를 쓰면 좋습니다"), rules)
    assert r["decision"] == "rule" and r["lines"] == ["에이전틱 RAG를 쓰면 좋습니다"]
    assert r["rules"] == ["ai-test/RAG"]
    # 규칙은 나지만 전사에 canonical이 없으면 LLM 후보 (전사가 근거가 못 된다)
    assert merger.prefilter(mk("에이전틱 레그를 쓰면", "에이전틱 다리를 쓰면"), rules)["decision"] == "llm"
    assert merger.prefilter(mk("완전히 다른 문장입니다", "전혀 상이한 내용이군요"), rules)["decision"] == "llm"


def test_merge_text_numbers_llm_verify_and_rejects(monkeypatch):
    """ⓓ 숫자 충돌은 LLM 결과를 덮고 양쪽 표기 ⓔ 줄 길이·숫자 추가 위반 큐 원복 ⓕ 커버리지·원복 비율 회로차단
    ⓖ LLM 줄 수 불일치·refusal·키 없음은 kept."""
    import merger
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    base = _srt([(0, 2, "삼성전자 주가가 오만원입니다"),      # 0: 숫자 충돌(전사 5만) → both
                 (2, 4, "코스피는 삼천을 넘었어요"),          # 1: LLM 수정 대상
                 (4, 6, "오늘 날씨가 좋네요"),                # 2: 동일 → kept
                 (6, 8, "짧다")])                             # 3: LLM이 과도하게 늘림 → reverted
    turbo = _srt([(0, 2, "삼성전자 주가가 5만원입니다"), (2, 4, "코스피는 3000을 넘었어요"),
                  (4, 6, "오늘 날씨가 좋네요"), (6, 8, "짧다 짧다")])
    answers = {1: ["코스피는 3000을 넘었어요"],                       # 숫자 추가 → 숫자 집합은 전사 ⊆ 허용이지만
               3: ["짧다 라고 했는데 아주아주아주 길게 늘어난 줄입니다"]}   # 길이 위반 → reverted
    fake = _FakeLLM(lambda i: answers.get(i))
    res = merger.merge_text(base, turbo, rules=(), use_llm=True, llm_client=fake)
    assert res["rejected"] is None and len(fake.calls) == 1
    out = {sp["cues"][0]: sp for sp in res["spans"]}
    # ⓓ 스팬0: 골격 유지 + 양쪽 표기 (LLM에 보내지도 않았어도 숫자는 결정적)
    assert out[0]["decision"] == "both" and out[0]["result"][0].startswith("삼성전자 주가가 오만원입니다")
    assert "⟦전사: 5⟧" in out[0]["result"][0]
    # 스팬1: 숫자 집합 골격 {} vs 전사 {3000} 충돌 → LLM 결과를 덮고 both
    assert out[1]["decision"] == "both" and "⟦전사: 3000⟧" in out[1]["result"][0]
    assert out[2]["decision"] == "kept"
    assert out[3]["decision"] == "reverted" and out[3]["reason"] == "length" and out[3]["result"] == ["짧다"]
    s = res["summary"]
    assert (s["kept"], s["both"], s["reverted"], s["llm"]) == (1, 2, 1, 0)
    # 큐 수·타임스탬프 불변
    import corrector
    o, n = corrector.parse_cues(base), corrector.parse_cues(res["srt"])
    assert [c.time for c in o] == [c.time for c in n] and len(o) == len(n) == 4

    # ⓖ 줄 수 불일치 → kept(llm_unanswered) · refusal → kept · 키 없음 → 호출 0회 + unjudged
    bad = _FakeLLM(lambda i: ["한 줄", "두 줄"])
    base2 = _srt([(0, 2, "완전히 다른 문장입니다")]); turbo2 = _srt([(0, 2, "전혀 상이한 내용이군요")])
    r2 = merger.merge_text(base2, turbo2, use_llm=True, llm_client=bad)
    assert r2["spans"][0]["decision"] == "kept" and r2["spans"][0]["reason"] == "llm_unanswered"
    r3 = merger.merge_text(base2, turbo2, use_llm=True, llm_client=_FakeLLM(lambda i: ["x"], refusal=True))
    assert r3["spans"][0]["decision"] == "kept"
    r4 = merger.merge_text(base2, turbo2, use_llm=True, llm_client=None)       # 키 없음
    assert r4["spans"][0]["reason"] == "no_llm" and r4["summary"]["unjudged"] == 1
    assert merger.llm_available() is False

    # ⓕ 커버리지 미달 → rejected(산출 없음)
    r5 = merger.merge_text(base, _srt([(0, 0.5, "삼성")]), use_llm=False)
    assert r5["rejected"].startswith("coverage") and r5["srt"] is None
    # 원복 비율 초과 → rejected (LLM이 모든 줄을 길게 늘인 경우)
    long = _FakeLLM(lambda i: ["아주아주아주아주아주아주아주아주아주 길게 늘어난 줄입니다 정말로요"])
    b6 = _srt([(0, 2, "가나다"), (2, 4, "라마바")]); t6 = _srt([(0, 2, "하하하"), (2, 4, "호호호")])
    r6 = merger.merge_text(b6, t6, use_llm=True, llm_client=long)
    assert r6["rejected"].startswith("reverted")


def test_merge_video_outputs_state_stale_forget(tmp_path, monkeypatch):
    """ⓗ `merge/` 5종 생성 · 원본·교정본 불변 · state/video_status · stale은 배지만(경로는 유지) · forget."""
    import merger, corrector
    out, ch = _fix_channel(tmp_path, monkeypatch, name="병합채널", basenames=("V1",))
    merger._invalidate_state_cache()
    rules = _test_rules(monkeypatch)
    base_srt = (ch / "srt" / "V1.srt").read_text(encoding="utf-8")
    # 전사 = 골격과 동일(큐 타이밍 그대로) + 큐3의 `레그`를 RAG로 — rule 스팬 1개가 나야 한다
    import transcriber as tr
    cues = su.parse_srt(base_srt)
    turbo = _srt([(s, e, t.replace("에이전틱 레그를", "에이전틱 RAG를").replace("&gt;&gt; ", "").replace("[음악] ", ""))
                  for s, e, t in cues])
    before = _digest(sorted((ch / "srt").glob("*")) + sorted((ch / "txt").glob("*")))
    entry = merger.merge_video("병합채널", "V1", turbo, rules=rules, use_llm=False, model_name="ggml-large-v3-turbo")
    assert entry.get("rejected") is None and entry["base_variant"] == "src"
    assert entry["rule"] >= 1 and entry["model"] == "ggml-large-v3-turbo" and entry["llm_model"] is None
    md = merger.merge_dirs("병합채널")
    for key, ext in (("srt", "srt"), ("txt", "txt"), ("changes", "json"), ("turbo", "srt")):
        assert (md[key] / f"V1.{ext}").exists(), key
    assert md["state"].exists()
    assert _digest(sorted((ch / "srt").glob("*")) + sorted((ch / "txt").glob("*"))) == before, "원본 불변"
    assert "RAG를" in (md["txt"] / "V1.txt").read_text(encoding="utf-8")
    assert merger.pick_merge("병합채널", "V1", kind="txt") == md["txt"] / "V1.txt"
    st = merger.video_status("병합채널")["V1"]
    assert st["merged"] is True and st["changes"] >= 1 and st["stale"] is False
    assert merger.has_fresh_merge("병합채널", "V1") is True
    # 골격이 바뀌면(재추출) stale — 하지만 경로는 여전히 돌려준다(DQ-81), 선정에서는 다시 대상
    (ch / "srt" / "V1.srt").write_text(base_srt + "\n99\n00:09:00,000 --> 00:09:01,000\n추가\n", encoding="utf-8")
    assert merger.video_status("병합채널")["V1"]["stale"] is True
    assert merger.pick_merge("병합채널", "V1") is not None
    assert merger.has_fresh_merge("병합채널", "V1") is False
    # 거부 기록은 "다시 대상이 되지 않는다"
    merger._write_state(md["state"], {"V1": {"rejected": "coverage 0.1", "base_sha": "x"}})
    assert merger.has_fresh_merge("병합채널", "V1") is True and merger.video_status("병합채널") == {}
    assert merger.pick_merge("병합채널", "V1") is None
    # forget — 파일 4종 + state 항목
    merger._write_state(md["state"], {"V1": entry})
    assert merger.forget_video("병합채널", "V1") == 4
    assert merger.load_state("병합채널") == {} and not (md["srt"] / "V1.srt").exists()
    # 사전 규칙이 교정본(fix)을 만든 뒤에는 골격이 교정본이다 (DQ-77)
    (ch / "srt" / "V1.srt").write_text(base_srt, encoding="utf-8")
    corrector._invalidate_state_cache(); corrector._rules_cache.clear()
    corrector.correct_channel("병합채널", apply=True, rules=rules)
    e2 = merger.merge_video("병합채널", "V1", turbo, rules=rules, use_llm=False)
    assert e2["base_variant"] == "fix"


# ════════════════════════════════════════════════════════════════════════════
# V-U43 — 턴보 run prepare / ingest (FR42.2~42.5·42.16, DQ-76)
# ════════════════════════════════════════════════════════════════════════════
def _turbo_channel(tmp_path, monkeypatch):
    """채널 1개: A=무자막(none) · B=auto(병합 대상) · C=manual(기본 제외) · D=auto+신선한 병합본."""
    import merger
    out = _isolate(tmp_path, monkeypatch)
    merger._invalidate_state_cache()
    reg = ChannelRegistry()
    reg.add("https://www.youtube.com/@turbo채널")
    ch = out / "turbo채널"
    for sub in ("srt", "txt", "meta"):
        (ch / sub).mkdir(parents=True, exist_ok=True)
    st = StateManager("turbo채널")
    srt = _srt([(0, 2, "안녕하세요 오늘은 레그 이야기"), (2, 4, "삼천 포인트를 넘었습니다")])
    for vid, sub, date in (("VIDB0000001", "auto", "20260103"), ("VIDC0000001", "manual", "20260102"),
                           ("VIDD0000001", "auto", "20260101")):
        b = f"{date}_{vid}"
        (ch / "srt" / f"{b}.srt").write_text(srt, encoding="utf-8")
        (ch / "txt" / f"{b}.txt").write_text(su.srt_to_txt(srt), encoding="utf-8")
        (ch / "meta" / f"{b}.json").write_text(json.dumps({"id": vid, "title": vid, "upload_date": date,
                                                            "sub_type": sub}), encoding="utf-8")
        st.state[vid] = {"upload_date": date, "modified_date": None, "sub_type": sub,
                         "extracted_at": "2026-12-01T00:00:00", "basename": b}
    st.state["VIDA0000001"] = {"upload_date": "20260104", "modified_date": None, "sub_type": "none",
                               "extracted_at": "2026-12-01T00:00:00", "basename": ""}
    st.save()
    md = merger.merge_dirs("turbo채널")
    merger._write_state(md["state"], {"20260101_VIDD0000001": {
        "engine": "turbo", "base_sha": merger.sha256_text(srt), "rule": 1, "llm": 0, "both": 0}})
    return out, ch, reg


def test_turbo_select_targets(tmp_path, monkeypatch):
    """ⓐ none→primary · auto 중 병합본 없음→merge · manual 제외 · 신선한 병합본 제외 · 최신순·limit · --video는 manual 포함."""
    import transcriber as tr
    out, ch, reg = _turbo_channel(tmp_path, monkeypatch)
    got = tr.select_targets(reg.get("turbo채널"))
    assert got == [{"vid": "VIDA0000001", "basename": None, "mode": "primary"},
                   {"vid": "VIDB0000001", "basename": "20260103_VIDB0000001", "mode": "merge"}]
    assert tr.select_targets(reg.get("turbo채널"), limit=1) == got[:1]
    v = tr.select_targets(reg.get("turbo채널"), videos=["VIDC0000001", "NOPE0000001"])
    assert v == [{"vid": "VIDC0000001", "basename": "20260102_VIDC0000001", "mode": "merge"}]


def test_turbo_prepare_and_ingest(tmp_path, monkeypatch):
    """ⓑ prepare: wav·info.json(formats 제거)·manifest(prompt=사전 용어) ⓒ ingest: primary=FR30 산출 · merge=merge/ + 원본 불변
    ⓓ 호스트 실패 항목 건너뜀(run 유지) ⓔ 성공 run 삭제 / --keep-run 유지."""
    import transcriber as tr, merger
    out, ch, reg = _turbo_channel(tmp_path, monkeypatch)
    rules = _test_rules(monkeypatch)                      # glossary → 픽스처 (prompt에 RAG·Harness·DEER)
    monkeypatch.setattr(tr.time, "sleep", lambda s: None)
    infos = {"VIDA0000001": dict(_ORIGIN_INFO, id="VIDA0000001", title="무자막 영상", upload_date="20260104",
                                 formats=[{"url": "x"}], thumbnails=[1], automatic_captions={"ko": []}),
             "VIDB0000001": dict(_ORIGIN_INFO, id="VIDB0000001", title="VIDB0000001", upload_date="20260103")}

    def fake_dl(self, vid, tmpdir):
        p = Path(tmpdir) / f"{vid}.m4a"; p.write_bytes(b"audio")
        return p, infos[vid]
    monkeypatch.setattr(tr.Transcriber, "_download_audio", fake_dl)
    monkeypatch.setattr(tr, "_to_wav16k", lambda src, dst: dst.write_bytes(b"RIFF" + src.read_bytes()))

    res = tr.prepare_run(reg, ["turbo채널"], run_id="20261226-000000")
    run_dir = tr.turbo_root() / "20261226-000000"
    assert res["items"] == 2 and run_dir == out / ".turbo" / "20261226-000000"
    man = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert [it["mode"] for it in man["items"]] == ["primary", "merge"]
    assert all((run_dir / it["wav"]).exists() and (run_dir / it["info"]).exists() for it in man["items"])
    info_a = json.loads((run_dir / "VIDA0000001.info.json").read_text(encoding="utf-8"))
    assert "formats" not in info_a and "automatic_captions" not in info_a and info_a["title"] == "무자막 영상"
    assert man["items"][0]["prompt"] == "DEER, Harness, Learnback, RAG"       # corrector.fixed_terms(규칙 canonical 정렬)
    assert man["items"][1]["basename"] == "20260103_VIDB0000001" and man["items"][0]["lang"] == "ko"

    # 호스트 결과 흉내 — B는 성공, A는 실패(결과 없음)
    (run_dir / "VIDB0000001.srt").write_text(
        _srt([(0, 2, "안녕하세요 오늘은 RAG 이야기"), (2, 4, "3000 포인트를 넘었습니다")]), encoding="utf-8")
    (run_dir / "VIDB0000001.json").write_text(json.dumps({"params": {"model": "/m/ggml-large-v3-turbo.bin"}}), encoding="utf-8")
    (run_dir / "host_result.json").write_text(json.dumps({"VIDB0000001": {"ok": True}, "VIDA0000001": {"ok": False}}), encoding="utf-8")
    before = _digest(sorted((ch / "srt").glob("*")) + sorted((ch / "txt").glob("*")))
    stats = tr.ingest_run(reg, "20261226-000000", use_llm=False)
    assert stats == {"primary": 0, "merged": 1, "rejected": 0, "skipped": 1, "error": 0, "total": 2}
    assert run_dir.exists(), "실패 항목이 있으면 run 유지(재개용)"
    md = merger.merge_dirs("turbo채널")
    assert (md["srt"] / "20260103_VIDB0000001.srt").exists()
    merged = (md["txt"] / "20260103_VIDB0000001.txt").read_text(encoding="utf-8")
    assert "RAG" in merged and "⟦전사: 3000⟧" in merged, "규칙 스팬 + 숫자 양쪽 표기"
    assert merger.load_state("turbo채널")["20260103_VIDB0000001"]["model"] == "ggml-large-v3-turbo"
    assert _digest(sorted((ch / "srt").glob("*")) + sorted((ch / "txt").glob("*"))) == before, "원본 불변"

    # A도 전사 결과가 생기면(재개) primary 저장 — FR30과 동일 산출
    (run_dir / "VIDA0000001.srt").write_text(_srt([(0, 2, "전사 문장")]), encoding="utf-8")
    (run_dir / "host_result.json").write_text(json.dumps({"VIDB0000001": {"ok": True}, "VIDA0000001": {"ok": True}}), encoding="utf-8")
    stats2 = tr.ingest_run(reg, "20261226-000000", use_llm=False, keep_run=True)
    assert stats2["primary"] == 1 and stats2["skipped"] == 0 and run_dir.exists(), "--keep-run"
    b = su.make_basename("20260104", "무자막 영상")
    meta = json.loads((ch / "meta" / f"{b}.json").read_text(encoding="utf-8"))
    assert meta["sub_type"] == "whisper" and meta["origin"][0]["kind"] == "transcribe"
    assert StateManager("turbo채널").state["VIDA0000001"]["sub_type"] == "whisper"
    assert (ch / "srt" / f"{b}.srt").exists() and (ch / "txt" / f"{b}.txt").exists()
    log_rows = (ch / "extract_log.csv").read_text(encoding="utf-8-sig")
    assert "transcribe:turbo" in log_rows and "merge:turbo" in log_rows
    stats3 = tr.ingest_run(reg, "20261226-000000", use_llm=False)
    assert not run_dir.exists(), "전부 성공하면 run 삭제"
    # 다음 선정에서 A·B는 빠진다(A는 whisper라 병합 대상이지만 D처럼 신선한 병합본은 없다 → merge 후보)
    nxt = tr.select_targets(reg.get("turbo채널"))
    assert [t["vid"] for t in nxt] == ["VIDA0000001"] and nxt[0]["mode"] == "merge"


# ════════════════════════════════════════════════════════════════════════════
# V-U44 — 병합본 소비 · 삭제 정합 (FR42.14~42.15, DQ-80)
# ════════════════════════════════════════════════════════════════════════════
def test_merge_consumption_and_delete(tmp_path, monkeypatch):
    """`/videos` 필드 · `/subtitle?variant=merge`(없으면 fix 규칙 폴백, variant는 실제 값) · Markdown · 삭제가 merge/ 정리."""
    pytest.importorskip("fastapi")
    import merger, corrector
    from kl_query import KLQuery
    out, ch = _fix_channel(tmp_path, monkeypatch, name="소비채널", basenames=("V1", "V2"))
    merger._invalidate_state_cache()
    import server
    vids = {v["basename"]: v for v in KLQuery("소비채널").list_videos()}
    assert vids["V1"]["merged"] is False and vids["V1"]["merge_changes"] == 0 and vids["V1"]["merge_stale"] is False
    got = server.subtitle(channel="소비채널", basename="V1", variant="merge")
    assert got["variant"] == "src", "병합본 없음 → fix 규칙 폴백(교정본도 없으니 원본)"

    base_srt = (ch / "srt" / "V1.srt").read_text(encoding="utf-8")
    turbo = _srt([(s, e, t.replace("에이전틱 레그를", "에이전틱 RAG를")) for s, e, t in su.parse_srt(base_srt)])
    merger.merge_video("소비채널", "V1", turbo, rules=_test_rules(monkeypatch), use_llm=False)
    vids = {v["basename"]: v for v in KLQuery("소비채널").list_videos()}
    assert vids["V1"]["merged"] is True and vids["V1"]["merge_changes"] >= 1 and vids["V2"]["merged"] is False
    m = server.subtitle(channel="소비채널", basename="V1", variant="merge")
    assert m["variant"] == "merge" and "RAG를" in m["text"] and m["merge_changes"] >= 1 and m["corrections"] == 0
    assert server.subtitle(channel="소비채널", basename="V1")["variant"] == "src", "기본은 바뀌지 않는다(열람 전용)"
    md = server.export_markdown(channel="소비채널", basename="V1", variant="merge")
    assert "RAG를" in md["markdown"]
    # 인덱서 소스 선택은 무변경 — 병합본을 글롭하거나 읽지 않는다 (DQ-80)
    src = (Path(__file__).parent.parent / "kl_indexer.py").read_text(encoding="utf-8")
    assert "merger" not in src and "pick_merge" not in src

    # 삭제 — merge/ 4파일 + state 항목까지
    from fastapi.testclient import TestClient
    import kl_indexer
    monkeypatch.setattr(kl_indexer.KLIndexer, "delete_video", lambda self, vid: None)
    monkeypatch.setattr(server.MANAGER, "is_busy", lambda: False)
    client = TestClient(server.app)
    r = client.post("/videos/delete", json={"channel": "소비채널", "basename": "V1"})
    assert r.status_code == 200, r.text
    mdirs = merger.merge_dirs("소비채널")
    assert not (mdirs["srt"] / "V1.srt").exists() and not (mdirs["turbo"] / "V1.srt").exists()
    assert merger.load_state("소비채널") == {}


def test_frontend_consumes_merge_shape():
    """프론트가 병합 응답 키를 실제로 읽는가 (FR42.14 — 배지·3상태 토글). DQ-62 교훈."""
    html = (Path(__file__).parent.parent / "dashboard" / "index.html").read_text(encoding="utf-8")
    for token in ("fmtMerge(v)", "mergeTitle(v)", "v.merged", "v.merge_changes", "v.merge_stale",
                  "nextVariant(", "merge_changes }", "class=\"mergemark", "VARIANT_LABEL[nxt]"):
        assert token in html, f"소비 UI 조각 누락: {token}"
    render = html.split("function renderLibList")[1].split("\nfunction ")[0]
    assert "fmtMerge(v)" in render, "라이브러리 행에 병합 배지가 없다"
    kl = (Path(__file__).parent.parent / "kl_query.py").read_text(encoding="utf-8")
    for key in ('"merged"', '"merge_changes"', '"merge_stale"'):
        assert key in kl, f"서버 응답 키 누락: {key}"


# ════════════════════════════════════════════════════════════════════════════
# V-U45 — 빈약 자동 자막 → 1차 자막 교체 (FR42.17, DQ-83)
# ════════════════════════════════════════════════════════════════════════════
def _sparse_channel(tmp_path, monkeypatch):
    """채널 1개(영상 길이 60분): S=auto 빈약(영어 오인식 3큐) · E=auto 0바이트 · N=auto 정상 밀도
    · M=manual 빈약(제외) · U=auto 빈약이지만 duration 모름(판정 불가)."""
    import merger
    out = _isolate(tmp_path, monkeypatch)
    merger._invalidate_state_cache()
    reg = ChannelRegistry()
    reg.add("https://www.youtube.com/@빈약채널")
    ch = out / "빈약채널"
    for sub in ("srt", "txt", "meta"):
        (ch / sub).mkdir(parents=True, exist_ok=True)
    st = StateManager("빈약채널")
    garbage = _srt([(480, 520, "[snorts] So happy"), (556, 561, "Trust me,"), (900, 910, "Okay.")])
    dense = _srt([(i * 3, i * 3 + 3, "오늘 시장은 삼천 포인트를 넘었습니다 " * 2) for i in range(120)])
    rows = (("VIDS0000001", "auto", "20260105", garbage, 3600),
            ("VIDE0000001", "auto", "20260104", "", 3600),
            ("VIDN0000001", "auto", "20260103", dense, 3600),
            ("VIDM0000001", "manual", "20260102", garbage, 3600),
            ("VIDU0000001", "auto", "20260101", garbage, None))
    for vid, sub, date, srt, dur in rows:
        b = f"{date}_{vid}"
        (ch / "srt" / f"{b}.srt").write_text(srt, encoding="utf-8")
        (ch / "txt" / f"{b}.txt").write_text(su.srt_to_txt(srt) if srt else "", encoding="utf-8")
        meta = {"id": vid, "title": vid, "upload_date": date, "sub_type": sub,
                "playlists": ["라이브 모음"], "content_type": "live",
                "origin": [{"kind": "video", "at": "2026-12-01T00:00:00"}]}
        if dur is not None:
            meta["duration"] = dur
        (ch / "meta" / f"{b}.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        st.state[vid] = {"upload_date": date, "modified_date": None, "sub_type": sub,
                         "extracted_at": "2026-12-01T00:00:00", "basename": b}
    st.save()
    return out, ch, reg, garbage


def test_sparse_auto_density_rule(tmp_path, monkeypatch):
    """ⓐ 밀도 = 공백 제외 글자 ÷ 분 · 길이 모르면 None ⓑ auto만·임계 미만만 빈약 · 0바이트도 빈약
    · manual·길이 미상·정상 밀도는 아님 ⓒ 임계값은 config 한 곳."""
    import transcriber as tr
    out, ch, reg, garbage = _sparse_channel(tmp_path, monkeypatch)
    assert tr.caption_cpm(_srt([(0, 2, "가 나 다"), (2, 4, "abc")]), 120) == 3.0
    assert tr.caption_cpm("", 600) == 0.0
    assert tr.caption_cpm(garbage, None) is None and tr.caption_cpm(garbage, 0) is None
    state = StateManager("빈약채널").state
    got = {vid[:4]: tr.is_sparse_auto("빈약채널", st) for vid, st in state.items()}
    assert got == {"VIDS": True, "VIDE": True, "VIDN": False, "VIDM": False, "VIDU": False}
    assert not tr.is_sparse_auto("빈약채널", {"sub_type": "auto", "basename": "없는파일"})
    assert not tr.is_sparse_auto("빈약채널", None)
    monkeypatch.setattr(config, "SPARSE_AUTO_CPM", 10_000)       # 임계값을 올리면 정상 밀도도 걸린다
    assert tr.is_sparse_auto("빈약채널", state["VIDN0000001"])
    assert not tr.is_sparse_auto("빈약채널", state["VIDM0000001"]), "manual은 임계값과 무관하게 제외"


def test_sparse_auto_becomes_primary(tmp_path, monkeypatch):
    """ⓓ 선정: 빈약 auto → primary(basename 유지) · --video도 동일 ⓔ ingest: 원본은 auto_orig/로 보존,
    srt/·txt/는 전사로 교체, meta `whisper`(재생목록·유형·출처 보존), 낡은 병합본 정리, 로그 표식
    ⓕ 교체 후에는 더 이상 빈약이 아니다 ⓖ 삭제 경로가 auto_orig/를 정리한다."""
    import transcriber as tr, merger
    out, ch, reg, garbage = _sparse_channel(tmp_path, monkeypatch)
    _test_rules(monkeypatch)
    monkeypatch.setattr(tr.time, "sleep", lambda s: None)
    cfg = reg.get("빈약채널")
    got = tr.select_targets(cfg)
    assert [(t["vid"][:4], t["mode"]) for t in got] == [
        ("VIDS", "primary"), ("VIDE", "primary"), ("VIDN", "merge"), ("VIDU", "merge")]
    assert got[0]["basename"] == "20260105_VIDS0000001", "교체는 기존 basename을 지킨다"
    assert tr.select_targets(cfg, videos=["VIDS0000001", "VIDN0000001"]) == [
        {"vid": "VIDS0000001", "basename": "20260105_VIDS0000001", "mode": "primary"},
        {"vid": "VIDN0000001", "basename": "20260103_VIDN0000001", "mode": "merge"}]

    b = "20260105_VIDS0000001"
    md = merger.merge_dirs("빈약채널")                            # 빈약 골격으로 만든 낡은 병합본
    for key, ext in (("srt", "srt"), ("txt", "txt"), ("changes", "json"), ("turbo", "srt")):
        md[key].mkdir(parents=True, exist_ok=True)
        (md[key] / f"{b}.{ext}").write_text("{}" if ext == "json" else garbage, encoding="utf-8")
    merger._write_state(md["state"], {b: {"engine": "turbo", "base_sha": merger.sha256_text(garbage)}})
    merger._invalidate_state_cache()

    def fake_dl(self, vid, tmpdir):
        p = Path(tmpdir) / f"{vid}.m4a"; p.write_bytes(b"audio")
        return p, dict(_ORIGIN_INFO, id=vid, title="제목이 바뀌어도 파일명은 그대로", upload_date="20260105",
                       duration=3600)
    monkeypatch.setattr(tr.Transcriber, "_download_audio", fake_dl)
    monkeypatch.setattr(tr, "_to_wav16k", lambda src, dst: dst.write_bytes(b"RIFF"))
    tr.prepare_run(reg, ["빈약채널"], videos=["VIDS0000001"], run_id="20261228-000000")
    run_dir = tr.turbo_root() / "20261228-000000"
    man = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert [(it["mode"], it["basename"]) for it in man["items"]] == [("primary", b)]
    # 큐마다 문장이 달라야 한다 — 같은 문장 200번은 반복 환각 관문(FR42.18, V-U46)이 거부한다
    full = _srt([(i * 3, i * 3 + 3, f"네 안녕하세요 오늘 라이브 시작하겠습니다 {i}번 종목입니다") for i in range(200)])
    (run_dir / "VIDS0000001.srt").write_text(full, encoding="utf-8")
    stats = tr.ingest_run(reg, "20261228-000000", use_llm=False)
    assert stats["primary"] == 1 and stats["error"] == 0

    od = tr.auto_orig_dirs("빈약채널")
    assert (od["srt"] / f"{b}.srt").read_text(encoding="utf-8") == garbage, "원본 자동 자막 보존"
    assert (od["txt"] / f"{b}.txt").exists()
    assert (ch / "srt" / f"{b}.srt").read_text(encoding="utf-8") == full
    assert "라이브 시작" in (ch / "txt" / f"{b}.txt").read_text(encoding="utf-8")
    assert not list((ch / "srt").glob("*파일명은*")), "새 제목으로 파일을 하나 더 만들지 않는다"
    meta = json.loads((ch / "meta" / f"{b}.json").read_text(encoding="utf-8"))
    assert meta["sub_type"] == "whisper"
    assert meta["playlists"] == ["라이브 모음"] and meta["content_type"] == "live"
    assert meta["origin"][0]["kind"] == "video", "최초 출처는 그대로"
    st = StateManager("빈약채널").state["VIDS0000001"]
    assert st["sub_type"] == "whisper" and st["basename"] == b
    assert not any((md[k] / f"{b}.{e}").exists()
                   for k, e in (("srt", "srt"), ("txt", "txt"), ("changes", "json"), ("turbo", "srt")))
    merger._invalidate_state_cache()
    assert b not in merger.load_state("빈약채널")
    assert "ok:replaced_auto" in (ch / "extract_log.csv").read_text(encoding="utf-8-sig")
    assert not tr.is_sparse_auto("빈약채널", st)
    others = ("20260104_VIDE0000001", "20260103_VIDN0000001")
    assert not any((od["srt"] / f"{o}.srt").exists() for o in others), "대상 영상만 건드린다"

    assert tr.forget_auto_orig("빈약채널", b) == 2 and tr.forget_auto_orig("빈약채널", b) == 0
    server_src = (Path(__file__).parent.parent / "dashboard" / "server.py").read_text(encoding="utf-8")
    assert "transcriber.forget_auto_orig(req.channel, req.basename)" in server_src


# ════════════════════════════════════════════════════════════════════════════
# V-U46 — 빈약 자동 자막 교체 안전장치: 표식 위주 제외 · 반복 환각 거부 (FR42.18, DQ-84)
# ════════════════════════════════════════════════════════════════════════════
def test_sparse_marker_and_repeat_metrics(monkeypatch):
    """ⓐ 표식 비율 = `[…]`·♪ 글자 ÷ 전체(공백·`>>` 제외, 엔티티 복원 후) · 내용 없으면 None
    ⓑ 반복 비율 = 최빈 큐 ÷ 내용 있는 큐 · 큐가 MIN 미만이면 None(판정 불가 = 통과)
    ⓒ 후렴·맞장구가 많은 정상 전사는 임계 아래다."""
    import transcriber as tr
    music = _srt([(42, 47, "[음악]\n해"), (94, 96, "[음악]\n[박수]"), (96, 112, "[음악]"),
                  (115, 126, "그렇게\n[음악]"), (145, 146, "[박수]"), (146, 168, "&gt;&gt; [음악]")])
    assert tr.marker_ratio(music) == pytest.approx(28 / 32)
    speech = _srt([(480, 520, "[snorts] So happy"), (556, 561, "Trust me,"), (900, 910, "Okay.")])
    assert tr.marker_ratio(speech) < 0.5
    assert tr.marker_ratio(_srt([(0, 2, "(이평선) 정배열")])) == 0.0, "괄호 속 일반 문구는 표식이 아니다"
    assert tr.marker_ratio("") is None and tr.marker_ratio(_srt([(0, 1, "&gt;&gt;")])) is None

    loop = _srt([(i * 30, i * 30 + 29, " 이 시각 세계였습니다.") for i in range(7)])
    assert tr.repeat_ratio(loop) == (1.0, "이 시각 세계였습니다.", 7)
    ratio, top, n = tr.repeat_ratio(_srt([(0, 1, "네"), (1, 2, "네")]))
    assert ratio is None and n == 2, "큐가 너무 적으면 판정하지 않는다"
    assert tr.repeat_ratio("") == (None, "", 0)
    chorus = [(i, i + 1, "감사합니다" if i % 3 == 0 else f"오늘의 {i}번째 이야기입니다") for i in range(30)]
    ratio, top, n = tr.repeat_ratio(_srt(chorus))
    assert top == "감사합니다" and ratio == pytest.approx(10 / 30) and ratio <= config.TURBO_REPEAT_REJECT_RATIO
    monkeypatch.setattr(config, "TURBO_REPEAT_MIN_CUES", 2)       # 기준은 config 한 곳
    assert tr.repeat_ratio(_srt([(0, 1, "네"), (1, 2, "네")]))[0] == 1.0


def test_sparse_auto_guards_skip_and_reject(tmp_path, monkeypatch):
    """ⓓ 선정: 표식 위주 원본은 primary도 merge도 아니다 · `--video` 명시는 제외를 건너뛴다
    ⓔ ingest: 반복 환각이면 **아무것도 쓰지 않는다**(srt·txt·meta·state·auto_orig 불변) + 거부 기록 + 로그
    ⓕ 거부 기록이 신선하면 다음 선정에서 빠지고, 원본이 바뀌면(재추출) 다시 대상이 된다
    ⓖ 임계값을 올리면 같은 전사가 통과한다 ⓗ `manual` 사유·미열거 사유 ⓘ 삭제 경로가 기록도 지운다."""
    import transcriber as tr
    out, ch, reg, garbage = _sparse_channel(tmp_path, monkeypatch)
    _test_rules(monkeypatch)
    monkeypatch.setattr(tr.time, "sleep", lambda s: None)
    cfg = reg.get("빈약채널")
    music = _srt([(42, 47, "[음악]\n해"), (94, 96, "[음악]\n[박수]"), (96, 112, "[음악]")])
    be = "20260104_VIDE0000001"
    (ch / "srt" / f"{be}.srt").write_text(music, encoding="utf-8")   # E: 0바이트 → 표식 위주로 바꾼다
    st = StateManager("빈약채널").state
    assert tr.is_sparse_auto("빈약채널", st["VIDE0000001"]) and tr.is_marker_dominant("빈약채널", be)
    assert tr.turbo_skip_reason("빈약채널", be) == "marker"
    assert [(t["vid"][:4], t["mode"]) for t in tr.select_targets(cfg)] == [
        ("VIDS", "primary"), ("VIDN", "merge"), ("VIDU", "merge")]
    assert tr.select_targets(cfg, videos=["VIDE0000001"]) == [
        {"vid": "VIDE0000001", "basename": be, "mode": "primary"}], "명시 지정은 제외를 건너뛴다"
    monkeypatch.setattr(config, "SPARSE_MARKER_RATIO", 0.99)      # 기준을 올리면 다시 대상
    assert "VIDE0000001" in [t["vid"] for t in tr.select_targets(cfg)]
    monkeypatch.setattr(config, "SPARSE_MARKER_RATIO", 0.5)

    b = "20260105_VIDS0000001"
    def fake_dl(self, vid, tmpdir):
        p = Path(tmpdir) / f"{vid}.m4a"; p.write_bytes(b"audio")
        return p, dict(_ORIGIN_INFO, id=vid, title="새 제목", upload_date="20260105", duration=3600)
    monkeypatch.setattr(tr.Transcriber, "_download_audio", fake_dl)
    monkeypatch.setattr(tr, "_to_wav16k", lambda src, dst: dst.write_bytes(b"RIFF"))
    loop = _srt([(i * 2, i * 2 + 1, " *Risoviazio*") for i in range(60)] + [(200, 201, "끝")])

    def run(run_id, keep=False):
        tr.prepare_run(reg, ["빈약채널"], videos=["VIDS0000001"], run_id=run_id)
        (tr.turbo_root() / run_id / "VIDS0000001.srt").write_text(loop, encoding="utf-8")
        return tr.ingest_run(reg, run_id, use_llm=False)

    before = {p: p.read_bytes() for p in (ch / "srt" / f"{b}.srt", ch / "txt" / f"{b}.txt",
                                           ch / "meta" / f"{b}.json")}
    stats = run("20261231-000001")
    assert stats["rejected"] == 1 and stats["primary"] == 0 and stats["error"] == 0
    assert all(p.read_bytes() == data for p, data in before.items()), "거부되면 원본·meta를 건드리지 않는다"
    assert StateManager("빈약채널").state["VIDS0000001"]["sub_type"] == "auto"
    od = tr.auto_orig_dirs("빈약채널")
    assert not (od["srt"] / f"{b}.srt").exists(), "교체하지 않았으니 보존본도 만들지 않는다"
    rec = tr.load_rejects("빈약채널")[b]
    assert rec["rejected"] == "repeat" and rec["vid"] == "VIDS0000001" and rec["cues"] == 61
    assert rec["ratio"] == pytest.approx(60 / 61, abs=1e-3) and rec["top"] == "*Risoviazio*"
    assert rec["src_sha256"] == tr._sha256(garbage) and rec["threshold"] == 0.5
    assert "rejected:repeat" in (ch / "extract_log.csv").read_text(encoding="utf-8-sig")

    assert tr.has_fresh_reject("빈약채널", b) and tr.turbo_skip_reason("빈약채널", b) == "rejected"
    assert "VIDS0000001" not in [t["vid"] for t in tr.select_targets(cfg)], "거부된 영상은 다시 뽑히지 않는다"
    (ch / "srt" / f"{b}.srt").write_text(garbage + "\n", encoding="utf-8")     # 재추출로 원본이 바뀜
    assert not tr.has_fresh_reject("빈약채널", b)
    assert ("VIDS0000001", "primary") in [(t["vid"], t["mode"]) for t in tr.select_targets(cfg)]

    monkeypatch.setattr(config, "TURBO_REPEAT_REJECT_RATIO", 0.99)   # 기준을 올리면 같은 전사가 통과
    stats = run("20261231-000002")
    assert stats["primary"] == 1 and stats["rejected"] == 0
    assert (ch / "srt" / f"{b}.srt").read_text(encoding="utf-8") == loop
    assert (od["srt"] / f"{b}.srt").exists()

    tr.record_reject("빈약채널", be, {"rejected": "manual", "src_sha256": tr._sha256(music), "note": "음악"})
    assert tr.turbo_skip_reason("빈약채널", be) == "rejected"
    with pytest.raises(ValueError):
        tr.record_reject("빈약채널", be, {"rejected": "기분", "src_sha256": "x"})
    od["state"].write_text("{깨진 json", encoding="utf-8")
    assert tr.load_rejects("빈약채널") == {} and not tr.has_fresh_reject("빈약채널", be)
    tr.record_reject("빈약채널", b, {"rejected": "repeat", "src_sha256": "x"})
    assert tr.forget_auto_orig("빈약채널", b) == 2
    assert b not in tr.load_rejects("빈약채널"), "삭제 경로가 거부 기록도 지운다"


# ════════════════════════════════════════════════════════════════════════════
# V-U47 — 무자막 영상 첫 전사의 반복 환각 거부 (FR42.19, DQ-85)
# ════════════════════════════════════════════════════════════════════════════
def _none_video(ch, vid="VIDX0000001", date="20260106"):
    """빈약채널에 무자막(`sub_type=none`) 영상 1편을 얹는다 — 파일·meta 없음, state만."""
    st = StateManager("빈약채널")
    st.state[vid] = {"upload_date": date, "modified_date": None, "sub_type": "none",
                     "extracted_at": "2026-12-01T00:00:00", "basename": f"{date}_옛_제목"}
    st.save()
    return vid


def test_none_first_transcript_repeat_rejected_turbo(tmp_path, monkeypatch):
    """ⓐ 무자막 첫 전사가 반복 환각이면 **아무것도 저장하지 않는다**(srt·txt·meta 없음 · state `none` 유지)
    ⓑ 거부 기록은 영상 ID 키 + `sub_type="none"` · 로그 `rejected:repeat`(자막 유형 열 `none`)
    ⓒ 다음 선정에서 빠지고 `--video` 명시는 낸다(관문은 그대로) ⓓ 정상 전사는 저장된다
    ⓔ 임계를 올리면 통과 ⓕ 삭제 경로가 그 basename의 기록을 지운다."""
    import transcriber as tr
    out, ch, reg, garbage = _sparse_channel(tmp_path, monkeypatch)
    _test_rules(monkeypatch)
    monkeypatch.setattr(tr.time, "sleep", lambda s: None)
    cfg = reg.get("빈약채널")
    vid = _none_video(ch)
    assert {"vid": vid, "basename": None, "mode": "primary"} in tr.select_targets(cfg)

    def fake_dl(self, v, tmpdir):
        p = Path(tmpdir) / f"{v}.m4a"; p.write_bytes(b"audio")
        return p, dict(_ORIGIN_INFO, id=v, title="무음 라이브", upload_date="20260106", duration=1800)
    monkeypatch.setattr(tr.Transcriber, "_download_audio", fake_dl)
    monkeypatch.setattr(tr, "_to_wav16k", lambda src, dst: dst.write_bytes(b"RIFF"))
    loop = _srt([(i * 30, i * 30 + 29, "시청해주셔서 감사합니다.") for i in range(40)] + [(1300, 1301, "끝")])
    good = _srt([(i * 3, i * 3 + 3, f"오늘 {i}번째 종목을 보겠습니다") for i in range(40)])

    def run(run_id, srt):
        tr.prepare_run(reg, ["빈약채널"], videos=[vid], run_id=run_id)
        (tr.turbo_root() / run_id / f"{vid}.srt").write_text(srt, encoding="utf-8")
        return tr.ingest_run(reg, run_id, use_llm=False)

    b = "20260106_옛_제목"                 # `--video` 명시는 state의 basename을 그대로 쓴다
    stats = run("20270101-000001", loop)
    assert stats["rejected"] == 1 and stats["primary"] == 0 and stats["error"] == 0
    assert not list((ch / "srt").glob("20260106_*")) and not list((ch / "txt").glob("20260106_*"))
    assert not list((ch / "meta").glob("20260106_*")), "거부되면 meta도 만들지 않는다"
    assert StateManager("빈약채널").state[vid]["sub_type"] == "none", "자막 없음으로 남는다"
    rec = tr.load_rejects("빈약채널")[vid]
    assert rec["rejected"] == "repeat" and rec["sub_type"] == "none" and rec["basename"] == b
    assert rec["cues"] == 41 and rec["ratio"] == pytest.approx(40 / 41, abs=1e-3) and rec["engine"] == "turbo"
    assert "src_sha256" not in rec, "대조할 원본이 없다"
    log_text = (ch / "extract_log.csv").read_text(encoding="utf-8-sig")
    assert "transcribe:turbo,none,rejected:repeat" in log_text

    assert tr.has_none_reject(tr.load_rejects("빈약채널"), vid)
    assert vid not in [t["vid"] for t in tr.select_targets(cfg)], "거부된 무자막 영상은 다시 뽑히지 않는다"
    assert tr.select_targets(cfg, videos=[vid]) == [{"vid": vid, "basename": b, "mode": "primary"}]
    assert not tr.has_none_reject({vid: {"rejected": "repeat"}}, vid), "교체 거부 기록(표식 없음)과 섞이지 않는다"
    assert not tr.has_none_reject({vid: {"rejected": "기분", "sub_type": "none"}}, vid)

    stats = run("20270101-000002", loop)                       # 명시 지정이어도 관문은 그대로
    assert stats["rejected"] == 1 and StateManager("빈약채널").state[vid]["sub_type"] == "none"
    monkeypatch.setattr(config, "TURBO_REPEAT_REJECT_RATIO", 0.99)   # 기준은 config 한 곳
    stats = run("20270101-000003", loop)
    assert stats["primary"] == 1 and (ch / "srt" / f"{b}.srt").read_text(encoding="utf-8") == loop
    assert StateManager("빈약채널").state[vid]["sub_type"] == "whisper"
    monkeypatch.setattr(config, "TURBO_REPEAT_REJECT_RATIO", 0.5)

    vid2 = _none_video(ch, "VIDY0000001", "20260107")          # 정상 전사는 그대로 저장
    tr.prepare_run(reg, ["빈약채널"], videos=[vid2], run_id="20270101-000004")
    (tr.turbo_root() / "20270101-000004" / f"{vid2}.srt").write_text(good, encoding="utf-8")
    stats = tr.ingest_run(reg, "20270101-000004", use_llm=False)
    assert stats["primary"] == 1 and stats["rejected"] == 0 and vid2 not in tr.load_rejects("빈약채널")

    assert vid in tr.load_rejects("빈약채널")
    tr.forget_auto_orig("빈약채널", b)
    assert vid not in tr.load_rejects("빈약채널"), "삭제 경로가 영상 ID 키 기록도 지운다"


def test_none_first_transcript_repeat_rejected_cpu(tmp_path, monkeypatch):
    """FR30 CPU 경로도 같은 관문(`_save_primary` 하나) — 거부는 오류가 아니라 `rejected`로 세고,
    거부된 영상은 `targets()`에서 빠진다."""
    import transcriber as tr
    out, ch, reg, garbage = _sparse_channel(tmp_path, monkeypatch)
    monkeypatch.setattr(tr.time, "sleep", lambda s: None)
    vid = _none_video(ch)
    t = tr.Transcriber(reg.get("빈약채널"))
    assert t.targets() == [vid]
    loop = _srt([(i * 30, i * 30 + 29, "시청해주셔서 감사합니다.") for i in range(10)])
    info = dict(_ORIGIN_INFO, id=vid, title="무음 라이브", upload_date="20260106", duration=1800)

    def fake_transcribe(self, v, on_progress=None):
        self._save_primary(v, info, loop)
        return "ok"
    monkeypatch.setattr(tr.Transcriber, "transcribe_video", fake_transcribe)
    stats = t.run()
    assert stats == {"ok": 0, "rejected": 1, "error": 0, "total": 1}
    assert tr.load_rejects("빈약채널")[vid]["engine"] == "whisper"
    assert "error:" not in (ch / "extract_log.csv").read_text(encoding="utf-8-sig")
    t2 = tr.Transcriber(reg.get("빈약채널"))
    assert t2.ext.state.state[vid]["sub_type"] == "none" and t2.targets() == []
    assert t2.run() == {"ok": 0, "rejected": 0, "error": 0, "total": 0}
