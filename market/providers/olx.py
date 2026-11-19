import time
from urllib.parse import urlsplit
from bs4 import BeautifulSoup
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from ..models import Listing, canonical_url, money, norm, stable_id
from .base import SourceError, SourceResult, queries


def category_filter(category, query):
    """Identyfikatory sprawdzone na rzeczywistych wynikach OLX, bez zgadywania innych."""
    text = norm(query)
    if category == 'phones' and 'iphone' in text:
        return 2298
    if category == 'laptops' and 'macbook' not in text:
        return 3104
    if category == 'monitors':
        return 1201
    if category == 'consoles':
        if 'playstation' in text or __import__('re').search(r'\bps[45]\b', text):
            return 2268
        if 'xbox' in text:
            return 2269
        if 'switch' in text:
            return 2270
    return None


def from_json(obj):
    params = {p.get('key'): p.get('value') for p in (obj.get('params') or []) if isinstance(p, dict)}
    price = money(obj.get('price') or params.get('price'))
    url = canonical_url(obj.get('url', ''))
    if price is None or price <= 0 or urlsplit(url).hostname not in ('olx.pl', 'www.olx.pl') or '/d/oferta/' not in url:
        return None
    state = params.get('state') or {}
    key = state.get('key', '') if isinstance(state, dict) else ''
    condition = {'used': 'used', 'new': 'new', 'damaged': 'damaged', 'refurbished': 'refurbished'}.get(key, 'unknown')
    raw = {k: v.get('label') if isinstance(v, dict) else v for k, v in params.items()}
    category_id = (obj.get('category') or {}).get('id')
    raw['portal_category_id'] = category_id
    # Zweryfikowane kategorie zwracane przez publiczny feed OLX (27.10.2026).
    raw['product_kind'] = {2272: 'game', 2273: 'game', 2274: 'game', 2280: 'accessory', 2283: 'part', 2910: 'accessory'}.get(category_id, 'unknown')
    if 'uszkodzon' in norm(raw.get('state')):
        condition = 'damaged'
    photo = (obj.get('photos') or [{}])[0]
    image = str(photo.get('link') or '').replace('{width}', '320').replace('{height}', '240')
    locality = obj.get('location') or {}
    city = locality.get('city') or {}
    region = locality.get('region') or {}
    location = ', '.join(v for v in [city.get('name'), region.get('name')] if v)
    description = BeautifulSoup(str(obj.get('description') or ''), 'html.parser').get_text(' ', strip=True)
    shipping = bool((obj.get('delivery') or {}).get('rock', {}).get('active'))
    pickup = bool(__import__('re').search(r'odbior\s+osobist', norm(description)))
    delivery = 'both' if shipping and pickup else 'shipping' if shipping else 'pickup' if pickup else 'unknown'
    return Listing('olx', stable_id('olx', url, obj.get('id')), str(obj.get('title') or ''), url, price,
        description=description, image_url=image, location=location, condition=condition,
        delivery=delivery, listed_at=obj.get('created_time'), raw_specs=raw)


class OLX:
    id = 'olx'
    def search(self, search, progress, options):
        result = SourceResult()
        qs = queries(search)
        pages = min(5, max(1, int(options.get('olx_pages_per_query', 2))))
        limit = min(50, max(1, int(options.get('max_results_per_query', 40))))
        with requests.Session(impersonate='chrome') as session:
            if options.get('olx_respect_robots', False):
                from urllib.robotparser import RobotFileParser
                response = session.get('https://www.olx.pl/robots.txt', timeout=18)
                response.raise_for_status()
                robot = RobotFileParser()
                robot.parse(response.text.splitlines())
                if not robot.can_fetch('ElectroRadar', 'https://www.olx.pl/api/v1/offers/'):
                    raise SourceError('robots.txt nie dopuszcza publicznego feedu OLX.')
            for qi, query in enumerate(qs):
                for page in range(pages):
                    if options.get('cancel_event') and options['cancel_event'].is_set():
                        result.status = 'partial' if result.offers else 'unavailable'
                        result.message = 'Zatrzymano proces aplikacji.'
                        return result
                    progress(f'Fraza {qi+1}/{len(qs)}, strona {page+1}/{pages}', result.fetched)
                    try:
                        params = {
                            'query': query, 'limit': limit, 'offset': page * limit, 'sort_by': 'created_at:desc',
                            'filter_float_price:from': search['budget_min'], 'filter_float_price:to': search['budget_max'],
                        }
                        cid = category_filter(search['category'], query)
                        if cid:
                            params['category_id'] = cid
                        response = session.get('https://www.olx.pl/api/v1/offers/', params=params,
                            headers={'Accept': 'application/json', 'Accept-Language': 'pl-PL,pl;q=0.9'}, timeout=20)
                        response.raise_for_status()
                        rows = response.json().get('data')
                        if isinstance(rows, dict):
                            rows = rows.get('offers')
                        if not isinstance(rows, list):
                            raise ValueError('Nieznany format danych OLX (data).')
                        result.fetched += len(rows)
                        for obj in rows:
                            if isinstance(obj, dict):
                                listing = from_json(obj)
                                if listing:
                                    result.offers.append(listing)
                        if len(rows) < limit:
                            break
                    except (RequestException, ValueError) as exc:
                        result.status = 'partial' if result.offers else 'unavailable'
                        result.message = f'OLX: {str(exc)[:350]}'
                        return result
                    time.sleep(.8)
        result.message = 'Publiczny JSON OLX; informacje i koszty według danych ogłoszeń.'
        return result
