#!/usr/bin/env python3
"""Bot okazji: OLX + Allegro Lokalnie -> ranking HTML/CSV i podsumowania w folderze.

Używa publicznych danych. Sprawdzanie robots.txt dla OLX jest konfigurowalne.
Nie loguje się do portali. Dane z ogłoszeń są deklaracjami sprzedawców.
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import html
import io
import json
import logging
from pathlib import Path
import re
import sqlite3
import time
from typing import Any
from urllib.parse import quote, urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests
from curl_cffi.requests.exceptions import RequestException as CurlRequestException

from market.instance import DataDirectoryBusy, lock_data_directory

BASE = Path(__file__).resolve().parent
DATA = BASE / "storage"
AGENT = "iPhoneOkazje/1.0 (+monitor prywatny; 1 request / query / 30 min)"
HEADERS = {"User-Agent": AGENT, "Accept-Language": "pl-PL,pl;q=0.9"}
MODEL_RE = re.compile(
    r"\biphon(?:e|a)\s*[-_ ]?(14|15)(?=\b|pro|plus)"
    r"(?:\s*[-_ ]?(pro\s*max|pro|plus)\b)?", re.IGNORECASE
)
EXTRA_RE = re.compile(r"\b(?:mini|se|podr[oó]bka|replika|atrapa|android)\b", re.IGNORECASE)
ACCESSORY_RE = re.compile(
    r"\b(?:etui|case|obudowa|szklo\s+hartowane|folia|nakladka|ladowarka|kabel|" 
    r"wyswietlacz|ekran\s+do|bateria\s+do|czesci\s+do|czesci\s+zamienne|" 
    r"pudelko\s+po|puste\s+pudelko|oryginalny\s+karton)\b", re.IGNORECASE
)
DAMAGE_RE = re.compile(
    r"(?:na\s+cz[eę]ści|uszkodzon|zbity|p[eę]kni[eę]t|zalany|" 
    r"nie\s+(?:działa|włącza\s+si[eę])|brak\s+face\s*id|bez\s+face\s*id|"
    r"face\s*id\s+nie\s+działa|blokad[ayę]\s+icloud|icloud\s+lock|"
    r"zablokowan[yae]|nie\s+odblokow|raty\s+do\s+spłaty|na\s+raty|"
    r"bez\s+możliwości\s+zwrotu|uszkodzony\s+dotyk)", re.IGNORECASE
)
BATTERY_RE = re.compile(
    r"(?:bateri[aięy]|akumulator[ae]?|kondycj[aię]|battery|bh)"
    r"\W{0,22}?(100|9\d|8\d|7\d|6\d)\s*%|"
    r"(100|9\d|8\d|7\d|6\d)\s*%\W{0,18}?(?:bateri|kondycj|bh)",
    re.IGNORECASE,
)
PRICE_RE = re.compile(r"(?<!\d)(\d{1,3}(?:[\s\u00a0\u202f.]\d{3})*|\d{3,5})(?:[,.](\d{1,2}))?\s*zł", re.IGNORECASE)


@dataclass
class Offer:
    source: str
    title: str
    url: str
    price: int | float
    description: str = ""
    location: str = ""
    model: int = 0
    battery: int | None = None
    score: int = 0
    status: str = ""
    notes: str = ""
    variant: str = ""


def clean(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def canonical_url(url: str) -> str:
    p = urlparse(url)
    return urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", "", ""))


def parse_price(value: Any) -> int | float | None:
    if isinstance(value, dict):
        if isinstance(value.get("value"), (int, float, str)):
            return parse_price(value["value"])
        return parse_price(value.get("label") or value.get("display_value"))
    if isinstance(value, (int, float)):
        return value if value > 0 else None
    if not value:
        return None
    s = clean(value)
    match = PRICE_RE.search(s)
    if match:
        integral = re.sub(r"[^0-9]", "", match.group(1))
        if not integral:
            return None
        amount = float(f"{integral}.{match.group(2) or '0'}")
        return int(amount) if amount.is_integer() else amount
    if re.fullmatch(r"\d+(?:[.,]\d+)?", s):
        amount = float(s.replace(",", "."))
        return (int(amount) if amount.is_integer() else amount) if amount > 0 else None
    return None


def analyze(offer: Offer, cfg: dict) -> Offer | None:
    """Konserwatywny filtr i heurystyczna ocena (to nie weryfikacja stanu!)."""
    title = clean(offer.title)
    match = MODEL_RE.search(title)
    if not match:
        return None
    model = int(match.group(1))
    suffix = re.sub(r"\s+", " ", match.group(2) or "").lower()
    suffix = "pro max" if suffix == "promax" else suffix
    variant = f"iPhone {model}" + (f" {suffix.title()}" if suffix else "")
    if model not in cfg["models"]:
        return None
    if cfg.get("variants") and variant not in cfg["variants"]:
        return None
    # Filtruj tylko tytuł: opis może wymieniać inne modele/etui w zestawie.
    if EXTRA_RE.search(title):
        return None
    # "iPhone 15 + etui" zostaw, ale "etui do iPhone 15" odrzuć.
    before_iphone = title[:match.start()]
    if ACCESSORY_RE.search(before_iphone):
        return None
    if re.search(r"^(?:apple\s+)?(?:oryginalny\s+)?(?:wyświetlacz|ekran|obudowa|bateria)\b", title, re.I):
        return None
    if not (cfg["min_price_pln"] <= offer.price <= cfg["budget_pln"]):
        return None
    body = clean(f"{title} {offer.description}")
    # "bez blokady iCloud" to zaleta, a nie informacja o blokadzie.
    checked_body = re.sub(r"\bbez\s+blokad[ay]\s+(?:icloud|aktywacji)\b", "", body, flags=re.I)
    checked_body = re.sub(r"\bbrak\s+blokad[ay]\s+(?:icloud|aktywacji)\b", "", checked_body, flags=re.I)
    if DAMAGE_RE.search(checked_body):
        return None
    if re.search(r"\bfabrycznie\s+nowy\b|\bnowy,?\s+nieu[żz]ywany\b", body, re.I):
        return None
    # Odrzucaj tylko widocznie sprzedawane części, nie opis 'w etui'.
    battery_match = BATTERY_RE.search(body)
    battery = None
    if battery_match:
        battery = int(next(v for v in battery_match.groups() if v is not None))

    score = 65 if model == 15 else 56
    target = 1400 if model == 15 else 1050
    score += max(-12, min(19, round((target - offer.price) / 25)))
    notes = []
    if battery is None:
        score -= 9
        notes.append("brak informacji o baterii")
    elif battery >= 95:
        score += 18
        notes.append(f"bateria {battery}%")
    elif battery >= 90:
        score += 13
        notes.append(f"bateria {battery}%")
    elif battery >= 85:
        score += 2
        notes.append(f"bateria {battery}%")
    else:
        score -= 22
        notes.append(f"bateria {battery}% — słabsza")
    if re.search(r"\b256\s*gb\b", title, re.I):
        score += 4
        notes.append("256 GB")
    if re.search(r"\b(?:faktur[ayę]|dow[oó]d\s+zakupu|paragon)\b", body, re.I):
        score += 5
        notes.append("wzmianka o dowodzie zakupu")
    if re.search(r"\b(?:gwarancj[aię]|r[eę]kojmi[aię])\b", body, re.I):
        score += 4
        notes.append("deklarowana gwarancja")
    if re.search(r"wymienion[ay]\s+(?:ekran|wy[śs]wietlacz|bateri)|nieoryginaln", body, re.I):
        score -= 12
        notes.append("wymienione / nieoryginalne części do sprawdzenia")
    offer.model, offer.battery = model, battery
    offer.variant = variant
    offer.score = max(0, min(100, score))
    offer.status = "Warto sprawdzić" if score >= 80 else "Do weryfikacji" if score >= 65 else "Niski priorytet"
    offer.notes = "; ".join(notes)
    offer.url = canonical_url(offer.url)
    return offer


class Robots:
    def __init__(self, session: requests.Session):
        self.session = session
        self.cache = {}

    def allowed(self, url: str) -> bool:
        domain = urlparse(url).netloc.lower()
        if domain not in self.cache:
            robots_url = f"https://{domain}/robots.txt"
            try:
                response = self.session.get(robots_url, timeout=18, headers=HEADERS)
                response.raise_for_status()
                parser = RobotFileParser()
                parser.parse(response.text.splitlines())
                self.cache[domain] = parser
            except requests.RequestException as exc:
                logging.warning("Nie mogę sprawdzić robots.txt (%s): %s; pomijam źródło", domain, exc)
                self.cache[domain] = None
        parser = self.cache[domain]
        return parser.can_fetch(AGENT, url) if parser else False


def olx_offer(obj: dict, cfg: dict) -> Offer | None:
    """Obsłuż cenę i stan z params w aktualnym publicznym feedzie OLX."""
    params = {item.get("key"): item.get("value")
              for item in (obj.get("params") or []) if isinstance(item, dict)}
    price_data = obj.get("price") or params.get("price")
    if isinstance(price_data, dict) and price_data.get("currency", "PLN") != "PLN":
        return None
    state = params.get("state") or {}
    if isinstance(state, dict) and (state.get("key") == "damaged" or
                                   "uszkodzon" in str(state.get("label", "")).lower()):
        return None
    price = parse_price(price_data)
    url, title = obj.get("url"), obj.get("title")
    if not (price is not None and url and title):
        return None
    parsed = urlparse(url)
    if parsed.netloc.lower() not in ("olx.pl", "www.olx.pl") or not parsed.path.startswith("/d/oferta/"):
        return None
    locality = obj.get("location") or {}
    city = locality.get("city", {}) if isinstance(locality, dict) else {}
    name = city.get("name", "") if isinstance(city, dict) else ""
    if not name and isinstance(locality, dict):
        name = locality.get("city_name", "")
    description = BeautifulSoup(str(obj.get("description") or ""), "html.parser").get_text(" ", strip=True)
    return analyze(Offer("OLX", title, url, price, description, clean(name)), cfg)


def olx_offers(session: requests.Session, robots: Robots, cfg: dict) -> list[Offer]:
    result = []
    base = "https://www.olx.pl/api/v1/offers/"
    limit = max(1, min(50, int(cfg["max_results_per_query"])))
    pages = max(1, int(cfg.get("olx_pages_per_query", 1)))
    # Oddzielna sesja HTTP z obsługą TLS/HTTP jak w przeglądarce.
    with curl_requests.Session(impersonate="chrome") as olx_session:
        for query in cfg["queries"]:
            for page in range(pages):
                params = {
                    "query": query,
                    "limit": limit,
                    "offset": page * limit,
                    "sort_by": "created_at:desc",
                    "filter_float_price:from": cfg["min_price_pln"],
                    "filter_float_price:to": cfg["budget_pln"],
                }
                prepared = requests.Request("GET", base, params=params).prepare().url
                if cfg.get("olx_respect_robots", True) and not robots.allowed(prepared):
                    logging.warning("OLX: robots.txt nie pozwala na %s; pomijam", base)
                    return result
                try:
                    response = olx_session.get(prepared, headers={"Accept": "application/json",
                                                "Accept-Language": "pl-PL,pl;q=0.9"}, timeout=25)
                    response.raise_for_status()
                    payload = response.json()
                    rows = payload.get("data", [])
                    if isinstance(rows, dict):
                        rows = rows.get("offers", [])
                    if not isinstance(rows, list):
                        raise ValueError("Nieznana struktura JSON (data)")
                    for obj in rows:
                        if isinstance(obj, dict):
                            good = olx_offer(obj, cfg)
                            if good:
                                result.append(good)
                    logging.info("OLX %s, strona %d: pobrano %d, pasujących łącznie %d",
                                 query, page + 1, len(rows), len(result))
                except (CurlRequestException, ValueError) as exc:
                    logging.error("OLX %s: nie udało się pobrać: %s", query, exc)
                    return result
                time.sleep(2)
                if len(rows) < limit:
                    break
    return result


def listing_card(a):
    """Odnajdź najmniejszego rodzica zawierającego cenę (HTML może się zmieniać)."""
    node = a
    for _ in range(8):
        if node is None:
            return None
        text = clean(node.get_text(" ", strip=True))
        if len(text) >= 12 and len(text) < 1800 and "zł" in text:
            if PRICE_RE.search(text):
                return node
        node = node.parent
    return None


def allegro_lokalnie_from_html(markup: str, query: str, cfg: dict) -> list[Offer]:
    soup = BeautifulSoup(markup, "html.parser")
    result = []
    used = set()
    # Oferty zwykle mają odnośnik /oferta/. Nie pobieramy stron indywidualnych ofert.
    for a in soup.select("a[href]"):
        href = a.get("href", "")
        link = urljoin("https://allegrolokalnie.pl", href)
        parsed = urlparse(link)
        if parsed.netloc not in ("allegrolokalnie.pl", "www.allegrolokalnie.pl"):
            continue
        if not parsed.path.startswith("/oferta/"):
            continue
        link = canonical_url(link)
        if link in used:
            continue
        card = listing_card(a)
        if not card:
            continue
        heading = a.find(["h2", "h3", "h4"])
        title = clean(heading.get_text(" ", strip=True) if heading else a.get_text(" ", strip=True))
        if not MODEL_RE.search(title):
            # Niekiedy tekst anchor zawiera zdjęcie, nazwa jest w atrybucie.
            title = clean(a.get("title") or a.get("aria-label") or "")
        if not MODEL_RE.search(title):
            continue
        full = clean(card.get_text(" ", strip=True))
        # Preferuj kwotę po ostatnim 'Kup teraz' / 'Ogłoszenie', by nie wziąć starej ceny.
        tail = re.split(r"Kup teraz|Ogłoszenie", full, flags=re.I)[-1]
        price_matches = list(PRICE_RE.finditer(tail[:250])) or list(PRICE_RE.finditer(full))
        if not price_matches:
            continue
        price = parse_price(price_matches[0].group(0))
        if price is None:
            continue
        used.add(link)
        offer = Offer("Allegro Lokalnie", title, link, price, full[:1400])
        good = analyze(offer, cfg)
        if good:
            result.append(good)
    return result


def allegro_lokalnie_offers(session: requests.Session, robots: Robots, cfg: dict) -> list[Offer]:
    result = []
    for query in cfg["queries"]:
        url = f"https://allegrolokalnie.pl/oferty/q/{quote(query)}"
        if not robots.allowed(url):
            logging.warning("Allegro Lokalnie: robots.txt zablokowany / niedostępny — pomijam")
            break
        try:
            response = session.get(url, headers=HEADERS, timeout=25)
            response.raise_for_status()
            offers = allegro_lokalnie_from_html(response.text, query, cfg)
            result.extend(offers)
            logging.info("Allegro Lokalnie %s: znaleziono %d pasujących", query, len(offers))
            if not offers:
                logging.warning("Brak danych Allegro Lokalnie: możliwa zmiana HTML lub brak pasujących ofert")
        except requests.RequestException as exc:
            logging.error("Allegro Lokalnie %s: błąd: %s", query, exc)
        time.sleep(2)
    return result


def get_db() -> sqlite3.Connection:
    DATA.mkdir(exist_ok=True)
    conn = sqlite3.connect(DATA / "oferty.sqlite")
    conn.execute("""CREATE TABLE IF NOT EXISTS offers (
      url TEXT PRIMARY KEY, source TEXT, title TEXT, price INTEGER, description TEXT,
      location TEXT, model INTEGER, battery INTEGER, score INTEGER, status TEXT,
      notes TEXT, first_seen TEXT, last_seen TEXT, variant TEXT DEFAULT ''
    )""")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(offers)")}
    if "variant" not in columns:
        conn.execute("ALTER TABLE offers ADD COLUMN variant TEXT DEFAULT ''")
    conn.commit()
    return conn


def save_offers(conn: sqlite3.Connection, offers: list[Offer]) -> list[Offer]:
    new = []
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for item in offers:
        old = conn.execute("SELECT 1 FROM offers WHERE url=?", (item.url,)).fetchone()
        if old is None:
            new.append(item)
            conn.execute("""INSERT INTO offers (url, source, title, price, description, location,
            model, battery, score, status, notes, first_seen, last_seen, variant) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (item.url, item.source, item.title, item.price, item.description, item.location,
                          item.model, item.battery, item.score, item.status, item.notes, now, now, item.variant))
        else:
            conn.execute("""UPDATE offers SET source=?, title=?, price=?, description=?, location=?,
            model=?, battery=?, score=?, status=?, notes=?, last_seen=?, variant=? WHERE url=?""",
                         (item.source, item.title, item.price, item.description, item.location,
                          item.model, item.battery, item.score, item.status, item.notes, now, item.variant, item.url))
    conn.commit()
    return new


def report(conn: sqlite3.Connection, cfg: dict) -> list[Offer]:
    # Pokazuj oferty napotkane w ostatnich 72 godzinach, żeby nie gromadzić wygasłych ogłoszeń.
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat(timespec="seconds")
    rows = conn.execute("""SELECT source, title, url, price, description, location, model,
      battery, score, status, notes, variant FROM offers
      WHERE last_seen >= ?""", (cutoff,)).fetchall()
    # Przelicz według aktualnej konfiguracji: stare iPhone'y 14 nie wracają do rankingu.
    offers = []
    for row in rows:
        item = analyze(Offer(*row), cfg)
        if item:
            offers.append(item)
    offers.sort(key=lambda offer: (-offer.score, offer.price))
    offers = offers[:cfg["report_limit"]]
    DATA.mkdir(exist_ok=True)
    columns = ["source", "title", "url", "price", "location", "model", "variant", "battery", "score", "status", "notes"]
    with (DATA / "ranking.csv").open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=columns, delimiter=";")
        writer.writeheader()
        for obj in offers:
            writer.writerow({field: getattr(obj, field) for field in columns})
    now = datetime.now().strftime("%d.%m.%Y %H:%M")
    card_rows = []
    for i, ob in enumerate(offers, 1):
        score_color = "good" if ob.score >= 80 else "mid" if ob.score >= 65 else "low"
        card_rows.append(f'''<tr><td>{i}</td><td><span class="score {score_color}">{ob.score}/100</span></td>
<td><a href="{html.escape(ob.url, quote=True)}" target="_blank" rel="noopener noreferrer">{html.escape(ob.title)}</a><div class="muted">{html.escape(ob.source)} · {html.escape(ob.location or 'lokalizacja nieznana')}</div></td>
<td class="price">{ob.price} zł</td><td>{(str(ob.battery) + '%') if ob.battery is not None else '—'}</td>
<td class="notes">{html.escape(ob.notes or 'Sprawdź ogłoszenie')}</td></tr>''')
    doc = '''<!doctype html><html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>iPhone — ranking okazji</title>
<style>body{font:16px system-ui,Arial;background:#f6f7fb;color:#1e293b;margin:0}main{max-width:1150px;margin:36px auto;padding:0 20px}h1{margin-bottom:6px}.muted{color:#64748b;font-size:13px;margin-top:4px}table{border-collapse:collapse;background:#fff;border-radius:16px;overflow:hidden;width:100%;box-shadow:0 4px 16px #0001}th,td{padding:13px 15px;border-bottom:1px solid #e5e7eb;text-align:left}th{background:#ecf0f8;font-size:13px;text-transform:uppercase}a{color:#155eef;text-decoration:none}a:hover{text-decoration:underline}.score{border-radius:8px;padding:5px 8px;font-weight:700;white-space:nowrap}.good{background:#dcfce7;color:#166534}.mid{background:#fef3c7;color:#92400e}.low{background:#e2e8f0;color:#334155}.price{font-weight:700;white-space:nowrap}.notes{max-width:280px;font-size:13px}.hint{line-height:1.5;margin:24px 0;color:#475569}@media(max-width:750px){table{display:block;overflow-x:auto}th,td{white-space:nowrap}.notes{white-space:normal;min-width:170px}}</style></head><body><main><h1>📱 Ranking rodziny iPhone 15</h1><p class="muted">Aktualizacja: {date} · ceny do 1500 zł · {count} ofert</p><p class="hint">Oceny to heurystyki na podstawie treści ofert, nie gwarancja uczciwości sprzedawcy ani kondycji urządzenia. Przed zakupem sprawdź iCloud/Find My, Face ID, baterię i części, numer IMEI i dowód zakupu. Nie płać poza platformą.</p><table><thead><tr><th>#</th><th>Ocena</th><th>Ogłoszenie</th><th>Cena</th><th>Bateria</th><th>Uwagi</th></tr></thead><tbody>{rows}</tbody></table></main></body></html>'''.replace("{date}", html.escape(now)).replace("{count}", str(len(offers))).replace("{rows}", "\n".join(card_rows))
    (DATA / "ranking.html").write_text(doc, encoding="utf-8")
    return offers


def write_summary(ranking: list[Offer], current: list[Offer], fresh: list[Offer],
                  cfg: dict, diagnostics: str = "") -> Path:
    """Zapisz historię sprawdzeń i najnowsze podsumowanie bez wysyłania wiadomości."""
    now = datetime.now().astimezone()
    folder = DATA / "podsumowania"
    folder.mkdir(parents=True, exist_ok=True)
    highlights = sorted(
        (offer for offer in current if offer.score >= cfg["min_score_to_highlight"]),
        key=lambda offer: (-offer.score, offer.price),
    )[:cfg["max_highlights_per_summary"]]
    lines = [
        "# Podsumowanie okazji — rodzina iPhone 15",
        "",
        f"Sprawdzenie: {now:%d.%m.%Y %H:%M:%S %Z}",
        f"Budżet: {cfg['min_price_pln']}–{cfg['budget_pln']} zł",
        f"Pasujące oferty w tym sprawdzeniu: {len(current)}",
        f"Nowe oferty w bazie: {len(fresh)}",
        f"Oferty w rankingu z ostatnich 72 godzin: {len(ranking)}",
        "",
        f"## Najlepsze oferty z tego sprawdzenia (od {cfg['min_score_to_highlight']}/100)",
        "",
    ]
    if highlights:
        new_urls = {offer.url for offer in fresh}
        for index, offer in enumerate(highlights, 1):
            battery = f"{offer.battery}%" if offer.battery is not None else "brak danych"
            label = " — NOWA" if offer.url in new_urls else ""
            lines.extend([
                f"{index}. {clean(offer.title)}{label}  ",
                f"   Model: {offer.variant or 'iPhone 15'}  ",
                f"   Cena: {offer.price} zł | Ocena: {offer.score}/100 | Bateria: {battery}  ",
                f"   Źródło: {offer.source} | Lokalizacja: {offer.location or 'brak danych'}  ",
                f"   Uwagi: {offer.notes or 'Sprawdź treść ogłoszenia'}  ",
                f"   Link: {offer.url}",
                "",
            ])
    else:
        lines.extend(["Brak ofert spełniających próg oceny w tym sprawdzeniu.", ""])
    lines.extend(["## Dostępność źródeł", ""])
    if diagnostics:
        lines.extend(["Podczas sprawdzania wystąpiły problemy; wyniki mogą być niepełne:",
                      "", "```text", diagnostics.strip(), "```", ""])
    else:
        lines.extend(["Sprawdzanie zakończone bez zgłoszonych błędów źródeł.", ""])
    lines.extend([
        "Pełny ranking: [ranking.html](../ranking.html) · [ranking.csv](../ranking.csv)",
        "",
        "Oceny wynikają z treści ogłoszeń. Przed zakupem sprawdź stan telefonu i sprzedawcę.",
        "",
    ])
    content = "\n".join(lines)
    filename = folder / f"{now:%Y-%m-%d_%H-%M-%S_%f}.md"
    filename.write_text(content, encoding="utf-8")
    (folder / "najnowsze.md").write_text(content, encoding="utf-8")
    return filename


def demo(cfg: dict) -> None:
    fake = [
        Offer("OLX", "iPhone 15 128GB, bateria 94%, dowód zakupu", "https://example.org/DEMO1", 1370, "Bez wad. Stan bardzo dobry."),
        Offer("Allegro Lokalnie", "iPhone 15 Plus 128 GB bateria 91%", "https://example.org/DEMO2", 1080, "Gwarancja"),
        Offer("OLX", "iPhone 15 Pro 256GB", "https://example.org/DEMO3", 1200),
        Offer("OLX", "iPhone 15 uszkodzony na części", "https://example.org/DEMO4", 900),
    ]
    kept = [analyze(x, cfg) for x in fake]
    kept = [x for x in kept if x is not None]
    # Nie mieszaj ofert DEMO z prawdziwymi w bazie: oddzielny plik.
    filename = DATA / "DEMO.txt"
    DATA.mkdir(exist_ok=True)
    filename.write_text("DANE PRZYKŁADOWE — NIE SĄ PRAWDZIWYMI OGŁOSZENIAMI\n\n" +
                        "\n".join(f"{o.score}/100: {o.title} — {o.price} zł" for o in kept), encoding="utf-8")
    print(filename.read_text(encoding="utf-8"))


def run_once(cfg: dict) -> Path:
    with lock_data_directory(DATA):
        return _run_once(cfg)


def _run_once(cfg: dict) -> Path:
    conn = get_db()
    diagnostics = io.StringIO()
    handler = logging.StreamHandler(diagnostics)
    handler.setLevel(logging.WARNING)
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logger = logging.getLogger()
    logger.addHandler(handler)
    try:
        with requests.Session() as session:
            robots = Robots(session)
            all_offers = []
            if cfg["sources"].get("olx"):
                all_offers += olx_offers(session, robots, cfg)
            if cfg["sources"].get("allegro_lokalnie"):
                all_offers += allegro_lokalnie_offers(session, robots, cfg)
        unique = {offer.url: offer for offer in all_offers}
        current = list(unique.values())
        fresh = save_offers(conn, current)
        ranking = report(conn, cfg)
        summary = write_summary(ranking, current, fresh, cfg, diagnostics.getvalue())
        logging.info("Zebrano %d unikalnych, nowych %d, w rankingu %d. Podsumowanie: %s",
                     len(unique), len(fresh), len(ranking), summary)
        print(f"\nPodsumowanie: {summary}\nRanking: {DATA / 'ranking.html'}\nCSV: {DATA / 'ranking.csv'}")
        return summary
    finally:
        logger.removeHandler(handler)
        handler.close()
        conn.close()


def main():
    global DATA
    parser = argparse.ArgumentParser(description="Rodzina iPhone 15 — podsumowania w folderze i ranking okazji")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="Jednorazowe sprawdzenie")
    mode.add_argument("--loop", action="store_true", help="Sprawdzanie co N minut")
    mode.add_argument("--demo", action="store_true", help="Pokaż przykładowe wyniki bez internetu")
    parser.add_argument("--data-dir", type=Path, default=DATA)
    args = parser.parse_args()
    DATA = args.data_dir.resolve()
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s", datefmt="%H:%M:%S")
    try:
        if args.demo:
            demo(cfg)
        elif args.once:
            run_once(cfg)
        else:
            with lock_data_directory(DATA):
                print(f"Monitoring uruchomiony (co {cfg['interval_minutes']} minut). Ctrl+C kończy.")
                try:
                    while True:
                        try:
                            _run_once(cfg)
                        except Exception:
                            logging.exception("Błąd cyklu — spróbuję ponownie później")
                        time.sleep(max(15, cfg["interval_minutes"]) * 60)
                except KeyboardInterrupt:
                    print("\nMonitoring zatrzymany")
    except DataDirectoryBusy as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
