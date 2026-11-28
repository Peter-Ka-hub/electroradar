"""Deterministyczna analiza deklaracji; brak danych nigdy nie jest domyślnym parametrem."""
from collections import defaultdict
import re
from statistics import median

from .models import CATEGORIES, norm

PHONE = r'\biphone\s*[- ]?(\d{1,2})(?:\s*(pro\s*max|pro|plus|mini|e))?\b'
THINKPAD = re.compile(
    r'\b(?P<family>thinkpad\s+[a-z]\d{2,3}[a-z]?)\b'
    r'(?:\s+(?:gen(?:eracja)?\.?|g)\s*(?P<generation>\d{1,2})\b)?'
)

MEMORY_FIELDS = {
    'phones': {'ram_gb': 'rammemory_phones', 'storage_gb': 'builtinmemory_phones'},
    'laptops': {'ram_gb': 'ramsize_laptops', 'storage_gb': 'disksize_laptops'},
}
UNLABELLED_STORAGE_SIZES = {
    'phones': {32, 64, 128, 256, 512, 1024, 2048},
    'laptops': {128, 256, 480, 500, 512, 960, 1000, 1024, 2000, 2048, 3072, 4096},
}
MEMORY_SIZE = r'(?<!\w)(?<!\d[.,])[1-9]\d{0,3}\s*(?:gb|tb)\b'
DDR = r'(?:lp)?ddr[2-5]?[lx]?'
RAM_LABEL = rf'(?:(?:pamiec\s+)?ram(?:\s+{DDR})?|{DDR})'
STORAGE_LABEL = (r'(?:pamiec(?:\s+(?:wbudowana|wewnetrzna))?(?!\s+ram\b)'
                 r'|pojemnosc|storage|rom|dysk(?:\s+(?:ssd|hdd|nvme))?|ssd|hdd|nvme)')
MEMORY_LABEL = rf'\b(?:{RAM_LABEL}|{STORAGE_LABEL})\b'
MEMORY_DECLARATION = re.compile(
    rf'(?P<prefix>{MEMORY_LABEL})\s*[:=\-]?\s*(?P<after>{MEMORY_SIZE})'
    rf'|(?P<before>{MEMORY_SIZE})\s*(?P<suffix>{MEMORY_LABEL})(?!\s*[:=])'
)
SCREEN_FAULT = re.compile(
    r'\b(?P<no_image>brak\s+obrazu|(?:ekran|wyswietlacz|matryca)\s+nie\s+(?:pokazuje|wyswietla)\s+obrazu)\b'
    r'|\b(?:(?:matryca|ekran|wyswietlacz)\s+(?:sie\s+rozlal\w*|rozlal\w*\s+sie)'
    r'|rozlan[ay]\s+(?:matryca|ekran|wyswietlacz))\b'
)


def matched(pattern, text, group=1):
    m = re.search(pattern, text, re.I)
    if not m:
        return None
    value = m.group(group)
    if value is None and group == 1:
        value = next((v for v in m.groups() if v is not None), None)
    return value.strip() if value is not None else None


def number(pattern, text):
    value = matched(pattern, text)
    return float(value.replace(',', '.')) if value else None


def capacity_gb(size):
    return int(size[:-2]) * (1024 if size.endswith('tb') else 1)


def memory_mentions(text):
    """Oddziel deklaracje z etykietą od wartości bez etykiety."""
    fields = {'ram_gb': set(), 'storage_gb': set()}

    def collect(match):
        label = match['prefix'] or match['suffix']
        size = match['after'] or match['before']
        if re.fullmatch(RAM_LABEL, label):
            if size.endswith('gb'):
                fields['ram_gb'].add(capacity_gb(size))
        else:
            fields['storage_gb'].add(capacity_gb(size))
        return ' | '

    # Liczba z etykietą RAM nie jest kandydatem na pojemność dysku ani odwrotnie.
    unlabelled = MEMORY_DECLARATION.sub(collect, text)
    return fields, {capacity_gb(match[0]) for match in re.finditer(MEMORY_SIZE, unlabelled)}


def extract_memory(listing, category):
    title, title_sizes = memory_mentions(norm(listing.title))
    description, description_sizes = memory_mentions(norm(listing.description))
    claims = {}
    for field, portal_key in MEMORY_FIELDS[category].items():
        values = title[field] | description[field]
        structured = re.fullmatch(MEMORY_SIZE, norm(listing.raw_specs.get(portal_key)).strip())
        if structured and (field == 'storage_gb' or structured[0].endswith('gb')):
            values.add(capacity_gb(structured[0]))
        if field == 'storage_gb':
            # Dawny zapis w tytułach, np. „iPhone 15 128 GB”. Same liczby w opisie
            # laptopa są słabszą wskazówką i mają znaczenie tylko jako ostatnia możliwość.
            standard_sizes = UNLABELLED_STORAGE_SIZES[category]
            values.update(title_sizes & standard_sizes)
            if not values and category == 'laptops':
                values.update(description_sizes & standard_sizes)
        if len(values) == 1:
            claims[field] = values.pop()
    return claims


def product_model(text, category):
    text = norm(text)
    if category == 'phones':
        m = re.search(PHONE, text)
        if m:
            suffix = re.sub(r'\s+', ' ', m.group(2) or '').replace('promax', 'pro max')
            if suffix == 'e':
                return f'iPhone {m.group(1)}e'
            return f'iPhone {m.group(1)}' + (' ' + suffix.title() if suffix else '')
        m = re.search(r'\b(?:samsung\s+)?(?:galaxy\s+)?([sa]\d{2})(?:\s*(ultra|plus|fe)\b|(\+)|\b)', text)
        if m:
            suffix = 'plus' if m.group(3) else m.group(2)
            return f'Samsung Galaxy {m.group(1).upper()}' + (f' {suffix.title()}' if suffix else '')
        m = re.search(r'\bpixel\s*(\d{1,2}a?)(?:\s*(pro\s*xl|pro|xl))?\b', text)
        if m:
            return 'Google Pixel ' + m.group(1) + (' ' + m.group(2).title() if m.group(2) else '')
    elif category == 'laptops':
        thinkpad = THINKPAD.search(text)
        if thinkpad:
            family = ' '.join(thinkpad['family'].split()).upper()
            generation = thinkpad['generation']
            return f'{family} GEN {int(generation)}' if generation else family
        patterns = [r'(macbook\s+(?:air|pro)(?:\s+\d{2})?(?:\s+m[1-5](?:\s+(?:pro|max))?)?(?:\s+20\d{2})?)',
                    r'(?:dell\s+)?(latitude\s+\d{4})', r'(?:dell\s+)?(xps\s+\d{2,4})',
                    r'(?:hp\s+)?((?:elitebook|probook)\s+\d{3,4}\s*g\d{1,2})',
                    r'(?:lenovo\s+)?(legion\s+[a-z0-9-]+)']
        for pattern in patterns:
            model = matched(pattern, text)
            if model:
                return re.sub(r'\s+', ' ', model).upper()
    elif category == 'consoles':
        if re.search(r'\b(?:ps5|playstation\s*5)\b', text):
            return 'PlayStation 5'
        if re.search(r'\b(?:ps4|playstation\s*4)\b', text):
            return 'PlayStation 4'
        m = re.search(r'\bxbox\s+(series\s*[xs]|one\s*[xs]?)\b', text)
        if m:
            return 'Xbox ' + re.sub(r'\s+', ' ', m.group(1)).title()
        if re.search(r'\b(?:nintendo\s+)?switch\b', text):
            return 'Nintendo Switch 2' if re.search(r'\bswitch\s*2\b', text) else 'Nintendo Switch'
    else:
        model = matched(r'\b(?:dell|lg|samsung|asus|aoc|acer|benq|gigabyte|msi|philips|iiyama|lenovo|hp)\s+([a-z]*\d{2,4}[a-z][a-z0-9-]*)\b', text)
        if model:
            return model.upper()
    return None


def extract_specs(listing, category):
    text = norm(listing.title + ' ' + listing.description + ' ' + ' '.join(f'{k}: {v}' for k, v in listing.raw_specs.items() if v))
    specs = dict(listing.specs)
    model = product_model(listing.title, category)
    if model:
        specs['model'] = model
    def put(key, value):
        if value is not None and value != '':
            specs.setdefault(key, value)
    if category in MEMORY_FIELDS:
        for key in MEMORY_FIELDS[category]:
            specs.pop(key, None)
        specs.update(extract_memory(listing, category))
    if category == 'phones':
        put('battery_pct', number(r'(?:bateri[aeyi]|kondycj[ai]|battery|bh)[^\d]{0,28}(100|[6-9]\d)\s*%', text)
            or number(r'(100|[6-9]\d)\s*%[^.]{0,20}(?:bateri|kondycj|battery|bh)', text))
        if re.search(r'\b(?:bez|brak)\s+blokad[ay]?\s*(?:icloud|aktywacji)|icloud\s*(?:wylogowany|wylaczony)|find\s*my\s*(?:off|wylacz)', text):
            put('activation_lock', 'brak (deklaracja)')
        elif re.search(r'blokad[aye]\s*(?:icloud|aktywacji)|icloud\s*lock|zablokowan', text):
            put('activation_lock', 'blokada')
        if re.search(r'nieoryginaln|wymienion[ayoe]\s+(?:ekran|bateri|wyswietlacz)'
                     r'|\b(?:ekran|wyswietlacz|matryca|bateria)\s+wymienion[ayoe]\b', text):
            put('repairs', 'naprawy / wymiana części')
        elif re.search(r'nie\s*(?:byl|byla)?\s*naprawian|bez\s+napraw|wszystkie\s+czesci\s+oryginalne', text):
            put('repairs', 'bez napraw (deklaracja)')
    elif category == 'laptops':
        cpu = matched(r'\b((?:intel\s+)?(?:core\s+)?i[3579]\s*[- ]?\s*\d{4,5}[a-z0-9]{0,4})\b', text)
        cpu = cpu or matched(r'\b((?:intel\s+)?core\s+ultra\s*[3579]\s+\d{3}[a-z]{1,3})\b', text)
        cpu = cpu or matched(r'\b((?:amd\s+)?ryzen\s*[3579]\s*\d{4,5}[a-z]{0,3})\b', text)
        cpu = cpu or matched(r'\b((?:apple\s+)?m[1-5](?:\s+(?:pro|max|ultra))?)\b', text)
        put('cpu', re.sub(r'\s+', ' ', cpu).upper() if cpu else None)
        gpu = matched(r'\b((?:rtx|gtx)\s*\d{3,4}(?:\s*(?:ti|super))?)\b', text)
        gpu = gpu or matched(r'\b((?:radeon\s*)?(?:rx\s*\d{3,4}[a-z]*|iris\s*xe|uhd\s*\d{3}|intel\s*hd\s*\d{3,4}))\b', text)
        put('gpu', gpu.upper() if gpu else None)
    elif category == 'consoles':
        m = specs.get('model', '')
        versions = [v for v in ('digital', 'slim', 'pro', 'oled', 'lite') if re.search(r'\b' + v + r'\b', text)]
        if re.search(r'\b(?:naped|disc|dyskowa)\b', text) and not re.search(r'bez\s+napedu', text):
            versions.append('disc')
        if 'Xbox' in m:
            versions = [m]
        put('edition', ' / '.join(sorted(set(versions))) or None)
        put('storage_gb', number(r'(256|500|512|825|1000|1024|2000)\s*gb', text)
            or ((number(r'([12])\s*tb\b', text) or 0) * 1024 or None))
        put('controllers', number(r'([1-4])\s*(?:pady|padami|padow|kontrolery|kontrolerow|kontroler)', text))
        if re.search(r'\bjeden\s+pad|\b1\s*pad\b', text):
            put('controllers', 1)
    if category in ('laptops', 'monitors'):
        # Kategorie portalu podają też przedziały, np. 14–14,9 cala. To nie dokładna przekątna.
        screen_text = re.sub(r'\d{2}(?:[.,]\d+)?\s*[-–]\s*\d{2}(?:[.,]\d+)?\s*(?:cal\w*|inch\w*|["″”„])', '', text)
        put('screen_inches', number(r'(?<!\d)(\d{2}(?:[.,]\d)?)\s*(?:cal|inch|["″”„])', screen_text))
        resolution = matched(r'\b(\d{4})\s*[x×]\s*(\d{3,4})\b', text, 0)
        if resolution:
            put('resolution', re.sub(r'\s+', '', resolution).replace('×', 'x'))
        else:
            for token, res in [('4k', '3840x2160'), ('uhd', '3840x2160'), ('qhd', '2560x1440'), ('wqhd', '2560x1440'), ('full hd', '1920x1080'), ('fhd', '1920x1080')]:
                if re.search(r'\b' + token + r'\b', text):
                    put('resolution', res)
                    break
    if category == 'monitors':
        put('refresh_hz', number(r'(\d{2,3})\s*hz\b', text))
        panel = matched(r'\b(qd-oled|woled|oled|ips|va|tn)\b', text)
        put('panel', panel.upper() if panel else None)
    return specs


def words(value):
    return [w.strip() for w in re.split(r'[,;\n]+', value) if w.strip()]


def has_phrase(phrase, text):
    return re.search(r'(?<!\w)' + re.escape(norm(phrase)) + r'(?!\w)', norm(text)) is not None


def _matches_product(phrase, expected_model, actual_model, text):
    if not expected_model:
        terms = [word for word in re.findall(r'[\w+-]+', norm(phrase)) if len(word) > 1]
        return bool(terms) and all(has_phrase(word, text) for word in terms)
    expected, actual = norm(expected_model), norm(actual_model)
    family = THINKPAD.fullmatch(expected)
    if family and family['generation'] is None:
        return actual == expected or actual.startswith(expected + ' gen ')
    return actual == expected


def _matches_query_storage(phrase, category, storage):
    if category not in UNLABELLED_STORAGE_SIZES:
        return True
    labelled, unlabelled = memory_mentions(norm(phrase))
    capacities = labelled['storage_gb'] | (unlabelled & UNLABELLED_STORAGE_SIZES[category])
    return not capacities or storage in capacities


def evaluate(listing, search):
    category = search['category']
    specs = extract_specs(listing, category)
    listing.specs = specs
    text = norm(listing.title + ' ' + listing.description)
    title = norm(listing.title)
    rejected, risks, explanation = [], [], []
    # Negacje stanu nie oznaczają uszkodzenia.
    checked = re.sub(r'bez\s+(?:uszkodzen|wad|blokad[ay]?\s*(?:icloud|aktywacji))|brak\s+blokad[ay]?\s*(?:icloud|aktywacji)|nie\s+jest\s+uszkodzon\w*', '', text)
    screen_fault = SCREEN_FAULT.search(checked)
    damage_reason = None
    if screen_fault:
        damage_reason = 'Usterka ekranu — brak obrazu' if screen_fault['no_image'] else 'Usterka ekranu — rozlana matryca'
    elif listing.condition == 'damaged' or re.search(r'uszkodzon|na\s+czesci|zbity|pekniet|zalany|nie\s+dziala|brak\s+face\s*id', checked):
        damage_reason = 'Jawne uszkodzenie lub nieprawidłowe działanie'
    if damage_reason:
        # Zapis i klucz porównania korzystają z tego samego stanu co ocena.
        listing.condition = 'damaged'
        risks.append(damage_reason)
        if not search['allow_damaged']:
            rejected.append(damage_reason)
    if specs.get('activation_lock') == 'blokada':
        rejected.append('Informacja o blokadzie aktywacji')
    prefix = r'^(?:(?:sprzedam|now[ayoe]|oryginaln[ayoe]|apple|do)\s+){0,3}'
    accessory = r'(?:etui|case|pudelko|karton|wyswietlacz|bateria|szybka|szklo|folia|kabel|ladowarka|zasilacz|obudowa|czesci|naprawa|serwis|wymiana|pad|kontroler|gra|gry|stojak|uchwyt|podstawka|pokrowiec|dualsense|dualshock|naped|klawiatura|palmrest|matryca)\b'
    if re.search(prefix + accessory, title) or re.search(r'\b(?:samo|sama|same|puste)\s+(?:pudelko|obudowa|czesci)', title):
        rejected.append('Akcesorium, część, pudełko lub usługa')
    if listing.raw_specs.get('product_kind') in ('game', 'accessory', 'part'):
        rejected.append('Kategoria portalu: gra, akcesorium lub część')
    if category == 'consoles':
        console_prefix = r'^(?:(?:konsol[ae]|sony|nowa|uzywana|sprzedam|oryginalna|sprawna|zestaw|nintendo|microsoft)\W+){0,6}'
        console_device = re.search(console_prefix + r'(?:ps[45]|playstation\s*[45]|xbox\s*(?:series|one)|switch(?:\s*2)?)\b', title)
        if not console_device:
            rejected.append('Brak jednoznacznego tytułu urządzenia — możliwa gra lub akcesorium')
    if re.search(r'\b(?:replika|atrapa|podrobka)\b', title):
        rejected.append('Replika lub atrapa')
    if re.search(r'\brata\s*(?:wynosi|tylko|od|:)?\s*\d+|\d+\s*zl\s*/\s*(?:mies|msc)|tylko\s+na\s+raty', text):
        rejected.append('Podano ratę zamiast ceny zakupu')
    comparable = not rejected
    if not search['budget_min'] <= listing.price <= search['budget_max']:
        rejected.append('Cena urządzenia poza budżetem')
    total = listing.total_cost
    if total is not None and total > search['budget_max']:
        rejected.append('Cena z dostawą i opłatami przekracza budżet')
    if search['require_total_known'] and total is None:
        rejected.append('Nieznany koszt całkowity')
    if search['condition'] != 'any' and listing.condition != search['condition']:
        rejected.append('Stan inny niż wymagany lub nieznany')
    if search['location'] and not has_phrase(search['location'], listing.location):
        rejected.append('Lokalizacja inna niż wymagana lub nieznana')
    if search['delivery'] != 'any' and listing.delivery not in (search['delivery'], 'both'):
        rejected.append('Brak potwierdzenia wymaganego sposobu dostawy')
    for word in words(search['excluded_words']):
        if has_phrase(word, text):
            rejected.append(f'Wykluczone słowo: {word}')
    for word in words(search['required_words']):
        if not has_phrase(word, text):
            rejected.append(f'Brak wymaganej frazy: {word}')
    phrases = [search['query']] + words(search['alternatives'])
    candidates = [(phrase, product_model(phrase, category)) for phrase in phrases]
    has_recognized_model = any(model for _, model in candidates)
    # Przy konkretnych modelach sama wzmianka o alternatywie w opisie nie wystarcza.
    fallback_text = title if has_recognized_model else text
    matches = [phrase for phrase, model in candidates
               if _matches_product(phrase, model, specs.get('model'), fallback_text)]
    if not matches:
        if has_recognized_model:
            rejected.append('Model nie jest produktem ani wskazaną alternatywą')
        else:
            rejected.append('Brak dopasowania do frazy')
    elif not any(_matches_query_storage(phrase, category, specs.get('storage_gb')) for phrase in matches):
        rejected.append('Pojemność inna niż podana we frazie lub nieznana')
    # Jeżeli użytkownik podał konkretną wersję konsoli, sprawdzamy również wersję.
    if category == 'consoles' and candidates[0][1] and not search['alternatives']:
        for version in ('digital', 'slim', 'pro', 'oled', 'lite'):
            if has_phrase(version, search['query']) and not has_phrase(version, specs.get('edition', '')):
                rejected.append(f'Brak wymaganej wersji: {version}')
    for key, rule in search['requirements'].items():
        actual = specs.get(key)
        expected, op = rule['value'], rule['op']
        okay = False
        if actual is not None:
            if op in ('gte', 'lte'):
                try:
                    okay = float(actual) >= float(expected) if op == 'gte' else float(actual) <= float(expected)
                except (ValueError, TypeError):
                    pass
            else:
                okay = norm(actual) == norm(expected) if op == 'eq' else norm(expected) in norm(actual)
                if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
                    okay = actual == expected
        if not okay:
            rejected.append(f"Wymaganie: {CATEGORIES[category]['fields'][key]} {op} {expected}; " + ('brak danych' if actual is None else f'podano {actual}'))
    expected_keys = list(CATEGORIES[category]['fields'])
    missing = [CATEGORIES[category]['fields'][k] for k in expected_keys if specs.get(k) is None]
    if listing.condition == 'unknown':
        missing.append('Stan produktu')
    if listing.shipping_cost is None:
        missing.append('Koszt dostawy')
    if listing.fees is None:
        missing.append('Opłaty kupującego')
    if specs.get('repairs') == 'naprawy / wymiana części':
        risks.append('Deklarowane naprawy lub wymienione części')
    if specs.get('battery_pct') is not None and specs['battery_pct'] < 85:
        risks.append('Bateria poniżej 85% według opisu')
    preferred = words(search['preferences'])
    found = [p for p in preferred if has_phrase(p, text)]
    preference_score = round(100 * len(found) / len(preferred)) if preferred else 0
    completeness = round(100 * (len(expected_keys) - sum(specs.get(k) is None for k in expected_keys)) / len(expected_keys))
    explanation.append(f'Znane parametry: {completeness}% (deklaracje z ogłoszenia)')
    if preferred:
        explanation.append(f'Preferencje: {len(found)}/{len(preferred)}' + (': ' + ', '.join(found) if found else ''))
    return {'accepted': not rejected, 'comparable': comparable, 'rejections': rejected, 'risks': risks, 'missing': missing,
            'preference_score': preference_score, 'completeness': completeness,
            'value_score': None, 'reference': None, 'explanation': explanation,
            'priority': round(completeness * .45 + preference_score * .35 - len(risks) * 12)}


def comparison_key(listing, category):
    keys = CATEGORIES[category]['comparison']
    if listing.condition == 'unknown' or any(listing.specs.get(k) is None for k in keys):
        return None
    if category == 'laptops':
        thinkpad = THINKPAD.fullmatch(norm(listing.specs['model']))
        if thinkpad and thinkpad['generation'] is None:
            return None
    return (category, listing.condition, *(norm(listing.specs[k]) for k in keys))


def compare_prices(items, category, history=()):
    """Minimum pięć INNYCH ofert, ta sama konfiguracja i stan; bez domyślnych kosztów."""
    def identity(listing):
        return listing.source, listing.external_id

    latest = {identity(listing): (listing, comparable) for listing, comparable in history}
    for listing, evaluation in items:
        key = identity(listing)
        if key not in latest or listing.checked_at >= latest[key][0].checked_at:
            latest[key] = listing, evaluation.get('comparable', evaluation['accepted'])

    groups = defaultdict(list)
    for listing, comparable in latest.values():
        key = comparison_key(listing, category)
        if key and comparable:
            groups[key].append(listing)

    for listing, evaluation in items:
        key = comparison_key(listing, category)
        if not key or not evaluation['accepted']:
            continue
        others = [other for other in groups[key] if identity(other) != identity(listing)]
        if len(others) < 5:
            continue
        use_total = listing.total_cost is not None and all(o.total_cost is not None for o in others)
        prices = [o.total_cost if use_total else o.price for o in others]
        reference = median(prices)
        price = listing.total_cost if use_total else listing.price
        ratio = price / reference if reference else 1
        basis = 'cena całkowita' if use_total else 'cena urządzenia bez dostawy i opłat'
        sample_from, sample_to = min(o.checked_at for o in others), max(o.checked_at for o in others)
        price_min, price_max = min(prices), max(prices)
        evaluation['reference'] = {'median': reference, 'n': len(prices), 'basis': basis,
            'configuration': {k: listing.specs[k] for k in CATEGORIES[category]['comparison']},
            'condition': listing.condition, 'offer_ids': [f'{o.source}:{o.external_id}' for o in others],
            'sample_from': sample_from, 'sample_to': sample_to, 'price_min': price_min, 'price_max': price_max}
        if ratio < .6:
            evaluation['risks'].append('Cena znacznie poniżej porównywalnych ofert — wymaga wyjaśnienia')
            evaluation['value_score'] = 15
            evaluation['priority'] -= 20
        else:
            evaluation['value_score'] = max(0, min(100, round(50 + (1 - ratio) * 150)))
            evaluation['priority'] += round((evaluation['value_score'] - 50) * .2)
        evaluation['explanation'].append(f'Mediana {len(prices)} innych ofert: {reference:.2f} zł ({basis})')
        evaluation['explanation'].append(f'Próba od {sample_from[:10]} do {sample_to[:10]}, '
                                         f'zakres cen {price_min:.2f}–{price_max:.2f} zł.')
    return items
