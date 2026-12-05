"""Aukro strážca – hľadá výhodné ponuky na aukro.sk a posiela ich na Telegram."""
import json
import os
import re
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote_plus

import requests
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
SEEN_FILE = ROOT / "seen.json"
DEBUG_DIR = ROOT / "debug"
DEBUG = os.getenv("DEBUG", "").lower() in ("1", "true", "yes")
TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

OFFER_RE = r"-(\d{9,12})(?:[/?#]|$)"

# JS beží v prehliadači: nájde odkazy na ponuky a text ich karty
EXTRACT_JS = r"""
(re) => {
  const rx = new RegExp(re);
  const out = {};
  for (const a of document.querySelectorAll('a[href]')) {
    const href = a.href.split('?')[0];
    const m = href.match(rx);
    if (!m) continue;
    const id = m[1];
    let card = a, text = '';
    for (let i = 0; i < 8 && card; i++) {
      text = card.innerText || '';
      if (text.includes('€') && text.length > 15) break;
      card = card.parentElement;
    }
    if (!text.includes('€')) continue;
    const title = (a.getAttribute('title') || a.innerText || '').trim();
    if (!out[id] || title.length > out[id].title.length) {
      out[id] = {id, url: href, title, text};
    }
  }
  return Object.values(out);
}
"""


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def parse_price(text: str):
    """Vráti prvú cenu v € z textu karty."""
    m = re.search(r"(\d[\d\s  .]*(?:,\d{1,2})?)\s*€", text)
    if not m:
        return None
    raw = re.sub(r"[\s  .]", "", m.group(1)).replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def parse_hours_left(text: str):
    """Odhadne zostávajúci čas aukcie v hodinách (None = nevieme)."""
    t = norm(text)
    d = re.search(r"(\d+)\s*(?:dni|den|dna|d\b)", t)
    h = re.search(r"(\d+)\s*(?:hod|h\b)", t)
    m = re.search(r"(\d+)\s*(?:min|m\b)", t)
    if not (d or h or m):
        return None
    return (int(d.group(1)) * 24 if d else 0) + (int(h.group(1)) if h else 0) + (int(m.group(1)) / 60 if m else 0)


def is_auction(text: str) -> bool:
    t = norm(text)
    return any(w in t for w in ("aukcia", "prihod", "aukce", "prihoz"))


def matches(title: str, model: dict) -> bool:
    t = norm(title)
    for word in CONFIG["global_exclude"] + model.get("exclude", []):
        if norm(word) in t:
            return False
    # "a|b" = stačí jedno z variantov
    return all(any(norm(alt) in t for alt in inc.split("|")) for inc in model["include"])


def send(msg: str):
    if not TOKEN or not CHAT_ID:
        print("[telegram chýba]", msg)
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data={"chat_id": CHAT_ID, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": "false"},
        timeout=20,
    )
    if not r.ok:
        print("Telegram chyba:", r.text)


def search(page, query: str, slug: str):
    url = CONFIG["search_url"].format(q=quote_plus(query))
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    accept_cookies(page)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    page.mouse.wheel(0, 4000)
    time.sleep(1.5)
    items = page.evaluate(EXTRACT_JS, OFFER_RE)
    if not items:
        # záloha: vyhľadávanie cez políčko na hlavnej stránke
        page.goto(CONFIG["base_url"], wait_until="domcontentloaded", timeout=45000)
        accept_cookies(page)
        box = page.locator("input[type=search], input[name*=search i], input[placeholder*=hľad i], input[placeholder*=hled i]").first
        box.fill(query)
        box.press("Enter")
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        time.sleep(2)
        items = page.evaluate(EXTRACT_JS, OFFER_RE)
    if DEBUG:
        DEBUG_DIR.mkdir(exist_ok=True)
        page.screenshot(path=str(DEBUG_DIR / f"{slug}.png"), full_page=False)
        (DEBUG_DIR / f"{slug}.json").write_text(json.dumps({"url": page.url, "items": items}, ensure_ascii=False, indent=1), encoding="utf-8")
    return items


_cookies_done = False


def accept_cookies(page):
    global _cookies_done
    if _cookies_done:
        return
    for label in ("Prijať všetko", "Súhlasím", "Prijať", "Přijmout vše", "Souhlasím", "Accept all"):
        try:
            btn = page.get_by_role("button", name=re.compile(label, re.I)).first
            if btn.is_visible(timeout=1500):
                btn.click()
                _cookies_done = True
                return
        except Exception:
            continue


def main():
    seen = set(json.loads(SEEN_FILE.read_text())) if SEEN_FILE.exists() else set()
    first_run = not seen
    min_profit, shipping = CONFIG["min_profit"], CONFIG["shipping"]
    alerts, stats = [], []

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(locale="sk-SK", user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"))
        page = ctx.new_page()
        for model in CONFIG["models"]:
            slug = re.sub(r"\W+", "_", model["name"].lower())
            try:
                items = search(page, model["query"], slug)
            except Exception as e:
                print(f"{model['name']}: chyba {e}")
                stats.append(f"{model['name']}: chyba")
                continue
            hits = 0
            for it in items:
                title = it["title"] or it["text"].split("\n")[0]
                if not matches(title, model):
                    continue
                price = parse_price(it["text"])
                if price is None:
                    continue
                auction = is_auction(it["text"])
                hours = parse_hours_left(it["text"]) if auction else None
                profit = model["resale"] - price - shipping
                key = it["id"]
                if profit < min_profit or key in seen:
                    continue
                if auction and (hours is None or hours > CONFIG["auction_alert_hours"]):
                    continue  # aukcia ešte ďaleko, cena sa zmení
                seen.add(key)
                hits += 1
                if first_run:
                    continue  # pri prvom spustení len naplní históriu
                kind = f"⏱ AUKCIA, koniec o ~{hours:.1f} h" if auction else "🛒 Kúp teraz"
                alerts.append(
                    f"<b>{model['name']}</b>\n{title}\n"
                    f"💶 {price:.0f} € → predaj ~{model['resale']} €\n"
                    f"📈 zisk ~{profit:.0f} € (s dopravou {shipping} €)\n{kind}\n{it['url']}"
                )
            stats.append(f"{model['name']}: {len(items)} ponúk, {hits} nových")
            print(stats[-1])
            time.sleep(1)
        browser.close()

    for a in alerts:
        send(a)
        time.sleep(0.5)
    if DEBUG or first_run:
        send("🔧 Aukro strážca " + ("– prvé spustenie, história naplnená" if first_run else "debug") + "\n" + "\n".join(stats))
    SEEN_FILE.write_text(json.dumps(sorted(seen)[-5000:]))


if __name__ == "__main__":
    main()
