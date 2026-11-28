from dataclasses import dataclass, field
import re

from ..models import money, norm


AMOUNT = r'(?:(?:\d{1,3}(?:[ .]\d{3})+|\d+)(?:[,.]\d{1,2})?)'
CURRENCY = r'(?:zl|pln)'
SHIPPING = r'(?:koszt\s+(?:dostawy|wysylki|przesylki)|dostawa|wysylka|przesylka)'
BUYER_FEES = r'(?:oplat(?:a|y)\s+(?:kupujacego|dla kupujacego)|oplata serwisowa(?: olx)?|pakiet ochronny(?: olx)?)'


def exact_amount(text, *, currency_required=True):
    suffix = CURRENCY if currency_required else rf'(?:{CURRENCY})?'
    match = re.fullmatch(rf'({AMOUNT})\s*{suffix}', norm(text).strip())
    return money(match[1]) if match else None


def explicit_costs(markup):
    """Odczytaj wyłącznie jednoznaczne kwoty przypisane do rodzaju kosztu."""
    fragments = list(markup.stripped_strings)
    fragments.extend(tag.get_text(' ', strip=True) for tag in markup.find_all(['div', 'p', 'li', 'span']))
    shipping, fees = set(), set()
    for line in (line for fragment in fragments for line in fragment.splitlines()):
        text = norm(line).strip().rstrip('.')
        if re.fullmatch(r'(?:darmowa|bezplatna)\s+(?:dostawa|wysylka|przesylka)', text):
            shipping.add(0)
            continue
        if re.fullmatch(r'bez oplat (?:kupujacego|dla kupujacego)', text):
            fees.add(0)
            continue
        for label, values in ((SHIPPING, shipping), (BUYER_FEES, fees)):
            match = re.fullmatch(rf'{label}\s*(?::|-)?\s*(.+)', text)
            if match:
                value = 0 if match[1] in ('gratis', 'za darmo') else exact_amount(match[1])
                if value is not None:
                    values.add(value)
    return tuple(next(iter(values)) if len(values) == 1 else None for values in (shipping, fees))


@dataclass
class SourceResult:
    offers: list = field(default_factory=list)
    status: str = 'ok'
    message: str = ''
    fetched: int = 0


class SourceError(Exception):
    pass


def queries(search):
    from ..analysis import words
    return list(dict.fromkeys([search['query']] + words(search['alternatives'])))[:5]
