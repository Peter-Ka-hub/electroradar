import re
from urllib.parse import quote, urljoin, urlsplit
from bs4 import BeautifulSoup
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from ..models import Listing, money, canonical_url, norm
from .base import SourceResult, queries


def from_html(markup):
    soup = BeautifulSoup(markup, 'html.parser')
    offers, seen = [], set()
    anchors = soup.select('a[href*="/oferta/"]')
    for a in anchors:
        url = canonical_url(urljoin('https://allegrolokalnie.pl', a.get('href', '')))
        if urlsplit(url).hostname not in ('allegrolokalnie.pl', 'www.allegrolokalnie.pl') or url in seen:
            continue
        heading = a.find(['h2', 'h3', 'h4'])
        title = (heading.get_text(' ', strip=True) if heading else a.get('title') or a.get('aria-label') or a.get_text(' ', strip=True))
        card = a
        for _ in range(5):
            if card is None:
                break
            if 'zł' in card.get_text(' ', strip=True) and len(card.get_text(' ', strip=True)) < 2500:
                break
            card = card.parent
        if card is None:
            continue
        full = card.get_text(' ', strip=True)
        if re.search(r'licytacja', norm(full)) and not re.search(r'kup teraz', norm(full)):
            continue
        price_tag = card.select_one('.mlc-itembox__price__offer-price, [itemprop="price"]')
        price = money(price_tag.get('content') or price_tag.get_text(' ', strip=True)) if price_tag else money(re.split('Kup teraz|Ogłoszenie', full, flags=re.I)[-1])
        if price is None or price <= 0 or not title:
            continue
        image = card.find('img')
        location = card.select_one('[class*="location"]')
        state = matched_state(full)
        shipping = 'shipping' if re.search(r'dostawa|przesylk|wysylk', norm(full)) else 'unknown'
        seen.add(url)
        offers.append(Listing('allegro_lokalnie', a.get('data-card-analytics-click') or url.rsplit('/', 1)[-1],
            title, url, price, description=full, image_url=(image.get('src') or image.get('data-src') or '') if image else '',
            location=location.get_text(' ', strip=True) if location else '', condition=state, delivery=shipping,
            raw_specs={'description_scope': 'Karta wyników wyszukiwania, bez pełnego opisu sprzedawcy'}))
    # Pusty parser przy obecnych kartach to awaria integracji, a nie brak ofert.
    if anchors and not offers:
        raise ValueError('Wyniki zawierają karty ofert, lecz parser nie odczytał cen/tytułów.')
    if not anchors and not re.search(r'brak ofert|nie znale|nie ma ofert|0 ofert', norm(soup.get_text(' ', strip=True))):
        raise ValueError('Brak rozpoznanej listy ofert — możliwa blokada lub zmiana HTML.')
    return offers


def matched_state(text):
    text = norm(text)
    if 'uszkodzon' in text:
        return 'damaged'
    if re.search(r'stan\s*:?\s*uzywan', text):
        return 'used'
    if re.search(r'stan\s*:?\s*now', text):
        return 'new'
    return 'unknown'


class AllegroLokalnie:
    id = 'allegro_lokalnie'
    def search(self, search, progress, options):
        result = SourceResult()
        with requests.Session(impersonate='chrome') as session:
            # Zachowana kontrola robots.txt dla tego źródła.
            if options.get('allegro_respect_robots', True):
                from urllib.robotparser import RobotFileParser
                response = session.get('https://allegrolokalnie.pl/robots.txt', timeout=18)
                response.raise_for_status()
                robot = RobotFileParser()
                robot.parse(response.text.splitlines())
                if not robot.can_fetch('ElectroRadar', f'https://allegrolokalnie.pl/oferty/q/{quote(search["query"])}'):
                    return SourceResult(status='unavailable', message='robots.txt Allegro Lokalnie nie dopuszcza wyszukiwania.')
            qs = queries(search)
            for i, query in enumerate(qs):
                if options.get('cancel_event') and options['cancel_event'].is_set():
                    result.status = 'partial' if result.offers else 'unavailable'
                    result.message = 'Zatrzymano proces aplikacji.'
                    return result
                progress(f'Fraza {i+1}/{len(qs)}', result.fetched)
                try:
                    response = session.get(f'https://allegrolokalnie.pl/oferty/q/{quote(query)}', timeout=20)
                    response.raise_for_status()
                    offers = from_html(response.text)
                    result.offers.extend(offers)
                    result.fetched += len(offers)
                except (RequestException, ValueError) as exc:
                    result.status = 'partial' if result.offers else 'unavailable'
                    result.message = f'Allegro Lokalnie: {str(exc)[:350]}'
                    return result
                if i < len(qs) - 1:
                    __import__('time').sleep(.8)
        result.message = 'Odczyt kart wyników; pełny opis, stan i koszty mogą być nieznane. Jedna strona na frazę.'
        return result
