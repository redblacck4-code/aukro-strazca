"""Aukro strážca – hľadá výhodné ponuky na aukro.sk a posiela ich na Telegram."""
import json
import os
import re
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote

import requests
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
SEEN_FILE = ROOT / "seen.json"
DEBUG_DIR = ROOT / "debug"
DEBUG = os.getenv("DEBUG", "").lower() in ("1", "true", "yes")
TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

OFFER_RE = r"-(\d{9,12})$"
CONDITIONS = ("POUŽITÉ", "NOVÉ", "ROZBALENÉ", "REPASOVANÉ", "POŠKODENÉ", "ZACHOVANÉ", "TOP SELLER")

# Karty ponúk na aukro.sk sú <a class="item-card" href="/nazov-7144106015">
EXTRACT_JS = r"""
(re) => {
  const rx = new RegExp(re);
  const out = {};
  let cards = [...document.querySelectorAll('a.item-card')];
  if (!cards.length) cards = [...document.querySelectorAll('a[href]')];
  for (const a of cards) {
    const href = a.href.split('?')[0].split('#')[0];
    const m = href.match(rx);
    if (!m) continue;
    const text = a.innerText || '';
    if (!text.includes('€')) continue;
    out[m[1]] = {id: m[1], url: href, text};
  }
  return Object.values(out);
}
"""


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def parse_price(text: str):
    """Prvá cena v € v texte."""
    m = re.search(r"(\d[\d\s  .]*(?:,\d{1,2})?)\s*€", text)
    if not m:
        return None
    raw = re.sub(r"[\s  .]", "", m.group(1)).replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def buy_now_price(text: str):
    m = re.search(r"K[úu]p teraz\s*([^\n]*€)", text)
    return parse_price(m.group(1)) if m else None


def parse_hours_left(text: str):
    """Zostávajúci čas v hodinách z 'Končí za 1 deň, 19 hodín' (None = nevieme)."""
    t = norm(text)
    i = t.find("konci za")
    if i == -1:
        return None
    t = t[i:]
    d = re.search(r"(\d+)\s*d(?:en|ni|na)", t)
    h = re.search(r"(\d+)\s*hod", t)
    m = re.search(r"(\d+)\s*min", t)
    if not (d or h or m):
        return None
    return (int(d.group(1)) * 24 if d else 0) + (int(h.group(1)) if h else 0) + (int(m.group(1)) / 60 if m else 0)


def is_price_line(t: str) -> bool:
    return any(w in t for w in ("prihod", "prihadz", "kup teraz"))


def is_auction(text: str) -> bool:
    t = norm(text)
    return "prihod" in t or "prihadz" in t


def card_title(text: str) -> str:
    """Názov = riadok pred cenou / 'prihodenie', bez štítkov a čísel."""
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    for i, l in enumerate(lines):
        if "€" in l or is_price_line(norm(l)):
            for cand in reversed(lines[:i]):
                if not cand.isdigit() and cand.upper() not in CONDITIONS:
                    return cand
            break
    return lines[0] if lines else ""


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


_cookies_done = False


def accept_cookies(page):
    global _cookies_done
    if _cookies_done:
        return
    for label in ("Prijať všetko", "Súhlasím", "Prijať", "Přijmout vše", "Accept all"):
        try:
            btn = page.get_by_role("button", name=re.compile(label, re.I)).first
            if btn.is_visible(timeout=1000):
                btn.click()
                _cookies_done = True
                return
        except Exception:
            continue


def search(page, query: str, slug: str):
    url = CONFIG["search_url"].format(q=quote(query))
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    accept_cookies(page)
    try:
        page.wait_for_selector("a.item-card", timeout=20000)
    except Exception:
        DEBUG_DIR.mkdir(exist_ok=True)
        page.screenshot(path=str(DEBUG_DIR / f"{slug}_chyba.png"))
        body = page.inner_text("body")[:150].replace("\n", " ")
        raise RuntimeError(f"žiadne karty | {page.title()[:60]} | {body}")
    for _ in range(6):  # karty sa načítavajú pri scrollovaní
        page.mouse.wheel(0, 1500)
        time.sleep(0.7)
    items = page.evaluate(EXTRACT_JS, OFFER_RE)
    if DEBUG:
        DEBUG_DIR.mkdir(exist_ok=True)
        page.screenshot(path=str(DEBUG_DIR / f"{slug}.png"))
        (DEBUG_DIR / f"{slug}.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    return items


def evaluate(it: dict, model: dict):
    """Vráti (druh, cena, názov) ak ponuka spĺňa minimálny zisk, inak None."""
    text = it["text"]
    title = card_title(text)
    if "POŠKODENÉ" in text.upper() or not matches(title, model):
        return None
    min_profit, shipping = CONFIG["min_profit"], CONFIG["shipping"]
    bn = buy_now_price(text)
    if bn is not None and model["resale"] - bn - shipping >= min_profit:
        return "🛒 Kúp teraz", bn, title
    cur = parse_price(text)
    hours = parse_hours_left(text)
    if (is_auction(text) and cur is not None and hours is not None
            and hours <= CONFIG["auction_alert_hours"]
            and model["resale"] - cur - shipping >= min_profit):
        return f"⏱ AUKCIA, koniec o ~{hours:.1f} h", cur, title
    return None


def main():
    seen = set(json.loads(SEEN_FILE.read_text())) if SEEN_FILE.exists() else set()
    first_run = not seen
    shipping = CONFIG["shipping"]
    alerts, stats, ok_searches = [], [], 0

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(locale="sk-SK", viewport={"width": 1400, "height": 1000}, user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"))
        page = ctx.new_page()
        for model in CONFIG["models"]:
            slug = re.sub(r"\W+", "_", model["name"].lower())
            try:
                items = search(page, model["query"], slug)
                ok_searches += 1
            except Exception as e:
                print(f"{model['name']}: chyba {e}")
                stats.append(f"{model['name']}: chyba – {str(e)[:150]}")
                continue
            hits = 0
            for it in items:
                if it["id"] in seen:
                    continue
                res = evaluate(it, model)
                if not res:
                    continue
                kind, price, title = res
                seen.add(it["id"])
                hits += 1
                if first_run:
                    continue  # pri prvom spustení len naplní históriu
                profit = model["resale"] - price - shipping
                alerts.append(
                    f"<b>{model['name']}</b>\n{title}\n"
                    f"💶 {price:.0f} € → predaj ~{model['resale']} €\n"
                    f"📈 zisk ~{profit:.0f} € (s dopravou {shipping} €)\n{kind}\n{it['url']}"
                )
            stats.append(f"{model['name']}: {len(items)} ponúk, {hits} výhodných")
            print(stats[-1])
            time.sleep(1)
        browser.close()

    for a in alerts:
        send(a)
        time.sleep(0.5)
    if DEBUG or first_run:
        head = "prvé spustenie" if first_run else "debug"
        send(f"🔧 Aukro strážca – {head}\n" + "\n".join(stats))
    if ok_searches == 0:
        return  # nič sa nenačítalo, históriu neukladaj
    seen.add("_init")
    SEEN_FILE.write_text(json.dumps(sorted(seen)[-5000:]))


if __name__ == "__main__":
    main()
