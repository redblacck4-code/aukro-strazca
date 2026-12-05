"""Aukro strážca – hľadá výhodné ponuky na aukro.sk a posiela ich na Telegram.

Číta verejnú stránku výsledkov na aukro.sk (bez prehliadača).
"""
import json
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
SEEN_FILE = ROOT / "seen.json"
DEBUG = os.getenv("DEBUG", "").lower() in ("1", "true", "yes")
TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

SEARCH_URL = "https://aukro.sk/vysledky-vyhladavania?text={q}"
HEADERS = {
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "sk-SK,sk;q=0.9",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
}
STATE_RE = re.compile(r'<script id="ng-state" type="application/json">(.*?)</script>', re.S)


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def matches(title: str, model: dict) -> bool:
    t = norm(title)
    for word in CONFIG["global_exclude"] + model.get("exclude", []):
        if norm(word) in t:
            return False
    # "a|b" = stačí jeden z variantov
    return all(any(norm(alt) in t for alt in inc.split("|")) for inc in model["include"])


def send(msg: str):
    if not TOKEN or not CHAT_ID:
        print("[telegram chýba]", msg)
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data={"chat_id": CHAT_ID, "text": msg[:4000], "parse_mode": "HTML"},
        timeout=20,
    )
    if not r.ok:
        print("Telegram chyba:", r.text)


def find_results(obj):
    """V dátach stránky nájde výsledky vyhľadávania (slovník s kľúčom 'content')."""
    if isinstance(obj, dict):
        c = obj.get("content")
        if isinstance(c, list) and (not c or (isinstance(c[0], dict) and "itemId" in c[0])):
            return c
        for v in obj.values():
            r = find_results(v)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_results(v)
            if r is not None:
                return r
    return None


def search(session: requests.Session, query: str):
    """Načíta verejnú stránku výsledkov na aukro.sk – len ponuky dostupné na Slovensku."""
    r = session.get(SEARCH_URL.format(q=quote(query)), timeout=30)
    m = STATE_RE.search(r.text)
    if r.status_code != 200 or not m:
        snippet = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))[:120]
        raise RuntimeError(f"HTTP {r.status_code}, bez dát: {snippet}")
    state = json.loads(m.group(1))
    cache = state.get("aukCache", {})
    for key, val in cache.items():
        if "searchItemsCommon" in key:
            res = find_results(val)
            if res is not None:
                return res
    return []  # stránka bez výsledkov (napr. presmerovanie na kategóriu)


def hours_left(item: dict):
    try:
        end = datetime.fromisoformat(item["endingTime"])
        return (end - datetime.now(timezone.utc)).total_seconds() / 3600
    except Exception:
        return None


def condition(item: dict) -> str:
    for a in item.get("attributes") or []:
        if a.get("attributeName") == "Stav tovaru":
            return a.get("attributeValue", "")
    return ""


def evaluate(item: dict, model: dict):
    """Vráti (druh, cena) ak ponuka spĺňa minimálny zisk, inak None."""
    title = item.get("itemName", "")
    if item.get("itemState") not in (None, "ACTIVE"):
        return None
    if norm(condition(item)) in [norm(c) for c in CONFIG.get("exclude_conditions", [])]:
        return None
    if not matches(title, model):
        return None
    min_profit, shipping = CONFIG["min_profit"], CONFIG["shipping"]
    floor = model["resale"] * CONFIG.get("min_price_ratio", 0.35)  # lacnejšie = doplnok alebo podvod
    if item.get("buyNowActive"):
        bn = (item.get("buyNowPrice") or {}).get("amount")
        if bn and bn >= floor and model["resale"] - bn - shipping >= min_profit:
            return "🛒 Kúp teraz", bn
    if item.get("auction"):
        cur = (item.get("price") or {}).get("amount")
        h = hours_left(item)
        if cur is not None and h is not None and 0 < h <= CONFIG["auction_alert_hours"] \
                and item.get("buyersCountRelative", 0) >= 1 \
                and model["resale"] - cur - shipping >= min_profit:
            return f"⏱ AUKCIA, koniec o ~{h*60:.0f} min ({item.get('buyersCountRelative', 0)} prihadzuje)", cur
    return None


def main():
    seen = set(json.loads(SEEN_FILE.read_text())) if SEEN_FILE.exists() else set()
    first_run = not seen
    shipping = CONFIG["shipping"]
    alerts, stats, ok = [], [], 0

    session = requests.Session()
    session.headers.update(HEADERS)

    for model in CONFIG["models"]:
        try:
            items = search(session, model["query"])
            ok += 1
        except Exception as e:
            stats.append(f"{model['name']}: chyba – {str(e)[:150]}")
            print(stats[-1])
            continue
        hits = 0
        for it in items:
            key = str(it.get("itemId"))
            if key in seen:
                continue
            res = evaluate(it, model)
            if not res:
                continue
            kind, price = res
            seen.add(key)
            hits += 1
            if first_run:
                continue  # pri prvom spustení len naplní históriu
            profit = model["resale"] - price - shipping
            seller = it.get("seller") or {}
            flag = {"SK": "🇸🇰", "CZ": "🇨🇿"}.get(seller.get("registrationDomain"), "")
            url = f"https://aukro.sk/{it.get('seoUrl', 'ponuka')}-{key}"
            alerts.append(
                f"<b>{model['name']}</b> {flag}\n{it.get('itemName', '')}\n"
                f"Stav: {condition(it) or '?'} · {it.get('location', '')}\n"
                f"💶 {price:.0f} € → predaj ~{model['resale']} €\n"
                f"📈 zisk ~{profit:.0f} € (s dopravou {shipping} €)\n{kind}\n{url}"
            )
        stats.append(f"{model['name']}: {len(items)} ponúk, {hits} výhodných")
        print(stats[-1])
        time.sleep(CONFIG.get("delay_seconds", 2))

    for a in alerts:
        send(a)
        time.sleep(0.5)
    if DEBUG or first_run:
        head = "prvé spustenie" if first_run else "debug"
        send(f"🔧 Aukro strážca – {head}\n" + "\n".join(stats))
    if ok == 0:
        return  # nič sa nenačítalo, históriu neukladaj
    seen.add("_init")
    SEEN_FILE.write_text(json.dumps(sorted(seen)[-5000:]))


if __name__ == "__main__":
    main()
