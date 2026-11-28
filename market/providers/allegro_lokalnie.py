import re
from itertools import takewhile
from urllib.parse import quote, urljoin, urlsplit
from bs4 import BeautifulSoup
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from ..models import Listing, canonical_url, norm
from .base import BUYER_FEES, SHIPPING, SourceResult, exact_amount, explicit_costs, queries


def listing_card(anchor, url):
    fallback = anchor
    for node in (anchor, *list(anchor.parents)[:4]):
        if node.name in ('body', 'html', '[document]'):
            break
        links = node.select('a[href*="/oferta/"]')
        if any(canonical_url(urljoin(url, link['href'])) != url for link in links):
            break
        if node.name in ('article', 'li') or 'mlc-itembox' in node.get('class', []):
            return node
        if fallback is anchor and re.search(r'zł|\bPLN\b|\blicytacja\b', node.get_text(' ', strip=True), re.I):
            fallback = node
    return fallback


def device_price(card):
    for tag in card.select('.mlc-itembox__price__offer-price, [itemprop="price"]'):
        if tag.name not in ('del', 's', 'strike') and not tag.find_parent(['del', 's', 'strike']):
            price = exact_amount(tag.get('content') or tag.get_text(' ', strip=True), currency_required=False)
            if price is not None:
                return price

    prices, labelled = set(), set()
    for node in card.find_all(string=True):
        if not node.strip() or node.find_parent(['h1', 'h2', 'h3', 'h4', 'del', 's', 'strike', 'script', 'style']):
            continue
        containers = [norm(tag.get_text(' ', strip=True))
                      for tag in takewhile(lambda tag: tag is not card, node.parents)]
        if any(re.match(rf'^(?:{SHIPPING}|{BUYER_FEES})\b', fragment) for fragment in containers):
            continue
        for fragment in [norm(node).strip(), *containers]:
            prefix = re.match(r'^(?:kup teraz|ogloszenie|cena)\s*:?\s*', fragment)
            price = exact_amount(fragment[prefix.end():] if prefix else fragment)
            if price is not None:
                (labelled if prefix else prices).add(price)
    candidates = labelled or prices
    return next(iter(candidates)) if len(candidates) == 1 else None


def from_html(markup):
    soup = BeautifulSoup(markup, 'html.parser')
    offers, seen = [], set()
    anchors = soup.select('a[href*="/oferta/"]')
    auctions, unreadable = False, False
    for a in anchors:
        url = canonical_url(urljoin('https://allegrolokalnie.pl', a.get('href', '')))
        if urlsplit(url).hostname not in ('allegrolokalnie.pl', 'www.allegrolokalnie.pl') or url in seen:
            continue
        heading = a.find(['h2', 'h3', 'h4'])
        title = (heading.get_text(' ', strip=True) if heading else a.get('title') or a.get('aria-label') or a.get_text(' ', strip=True))
        card = listing_card(a, url)
        full = card.get_text(' ', strip=True)
        if re.search(r'\blicytacja\b', norm(full)) and not re.search(r'\bkup teraz\b', norm(full)):
            auctions = True
            continue
        price = device_price(card)
        if price is None or price <= 0 or not title:
            unreadable = True
            continue
        image = card.find('img')
        location = card.select_one('[class*="location"]')
        state = matched_state(full)
        shipping = 'shipping' if re.search(r'dostawa|przesylk|wysylk', norm(full)) else 'unknown'
        shipping_cost, fees = explicit_costs(card)
        seen.add(url)
        offers.append(Listing('allegro_lokalnie', a.get('data-card-analytics-click') or url.rsplit('/', 1)[-1],
            title, url, price, description=full, image_url=(image.get('src') or image.get('data-src') or '') if image else '',
            location=location.get_text(' ', strip=True) if location else '', condition=state, delivery=shipping,
            shipping_cost=shipping_cost, fees=fees,
            raw_specs={'description_scope': 'Karta wyników wyszukiwania, bez pełnego opisu sprzedawcy'}))
    # Pusty parser przy obecnych kartach to awaria integracji, a nie brak ofert.
    if anchors and not offers and (unreadable or not auctions):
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
