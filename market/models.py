from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import math
import re
import unicodedata
from urllib.parse import urlsplit, urlunsplit


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def norm(value):
    value = str(value or '').lower().replace('ł', 'l')
    return ''.join(c for c in unicodedata.normalize('NFKD', value) if not unicodedata.combining(c))


def canonical_url(url):
    p = urlsplit(str(url))
    if p.scheme not in ('https', 'http') or not p.hostname:
        return ''
    return urlunsplit((p.scheme, p.netloc.lower(), p.path.rstrip('/'), '', ''))


def stable_id(source, url, fallback=''):
    if source == 'olx':
        match = re.search(r'-ID([A-Za-z0-9]+)(?:\.html)?$', urlsplit(url).path)
        if match:
            return match.group(1)
    return str(fallback or canonical_url(url))


def money(value):
    """Kwota PLN bez zaokrąglania groszy do pełnych złotych."""
    if isinstance(value, dict):
        if value.get('currency', 'PLN') != 'PLN':
            return None
        value = value.get('value', value.get('amount', value.get('label')))
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and (not math.isfinite(value) or value < 0):
        return None
    text = str(value).replace('\xa0', '').replace('\u202f', '').replace(' ', '')
    if text.startswith('-'):
        return None
    text = re.sub(r'(?<=\d)\.(?=\d{3}(?:[.,]|zł|PLN|$))', '', text)
    match = re.search(r'(?<![\d.,])(\d+(?:[.,]\d{1,2})?)(?:zł|PLN|$)', text, re.I)
    if not match:
        return None
    try:
        amount = Decimal(match.group(1).replace(',', '.'))
        return float(amount) if amount.is_finite() and amount >= 0 else None
    except InvalidOperation:
        return None


# Pola i zasady kategorii są wspólne dla formularza, parsera i porównywania.
CATEGORIES = {
    'phones': {'label': 'Telefony', 'icon': '▯', 'example': 'iPhone 15', 'fields': {
        'model': 'Model / wariant', 'storage_gb': 'Pamięć (GB)', 'ram_gb': 'RAM (GB)',
        'battery_pct': 'Bateria (%)', 'activation_lock': 'Blokada aktywacji', 'repairs': 'Naprawy / części'},
        'comparison': ['model', 'storage_gb']},
    'laptops': {'label': 'Laptopy', 'icon': '▱', 'example': 'ThinkPad T14', 'fields': {
        'model': 'Model / generacja', 'cpu': 'Dokładny procesor', 'ram_gb': 'RAM (GB)',
        'storage_gb': 'Dysk (GB)', 'gpu': 'GPU', 'screen_inches': 'Ekran (cale)', 'resolution': 'Rozdzielczość'},
        'comparison': ['model', 'cpu', 'ram_gb', 'storage_gb', 'gpu', 'screen_inches', 'resolution']},
    'consoles': {'label': 'Konsole', 'icon': '⌁', 'example': 'PlayStation 5', 'fields': {
        'model': 'Generacja / model', 'edition': 'Wersja', 'storage_gb': 'Pamięć (GB)', 'controllers': 'Liczba padów'},
        'comparison': ['model', 'edition', 'storage_gb', 'controllers']},
    'monitors': {'label': 'Monitory', 'icon': '▣', 'example': 'Dell U2720Q', 'fields': {
        'model': 'Dokładny model', 'screen_inches': 'Przekątna (cale)', 'resolution': 'Rozdzielczość',
        'refresh_hz': 'Odświeżanie (Hz)', 'panel': 'Matryca'},
        'comparison': ['model', 'screen_inches', 'resolution', 'refresh_hz', 'panel']},
}
NUMERIC_FIELDS = {'storage_gb', 'ram_gb', 'battery_pct', 'screen_inches', 'refresh_hz', 'controllers'}


@dataclass
class Listing:
    source: str
    external_id: str
    title: str
    url: str
    price: float
    description: str = ''
    image_url: str = ''
    location: str = ''
    condition: str = 'unknown'
    delivery: str = 'unknown'
    shipping_cost: float | None = None
    fees: float | None = None
    listed_at: str | None = None
    checked_at: str = field(default_factory=now)
    specs: dict = field(default_factory=dict)
    raw_specs: dict = field(default_factory=dict)

    @property
    def total_cost(self):
        if self.shipping_cost is None or self.fees is None:
            return None
        return round(self.price + self.shipping_cost + self.fees, 2)

    def to_dict(self):
        return {**asdict(self), 'total_cost': self.total_cost}

    @classmethod
    def from_dict(cls, value):
        return cls(**{key: val for key, val in value.items() if key in cls.__dataclass_fields__})


def validate_search(data):
    from copy import deepcopy
    data = deepcopy(data)
    query = str(data.get('query', '')).strip()[:160]
    if len(query) < 2:
        raise ValueError('Wpisz produkt lub frazę (co najmniej 2 znaki).')
    category = data.get('category', 'phones')
    if category not in CATEGORIES:
        raise ValueError('Nieznana kategoria.')
    sources = list(dict.fromkeys(data.get('sources', ['olx', 'allegro_lokalnie'])))
    if not sources or any(s not in ('olx', 'allegro_lokalnie', 'allegro', 'vinted') for s in sources):
        raise ValueError('Wybierz co najmniej jeden obsługiwany portal.')
    result = {
        'query': query, 'category': category, 'sources': sources,
        'condition': data.get('condition', 'any'), 'delivery': data.get('delivery', 'any'),
        'location': str(data.get('location', '')).strip()[:100],
        'excluded_words': str(data.get('excluded_words', '')).strip()[:1000],
        'required_words': str(data.get('required_words', '')).strip()[:1000],
        'preferences': str(data.get('preferences', '')).strip()[:1000],
        'alternatives': str(data.get('alternatives', '')).strip()[:1000],
        'allow_damaged': bool(data.get('allow_damaged', False)),
        'require_total_known': bool(data.get('require_total_known', False)),
        'requirements': {},
    }
    if result['condition'] not in ('any', 'used', 'new', 'refurbished') or result['delivery'] not in ('any', 'shipping', 'pickup'):
        raise ValueError('Nieprawidłowy stan lub dostawa.')
    for key, default in [('budget_min', 0), ('budget_max', 1500)]:
        try:
            value = float(data.get(key) if data.get(key) not in (None, '') else default)
        except (ValueError, TypeError):
            raise ValueError('Budżet musi być liczbą.')
        if not math.isfinite(value) or not 0 <= value <= 1000000:
            raise ValueError('Budżet musi mieścić się między 0 a 1 000 000 zł.')
        result[key] = value
    if result['budget_max'] < result['budget_min']:
        raise ValueError('Budżet maksymalny jest mniejszy od minimalnego.')
    if not isinstance(data.get('requirements', {}), dict):
        raise ValueError('Wymagania muszą być mapą pól i wartości.')
    for key, rule in data.get('requirements', {}).items():
        if key not in CATEGORIES[category]['fields'] or not isinstance(rule, dict):
            raise ValueError('Nieprawidłowe wymaganie.')
        value = str(rule.get('value', '')).strip()[:160]
        if not value:
            continue
        op = rule.get('op', 'eq')
        if op not in ('eq', 'contains', 'gte', 'lte'):
            raise ValueError('Nieprawidłowy operator wymagania.')
        if key in NUMERIC_FIELDS:
            try:
                value = float(value.replace(',', '.'))
            except ValueError:
                raise ValueError('Wymagania liczbowe muszą być liczbami.')
            if not math.isfinite(value) or value < 0:
                raise ValueError('Nieprawidłowa wartość wymagania.')
        elif op in ('gte', 'lte'):
            raise ValueError('Porównania minimum/maksimum dotyczą pól liczbowych.')
        result['requirements'][key] = {'op': op, 'value': value}
    return result
