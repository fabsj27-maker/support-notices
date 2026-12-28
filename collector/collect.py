"""K-Startup과 기업마당의 모집 중 공고를 모아 data/notices.json에 저장한다.

- 파이썬 기본 기능만 쓴다(설치할 것 없음). 비밀번호나 인증키도 쓰지 않는다.
- 공개된 공고 정보만 저장한다. 우리 사업 조건과 메모는 구글 시트에만 둔다.
- 한 사이트를 못 읽으면 그 사이트의 지난 공고를 그대로 두고, 마지막에 실패로 끝내 알린다.
"""
import html
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "notices.json")
UA = "Mozilla/5.0 (compatible; support-notice-reader/1.0)"
KS = "https://www.k-startup.go.kr/web/contents/bizpbanc-ongoing.do"
BIZ = "https://www.bizinfo.go.kr/sii/siia/"
DETAIL_LIMIT = {"K-Startup": 150, "기업마당": 40}  # 하루에 새로 여는 상세 페이지 수
PAUSE = {"www.k-startup.go.kr": 0.5, "www.bizinfo.go.kr": 3}  # 쪽 사이에 쉬는 초. 기업마당은 빨리 열면 접속을 막는다
MAX_PAGES = 150


def get(url, waits=(0, 3, 10), timeout=30):
    last = None
    for wait in waits:
        time.sleep(wait or PAUSE[url.split("/")[2]])
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ko"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # 접속 오류는 종류가 많아 모두 다시 시도한다
            last = e
    raise RuntimeError(f"{url} 접속 실패: {last}")


def text(s):
    s = re.sub(r"(?s)<(script|style)\b.*?</\1>|<!--.*?-->", " ", s)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def clean(s, n):
    """연락처를 지우고 길이를 줄인다."""
    s = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "", s)
    s = re.sub(r"(?<!\d)0\d{1,2}[-)\s.]\s?\d{3,4}[-\s.]\d{4}(?!\d)", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def first(pattern, s):
    m = re.search(pattern, s, re.S)
    return m.group(1).strip() if m else ""


# ---------- K-Startup ----------
def parse_kstartup(page):
    i = page.find('id="bizPbancList"')
    rows = []
    for li in page[i:].split('<li class="notice">')[1:] if i >= 0 else []:
        sn = first(r"go_view\((\d+)\)", li)
        title = text(first(r'<p class="tit">(.*?)</p>', li))
        if not sn or not title:
            continue
        info = [text(x) for x in re.findall(r'<span class="list">(.*?)</span>', li, re.S)]
        plain = [x for x in info if not re.match(r"(등록일자|시작일자|마감일자|조회)", x)]
        joined = " ".join(info)
        rows.append({
            "id": "ks-" + sn, "source": "K-Startup", "title": title,
            "org": plain[-1] if plain else "",
            "category": text(first(r'<span class="flag type\d+">(.*?)</span>', li)),
            "start": first(r"시작일자 ([\d-]{10})", joined), "end": first(r"마감일자 ([\d-]{10})", joined),
            "posted": first(r"등록일자 ([\d-]{10})", joined),
            "url": f"{KS}?schM=view&pbancSn={sn}",
        })
    return rows


def list_kstartup(before, full, today):
    """매번 전체를 읽는다. (목록, 끝까지 읽었는지)를 돌려준다."""
    found = {}
    for cls in ("PBC010", "PBC020"):
        for p in range(1, MAX_PAGES):
            rows = parse_kstartup(get(f"{KS}?pbancClssCd={cls}&page={p}"))
            new = [r for r in rows if r["id"] not in found]
            if not new:
                break
            found.update((r["id"], r) for r in new)
    if len(found) < len(before) * 0.3:  # 갑자기 확 줄면 사이트 구조가 바뀐 것으로 본다
        raise RuntimeError(f"목록이 {len(found)}건뿐이에요(지난번 {len(before)}건)")
    return found, True


def detail_kstartup(page):
    t = text(page)
    m = re.search(r"지원분야 (.{0,40}?) 대상연령 (.{0,120}?) 기관구분 .{0,40}? 담당부서 .{0,80}? 지역 (.{0,120}?) "
                  r"접수기간 .{0,80}? 주관기관명 .{0,80}? 대상 (.{0,200}?) 창업업력 (.{0,120}?) 연락처", t)
    body = t[m.end():] if m else t
    want = first(r"신청대상 (.*?)(?: 제외대상| 제출서류| 선정절차)", body)
    give = first(r"지원내용 (.*?)(?: 문의처| 첨부파일)", body)
    d = {"target": clean(want, 400), "summary": clean(give, 400)}
    if m:
        d.update(age=m.group(2), region=m.group(3), who=m.group(4), years=m.group(5))
    return d


# ---------- 기업마당 ----------
def parse_bizinfo(page):
    rows = []
    for tr in re.findall(r"<tr>(.*?)</tr>", page, re.S):
        pid = first(r"pblancId=(PBLN_\d+)", tr)
        td = [text(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if not pid or len(td) < 7:
            continue
        dates = re.findall(r"\d{4}-\d{2}-\d{2}", td[3])
        tag = re.match(r"\[([^\]]+)\]", td[2])
        rows.append({
            "id": "bz-" + pid[5:].lstrip("0"), "source": "기업마당", "title": td[2],
            "org": td[5] or td[4], "category": td[1],
            "start": dates[0] if len(dates) == 2 else "", "end": dates[1] if len(dates) == 2 else "",
            "period": "" if len(dates) == 2 else td[3], "posted": td[6],
            "region": tag.group(1) if tag else "",
            "url": f"{BIZ}selectSIIA200Detail.do?pblancId={pid}",
        })
    return rows


def list_bizinfo(before, full, today):
    """처음에는 끝까지, 그다음부터는 새 공고가 없는 쪽까지만 읽고 지난 목록에 더한다."""
    found, done = {}, False
    for p in range(1, MAX_PAGES):
        try:
            rows = parse_bizinfo(get(f"{BIZ}selectSIIA200View.do?rows=15&cpage={p}&schEndAt=N"))
        except RuntimeError as e:
            if not found:
                raise
            print(f"기업마당 {p}쪽에서 멈춤, 내일 이어서 읽음: {e}", file=sys.stderr)
            break
        new = [r for r in rows if r["id"] not in found]
        found.update((r["id"], r) for r in new)
        if not new or (full and p >= 5 and all(r["id"] in before for r in rows)):
            done = True
            break
    keep = {k: v for k, v in before.items() if not v["end"] or v["end"] >= today}
    return {**keep, **found}, done


def detail_bizinfo(page):
    t = first(r"사업개요 (.*?) 사업신청 방법", text(page))
    parts = [x.strip() for x in t.split("☞")]
    return {"summary": clean(" ".join([parts[0]] + parts[2:]), 400), "target": clean(parts[1], 400) if len(parts) > 1 else ""}


# ---------- 합치기 ----------
SOURCES = {
    "K-Startup": (list_kstartup, detail_kstartup),
    "기업마당": (list_bizinfo, detail_bizinfo),
}
DETAIL_KEYS = ("target", "summary", "age", "who", "years", "detailed")


def far(n):
    """제목에 서울이 아닌 지역만 적힌 공고는 상세를 열지 않는다."""
    return n["source"] == "기업마당" and n["region"] and not re.search("서울|전국", n["region"])


def collect(name, old, full, today):
    lister, detail = SOURCES[name]
    before = {k: v for k, v in old.items() if v["source"] == name}
    try:
        rows, full = lister(before, full, today)
        if not rows:
            raise RuntimeError("공고를 하나도 찾지 못했어요")
    except Exception as e:
        print(f"[{name}] {e}", file=sys.stderr)
        return before, {"ok": False, "count": len(before), "full": full, "error": str(e)[:200]}
    for k, n in rows.items():
        p = before.get(k, {})
        n["firstSeen"] = p.get("firstSeen", today)
        if p.get("detailed") and p["title"] == n["title"] and p["end"] == n["end"]:
            n.update({x: p[x] for x in DETAIL_KEYS if x in p})
            n["region"] = n.get("region") or p.get("region", "")

    todo = [n for n in rows.values() if not n.get("detailed") and not far(n)]
    todo.sort(key=lambda n: n.get("posted", ""), reverse=True)
    done = streak = 0
    for n in todo[:DETAIL_LIMIT[name]]:
        try:
            n.update(detail(get(n["url"], waits=(0,), timeout=12)))
            n["detailed"] = True
            done, streak = done + 1, 0
        except Exception as e:
            streak += 1
            print(f"상세 실패 {n['id']}: {e}", file=sys.stderr)
            if streak >= 3:  # 사이트가 막기 시작하면 멈추고 다음 날 이어서 연다
                break
    return rows, {"ok": True, "count": len(rows), "full": full, "detailLeft": len(todo) - done}


def main():
    now = datetime.now(KST)
    today = now.strftime("%Y-%m-%d")
    try:
        with open(OUT, encoding="utf-8") as f:
            saved = json.load(f)
    except FileNotFoundError:
        saved = {"notices": [], "sources": {}}
    old = {n["id"]: n for n in saved["notices"]}
    result, status = {}, {}
    # 서로 다른 사이트라 동시에 읽는다. 한 사이트 안에서는 한 번에 한 쪽씩만 읽는다.
    with ThreadPoolExecutor(len(SOURCES)) as pool:
        for name, (rows, st) in zip(SOURCES, pool.map(lambda x: collect(x, old, saved["sources"].get(x, {}).get("full", False), today), SOURCES)):
            result.update(rows)
            status[name] = st

    notices = sorted(result.values(), key=lambda n: (n.get("posted", ""), n["id"]), reverse=True)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"updatedAt": now.isoformat(timespec="seconds"), "sources": status, "notices": notices},
                  f, ensure_ascii=False, indent=1)
    print(json.dumps(status, ensure_ascii=False))
    return 0 if all(s["ok"] for s in status.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
