#!/usr/bin/env python3
"""
melon_watch.py — 멜론티켓 취소표(잔여석) 모니터 & 알림

이 도구는 "확인"만 합니다.
로그인 / 좌석 선택 / 결제 / 캡챠 입력은 전부 사람이 직접 합니다.

동작:
  멜론 좌석 요약 API(block/summary.json)를 점잖은 간격으로 폴링해서,
  빈자리(취소표)가 생기면 소리 + 데스크톱 알림(+선택적으로 브라우저 열기 /
  텔레그램·슬랙·디스코드 알림)으로 알려줍니다. 그다음 예매는 사람이 직접 합니다.

세션 쿠키가 필요하므로, 브라우저(로그인 후 좌석 화면)에서 summary.json 요청을
"Copy as cURL"로 복사해 request.curl 파일에 저장하면 그 요청을 그대로 재생합니다.

자세한 사용법은 README.md 참고.

표준 라이브러리만 사용 — 별도 설치 불필요. (python3 melon_watch.py)
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import platform
import random
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zlib
from datetime import datetime


# ────────────────────────────── 설정 로딩 ──────────────────────────────
def load_env(path: str = ".env") -> None:
    """간단한 .env 로더 (python-dotenv 없이)."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


# ────────────────────────────── cURL 파싱 ──────────────────────────────
def _decode_cmd_curl(text: str) -> str:
    """Windows 'Copy as cURL (cmd)' (^" 따옴표, 줄끝 ^, ^&/^% 이스케이프) → 일반 텍스트."""
    text = re.sub(r"\^\r?\n[ \t]*", "", text)        # 줄 끝 ^ 로 이어진 줄 연결
    out, i, n = [], 0, len(text)
    while i < n:                                       # ^X -> X (cmd 이스케이프 해제)
        if text[i] == "^" and i + 1 < n:
            out.append(text[i + 1]); i += 2
        else:
            out.append(text[i]); i += 1
    return "".join(out)


def parse_curl(curl_text: str) -> dict:
    """브라우저 'Copy as cURL' 결과(bash/cmd 모두)를 method/url/headers/data로 분해."""
    text = curl_text.strip()
    if '^"' in text or re.search(r"\^\r?\n", text):    # Windows cmd 형식
        text = _decode_cmd_curl(text)
    else:                                              # bash / PowerShell
        text = text.replace("\\\n", " ").replace("`\n", " ")
    tokens = shlex.split(text, posix=True)
    if tokens and tokens[0] == "curl":
        tokens = tokens[1:]

    method = None
    url = None
    headers: dict[str, str] = {}
    data = None

    no_value = {"--compressed", "-s", "--silent", "-L", "--location", "-k",
                "--insecure", "-i", "--include", "-#", "--progress-bar",
                "-v", "--verbose", "-g", "--globoff", "-S", "--show-error",
                "-j", "--junk-session-cookies"}

    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t in ("-X", "--request"):
            method = tokens[i + 1]; i += 2; continue
        if t in ("-H", "--header"):
            h = tokens[i + 1]; i += 2
            if ":" in h:
                k, _, v = h.partition(":")
                headers[k.strip()] = v.strip()
            continue
        if t in ("-b", "--cookie"):
            headers["Cookie"] = tokens[i + 1]; i += 2; continue
        if t in ("-A", "--user-agent"):
            headers["User-Agent"] = tokens[i + 1]; i += 2; continue
        if t in ("-e", "--referer"):
            headers["Referer"] = tokens[i + 1]; i += 2; continue
        if t in ("--data", "--data-raw", "--data-binary", "--data-ascii", "-d", "--data-urlencode"):
            d = tokens[i + 1]; i += 2
            data = d if data is None else data + "&" + d
            continue
        if t in no_value:
            i += 1; continue
        if t.startswith("-"):
            # 모르는 플래그는 안전하게 플래그만 건너뜀
            i += 1; continue
        if url is None and t.startswith("http"):
            url = t
        i += 1

    if url is None:
        raise ValueError("cURL에서 URL(http...)을 찾지 못했습니다.")
    if method is None:
        method = "POST" if data is not None else "GET"
    return {"method": method.upper(), "url": url, "headers": headers, "data": data}


# ────────────────────────────── HTTP 요청 ──────────────────────────────
_SKIP_HEADERS = {"content-length", "host", "connection", "accept-encoding"}


def fetch(spec: dict, timeout: float = 10.0):
    """요청을 그대로 재생. (status, text) 반환. 네트워크 오류는 status=None."""
    headers = {k: v for k, v in spec["headers"].items()
               if k.lower() not in _SKIP_HEADERS and not k.startswith(":")}
    headers["Accept-Encoding"] = "gzip, deflate"  # br(brotli) 회피
    data_bytes = spec["data"].encode("utf-8") if spec["data"] is not None else None
    req = urllib.request.Request(spec["url"], data=data_bytes, headers=headers, method=spec["method"])
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw, status = resp.read(), resp.status
            enc = (resp.headers.get("Content-Encoding") or "").lower()
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
        enc = (e.headers.get("Content-Encoding") or "").lower()
    except Exception as e:  # noqa: BLE001 — 네트워크/타임아웃 등
        return None, f"__NETERR__:{e}"

    try:
        if "gzip" in enc or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        elif "deflate" in enc:
            try:
                raw = zlib.decompress(raw)
            except zlib.error:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    except Exception:  # noqa: BLE001
        pass

    try:
        return status, raw.decode("utf-8")
    except UnicodeDecodeError:
        return status, raw.decode("euc-kr", errors="replace")


# ────────────────────────────── 응답 파싱 ──────────────────────────────
class AuthError(Exception):
    """세션 만료/차단 등으로 정상 JSON을 못 받은 경우."""


class ParseError(Exception):
    """JSON은 받았는데 구조가 예상과 다른 경우."""


def extract_json(text: str):
    """JSONP 래퍼(name({...}))를 벗겨 JSON으로 파싱."""
    t = text.strip()
    if not (t.startswith("{") or t.startswith("[")):
        lp, rp = t.find("("), t.rfind(")")
        if lp != -1 and rp != -1 and rp > lp:
            t = t[lp + 1:rp].strip()
    t = t.rstrip(";").strip()
    return json.loads(t)


def parse_summary(status, text: str):
    """(available_blocks, total_seats) 반환. available_blocks: 자리 있는 구역 목록."""
    if text.startswith("__NETERR__"):
        raise ParseError(text.replace("__NETERR__:", "네트워크 오류: "))
    try:
        data = extract_json(text)
    except Exception:
        raise AuthError(
            f"응답을 JSON으로 해석 불가 (HTTP {status}). 세션 만료/봇 차단 가능성. "
            f"앞부분: {text[:120]!r}")

    summary = None
    if isinstance(data, dict):
        summary = data.get("summary")
        if summary is None:
            for v in data.values():
                if isinstance(v, dict) and isinstance(v.get("summary"), list):
                    summary = v["summary"]; break
    elif isinstance(data, list):
        summary = data
    if not isinstance(summary, list):
        keys = list(data)[:8] if isinstance(data, dict) else type(data).__name__
        raise ParseError(f"summary 배열을 못 찾음 (keys={keys})")

    available, total = [], 0
    for item in summary:
        if not isinstance(item, dict):
            continue
        cnt = item.get("realSeatCntlk", item.get("realSeatCnt", item.get("realSeatCntLk", 0)))
        try:
            cnt = int(cnt)
        except (TypeError, ValueError):
            cnt = 0
        total += max(cnt, 0)
        if cnt > 0:
            available.append({
                "floorNo": item.get("floorNo", ""),
                "floorName": item.get("floorName", item.get("floorNm", "")),
                "areaNo": item.get("areaNo", ""),
                "areaName": item.get("areaName", item.get("areaNm", "")),
                "gradeName": item.get("seatGradeName", item.get("seatGradeNm", item.get("gradeName", ""))),
                "count": cnt,
            })
    return available, total


def fmt_blocks(blocks) -> str:
    parts = []
    for b in blocks:
        bits = [str(b.get(k) or "").strip() for k in ("floorName", "areaName", "gradeName")]
        label = " ".join(x for x in bits if x)
        if not label:
            label = f"구역{b['areaNo']}" if b.get("areaNo") not in ("", None) else "좌석"
        parts.append(f"{label}({b['count']}석)")
    return ", ".join(parts)


# ────────────────────────────── 알림 ──────────────────────────────
def play_sound(times: int = 3) -> None:
    system = platform.system()
    for _ in range(max(times, 1)):
        try:
            if system == "Darwin":
                subprocess.run(["afplay", "/System/Library/Sounds/Glass.aiff"],
                               timeout=5, check=False)
            elif system == "Linux":
                played = False
                for player, snd in (
                    ("paplay", "/usr/share/sounds/freedesktop/stereo/complete.oga"),
                    ("aplay", "/usr/share/sounds/alsa/Front_Center.wav"),
                ):
                    if shutil.which(player) and os.path.exists(snd):
                        subprocess.run([player, snd], timeout=5, check=False)
                        played = True
                        break
                if not played:
                    sys.stdout.write("\a"); sys.stdout.flush()
            elif system == "Windows":
                subprocess.run(
                    ["powershell", "-NoProfile", "-c",
                     "[console]::beep(880,250);[console]::beep(1175,250);[console]::beep(1568,350)"],
                    timeout=5, check=False)
            else:
                sys.stdout.write("\a"); sys.stdout.flush()
        except Exception:  # noqa: BLE001
            sys.stdout.write("\a"); sys.stdout.flush()
        time.sleep(0.15)


def notify_desktop(title: str, message: str) -> None:
    system = platform.system()
    try:
        if system == "Darwin":
            safe_m = message.replace('"', "'")
            safe_t = title.replace('"', "'")
            subprocess.run(
                ["osascript", "-e",
                 f'display notification "{safe_m}" with title "{safe_t}" sound name "Glass"'],
                timeout=5, check=False)
        elif system == "Linux":
            if shutil.which("notify-send"):
                subprocess.run(["notify-send", "-u", "critical", title, message],
                               timeout=5, check=False)
        elif system == "Windows":
            safe_m = message.replace("'", "`'")
            safe_t = title.replace("'", "`'")
            ps = ("Add-Type -AssemblyName System.Windows.Forms;"
                  f"[System.Windows.Forms.MessageBox]::Show('{safe_m}','{safe_t}')")
            subprocess.Popen(["powershell", "-NoProfile", "-c", ps])  # 논블로킹
    except Exception:  # noqa: BLE001
        pass


# 일부 서비스(특히 Cloudflare 뒤의 디스코드)는 기본 Python-urllib UA를 403으로 막음
_WEBHOOK_UA = "Mozilla/5.0 (compatible; melon-watch/1.0; +https://github.com/od-su-dang/Macro)"


def send_webhook(message: str):
    """선택적 원격 알림 (텔레그램/슬랙/디스코드). (설정한 개수, 전송 성공 개수) 반환."""
    configured = 0
    sent = 0

    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID")
    if tg_token and tg_chat:
        configured += 1
        try:
            url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
            payload = urllib.parse.urlencode({"chat_id": tg_chat, "text": message}).encode()
            req = urllib.request.Request(url, data=payload, headers={"User-Agent": _WEBHOOK_UA})
            urllib.request.urlopen(req, timeout=10)
            sent += 1
        except Exception as e:  # noqa: BLE001
            print(f"  (텔레그램 전송 실패: {e})")

    for env_key, key, label in (
        ("SLACK_WEBHOOK_URL", "text", "슬랙"),
        ("DISCORD_WEBHOOK_URL", "content", "디스코드"),
    ):
        hook = os.environ.get(env_key)
        if not hook:
            continue
        configured += 1
        try:
            payload = json.dumps({key: message}).encode()
            req = urllib.request.Request(
                hook, data=payload,
                headers={"Content-Type": "application/json", "User-Agent": _WEBHOOK_UA})
            urllib.request.urlopen(req, timeout=10)
            sent += 1
        except Exception as e:  # noqa: BLE001
            print(f"  ({label} 전송 실패: {e})")

    return configured, sent


# ────────────────────────────── 유틸 ──────────────────────────────
def default_open_url(spec: dict) -> str:
    """요청에서 prodId를 뽑아 공연 페이지 URL을 추정."""
    haystacks = [spec.get("url") or ""]
    if spec.get("data"):
        haystacks.append(spec["data"])
    for hs in haystacks:
        m = re.search(r"prodId[=:\"\s]+(\d+)", hs)
        if m:
            return f"https://ticket.melon.com/performance/index.htm?prodId={m.group(1)}"
    return ""


def short_url(u: str, n: int = 64) -> str:
    return u if len(u) <= n else u[:n] + "…"


# ────────────────────────────── 메인 ──────────────────────────────
def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="멜론티켓 취소표(잔여석) 모니터 & 알림 — 확인/알림만 하고, 예매는 사람이 직접 합니다.")
    p.add_argument("--curl-file", default=os.environ.get("MELON_CURL_FILE", "request.curl"),
                   help="'Copy as cURL'한 summary.json 요청 파일 (기본: request.curl)")
    p.add_argument("--interval", type=float, default=float(os.environ.get("POLL_INTERVAL", "3")),
                   help="폴링 간격(초). 너무 짧게 두지 마세요 (기본 3, 최소 1.5)")
    p.add_argument("--jitter", type=float, default=float(os.environ.get("POLL_JITTER", "1.0")),
                   help="간격에 더하는 랜덤 지터(초) (기본 1.0)")
    p.add_argument("--remind-every", type=float, default=float(os.environ.get("REMIND_EVERY", "20")),
                   help="자리가 계속 남아있을 때 재알림 간격(초) (기본 20)")
    p.add_argument("--open-url", default=os.environ.get("OPEN_URL", ""),
                   help="자리 발견 시 브라우저로 열 예매 페이지 (기본: cURL에서 prodId 자동 추정)")
    p.add_argument("--no-browser", action="store_true", help="자리 발견 시 브라우저 자동 열기 끄기")
    p.add_argument("--no-sound", action="store_true", help="소리 알림 끄기")
    p.add_argument("--once", action="store_true", help="한 번만 확인하고 종료 (요청 동작 테스트용)")
    p.add_argument("--test-alert", action="store_true", help="알림(소리/데스크톱/웹훅)만 테스트하고 종료")
    p.add_argument("--debug", action="store_true", help="응답 원문을 출력 (구조 진단용)")
    return p


def main() -> int:
    load_env()
    args = build_argparser().parse_args()

    if args.test_alert:
        print("🔔 알림 테스트…")
        if not args.no_sound:
            play_sound(2)
        notify_desktop("멜론 취소표 알림 (테스트)", "이렇게 알림이 옵니다 ✅")
        configured, sent = send_webhook("멜론 취소표 알림 테스트 ✅ (이 메시지가 보이면 웹훅 정상)")
        if configured == 0:
            print("  웹훅 미설정 — 로컬 알림(소리/데스크톱)만 사용됩니다.")
        elif sent == configured:
            print(f"  웹훅 전송 완료 ({sent}/{configured}).")
        else:
            print(f"  웹훅 일부 실패 ({sent}/{configured} 전송) — 위 오류 메시지 확인.")
        return 0

    if not os.path.exists(args.curl_file):
        print(f"[!] cURL 파일이 없습니다: {args.curl_file}\n")
        print("    1) 브라우저에서 멜론 로그인 → 예매 → 회차 선택 → '좌석 선택' 화면 진입")
        print("    2) F12 → Network 탭 → 필터 'summary' → summary.json 요청 클릭")
        print("    3) 우클릭 → Copy → 'Copy as cURL (bash)'")
        print(f"    4) 그 내용을 통째로 '{args.curl_file}' 에 저장 후 다시 실행")
        print("    (자세한 예시는 request.curl.example 참고)")
        return 1

    with open(args.curl_file, "r", encoding="utf-8") as f:
        curl_text = f.read()

    if "cookie" not in curl_text.lower() or "XXXXXXXX" in curl_text:
        print("[!] request.curl 에 실제 세션 쿠키가 안 보입니다.")
        print("    request.curl.example 안내대로, 로그인 후 좌석 화면의 summary.json 요청을")
        print("    'Copy as cURL'해서 저장했는지 확인하세요.")
        return 1

    try:
        spec = parse_curl(curl_text)
    except Exception as e:  # noqa: BLE001
        print(f"[!] cURL 파싱 실패: {e}")
        return 1

    if "summary.json" not in spec["url"]:
        print(f"[!] 경고: URL이 summary.json이 아닙니다 → {short_url(spec['url'])}")
        print("    좌석 '요약' 요청(block/summary.json)인지 확인하세요. 그래도 계속 시도합니다.\n")

    interval = max(args.interval, 1.5)
    if interval != args.interval:
        print(f"[i] 간격이 너무 짧아 {interval}s로 조정했습니다 (서버 예의상).")
    open_url = args.open_url or default_open_url(spec)

    print(f"▶ 모니터 시작 — {spec['method']} {short_url(spec['url'])}")
    print(f"  간격 {interval}s(+지터 {args.jitter}s) | 브라우저열기 {not args.no_browser} | 소리 {not args.no_sound}")
    print(f"  자리 발견 시 열 페이지: {open_url or '(없음)'}")
    print("  중지: Ctrl+C\n")

    poll = 0
    auth_fail = 0
    last_available = False
    last_alert_ts = 0.0

    try:
        while True:
            poll += 1
            status, text = fetch(spec)
            now = datetime.now().strftime("%H:%M:%S")
            if args.debug or args.once:
                preview = " ".join(text[:300].split())
                print(f"  [응답] HTTP {status} · {len(text)}B · {preview}")

            try:
                available, total = parse_summary(status, text)
                auth_fail = 0
            except AuthError as e:
                auth_fail += 1
                print(f"[{now}] #{poll}  ⚠ {e}")
                if auth_fail in (1, 5, 20, 50):
                    notify_desktop("멜론 모니터: 세션 확인 필요",
                                   "로그인이 풀렸을 수 있어요. 좌석 화면에서 cURL을 다시 복사하세요.")
                    if not args.no_sound:
                        play_sound(1)
                if args.once:
                    return 2
                time.sleep(interval + random.uniform(0, args.jitter))
                continue
            except ParseError as e:
                print(f"[{now}] #{poll}  ? 파싱 문제: {e}")
                if args.once:
                    return 2
                time.sleep(interval + random.uniform(0, args.jitter))
                continue

            if available:
                blocks = fmt_blocks(available)
                print(f"[{now}] #{poll}  🟢 자리 발견! 총 {total}석 → {blocks}")
                fire = (not last_available) or (time.time() - last_alert_ts >= args.remind_every)
                if fire:
                    if not args.no_sound:
                        play_sound(4)
                    notify_desktop("🎫 멜론 취소표 발견!", f"총 {total}석: {blocks}")
                    send_webhook(f"🎫 멜론 취소표! 총 {total}석: {blocks}\n지금 바로 예매하세요!")
                    if open_url and not args.no_browser and not last_available:
                        try:
                            webbrowser.open(open_url)
                        except Exception:  # noqa: BLE001
                            pass
                    last_alert_ts = time.time()
                last_available = True
            else:
                print(f"[{now}] #{poll}  ·  잔여석 없음")
                last_available = False

            if args.once:
                return 0 if available else 3
            time.sleep(interval + random.uniform(0, args.jitter))
    except KeyboardInterrupt:
        print("\n중지했습니다. 좋은 예매 되세요! 🎫")
        return 0


if __name__ == "__main__":
    sys.exit(main())
