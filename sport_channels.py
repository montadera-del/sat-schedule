#!/usr/bin/env python3
"""
جدول المباريات + كل القنوات الناقلة + القمر والتردد والتشفير.

المصادر:
  1. LiveSoccerTV  : قائمة مباريات اليوم، ولكل مباراة القنوات الناقلة في كل دولة.
  2. KingOfSat     : لكل قناة: القمر، التردد، الاستقطاب، معدل الترميز، التشفير.
  3. 365Scores     : كل مباريات العالم بالعربي (الفرق، الشعارات، البطولات وترتيبها حسب الشعبية).
  4. FilGoal + Yallakora : القناة العربية الناقلة والمعلّق (انظر arab_sources.py).

المخرجات:
  out/matches.json   ← يقرأه التطبيق
  out/unmatched.txt  ← قنوات لم يُعثر لها على تردد (أضف لها alias في config.json)
  cache/channels_db.json ← ذاكرة الترددات (تُحدّث كل channel_cache_days يوم)

التشغيل:
  python sport_channels.py                 # اليوم
  python sport_channels.py --date 2026-11-25
  python sport_channels.py --all           # بدون فلترة البطولات
  python sport_channels.py --limit 3 --debug   # تجربة سريعة + حفظ صفحات HTML في debug/
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus, urljoin
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

import arab_sources
import channel_book

ROOT = Path(__file__).resolve().parent
LST = "https://www.livesoccertv.com"
KOS = "https://en.kingofsat.net"

CFG: dict = {}
DEBUG = False
_session = None


# ───────────────────────────── شبكة ─────────────────────────────
import threading
_tls = threading.local()


def _get_session():
    """جلسة لكل خيط: curl_cffi (يقلّد كروم) وإلا requests."""
    if getattr(_tls, "s", None) is not None:
        return _tls.s
    _tls.s = _new_session()
    return _tls.s


def _new_session():
    _session = None
    try:
        from curl_cffi import requests as creq  # type: ignore
        return creq.Session(impersonate="chrome")
    except ImportError:
        import requests
        _session = requests.Session()
        _session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        })
    return _session


_rate_lock = threading.Lock()
_last_by_host: dict[str, float] = {}


def _host_delay(url: str) -> tuple[str, float]:
    from urllib.parse import urlparse
    host = urlparse(url).netloc
    for k, v in CFG.get("host_delays", {}).items():
        if k in host:
            return host, float(v)
    return host, float(CFG.get("request_delay_seconds", 0.4))


def fetch(url: str, debug_name: str | None = None) -> str | None:
    """طلب مع فاصل زمني خاص بكل موقع (آمن مع عدة خيوط)، وانتظار أطول عند 429."""
    host, delay = _host_delay(url)
    for attempt in range(4):
        while True:
            with _rate_lock:
                wait = delay - (time.time() - _last_by_host.get(host, 0))
                if wait <= 0:
                    _last_by_host[host] = time.time()
                    break
            time.sleep(wait)
        try:
            r = _get_session().get(url, timeout=30)
            if r.status_code == 200:
                if DEBUG and debug_name:
                    d = ROOT / "debug"
                    d.mkdir(exist_ok=True)
                    (d / f"{debug_name}.html").write_text(r.text, encoding="utf-8")
                return r.text
            if r.status_code == 429:
                pause = 30 * (attempt + 1)
                log(f"  … الموقع طلب التمهّل، انتظار {pause} ثانية")
                with _rate_lock:
                    _last_by_host[host] = time.time() + pause
                continue
            log(f"  ! HTTP {r.status_code} ← {url}")
            if r.status_code in (403, 404):
                return None
        except Exception as e:  # noqa: BLE001
            log(f"  ! {type(e).__name__}: {e} ← {url}")
        time.sleep(3 * (attempt + 1))
    return None


def log(msg: str):
    print(msg, file=sys.stderr, flush=True)


# ─────────────────────────── أدوات نصوص ───────────────────────────
def norm(s: str) -> str:
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)          # MagentaSport → Magenta Sport
    s = re.sub(r"(\d)([A-Za-z])", r"\1 \2", s)          # 5Sport → 5 Sport
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace("+", " plus ").replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


QUALITY = {"hd", "uhd", "fhd", "sd", "4k", "hevc", "tv", "channel"}


def tokens(s: str) -> set[str]:
    return {t for t in norm(s).split() if t not in QUALITY}


def slug_safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s)[:60]


# ───────────────────── 1) مباريات اليوم من LST ─────────────────────
def competition_info(name: str) -> tuple[int, str] | None:
    """ترتيب البطولة (حسب القوة، من config.json) واسمها العربي، أو None إن لم تكن ضمن القائمة."""
    if re.search(r"women|femen|frauen|u-?\d\d|youth|reserve|primavera", name, re.I):
        return None
    for i, (pat, ar) in enumerate(CFG["competitions"]):
        if re.search(pat, name, re.I):
            return i, ar
    return None


def parse_schedule(html: str) -> list[dict]:
    """صفوف tr.matchrow بالترتيب، وعنوان البطولة من span.r_compname الذي يسبقها."""
    soup = BeautifulSoup(html, "html.parser")
    current_comp = ""
    out, seen = [], set()
    for el in soup.select("tr.sortable_comp, tr.matchrow"):
        if "sortable_comp" in (el.get("class") or []):
            link = el.find("a", class_="r_complink") or el
            current_comp = link.get_text(" ", strip=True)
            continue
        a = el.find("a", href=re.compile(r"/match/"))
        if not a:
            continue
        url = urljoin(LST, a["href"].split("#")[0])
        if url in seen:
            continue
        seen.add(url)
        title = (a.get("title") or a.get_text(" ", strip=True)).strip()
        if " vs " not in title:
            continue
        ts = el.find(class_="ts", attrs={"dv": True})
        ko_utc = None
        if ts and ts["dv"].isdigit():
            ko_utc = datetime.fromtimestamp(int(ts["dv"]) / 1000, timezone.utc).isoformat()
        home, away = [x.strip() for x in title.split(" vs ", 1)]
        out.append({
            "competition": current_comp, "home": home, "away": away, "url": url,
            "lst_id": el.get("id"), "ko_utc": ko_utc, "has_tv": el.get("data-has-tv") != "0",
        })
    return out


# ───────────────── 2) القنوات الناقلة لكل مباراة ─────────────────
def _ld_objects(soup):
    for sc in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(sc.string or "")
        except Exception:  # noqa: BLE001
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            o = stack.pop(0)
            if isinstance(o, dict):
                if "@graph" in o:
                    stack.extend(o["@graph"])
                yield o


def parse_match_page(html: str) -> tuple[str | None, dict[str, list[str]], dict]:
    """من JSON-LD: (startDate, {القناة: [الدول]}, معلومات إضافية)."""
    soup = BeautifulSoup(html, "html.parser")
    start, extra = None, {}
    channels: dict[str, list[str]] = {}
    for o in _ld_objects(soup):
        t = o.get("@type")
        if t == "SportsEvent":
            start = o.get("startDate") or start
            extra["venue"] = (o.get("location") or {}).get("name", "")
            extra["status"] = (o.get("eventStatus") or "").rsplit("/", 1)[-1]
        elif t == "BroadcastEvent":
            svc = o.get("publishedOn") or {}
            name = (svc.get("name") or "").strip()
            if not name:
                continue
            area = svc.get("areaServed") or {}
            areas = area if isinstance(area, list) else [area]
            lst = channels.setdefault(name, [])
            for ar in areas:
                c = ar.get("name") if isinstance(ar, dict) else str(ar)
                if c and c not in lst:
                    lst.append(c)
    # الجدول الكامل (JSON-LD أحياناً يحوي جزءاً فقط من القنوات)
    table = soup.find("table", class_="ichannels")
    if table:
        for tr in table.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) < 2:
                continue
            country = tds[0].get_text(" ", strip=True)
            for a in tds[1].find_all("a", href=re.compile(r"/channels/")):
                name = a.get_text(" ", strip=True)
                if not name:
                    continue
                lst = channels.setdefault(name, [])
                if country and country not in lst:
                    lst.append(country)
    return start, channels, extra


# ──────────────── 3) القمر والتردد من KingOfSat ────────────────
CAS = ["Conax", "Viaccess", "Irdeto", "Nagravision", "Nagra", "Videoguard", "VideoGuard", "Mediaguard",
       "Cryptoworks", "BISS", "PowerVu", "Verimatrix", "Tandberg", "Seca", "DRE-Crypt", "Bulcrypt", "Clear"]


def parse_kos(html: str) -> list[dict]:
    """جداول KingOfSat: tr.frequency-row (التردد) يليه table.kos-channel-table (القنوات)."""
    soup = BeautifulSoup(html, "html.parser")
    results, tp = [], None
    for el in soup.select("tr.frequency-row, table.kos-channel-table tr[data-channel-id]"):
        tds = el.find_all("td", recursive=False)
        if "frequency-row" in (el.get("class") or []):
            pos = re.search(r"(\d{1,3}(?:\.\d)?)\s*°\s*([EW])", tds[0].get_text())
            fp = re.search(r"(\d{4,5})(?:\.\d+)?\s*([HVLR])", tds[2].get_text(" ", strip=True))
            if not (pos and fp):
                tp = None
                continue
            sat_a = tds[1].find("a")
            sr = tds[7].get_text(strip=True) if len(tds) > 7 else ""
            fec = tds[8].get_text(strip=True) if len(tds) > 8 else ""
            tp = {
                "position": f"{float(pos.group(1)):.1f}{pos.group(2)}",
                "satellite": (sat_a.get_text(strip=True) if sat_a else tds[1].get_text(strip=True)),
                "frequency": int(fp.group(1)),
                "polarization": fp.group(2),
                "symbol_rate": int(sr) if sr.isdigit() else None,
                "fec": fec,
                "standard": tds[5].get_text(strip=True) if len(tds) > 5 else "",
            }
            continue
        if tp is None:
            continue
        ch = el.find("td", class_="ch")
        if not ch:
            continue
        a = ch.find("a")
        name = ch.get_text(" ", strip=True)
        cid = (a.get("title") or "").replace("Id:", "").strip() if a else ""
        enc_td = el.find("span", class_="encryption-label") or (tds[5] if len(tds) > 5 else None)
        enc = " / ".join(enc_td.stripped_strings) if enc_td else ""
        def cell(cls):
            c = el.find("td", class_=cls)
            return c.get_text(" ", strip=True) if c else ""
        results.append({
            **tp, "name": name, "kos_id": cid, "country": cell("pays"), "package": cell("bq"),
            "encryption": enc,
            "free": enc == "" or enc.lower() in ("clear", "fta", "free", "free to air"),
        })
    return results


_html_cache: dict[str, str | None] = {}


def fetch_cached(url: str, debug_name: str | None = None) -> str | None:
    if url not in _html_cache:
        _html_cache[url] = fetch(url, debug_name)
    return _html_cache[url]


def alias_for(name: str) -> tuple[str, list[str]]:
    """يرجع (نص البحث في KingOfSat, [الأسماء المقبولة]). يدعم alias نصي أو {query, match} أو regex."""
    a = CFG["aliases"].get(name)
    if isinstance(a, dict):
        return a["query"], a.get("match") or [a["query"]]
    if isinstance(a, str):
        return a, [a]
    for pat, rep in CFG.get("regex_aliases", []):
        if re.fullmatch(pat, name, flags=re.I):
            new = re.sub(pat, rep, name, flags=re.I)
            return new, [new]
    return name, [name]


def is_online_only(name: str) -> bool:
    low = name.lower()
    return any(re.search(p, low) for p in CFG["online_only_patterns"])


def same_channel(lst_name: str, kos: dict, use_id: bool = False) -> bool:
    a = tokens(lst_name)
    return bool(a) and a == tokens(kos["kos_id"] if use_id else kos["name"])


def needs_lookup(name: str, db: dict) -> bool:
    c = db.get(name)
    if not c:
        return True
    age = datetime.now(timezone.utc) - datetime.fromisoformat(c["checked"])
    return age > timedelta(days=CFG.get("channel_cache_days", 7))


def resolve_channel(name: str, db: dict, countries: list[str] | None = None) -> dict:
    """يرجع {"status": "sat"/"online"/"unmatched", "sat": [...]}، مع ذاكرة محلية."""
    cached = db.get(name)
    max_age = timedelta(days=CFG.get("channel_cache_days", 7))
    if cached and datetime.fromisoformat(cached["checked"]) > datetime.now(timezone.utc) - max_age:
        return cached
    entry = {"status": "online", "sat": [], "checked": datetime.now(timezone.utc).isoformat()}
    if not is_online_only(name):
        query, targets = alias_for(name)
        queries = [query]
        split = re.sub(r"(\d)([A-Za-z])", r"\1 \2", re.sub(r"([a-z])([A-Z])", r"\1 \2", query))
        if split != query:
            queries.append(split)
        words = re.sub(r"\b(HD|SD|UHD|4K)\b", "", split, flags=re.I).split()
        country_words = {norm(c) for c in (countries or [])} | {
            "croatia", "serbia", "romania", "greece", "poland", "italy", "italia", "france", "germany",
            "spain", "portugal", "turkey", "israel", "hungary", "bulgaria", "slovenia", "uk", "hr", "srb"}
        if len(words) > 2 and targets == [query] and norm(words[-1]) in country_words:
            queries.append(" ".join(words[:-1]))      # بدون اسم الدولة في آخر الاسم
        found = []
        for q in dict.fromkeys(queries):
            html = fetch_cached(f"{KOS}/find.php?question={quote_plus(q)}", f"kos_{slug_safe(q)}")
            if not html:
                continue
            rows = parse_kos(html)
            tg = targets + [q]
            found = [r for r in rows if any(same_channel(t, r) for t in tg)] or \
                    [r for r in rows if r["kos_id"] and any(same_channel(t, r, use_id=True) for t in tg)]
            if found:
                break
        uniq = {}
        for r in found:
            uniq[(r["position"], r["frequency"], r["polarization"])] = r
        entry["sat"] = list(uniq.values())
        entry["status"] = "sat" if entry["sat"] else "unmatched"
    db[name] = entry
    return entry


def fix_positions(sats: list[dict]) -> list[dict]:
    """نسخ الترددات مع توحيد المواقع المتجاورة (KingOfSat يضع ترددات نايل سات تحت 8.0W) وحذف المكرر."""
    alias = CFG.get("position_alias", {})
    out, seen = [], set()
    for x in sats:
        x = dict(x)
        if x["position"] in alias:
            x["position"] = alias[x["position"]]
            x["satellite_ar"] = ""
        k = (x["position"], int(x["frequency"]), x.get("polarization", ""))
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out


def sat_sort_key(s: dict):
    pr = CFG["satellite_priority"]
    return (0 if s["free"] else 1, pr.index(s["position"]) if s["position"] in pr else len(pr), s["frequency"])


# ───────────────────────────── الوقت ─────────────────────────────
def to_local(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(CFG["timezone"]))


ARAB_COUNTRIES = {
    "Algeria", "Bahrain", "Comoros", "Djibouti", "Egypt", "Iraq", "Jordan", "Kuwait", "Lebanon", "Libya",
    "Mauritania", "Morocco", "Oman", "Palestine", "Qatar", "Saudi Arabia", "Somalia", "Sudan", "Syria",
    "Tunisia", "United Arab Emirates", "Yemen"}
NON_ARABIC = re.compile(r"english|french|\ben\b|\bfr\b", re.I)

# دول تظهر مع باقات أفريقية (SuperSport/DStv/Canal+ Afrique…) وليست مقياساً لصاحب الحقوق العربي
ARAB_CORE = ARAB_COUNTRIES - {"Somalia", "Sudan", "Djibouti", "Comoros", "Mauritania"}
NOT_ARAB_NETWORK = re.compile(r"supersport|dstv|canal\+|startimes|azam|zbc|gotv|\bnow\b", re.I)

# أسماء الدول بين LiveSoccerTV و KingOfSat + دول تتشارك نفس القنوات
_COUNTRY_SAME = {"the netherlands": "netherlands", "united kingdom": "great britain", "uk": "great britain",
                 "ireland republic": "ireland", "czech republic": "czech", "czech republic ": "czech",
                 "bosnia and herzegovina": "bosnia", "north macedonia": "macedonia", "usa": "united states",
                 "united states of america": "united states", "uae": "united arab emirates"}
_COUNTRY_GROUPS = [
    {"czech", "slovakia"},
    {"serbia", "croatia", "bosnia", "slovenia", "macedonia", "montenegro", "kosovo"},
    {"albania", "kosovo"}, {"greece", "cyprus"}, {"great britain", "ireland"},
    {"sweden", "norway", "denmark", "finland"}, {"estonia", "latvia", "lithuania"},
    {"austria", "germany", "switzerland"}, {"belgium", "netherlands", "luxembourg"},
]


def _cnorm(c: str) -> str:
    c = (c or "").strip().lower()
    return _COUNTRY_SAME.get(c, c)


def kos_country(x: dict) -> str:
    """بلد تردد KingOfSat، مصحّح من اسم الباقة لما يكون علم البلد بالموقع غلط
    (مثلاً VTM 2 بباقة «TV Vlaanderen» مكتوب بلدها Belarus، وCanal+ Extra 1 بباقة «Platforma Canal+» مكتوب Sweden)."""
    pkg = (x.get("package") or "").lower()
    for key, country in CFG.get("package_country", {}).items():
        if key.lower() in pkg:
            return country
    return x.get("country", "") or ""


def country_ok(kos_country: str, lst_countries: list[str]) -> bool:
    """هل تردد KingOfSat (لبلد معيّن) يصلح لقناة يذكرها LiveSoccerTV لهذه الدول؟"""
    k = _cnorm(kos_country)
    if k in ("", "undefined", "international", "europe", "multi"):
        return True
    if k in CFG.get("arab_sat_countries", ["qatar", "saudi arabia", "united arab emirates", "egypt"]):
        k = "arab"
    want = set()
    for c in lst_countries or []:
        c = _cnorm(c)
        want.add("arab" if c in {x.lower() for x in ARAB_COUNTRIES} else c)
    if not want or k in want:
        return True
    return any(k in g and (want & g) for g in _COUNTRY_GROUPS)


# دول يصلها بث الأقمار التي يختارها المستخدم: قناة بلا بلد معروف تُقبل فقط لهذه الدول
SAT_REGION = {c.lower() for c in ARAB_COUNTRIES} | {x.lower() for x in (
    "Albania Andorra Armenia Austria Azerbaijan Belarus Belgium Bulgaria Croatia Cyprus Denmark Estonia Finland France "
    "Georgia Germany Greece Hungary Iceland Iran Ireland Israel Italy Kazakhstan Kosovo Kyrgyzstan Latvia Lithuania "
    "Luxembourg Malta Moldova Monaco Montenegro Netherlands Norway Poland Portugal Romania Russia Serbia Slovakia "
    "Slovenia Spain Sweden Switzerland Tajikistan Turkey Turkmenistan Ukraine Uzbekistan Afghanistan Pakistan").split()} | {
    "great britain", "ireland republic", "czech republic", "bosnia and herzegovina", "macedonia", "north macedonia",
    "san marino", "united kingdom"}


def rights_for(comp_ar: str) -> dict | None:
    """صاحب الحقوق في الوطن العربي من config (arab_rights) — مثل جدول الحقوق في Sat Air."""
    for r in CFG.get("arab_rights", []):
        if comp_ar in r["competitions"]:
            return r
    return None
AR_DAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
AR_MONTHS = ["كانون الثاني", "شباط", "آذار", "نيسان", "أيار", "حزيران", "تموز", "آب", "أيلول",
             "تشرين الأول", "تشرين الثاني", "كانون الأول"]


def ar_date(dt: datetime) -> str:
    return f"{AR_DAYS[dt.weekday()]} {dt.day} {AR_MONTHS[dt.month - 1]}"


def ar_12h(dt: datetime) -> str:
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d} {'ص' if dt.hour < 12 else 'م'}"


# ─────────────────────── 365Scores: أسماء عربية ───────────────────────
S365 = ("https://webws.365scores.com/web/games/?langId={lang}&timezoneName=UTC&userCountryId=-1"
        "&appTypeId=5&sports=1&startDate={d}&endDate={d}")


COMP365: dict[int, dict] = {}


def tv_365(day: date, country_id: str) -> dict[int, list[str]]:
    """365Scores: القنوات الناقلة لكل مباراة في بلد معيّن (6 = إسرائيل، 122 = السعودية)، بالاسم الدقيق للمباراة."""
    out: dict[int, list[str]] = {}
    ids = set()
    for d in (day - timedelta(days=1), day):
        txt = fetch(S365.format(lang=1, d=d.strftime("%d/%m/%Y")).replace("userCountryId=-1", f"userCountryId={country_id}"))
        try:
            for g in json.loads(txt or "{}").get("games", []):
                if g.get("hasTVNetworks"):
                    ids.add(g["id"])
        except ValueError:
            pass
    now = datetime.now(timezone.utc)
    for gid in ids:
        key = f"tv365:{country_id}:{gid}"
        c = MATCH_CACHE.get(key)
        if c and now - datetime.fromisoformat(c["checked"]) < timedelta(hours=CFG.get("match_cache_hours", 6)):
            out[gid] = c["names"]
            continue
        txt = fetch(f"https://webws.365scores.com/web/game/?appTypeId=5&langId=1&timezoneName=UTC"
                    f"&userCountryId={country_id}&gameId={gid}")
        try:
            names = [n.get("name", "") for n in (json.loads(txt or "{}").get("game") or {}).get("tvNetworks", []) if n.get("name")]
        except ValueError:
            continue
        MATCH_CACHE[key] = {"checked": now.isoformat(), "names": names}
        out[gid] = names
    return out


def add_country_tv(r: dict, names: list[str], country: str, db: dict, unmatched: dict, sat_count: dict, sat_names: dict):
    """القنوات الدقيقة لهذه المباراة في بلد (مثل إسرائيل على عاموس): تُضاف، وتُحذف شبكة ذلك البلد العامة."""
    added = False
    for name in names:
        if is_online_only(name):
            continue
        if any(tokens(c["name"]) == tokens(name) for c in r["channels"]):
            added = True
            continue
        book = [x for x in channel_book.lookup(name, tokens, arab_sources.ar_norm) if country_ok(kos_country(x), [country])]
        if any(x.get("country") for x in book):
            book = [x for x in book if x.get("country")]
        if not book:
            info = resolve_channel(name, db, [country])
            book = [x for x in info.get("sat", []) if country_ok(kos_country(x), [country])]
        if not book:
            unmatched[name] = [country]
            continue
        sats = sorted(fix_positions(book), key=sat_sort_key)
        for s_ in sats:
            s_["satellite_ar"] = CFG["satellites_ar"].get(s_["position"], s_.get("satellite_ar") or s_["satellite"])
            sat_count[s_["position"]] = sat_count.get(s_["position"], 0) + 1
            sat_names.setdefault(s_["position"], s_["satellite_ar"])
        r["channels"].append({"name": name, "countries": [country], "arab_rights": False,
                              "free": any(x["free"] for x in sats), "sat": sats})
        added = True
    if added:   # الرقم الدقيق معروف: لا داعي لشبكة «… (Israel)» العامة
        r["channels"] = [c for c in r["channels"] if not (c.get("network") and f"({country})" in c["name"])]


def fetch_365(day: date) -> list[dict]:
    """مباريات اليوم من 365Scores بالإنجليزي والعربي (نفس الـ id) لترجمة الفرق وإضافة رقم المباراة للنتيجة المباشرة."""
    games: dict[int, dict] = {}
    for d in (day - timedelta(days=1), day):          # التوقيت UTC، ويوم بغداد يبدأ 21:00 UTC من اليوم السابق
        ds = d.strftime("%d/%m/%Y")
        for lang in (1, 27):
            txt = fetch(S365.format(lang=lang, d=ds))
            if not txt:
                continue
            try:
                data = json.loads(txt)
            except ValueError:
                continue
            comps = {c["id"]: c.get("name", "") for c in data.get("competitions", [])}
            for c in data.get("competitions", []):
                COMP365.setdefault(c["id"], {})[lang] = c.get("name", "")
                COMP365[c["id"]]["pop"] = c.get("popularityRank", 0)
                COMP365[c["id"]]["img"] = c.get("imageVersion", 1)
            for g in data.get("games", []):
                e = games.setdefault(g["id"], {"id": g["id"], "start": g.get("startTime"),
                                               "comp_id": g.get("competitionId"),
                                               "round": (f"الجولة {g['roundNum']}" if g.get("roundNum")
                                                         else "" if (g.get("roundName") or "") in ("Round", "")
                                                         else g.get("roundName"))})
                suffix = "en" if lang == 1 else "ar"
                e[f"home_{suffix}"] = (g.get("homeCompetitor") or {}).get("name", "")
                e[f"away_{suffix}"] = (g.get("awayCompetitor") or {}).get("name", "")
                e[f"comp_{suffix}"] = comps.get(g.get("competitionId"), "")
                for side in ("home", "away"):
                    c = g.get(f"{side}Competitor") or {}
                    if c.get("id"):
                        e[f"{side}_logo"] = (
                            "https://imagecache.365scores.com/image/upload/f_png,w_64,h_64,c_limit,q_auto:eco,"
                            f"dpr_1,d_Competitors:default1.png/v{c.get('imageVersion', 1)}/Competitors/{c['id']}")
    return [g for g in games.values() if g.get("home_en") and g.get("start")]


def _sim(a: str, b: str) -> float:
    from difflib import SequenceMatcher
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def match_365(m: dict, ko: datetime, games: list[dict]) -> dict | None:
    best, best_score = None, 0.0
    for g in games:
        try:
            gs = datetime.fromisoformat(g["start"].replace("Z", "+00:00"))
        except ValueError:
            continue
        if abs((gs - ko).total_seconds()) > 20 * 60:
            continue
        sc = (_sim(m["home"], g["home_en"]) + _sim(m["away"], g["away_en"])) / 2
        sc = max(sc, (_sim(m["home"], g["away_en"]) + _sim(m["away"], g["home_en"])) / 2)
        if sc > best_score:
            best, best_score = g, sc
    return best if best_score >= 0.55 else None


# ───────────────────────────── التشغيل ─────────────────────────────
MATCH_CACHE: dict = {}


def match_channels(m: dict):
    """قنوات المباراة مع ذاكرة (match_cache_hours) حتى لا نطلب نفس الصفحة كل مرة."""
    key = m["url"]
    c = MATCH_CACHE.get(key)
    max_age = timedelta(hours=CFG.get("match_cache_hours", 6))
    if c and datetime.now(timezone.utc) - datetime.fromisoformat(c["checked"]) < max_age:
        return c["start"], c["channels"], c["extra"]
    html = fetch(m["url"], f"match_{slug_safe(m['home'])}")
    if not html:
        return (c["start"], c["channels"], c["extra"]) if c else None
    start_iso, ch_map, extra = parse_match_page(html)
    MATCH_CACHE[key] = {"start": start_iso, "channels": ch_map, "extra": extra,
                        "checked": datetime.now(timezone.utc).isoformat()}
    return start_iso, ch_map, extra


def build_match(m: dict, db: dict, unmatched: dict, sat_count: dict, sat_names: dict) -> dict | None:
    got = match_channels(m)
    if not got:
        return None
    start_iso, ch_map, extra = got
    ko = to_local(start_iso) or m["ko"]
    db_path = ROOT / "cache" / "channels_db.json"

    # البحث عن ترددات القنوات الجديدة بالتوازي (القنوات المحفوظة لا تُطلب مرة أخرى)
    todo = [(n, c) for n, c in ch_map.items()
            if not (any(x in ARAB_COUNTRIES for x in c) and NON_ARABIC.search(n)) and needs_lookup(n, db)]
    if todo:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=CFG.get("workers", 6)) as ex:
            list(ex.map(lambda nc: resolve_channel(nc[0], db, nc[1]), todo))
        db_path.write_text(json.dumps(db, ensure_ascii=False, indent=1), encoding="utf-8")

    hidden = [re.compile(h, re.I) for h in CFG.get("hidden_channels", [])]
    arab, others, arab_online = [], [], []
    for name, countries in ch_map.items():
        in_arab = any(c in ARAB_CORE for c in countries) and not NOT_ARAB_NETWORK.search(name)
        if any(c in ARAB_COUNTRIES for c in countries) and NON_ARABIC.search(name):  # beIN English / French … تُلغى
            continue
        if any(h.fullmatch(name) for h in hidden):
            continue
        reach = not countries or any(c.lower() in SAT_REGION for c in countries)
        book = [x for x in channel_book.lookup(name, tokens, arab_sources.ar_norm)
                if country_ok(kos_country(x), countries) and (x.get("country") or reach)]
        if any(x.get("country") for x in book):           # بلدها معروف ومطابق: لا نخلط معها قنوات بنفس الاسم بلا بلد
            book = [x for x in book if x.get("country")]
        info = {"status": "sat", "sat": book} if book else resolve_channel(name, db, countries)
        if info["status"] == "sat":
            # تردد لقناة بنفس الاسم في بلد آخر (Canal+ فرنسا بدل بولندا، beIN العربية بدل أستراليا…) يُرفض
            good = [x for x in info["sat"] if country_ok(kos_country(x), countries)
                    and (x.get("country") not in ("", "undefined", None) or reach)]
            if not good:
                info = {"status": "unmatched", "sat": []}
            else:
                info = {**info, "sat": [dict(x) for x in good]}
        if info["status"] != "sat":
            if in_arab and name not in arab_online:
                arab_online.append(name)             # صاحبة الحقوق على الإنترنت: بخانة "يعرض على" فقط
            if info["status"] == "unmatched":
                unmatched[name] = countries
            continue
        sats = sorted(fix_positions(info["sat"]), key=sat_sort_key)
        for s_ in sats:
            s_["satellite_ar"] = CFG["satellites_ar"].get(s_["position"], s_.get("satellite_ar") or s_["satellite"])
            sat_count[s_["position"]] = sat_count.get(s_["position"], 0) + 1
            sat_names.setdefault(s_["position"], s_["satellite_ar"])
        ident = alias_for(name)[1][0].lower()           # نفس القناة باسمين → قناة واحدة
        dup = next((c for c in arab + others if c["_id"] == ident), None)
        if dup:
            dup["countries"] += [c for c in countries if c not in dup["countries"]]
            if dup in others and in_arab:
                others.remove(dup)
                dup["arab_rights"] = True
                arab.append(dup)
            continue
        m_bein = re.fullmatch(r"beIN Sports (?:HD |Arabia )?((?:Xtra |Max )?\d*)(?: HD)?", name, re.I)
        shown = f"beIN SPORTS {m_bein.group(1).upper()}".strip() if m_bein and m_bein.group(1) else name
        ch = {"_id": ident, "name": shown, "countries": countries, "arab_rights": in_arab,
              "free": any(x["free"] for x in sats), "sat": sats}
        (arab if in_arab else others).append(ch)

    for c in arab + others:
        c.pop("_id", None)
    key = lambda c: (not c["free"], sat_sort_key(c["sat"][0]))

    # صاحب الحقوق العربي: من جدول الحقوق (arab_rights) أولاً، وإلا من دول LiveSoccerTV العربية
    rights = rights_for(m.get("comp_ar", ""))
    if rights:
        rx = re.compile(rights["channels"], re.I)
        holders = [c for c in arab + others if rx.search(c["name"])]
        for c in arab + others:
            c["arab_rights"] = c in holders
        arab, others = holders, [c for c in arab + others if c not in holders]
        online = [n for n in arab_online if rx.search(n)]
        broadcast_on = [c["name"] for c in sorted(arab, key=key)] or online or rights.get("show", [])
    else:
        broadcast_on = None
    arab.sort(key=key)
    others.sort(key=key)
    if broadcast_on is None:
        broadcast_on = [c["name"] for c in arab] or [
            n for n in arab_online if not re.search(r"connect|\btod\b", n, re.I)] or arab_online
    return {
        "id": m["lst_id"] or m["url"].rstrip("/").rsplit("/", 1)[-1],
        "kickoff": ko.isoformat(),
        "time_ar": ar_12h(ko),
        "venue": extra.get("venue", ""),
        "status": extra.get("status", ""),
        "broadcast_on": broadcast_on,
        "channels": arab + others,
        "source_url": m["url"],
        "_ko": ko,
    }


def apply_arab(r: dict, tv: list[dict], comp_ar: str, db: dict, unmatched: dict, sat_count: dict, sat_names: dict):
    """يضع القناة العربية الناقلة (مع المعلّق) أول القنوات وفي «يعرض على»."""
    if not tv:
        if not r["broadcast_on"]:
            rights = rights_for(comp_ar)
            if rights:
                r["broadcast_on"] = list(rights.get("show", []))
        r["arab"] = []
        return
    arab_info, names = [], []
    for t in tv:
        en = arab_sources.channel_en(t["name"], CFG)
        names.append(en)
        arab_info.append({"name": en, "name_src": t["name"], "commentator": t.get("commentator", ""),
                          "satellite": t.get("satellite", "")})
        same = next((c for c in r["channels"] if tokens(c["name"]) == tokens(en)), None)
        if same:
            same["arab_rights"] = True
            if t.get("commentator"):
                same["commentator"] = t["commentator"]
            r["channels"].remove(same)
            r["channels"].insert(0, same)
            continue
        if is_online_only(en) or re.search(r"\bapp\b|starz|shahid|شاهد|tod\b", en, re.I):
            continue
        good = [x for x in channel_book.lookup(en, tokens, arab_sources.ar_norm)
                + channel_book.lookup(t["name"], tokens, arab_sources.ar_norm)
                if country_ok(kos_country(x), ["Saudi Arabia"])]
        info = {"status": "sat"} if good else resolve_channel(en, db, ["Saudi Arabia"])
        if not good:
            good = [x for x in info.get("sat", []) if country_ok(kos_country(x), ["Saudi Arabia"])]
        if not good:
            if info.get("status") == "unmatched":
                unmatched[en] = ["عربي"]
            continue
        sats = sorted(fix_positions(good), key=sat_sort_key)
        for s_ in sats:
            s_["satellite_ar"] = CFG["satellites_ar"].get(s_["position"], s_["satellite"])
            sat_count[s_["position"]] = sat_count.get(s_["position"], 0) + 1
            sat_names.setdefault(s_["position"], s_["satellite_ar"])
        ch = {"name": en, "countries": ["MENA"], "arab_rights": True, "free": any(x["free"] for x in sats),
              "sat": sats}
        if t.get("commentator"):
            ch["commentator"] = t["commentator"]
        r["channels"].insert(0, ch)
    for c in r["channels"]:
        if c["name"] not in names:
            c["arab_rights"] = False
    r["broadcast_on"] = list(dict.fromkeys(names))
    r["arab"] = arab_info
    r["commentator"] = next((a["commentator"] for a in arab_info if a["commentator"]), "")


NETWORKS: list[dict] = []


def add_networks(r: dict, comp_ar: str, sat_count: dict, sat_names: dict):
    """الشبكات التي تنقل البطولة (networks.json) تُضاف للمباراة إذا لم تكن قنواتها فيها أصلاً."""
    if not CFG.get("add_networks", False):   # الشبكة العامة بلا رقم قناة: مطفأة (القنوات الدقيقة فقط)
        return
    n = arab_sources.ar_norm(comp_ar)
    if not n:
        return
    have = {(s["position"], int(s["frequency"])) for c in r["channels"] for s in c["sat"]}
    names = {frozenset(tokens(c["name"])) for c in r["channels"]}
    for net in NETWORKS:
        hit = False
        for c in net.get("competitions", []):
            m = arab_sources.ar_norm(c)
            if m == n or (len(n) >= 8 and len(m) >= 8 and (m.startswith(n) or n.startswith(m))):
                hit = True
                break
        if not hit or frozenset(tokens(net["network"])) in names:
            continue
        sats = []
        for x in fix_positions(net.get("satellites", [])):
            if (x["position"], int(x["frequency"])) in have:
                continue
            x.setdefault("fec", ""); x.setdefault("standard", ""); x.setdefault("country", "")
            x["satellite_ar"] = CFG["satellites_ar"].get(x["position"], x.get("satellite_ar") or x["satellite"])
            sat_count[x["position"]] = sat_count.get(x["position"], 0) + 1
            sat_names.setdefault(x["position"], x["satellite_ar"])
            have.add((x["position"], int(x["frequency"])))
            sats.append(x)
        if sats:
            sats.sort(key=sat_sort_key)
            r["channels"].append({"name": net["network"], "countries": [], "arab_rights": False, "network": True,
                                  "free": any(x["free"] for x in sats), "sat": sats})


def day_label(d: date, today: date) -> str:
    return {-1: "أمس", 0: "اليوم", 1: "غداً"}.get((d - today).days, ar_date(datetime.combine(d, datetime.min.time())))


def main():
    global CFG, DEBUG
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="أول يوم YYYY-MM-DD بتوقيت بغداد (الافتراضي اليوم)")
    ap.add_argument("--days", type=int, help="عدد الأيام (الافتراضي من config: اليوم + days_ahead)")
    ap.add_argument("--all", action="store_true", help="كل البطولات حتى غير الموجودة في config")
    ap.add_argument("--limit", type=int, default=0, help="أقصى عدد مباريات لكل يوم (للتجربة)")
    ap.add_argument("--debug", action="store_true", help="حفظ صفحات HTML في مجلد debug/")
    args = ap.parse_args()

    CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    DEBUG = args.debug
    channel_book.load(ROOT, tokens, arab_sources.ar_norm, log)
    nf = ROOT / "networks.json"
    NETWORKS[:] = json.loads(nf.read_text(encoding="utf-8")).get("networks", []) if nf.exists() else []
    log(f"• جدول الحقوق: {len(NETWORKS)} شبكة")
    tz = ZoneInfo(CFG["timezone"])
    today = datetime.now(tz).date()
    first = date.fromisoformat(args.date) if args.date else today
    n_days = args.days or (1 + CFG.get("days_ahead", 2))
    days = [first + timedelta(days=i) for i in range(n_days)]

    db_path = ROOT / "cache" / "channels_db.json"
    db_path.parent.mkdir(exist_ok=True)
    db = json.loads(db_path.read_text(encoding="utf-8")) if db_path.exists() else {}
    mc_path = ROOT / "cache" / "match_cache.json"
    if mc_path.exists():
        MATCH_CACHE.update(json.loads(mc_path.read_text(encoding="utf-8")))

    # جداول LST (بتوقيت مختلف) ليوم قبل أول يوم إلى يوم بعد آخر يوم
    lst, seen = [], set()
    d = days[0] - timedelta(days=1)
    while d <= days[-1] + timedelta(days=1):
        html = fetch(f"{LST}/schedules/{d.isoformat()}/", f"schedule_{d}")
        sc_path = ROOT / "cache" / f"schedule_{d}.json"
        if html:
            rows = parse_schedule(html)
            sc_path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        elif sc_path.exists():                       # الموقع رفض الطلب: آخر نسخة محفوظة لهذا اليوم
            log(f"  … جدول {d} من النسخة المحفوظة")
            rows = json.loads(sc_path.read_text(encoding="utf-8"))
        else:
            rows = []
        for m in rows:
            if m["url"] not in seen:
                seen.add(m["url"])
                lst.append(m)
        d += timedelta(days=1)

    # (2026-12-10) LiveSoccerTV's daily page lists only its featured games: a smaller club's European match
    # (Kairat - Craiova) was missing and showed without channels. Each competition page lists ALL its games.
    for page, comp in CFG.get("lst_competition_pages", {}).items():
        html = fetch(f"{LST}{page}", "comp_" + slug_safe(comp))
        if not html:
            continue
        added = 0
        for m in parse_schedule(html):
            if m["url"] in seen or not m["ko_utc"]:
                continue
            seen.add(m["url"])
            lst.append({**m, "competition": comp})
            added += 1
        log(f"  {comp}: +{added} matches from the competition page")

    unmatched: dict = {}
    sat_count: dict[str, int] = {}
    sat_names: dict[str, str] = {}
    comp_seen: dict[str, dict] = {}
    out_days = []

    # القنوات العربية + المعلّق (FilGoal / Yallakora)
    ac_path = ROOT / "cache" / "arab_cache.json"
    arab_cache = json.loads(ac_path.read_text(encoding="utf-8")) if ac_path.exists() else {}
    arab_all = arab_sources.collect(fetch, days, arab_cache, log, CFG.get("arab_refresh_hours", 6))
    ac_path.write_text(json.dumps(arab_cache, ensure_ascii=False), encoding="utf-8")
    log(f"• مصادر القنوات العربية: {len(arab_all)} مباراة")
    skip365 = re.compile(CFG.get("exclude_365", r"تحت ?\d+|سيدات|نساء|للسيدات|الرديف|احتياط|شباب|ناشئين|أولمبي"))
    comp_rank: dict[int, tuple[int, str]] = {}      # بطولة 365 → (ترتيب config, الاسم العربي)

    for day in days:
        todays = []
        for m in lst:
            ko = to_local(m["ko_utc"])
            if ko is None or ko.date() != day or not m["has_tv"]:
                continue
            ci = competition_info(m["competition"])
            if ci is None and not args.all:
                continue
            m = {**m, "ko": ko, "rank": ci[0] if ci else 999, "comp_ar": ci[1] if ci else m["competition"]}
            todays.append(m)
        todays.sort(key=lambda m: (m["rank"], m["ko"]))
        log(f"• {day}: {len(todays)} مباراة من LiveSoccerTV")
        games365 = [g for g in fetch_365(day)
                    if (to_local(g["start"]) or datetime.min.replace(tzinfo=tz)).date() == day]
        log(f"  365Scores: {len(games365)} مباراة")
        tv_maps = {cid: tv_365(day, cid) for cid in CFG.get("tv_countries", {})}
        log("  القنوات حسب البلد: " + ", ".join(f"{CFG['tv_countries'][k]} {len(v)}" for k, v in tv_maps.items()))

        entries = []                                   # (مفتاح البطولة, الاسم, الترتيب, المباراة)
        used365 = set()
        for i, m in enumerate(todays):
            if args.limit and i >= args.limit:
                break
            log(f"  [{i + 1}/{len(todays)}] {m['ko']:%H:%M} {m['home']} × {m['away']}  ({m['comp_ar']})")
            r = build_match(m, db, unmatched, sat_count, sat_names)
            if not r:
                continue
            g = match_365(m, r["_ko"], games365)
            r.update({
                "home": (g or {}).get("home_ar") or m["home"],
                "away": (g or {}).get("away_ar") or m["away"],
                "home_en": m["home"], "away_en": m["away"],
                "home_logo": (g or {}).get("home_logo"), "away_logo": (g or {}).get("away_logo"),
                "s365_id": (g or {}).get("id"),
                "round": (g or {}).get("round", ""),
                "_cid": (g or {}).get("comp_id"),
            })
            if g and (g["home_en"] and _sim(m["home"], g["away_en"]) > _sim(m["home"], g["home_en"])):
                r["home"], r["away"] = g["away_ar"], g["home_ar"]
                r["home_logo"], r["away_logo"] = g.get("away_logo"), g.get("home_logo")
            if g:
                used365.add(g["id"])
                if g.get("comp_id") is not None:
                    comp_rank.setdefault(g["comp_id"], (m["rank"], m["comp_ar"]))
            mc_path.write_text(json.dumps(MATCH_CACHE, ensure_ascii=False), encoding="utf-8")
            entries.append([m["competition"], m["comp_ar"], m["competition"], m["rank"], r])

        # كل باقي مباريات العالم من 365Scores (بدون قنوات أجنبية، لكن بالقناة العربية والمعلّق)
        for g in games365:
            if g["id"] in used365 or skip365.search(g.get("comp_ar", "") + " " + g.get("home_ar", "") + " " + g.get("away_ar", "")):
                continue
            ko = to_local(g["start"])
            r = {"id": f"s365-{g['id']}", "kickoff": ko.isoformat(), "time_ar": ar_12h(ko), "venue": "", "status": "",
                 "broadcast_on": [], "channels": [], "source_url": "",
                 "home": g.get("home_ar") or g["home_en"], "away": g.get("away_ar") or g["away_en"],
                 "home_en": g["home_en"], "away_en": g["away_en"],
                 "home_logo": g.get("home_logo"), "away_logo": g.get("away_logo"),
                 "s365_id": g["id"], "round": g.get("round", ""), "_ko": ko, "_cid": g.get("comp_id")}
            cid = g.get("comp_id")
            entries.append([f"s365:{cid}", g.get("comp_ar") or g.get("comp_en", ""), g.get("comp_en", ""), None, r, cid])

        # القناة العربية + المعلّق لكل مباراة
        for e in entries:
            r = e[4]
            if len(e) > 5 and e[5] in comp_rank:          # بطولة نعرفها من LST: نفس الاسم والترتيب
                e[3], e[1] = comp_rank[e[5]]
            tv = arab_sources.merge_tv(arab_all, r["home"], r["away"], r["_ko"])
            gid = r.get("s365_id")
            if not tv and gid and gid in tv_maps.get("122", {}):     # القناة العربية من 365Scores (السعودية)
                tv = [{"name": n, "satellite": "", "commentator": ""} for n in tv_maps["122"][gid]]
            apply_arab(r, tv, e[1], db, unmatched, sat_count, sat_names)
            add_networks(r, e[1], sat_count, sat_names)
            for cid, country in CFG.get("tv_countries", {}).items():
                if cid == "122":
                    continue
                if gid and gid in tv_maps.get(cid, {}):
                    add_country_tv(r, tv_maps[cid][gid], country, db, unmatched, sat_count, sat_names)
                elif gid and tv_maps.get(cid):   # 365Scores لا يذكر قناة لهذا البلد: لا نخمّن شبكته العامة
                    r["channels"] = [c for c in r["channels"] if not (c.get("network") and f"({country})" in c["name"])]
            if not r.get("venue"):
                r["venue"] = arab_sources.stadium(arab_all, r["home"], r["away"], r["_ko"])
            r.pop("_ko", None)

        groups: dict[str, dict] = {}
        pops = sorted({c.get("pop", 0) for c in COMP365.values()}, reverse=True)
        for e in entries:
            key, name_ar, name_en, rank, r = e[:5]
            if rank is None:                              # بطولة من config بنفس الاسم العربي تقريباً
                n = arab_sources.ar_norm(name_ar)
                for i_, (_, ar_) in enumerate(CFG["competitions"]):
                    a = arab_sources.ar_norm(ar_)
                    if n and (n == a or (a.startswith(n) and len(n) >= 8)):
                        rank, name_ar = i_, ar_
                        break
            if rank is None:                              # ترتيب حسب شعبية البطولة في 365Scores
                cid = e[5] if len(e) > 5 else None
                pop = COMP365.get(cid, {}).get("pop", 0)
                rank = 100 + (pops.index(pop) if pop in pops else len(pops))
            grp = groups.setdefault(name_ar, {"competition": name_ar, "competition_en": name_en,
                                              "rank": rank, "logo": "", "matches": []})
            cid = r.pop("_cid", None)
            if not grp["logo"] and cid in COMP365:
                grp["logo"] = ("https://imagecache.365scores.com/image/upload/f_png,w_64,h_64,c_limit,q_auto:eco,dpr_1,"
                               f"d_Countries:round:15.png/v{COMP365[cid].get('img', 1)}/Competitions/{cid}")
            grp["rank"] = min(grp["rank"], rank)
            grp["matches"].append(r)
            comp_seen.setdefault(name_ar, {"name_ar": name_ar, "name_en": name_en, "rank": grp["rank"]})
        for g_ in groups.values():
            g_["matches"].sort(key=lambda x: x["kickoff"])
        out_days.append({
            "date": day.isoformat(),
            "label": day_label(day, today),
            "date_ar": ar_date(datetime.combine(day, datetime.min.time())),
            "competitions": sorted(groups.values(), key=lambda g: (g["rank"], g["competition"])),
        })

    mc_path.write_text(json.dumps(MATCH_CACHE, ensure_ascii=False), encoding="utf-8")
    od = ROOT / "out"
    od.mkdir(exist_ok=True)
    payload = {
        "generated": datetime.now(tz).isoformat(timespec="seconds"),
        "timezone": CFG["timezone"],
        # للتطبيق: قوائم الاختيار (الأقمار والبطولات) عند أول دخول وفي الإعدادات
        "satellites": [{"position": p, "name_ar": sat_names[p], "channels": n}
                       for p, n in sorted(sat_count.items(), key=lambda kv: sat_sort_key(
                           {"free": True, "position": kv[0], "frequency": 0}))],
        # كل البطولات المعروفة (حتى بدون مباريات اليوم) حتى يختار المستخدم منها
        "competitions": [{"name_ar": c["name_ar"], "name_en": c["name_en"], "rank": c["rank"]}
                         for c in sorted(comp_seen.values(), key=lambda c: (c["rank"], c["name_ar"]))],
        "days": out_days,
    }
    (od / "matches.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    (od / "unmatched.txt").write_text(
        "\n".join(f"{k}\t{', '.join(v)}" for k, v in sorted(unmatched.items())), encoding="utf-8")
    n_m = sum(len(g["matches"]) for d_ in out_days for g in d_["competitions"])
    log(f"✓ {len(out_days)} أيام، {n_m} مباراة، {len(unmatched)} قناة بلا تردد")


if __name__ == "__main__":
    main()
