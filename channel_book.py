"""
قاعدة قنواتك (channels.json في جذر المشروع): تغلب KingOfSat دائماً.

بدايتها نسخة من Sat Air (بإذن صاحبه)، وبعدها أنت من يعدّلها:
  - قناة غيّرت ترددها      ← عدّل frequency / polarization / symbol_rate
  - قناة ناقصة             ← أضف عنصراً جديداً في channels
  - اسم آخر لنفس القناة    ← أضفه في aliases (إنجليزي أو عربي)
  - country في كل قمر (اختياري): البلد الذي تخصه القناة، حتى لا تُعطى قناة بنفس الاسم في بلد آخر هذا التردد.
"""
from __future__ import annotations

import json
from pathlib import Path

BOOK: list[dict] = []
_IDX: dict[str, list[dict]] = {}


def load(root: Path, tokens, ar_norm, log) -> None:
    f = root / "channels.json"
    BOOK.clear()
    _IDX.clear()
    if not f.exists():
        log("• channels.json غير موجود: الترددات من KingOfSat فقط")
        return
    data = json.loads(f.read_text(encoding="utf-8"))
    BOOK.extend(data.get("channels", []))
    for e in BOOK:
        for n in [e.get("name", "")] + list(e.get("aliases", [])):
            for k in _keys(n, tokens, ar_norm):
                _IDX.setdefault(k, []).append(e)
    log(f"• قاعدة قنواتك: {len(BOOK)} قناة")


def _keys(name: str, tokens, ar_norm) -> list[str]:
    out = []
    t = " ".join(sorted(tokens(name)))
    if t:
        out.append("en:" + t)
    a = ar_norm(name)
    if a and any("؀" <= ch <= "ۿ" for ch in a):
        out.append("ar:" + a)
    return out


def lookup(name: str, tokens, ar_norm) -> list[dict]:
    """ترددات القناة من قاعدتك بصيغة KingOfSat (نفس الحقول)، أو [] إن لم تكن فيها."""
    seen, out = set(), []
    for k in _keys(name, tokens, ar_norm):
        for e in _IDX.get(k, []):
            for s in e.get("satellites", []):
                key = (s["position"], s["frequency"])
                if key in seen:
                    continue
                seen.add(key)
                out.append({"position": s["position"], "satellite": s.get("satellite", ""),
                            "frequency": int(s["frequency"]), "polarization": s.get("polarization", ""),
                            "symbol_rate": int(s.get("symbol_rate") or 0), "fec": s.get("fec", ""),
                            "standard": s.get("standard", ""), "name": e["name"], "kos_id": "",
                            "country": s.get("country", ""), "package": s.get("package", ""),
                            "encryption": s.get("encryption") or ("Clear" if s.get("free") else ""),
                            "free": bool(s.get("free")), "satellite_ar": s.get("satellite_ar", ""),
                            "source": "book"})
        if out:
            break
    return out
