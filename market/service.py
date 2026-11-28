from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import sqlite3
import threading

from .models import now
from .analysis import evaluate, compare_prices
from .providers import PROVIDERS, SOURCE_NAMES
from .providers.base import SourceResult


SCHEDULER_INTERVAL = 4
PRICE_SAMPLE_DAYS = 30


class RunStartError(RuntimeError):
    pass


class SearchService:
    def __init__(self, store, data_dir, options=None, providers=None):
        self.store = store
        self.data_dir = Path(data_dir)
        self.options = options or {}
        self.providers = providers if providers is not None else PROVIDERS
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix='search')
        self.lock = threading.RLock()
        self.running = {}
        self.stop_event = threading.Event()
        self.paused = bool(store.setting('monitoring_paused'))
        self.scheduler = None
        self._queue_check = (None, False)

    def start(self):
        self.store.recover()
        self.scheduler = threading.Thread(target=self._schedule, daemon=True, name='monitoring')
        self.scheduler.start()

    def stop(self):
        self.stop_event.set()
        if self.scheduler is not None and self.scheduler.ident is not None:
            self.scheduler.join()
        self.pool.shutdown(wait=True, cancel_futures=True)

    def set_paused(self, paused):
        with self.lock:
            self.store.setting('monitoring_paused', paused)
            self.paused = paused

    def scheduler_status(self):
        last_checked_at, retrying = self._queue_check
        if not self.scheduler or not self.scheduler.is_alive() or self.stop_event.is_set():
            status = 'failed'
        elif self.paused:
            status = 'paused'
        elif retrying:
            status = 'retrying'
        elif last_checked_at is None:
            status = 'starting'
        else:
            status = 'running'
        return {'status': status, 'last_checked_at': last_checked_at}

    def trigger(self, sid, *, scheduled=False):
        with self.lock:
            if sid in self.running:
                return self.running[sid]
            if self.stop_event.is_set():
                raise RunStartError('Aplikacja jest zatrzymywana. Cykl nie został uruchomiony.')
            search = self.store.search(sid)
            # Kolejka mogła się zmienić od odczytu listy przez harmonogram.
            if scheduled and (self.paused or not search['enabled'] or
                              (search['next_run'] and search['next_run'] > now())):
                return None
            rid = self.store.create_run(sid, search['settings'])
            self.running[sid] = rid
            try:
                with self.store.connect() as db:
                    next_run = datetime.now(timezone.utc) + timedelta(minutes=search['interval_minutes'])
                    db.execute('UPDATE app_searches SET next_run=? WHERE id=?',
                               (next_run.isoformat(timespec='seconds'), sid))
                    self.pool.submit(self._execute, sid, rid, search)
            except Exception as exc:
                self.running.pop(sid, None)
                logging.exception('Nie udało się przekazać cyklu %s do wykonania', rid)
                message = 'Nie udało się uruchomić cyklu. Możesz ponowić próbę.'
                try:
                    self.store.mark_run_not_started(rid, message)
                except sqlite3.Error:
                    logging.exception('Nie udało się zapisać stanu nieuruchomionego cyklu %s', rid)
                raise RunStartError(message) from exc
            return rid

    def _schedule(self):
        while not self.stop_event.is_set():
            if not self.paused:
                self._check_queue()
            self.stop_event.wait(SCHEDULER_INTERVAL)

    def _check_queue(self):
        last_checked_at, _ = self._queue_check
        try:
            searches = self.store.searches()
        except sqlite3.OperationalError:
            self._queue_check = (last_checked_at, True)
            logging.warning('Błąd odczytu kolejki monitoringu. Ponowię próbę.', exc_info=True)
            return

        retrying = False
        for search in searches:
            if search['enabled'] and (not search['next_run'] or search['next_run'] <= now()):
                try:
                    self.trigger(search['id'], scheduled=True)
                except Exception:
                    retrying = True
                    logging.exception('Nie udało się uruchomić monitoringu %s', search['id'])
        self._queue_check = (last_checked_at if retrying else now(), retrying)

    def _source(self, source, settings, rid):
        def progress(message, fetched=0):
            self.store.source_update(rid, source, 'running', message, fetched)
        progress('Łączenie ze źródłem')
        try:
            return self.providers[source].search(settings, progress, {**self.options, 'cancel_event': self.stop_event})
        except Exception as exc:
            logging.exception('Błąd źródła %s', source)
            return SourceResult(status='unavailable', message=f'{type(exc).__name__}: {str(exc)[:350]}')

    def _execute(self, sid, rid, search):
        with self.lock:
            # Wątek czeka na zatwierdzenie terminu. Po wycofaniu zapisu cykl nie startuje.
            if self.running.get(sid) != rid:
                return
        settings = search['settings']
        try:
            self.store.update_run(rid, status='running')
            all_offers, statuses = {}, {}
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix='source') as pool:
                tasks = {pool.submit(self._source, source, settings, rid): source for source in settings['sources']}
                for future in as_completed(tasks):
                    source = tasks[future]
                    result = future.result()
                    # Powtórzone promowane ogłoszenia i powtórzenia między frazami nie zwiększają próby.
                    unique = {(offer.source, offer.external_id): offer for offer in result.offers if offer.url}
                    accepted = 0
                    for listing in unique.values():
                        evaluation = evaluate(listing, settings)
                        accepted += evaluation['accepted']
                        all_offers[(listing.source, listing.external_id)] = (listing, evaluation)
                    self.store.source_update(rid, source, result.status, result.message, result.fetched, accepted)
                    statuses[source] = result.status
            items = list(all_offers.values())
            if any(evaluation['accepted'] for _, evaluation in items):
                as_of = datetime.now(timezone.utc)
                since = as_of - timedelta(days=PRICE_SAMPLE_DAYS)
                history = self.store.recent_price_observations(
                    settings['category'], settings['sources'], since.isoformat(timespec='seconds'),
                    as_of.isoformat(timespec='seconds'))
                compare_prices(items, settings['category'], history)
            new, changed = self.store.save_results(sid, rid, items)
            statuses_values = list(statuses.values())
            status = 'completed' if all(v == 'ok' for v in statuses_values) else 'partial' if any(v in ('ok', 'partial') for v in statuses_values) else 'failed'
            self.store.update_run(rid, status=status, total=len(items), accepted=sum(e['accepted'] for _, e in items),
                                  new_count=new, changed_count=changed, finished_at=now())
            summary = self._summary(sid, rid, search, items)
            self.store.update_run(rid, summary_path=str(summary.relative_to(self.data_dir)))
        except Exception as exc:
            logging.exception('Błąd wyszukiwania %s', sid)
            self.store.update_run(rid, status='failed', error=f'{type(exc).__name__}: {str(exc)[:500]}', finished_at=now())
        finally:
            with self.lock:
                self.running.pop(sid, None)

    def _summary(self, sid, rid, search, items):
        folder = self.data_dir / 'podsumowania' / f'wyszukiwanie-{sid}'
        folder.mkdir(parents=True, exist_ok=True)
        run = self.store.run(rid)
        lines = [f'# {search["name"]}', '', f'Cykl: {rid} · {run["finished_at"]}',
            f'Fraza: {search["settings"]["query"]}', f'Stan cyklu: {run["status"]}',
            f'Oferty: {run["total"]}; spełniające wymagania: {run["accepted"]}; nowe: {run["new_count"]}; zmienione ceny/koszty: {run["changed_count"]}',
            '', '## Źródła', '']
        for source in run['sources']:
            lines.append(f'- {SOURCE_NAMES[source["source"]]}: {source["status"]}, pobrano {source["fetched"]}, pasuje {source["accepted"]}. {source["message"]}')
        lines += ['', '## Oferty do porównania', '']
        accepted = sorted([(o, e) for o, e in items if e['accepted']], key=lambda x: -x[1]['priority'])
        if not accepted:
            lines += ['Brak ofert spełniających wymagania w tym cyklu.', '']
        for listing, evaluation in accepted[:15]:
            total = f'{listing.total_cost:.2f} zł' if listing.total_cost is not None else 'nieznany (brak kosztów dostawy lub opłat)'
            lines += [f'### {listing.title}', f'- Cena urządzenia: {listing.price:.2f} zł; całkowita: {total}',
                f'- Model / parametry: {listing.specs}', f'- Źródło: {SOURCE_NAMES[listing.source]}; {listing.location or "lokalizacja nieznana"}',
                f'- Ocena: {"; ".join(evaluation["explanation"])}',
                f'- Ryzyka: {"; ".join(evaluation["risks"]) or "brak rozpoznanych w treści"}',
                f'- Brak danych: {", ".join(evaluation["missing"]) or "brak"}', f'- Link: {listing.url}', '']
        lines += ['Dane pochodzą z ogłoszeń i nie stanowią weryfikacji produktu ani sprzedawcy. Nieznanych kosztów nie przyjęto jako zero.', '']
        content = '\n'.join(lines)
        path = folder / (datetime.now().strftime('%Y-%m-%d_%H-%M-%S') + f'-cykl-{rid}.md')
        path.write_text(content, encoding='utf-8')
        (folder / 'najnowsze.md').write_text(content, encoding='utf-8')
        return path
