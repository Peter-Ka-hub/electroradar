from .olx import OLX
from .allegro_lokalnie import AllegroLokalnie
from .unavailable import Unavailable, REASONS

PROVIDERS = {'olx': OLX(), 'allegro_lokalnie': AllegroLokalnie(),
             'allegro': Unavailable('allegro'), 'vinted': Unavailable('vinted')}
SOURCE_NAMES = {'olx': 'OLX', 'allegro_lokalnie': 'Allegro Lokalnie', 'allegro': 'Allegro', 'vinted': 'Vinted'}


def source_catalog():
    return [{'id': key, 'label': value, 'available': key not in REASONS,
             'reason': REASONS.get(key, 'Dostęp sprawdzany podczas każdego wyszukiwania.')} for key, value in SOURCE_NAMES.items()]
