#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""소스 네트워크 접근을 '이 맥 IP에서, 예의 바르게' 통과시키는 단일 창구 (차단 대책).

왜 이게 있나:
  국악신문(kukak21) 등은 **버스트 트래픽에 IP 단위 일시 차단**을 건다. 클라우드 예약 루틴의
  데이터센터 egress 가 그 문턱을 넘어 여러 번 밴됐다(사용자 아이폰 보고). 반면 이 맥(국내 IP)의
  저빈도 요청은 멀쩡하다(실측). 그래서 **모든 소스 접근을 이 맥에서 curl 수준으로 내보내고**(WebFetch 는
  Anthropic IP 라 소용없음), **간격·상한·차단감지**로 밴을 애초에 안 걸리게 한다.

무엇을 하나(결정적·네트워킹만):
  · get  — URL 하나를 예의 바르게 GET. 호스트별 **최소 간격**(sleep)·**하루 요청 상한**·세션 쿠키 재사용·
           **차단 페이지 감지**. 받은 본문을 스테이징 파일로 저장하고 결과 JSON 한 줄을 출력.
  · hwp  — 그누보드 download.php 쿠키 흐름(기사 먼저 방문 → 쿠키+Referer 로 첨부 받기).
  · reset — 하루 상한·차단 플래그를 새 실행용으로 초기화(루틴 시작에서 1회).
  · --selftest — 순수 판정 함수 회귀검사(종료코드 0/1).

무엇을 안 하나:
  **사실을 뽑지 않는다.** 날짜·회차·장소 등 필드 추출은 여전히 Claude 가 저장된 파일(HTML/hwp/포스터)을
  풀 추론으로 읽어서 한다(ROUTINE 룰7). 이 도구는 '바이트를 되는 IP 로 가져오는' 일만.

스테이징: tools/monitor/.fetch_cache/ (gitignore — 저작권 원문이라 절대 커밋 안 함).
상태:     tools/monitor/.fetch_state.json (gitignore — 호스트별 마지막 요청시각·오늘 요청수·차단여부).

사용:
  python3 fetch.py reset
  python3 fetch.py get "https://www.kukak21.com/bbs/search.php?...stx=%EA%B2%BD%EC%97%B0" --source kukak21
  python3 fetch.py get "<기사URL>" --source kukak21 --out article.html
  python3 fetch.py hwp "<기사URL>" "<download.php?...&no=N>" --source kukak21 --out f.hwp
  python3 fetch.py --selftest
"""
import argparse
import http.cookiejar
import io
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# 시스템 python3(3.6)·빈 로케일에선 stdout 이 US-ASCII 라 한글 print 가 깨진다(reconfigure 는 3.7+).
# 저장소의 검증된 방식대로 buffer 를 UTF-8 로 감싼다(예약 태스크·리다이렉트 환경 포함).
for _name in ("stdout", "stderr"):
    try:
        setattr(sys, _name, io.TextIOWrapper(getattr(sys, _name).buffer,
                                             encoding="utf-8", line_buffering=True))
    except (AttributeError, ValueError):
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(HERE, ".fetch_cache")
STATE_PATH = os.path.join(HERE, ".fetch_state.json")
COOKIE_DIR = os.path.join(CACHE_DIR, "cookies")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15")

# ── 예의 바른 접근 파라미터 (밴 예방) ──
MIN_INTERVAL = 2.5      # 같은 호스트 연속 요청 사이 최소 간격(초)
JITTER = 1.5            # 간격에 더하는 무작위 흔들림(0~JITTER 초) — 규칙적 패턴 회피
DAILY_CAP = 150        # 호스트별 하루 요청 상한(초과 시 중단 — 폭주 방지)
TIMEOUT = 25           # 요청 타임아웃(초)
RETRIES = 2            # 일시적 네트워크 오류(차단 아님)에만 재시도
# 정상 페이지가 이보다 터무니없이 작으면 차단/빈 페이지 의심(바이트). 소스 목록/기사 모두 보통 수만 바이트.
MIN_OK_BYTES = 1500

# ── 차단 페이지 표지. 실제 밴 문구를 못 캡처했으므로 1차 신호는 **상태코드(403/429/503)**이고,
#    문구는 **정상 페이지 가구와 충돌하지 않는 구체적 구절**만 둔다(범용 단어 금지 — 실측: 정상
#    검색 페이지가 CDN 참조로 "cloudflare"를 포함해 오탐했다. "forbidden"·"captcha"·"ddos" 같은
#    단어, "보안정책"(개인정보처리방침 링크)·"자동입력 방지"(댓글 캡차 가구)도 충돌 위험이라 제외).
BLOCK_MARKERS = [
    "비정상적인 접근", "비정상적인 요청", "접근이 제한", "접근이 차단", "접근이 거부",
    "일시적으로 차단", "접속이 차단", "차단되었습니다", "웹방화벽에", "방화벽에 의해",
    "access denied", "access is denied", "access to this page has been denied",
    "you have been blocked", "has been blocked", "request blocked",
    "you are being rate limited", "too many requests", "attention required! cloudflare",
]


def host_of(url):
    return (urllib.parse.urlparse(url).hostname or "").lower()


def classify(status, body_bytes, min_ok=MIN_OK_BYTES):
    """응답을 ok / blocked / empty / error 로 분류 (순수 함수 — selftest 대상).

    · status 403/429/503 → blocked (전형적 차단·레이트리밋 코드).
    · 본문에 BLOCK_MARKERS → blocked.
    · status 200 인데 본문이 비었거나(0) min_ok 미만 → empty(차단 의심이지만 하드 아님).
    · status 그 외 4xx/5xx → error.
    · 그 외 → ok.
    """
    if status in (403, 429, 503):
        return "blocked"
    text = ""
    try:
        text = body_bytes.decode("utf-8", "ignore").lower()
    except Exception:
        text = ""
    for m in BLOCK_MARKERS:
        if m in text:
            return "blocked"
    if status == 200:
        if not body_bytes or len(body_bytes) < min_ok:
            return "empty"
        return "ok"
    if 400 <= status < 600:
        return "error"
    return "ok"


def next_delay(min_interval=MIN_INTERVAL, jitter=JITTER, rng=None):
    """다음 요청까지 기다릴 간격(초). rng 를 주면 결정적(selftest 대상)."""
    r = (rng or random).random()
    return min_interval + r * jitter


# ── 상태(호스트별) ──
def _today():
    return time.strftime("%Y-%m-%d", time.localtime())


def load_state():
    try:
        with io.open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save_state(st):
    os.makedirs(CACHE_DIR, exist_ok=True)
    with io.open(STATE_PATH, "w", encoding="utf-8") as f:
        f.write(json.dumps(st, ensure_ascii=False, indent=2) + "\n")


def host_state(st, host):
    h = st.setdefault(host, {})
    if h.get("day") != _today():
        h.update({"day": _today(), "count": 0, "blocked": False, "last_ts": 0.0})
    return h


def _opener(host):
    os.makedirs(COOKIE_DIR, exist_ok=True)
    cj = http.cookiejar.MozillaCookieJar(os.path.join(COOKIE_DIR, host + ".txt"))
    try:
        cj.load(ignore_discard=True, ignore_expires=True)
    except (FileNotFoundError, http.cookiejar.LoadError):
        pass
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = []  # 헤더는 Request 에서 직접
    return op, cj


def _request(opener, url, referer=None):
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = opener.open(req, timeout=TIMEOUT)
        return resp.getcode(), resp.read(), None
    except urllib.error.HTTPError as e:
        # 4xx/5xx 도 본문을 읽어 분류(차단 페이지일 수 있음)
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, body, None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, b"", str(e)


def _throttle(h):
    """호스트별 최소 간격 준수 — 직전 요청 이후 모자란 시간만큼 sleep."""
    wait = next_delay()
    elapsed = time.time() - float(h.get("last_ts") or 0)
    if elapsed < wait:
        time.sleep(wait - elapsed)


def polite_get(url, source=None, referer=None, out=None, min_ok=MIN_OK_BYTES):
    """한 번의 예의 바른 GET. 간격·상한·차단감지·쿠키 적용. 결과 dict 반환."""
    host = host_of(url)
    st = load_state()
    h = host_state(st, host)

    if h.get("blocked"):
        # 오늘 이 호스트는 이미 차단 판정 → 네트워크를 더 두드리지 않는다(밴 악화 방지).
        save_state(st)
        return {"ok": False, "status": "blocked-cached", "host": host, "url": url,
                "note": "오늘 이 호스트는 차단으로 표시됨 — 접근 생략(다음 실행에서 재시도)"}
    if h.get("count", 0) >= DAILY_CAP:
        save_state(st)
        return {"ok": False, "status": "cap-reached", "host": host, "url": url,
                "note": "호스트 하루 요청 상한 도달 — 중단"}

    opener, cj = _opener(host)
    status, body, err = None, b"", None
    for attempt in range(RETRIES + 1):
        _throttle(h)
        status, body, err = _request(opener, url, referer=referer)
        h["last_ts"] = time.time()
        h["count"] = h.get("count", 0) + 1
        if err is None:
            break
        time.sleep(1.5 * (attempt + 1))  # 일시적 오류(차단 아님) 백오프
    try:
        cj.save(ignore_discard=True, ignore_expires=True)
    except Exception:
        pass

    if err is not None:
        save_state(st)
        return {"ok": False, "status": "neterror", "host": host, "url": url, "error": err}

    kind = classify(status, body, min_ok=min_ok)
    if kind == "blocked":
        h["blocked"] = True  # 이 호스트는 오늘 더 안 두드린다
    save_state(st)

    path = None
    if out:
        os.makedirs(CACHE_DIR, exist_ok=True)
        path = out if os.path.isabs(out) else os.path.join(CACHE_DIR, out)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(body)

    return {"ok": kind == "ok", "status": kind, "http": status, "host": host,
            "url": url, "bytes": len(body), "path": path,
            "count_today": h["count"], "cap": DAILY_CAP}


def fetch_hwp(article_url, download_url, source=None, out=None):
    """그누보드 download.php 쿠키 흐름: 기사 먼저 방문(PHPSESSID) → 쿠키+Referer 로 첨부 받기."""
    host = host_of(article_url)
    # 1) 기사 방문으로 세션 쿠키 확보(본문은 버림)
    pre = polite_get(article_url, source=source)
    if pre.get("status") in ("blocked", "blocked-cached", "cap-reached", "neterror"):
        return {"ok": False, "status": pre.get("status"), "stage": "article-visit",
                "host": host, "note": "첨부 전 기사 방문 단계에서 막힘"}
    # 2) 쿠키 자동 재사용(같은 cookiejar 파일) + Referer 로 첨부 다운로드
    res = polite_get(download_url, source=source, referer=article_url,
                     out=out, min_ok=200)  # 첨부는 작을 수 있어 크기 문턱 낮춤
    res["stage"] = "download"
    return res


def cmd_reset():
    """하루 상한·차단 플래그를 새 실행용으로 초기화. 쿠키·캐시는 건드리지 않는다."""
    st = load_state()
    for host, h in st.items():
        h["day"] = _today()
        h["count"] = 0
        h["blocked"] = False
    save_state(st)
    print(json.dumps({"reset": True, "hosts": sorted(st.keys()), "day": _today()},
                     ensure_ascii=False))


def selftest():
    fails = []

    def chk(name, cond):
        if not cond:
            fails.append(name)

    # classify — 차단/정상/빈/오류
    big = b"x" * 5000
    chk("cls-ok-200", classify(200, big) == "ok")
    chk("cls-blocked-403", classify(403, big) == "blocked")
    chk("cls-blocked-429", classify(429, big) == "blocked")
    chk("cls-blocked-503", classify(503, big) == "blocked")
    # 실제 밴 유형: 200 인데 본문에 차단 문구
    chk("cls-marker-ko", classify(200, "비정상적인 접근입니다".encode("utf-8")) == "blocked")
    chk("cls-marker-en", classify(200, b"<h1>Access Denied</h1>" + big) == "blocked")
    chk("cls-marker-cf", classify(200, b"Attention Required! Cloudflare " + big) == "blocked")
    # ★ 회귀(실측 오탐): 정상 페이지가 CDN 참조로 "cloudflare" 낱말을 포함 → 'ok' 여야 한다.
    cdn = b'<script src="https://cdnjs.cloudflare.com/ajax/libs/jquery/3.6.0/jquery.min.js"></script>'
    chk("cls-ok-cdn-cloudflare", classify(200, cdn + big) == "ok")
    chk("cls-ok-privacy-link", classify(200, "개인정보처리방침 | 청소년보호정책".encode("utf-8") + big) == "ok")
    # 200 인데 본문이 비거나 너무 작음 → empty(차단 의심, 하드 아님)
    chk("cls-empty-0", classify(200, b"") == "empty")
    chk("cls-empty-tiny", classify(200, b"<html></html>") == "empty")
    # 정상 404 등은 error(차단 아님 — 기사 없음일 수 있음)
    chk("cls-404-error", classify(404, big) == "error")
    # 정상 페이지에 'forbidden' 같은 낱말이 본문 기사로 들어가도… 보수성 트레이드오프:
    #   마커 매칭이라 오탐 가능 → 마커는 '분명한 차단문구'만. 평범한 기사엔 안 들어갈 문구로 한정했는지 점검.
    chk("cls-ok-normalword", classify(200, "경연대회 접수 안내".encode("utf-8") + big) == "ok")

    # next_delay — 결정적(rng 주입), 범위 [min, min+jitter]
    class R:  # 고정 난수
        def __init__(self, v): self.v = v
        def random(self): return self.v
    chk("delay-min", abs(next_delay(2.5, 1.5, R(0.0)) - 2.5) < 1e-9)
    chk("delay-max", abs(next_delay(2.5, 1.5, R(1.0)) - 4.0) < 1e-9)
    chk("delay-mid", abs(next_delay(2.0, 2.0, R(0.5)) - 3.0) < 1e-9)
    chk("delay-ge-min", next_delay(2.5, 1.5, R(0.3)) >= 2.5)

    # host_of
    chk("host-basic", host_of("https://www.kukak21.com/bbs/board.php?x=1") == "www.kukak21.com")

    if fails:
        print("❌ fetch.py selftest 실패(%d): %s" % (len(fails), ", ".join(fails)))
        return 1
    print("✅ fetch.py selftest: 모든 검사 통과")
    return 0


def main():
    ap = argparse.ArgumentParser(description="소스 접근 단일 창구(이 맥 IP·예의·차단감지)")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    g = sub.add_parser("get")
    g.add_argument("url")
    g.add_argument("--source")
    g.add_argument("--referer")
    g.add_argument("--out")

    hw = sub.add_parser("hwp")
    hw.add_argument("article_url")
    hw.add_argument("download_url")
    hw.add_argument("--source")
    hw.add_argument("--out", required=True)

    sub.add_parser("reset")

    a = ap.parse_args()

    if a.selftest:
        sys.exit(selftest())
    if a.cmd == "reset":
        cmd_reset()
        return
    if a.cmd == "get":
        res = polite_get(a.url, source=a.source, referer=a.referer, out=a.out)
    elif a.cmd == "hwp":
        res = fetch_hwp(a.article_url, a.download_url, source=a.source, out=a.out)
    else:
        ap.error("하위 명령이 필요: get / hwp / reset (또는 --selftest)")
        return
    print(json.dumps(res, ensure_ascii=False))
    # 차단이면 종료코드로도 알린다(루틴이 소스 스킵 판단에 쓸 수 있게)
    sys.exit(0 if res.get("ok") or res.get("status") in ("empty",) else 3)


if __name__ == "__main__":
    main()
