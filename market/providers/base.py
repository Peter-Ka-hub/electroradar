from dataclasses import dataclass, field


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
