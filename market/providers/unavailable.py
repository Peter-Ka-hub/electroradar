from .base import SourceResult


REASONS = {
    'allegro': 'Test publicznej listy Allegro z 27.10.2026: HTTP 403. Brak skonfigurowanego dostępu do oficjalnego API ofert. Automatyczne pobieranie wyłączone.',
    'vinted': 'Test endpointu katalogu Vinted z 27.10.2026: HTTP 404 (HTML zamiast JSON). Nie potwierdzono niezawodnej integracji bez sesji konta; automatyczne pobieranie wyłączone.',
}


class Unavailable:
    def __init__(self, source):
        self.id = source
    def search(self, search, progress, options):
        return SourceResult(status='unavailable', message=REASONS[self.id])
