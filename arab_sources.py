"""
القناة العربية الناقلة + المعلّق لكل مباراة (مثل Sat Air، لكن من مصادر تسمح بالقراءة الآلية).

  1. FilGoal   : صفحة كل مباراة فيها JSON (viewModelData) بداخله TvCoverage:
                 [{TvChannelName, SatelliteName, CommenterName}]  ← القناة + القمر + المعلّق
  2. Yallakora : قائمة اليوم فيها القناة الناقلة لكل مباراة (بدون معلّق) — احتياط.

ملاحظة: YSScores (مصدر Sat Air) محمي بتحدّي Cloudflare ضد البرامج، فلا نستخدمه.
كل الأوقات في المصدرين بتوقيت القاهرة.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

CAIRO = ZoneInfo("Africa/Cairo")
FG = "https://www.filgoal.com"
YK = "https://www.yallakora.com"


# ─────────────────────────── تطبيع الأسماء العربية ───────────────────────────
_AR_STOP = {"نادي", "فريق", "اف", "سي", "اس", "fc", "sc", "cf"}


def ar_norm(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"[ً-ْٰـ]", "", s)          # تشكيل وتطويل
    s = re.sub(r"[أإآٱ]", "ا", s).replace("ة", "ه").replace("ى", "ي").replace("ئ", "ي").replace("ؤ", "و")
    s = re.sub(r"[^\w\s]", " ", s)
    words = [re.sub(r"^ال", "", w) for w in s.split() if w not in _AR_STOP]
    return " ".join(w for w in words if w)


def ar_sim(a: str, b: str) -> float:
    a, b = ar_norm(a), ar_norm(b)
    if not a or not b:
        return 0.0
    if a == b or (len(a) > 3 and len(b) > 3 and (a in b or b in a)):
        return 1.0
    return SequenceMatcher(None, a.replace(" ", ""), b.replace(" ", "")).ratio()


def pair_score(h1: str, a1: str, h2: str, a2: str) -> float:
    s = (ar_sim(h1, h2) + ar_sim(a1, a2)) / 2
    return max(s, (ar_sim(h1, a2) + ar_sim(a1, h2)) / 2)


# ─────────────────────────── أسماء القنوات ───────────────────────────
def channel_en(name: str, cfg: dict) -> str:
    """اسم القناة كما يُعرض ويُبحث عنه: «بى ان سبورت اكسترا 1» → «beIN SPORTS XTRA 1»."""
    n = re.sub(r"\s+", " ", (name or "").strip())
    for pat, rep in cfg.get("arab_channel_names", []):
        if re.fullmatch(pat, n, flags=re.I):
            return re.sub(pat, rep, n, flags=re.I).strip()
    return n


# ─────────────────────────── FilGoal ───────────────────────────
def filgoal_day(fetch, day: date) -> list[str]:
    """أرقام مباريات يوم (بتوقيت القاهرة) من FilGoal."""
    html = fetch(f"{FG}/matches/?date={day.isoformat()}", f"fg_{day}")
    if not html:
        return []
    return list(dict.fromkeys(re.findall(r'href="/matches/(\d+)/', html)))


def filgoal_match(fetch, mid: str) -> dict | None:
    html = fetch(f"{FG}/matches/{mid}/", f"fgm_{mid}")
    if not html:
        return None
    m = re.search(r"var viewModelData\s*=\s*(\{.*?\});\s*\n", html, re.S)
    if not m:
        i = html.find("var viewModelData")
        if i < 0:
            return None
        # احتياط: نقطع الـ JSON بموازنة الأقواس
        j, depth, k = html.find("{", i), 0, None
        for k in range(j, len(html)):
            c = html[k]
            depth += c == "{"
            depth -= c == "}"
            if depth == 0:
                break
        raw = html[j:k + 1]
    else:
        raw = m.group(1)
    try:
        d = json.loads(raw)
    except ValueError:
        return None
    try:
        ko = datetime.fromisoformat(d["Date"]).replace(tzinfo=CAIRO)
    except (KeyError, ValueError, TypeError):
        return None
    tv = []
    for t in d.get("TvCoverage") or []:
        name = (t.get("TvChannelName") or "").strip()
        if name:
            tv.append({"name": name, "satellite": (t.get("SatelliteName") or "").strip(),
                       "commentator": (t.get("CommenterName") or "").strip()})
    return {"src": "filgoal", "id": mid, "home": d.get("HomeTeamName", ""), "away": d.get("AwayTeamName", ""),
            "comp": d.get("ChampionshipName", ""), "kickoff": ko.astimezone(timezone.utc).isoformat(),
            "stadium": d.get("StadiumName") or "", "referee": d.get("RefereeName") or "", "tv": tv}


# ─────────────────────────── Yallakora ───────────────────────────
def yallakora_day(fetch, day: date) -> list[dict]:
    html = fetch(f"{YK}/match-center?date={day.month}/{day.day}/{day.year}", f"yk_{day}")
    if not html:
        return []
    out = []
    for card in re.split(r'<div class="\d+ matchCard matchesList">', html)[1:]:
        t = re.search(r"<h2>\s*([^<]+?)\s*</h2>", card)
        comp = t.group(1).strip() if t else ""
        for it in re.split(r"<div liveScoreMatchId=", card)[1:]:
            teams = re.findall(r"<p>\s*([^<]+?)\s*</p>", it)[:2]
            tm = re.search(r'class="time">\s*(\d{1,2}):(\d{2})\s*<', it)
            ch = re.search(r'class="channel icon-channel">\s*([^<]*?)\s*<', it)
            if len(teams) < 2 or not tm:
                continue
            ko = datetime(day.year, day.month, day.day, int(tm.group(1)), int(tm.group(2)), tzinfo=CAIRO)
            tv = [{"name": ch.group(1), "satellite": "", "commentator": ""}] if ch and ch.group(1) else []
            out.append({"src": "yallakora", "home": teams[0], "away": teams[1], "comp": comp,
                        "kickoff": ko.astimezone(timezone.utc).isoformat(), "tv": tv})
    return out


# ─────────────────────────── التجميع ───────────────────────────
def collect(fetch, days: list[date], cache: dict, log, refresh_hours: float = 6) -> list[dict]:
    """كل مباريات المصدرين للأيام المطلوبة (بتوقيت القاهرة: يوم قبل ويوم بعد للاحتياط)."""
    now = datetime.now(timezone.utc)
    wanted = sorted({d + timedelta(days=k) for d in days for k in (-1, 0)})
    out: list[dict] = []
    fg = cache.setdefault("filgoal", {})
    for d in wanted:
        ids = filgoal_day(fetch, d)
        log(f"  FilGoal {d}: {len(ids)} مباراة")
        for mid in ids:
            c = fg.get(mid)
            fresh = c and now - datetime.fromisoformat(c["checked"]) < timedelta(hours=refresh_hours)
            # مباراة انتهت ولها قنوات محفوظة لا تُطلب مرة أخرى
            done = c and c.get("data") and datetime.fromisoformat(c["data"]["kickoff"]) < now - timedelta(hours=3)
            if not (fresh or done):
                data = filgoal_match(fetch, mid)
                if data:
                    fg[mid] = {"checked": now.isoformat(), "data": data}
                    c = fg[mid]
            if c and c.get("data"):
                out.append(c["data"])
    for d in wanted:
        rows = yallakora_day(fetch, d)
        log(f"  Yallakora {d}: {len(rows)} مباراة")
        out += rows
    # تنظيف الذاكرة من المباريات القديمة
    old = (now - timedelta(days=3)).isoformat()
    for k in [k for k, v in fg.items() if v.get("data", {}).get("kickoff", "9") < old]:
        fg.pop(k)
    return out


def merge_tv(arab: list[dict], home: str, away: str, ko: datetime) -> list[dict]:
    """القنوات العربية + المعلق من كل المصادر (FilGoal أولاً)، بدون تكرار."""
    tv, seen = [], set()
    cands = [a for a in arab if abs((datetime.fromisoformat(a["kickoff"]) - ko).total_seconds()) <= 25 * 60
             and pair_score(home, away, a["home"], a["away"]) >= 0.62]
    cands.sort(key=lambda a: a["src"] != "filgoal")
    for a in cands:
        for t in a["tv"]:
            key = re.sub(r"\W|hd$", "", t["name"].lower())
            if key in seen:
                if t.get("commentator"):
                    for x in tv:
                        if re.sub(r"\W|hd$", "", x["name"].lower()) == key and not x["commentator"]:
                            x["commentator"] = t["commentator"]
                continue
            seen.add(key)
            tv.append(dict(t))
    return tv


def stadium(arab: list[dict], home: str, away: str, ko: datetime) -> str:
    """ملعب المباراة من FilGoal (إن وُجد)."""
    for a in arab:
        if a["src"] == "filgoal" and a.get("stadium") and \
                abs((datetime.fromisoformat(a["kickoff"]) - ko).total_seconds()) <= 25 * 60 and \
                pair_score(home, away, a["home"], a["away"]) >= 0.62:
            return re.sub(r"\s*\([^)]*\)\s*$", "", a["stadium"])
    return ""
