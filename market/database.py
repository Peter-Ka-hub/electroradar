from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from .models import Listing, now, canonical_url, validate_search, stable_id
from .analysis import evaluate


RESULT_RUN = "status NOT IN ('queued','running','not_started')"
OFFER_ORDERS = {
    'priority': "json_extract(evaluation,'$.priority') DESC",
    'complete': "json_extract(evaluation,'$.completeness') DESC",
    'price': "json_extract(payload,'$.price') ASC",
    'price_desc': "json_extract(payload,'$.price') DESC",
    'total': "json_extract(payload,'$.total_cost') IS NULL, json_extract(payload,'$.total_cost') ASC",
    'checked': "json_extract(payload,'$.checked_at') DESC",
}


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class Store:
    def __init__(self, path, legacy_config=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.legacy_config = legacy_config or {}
        self.migrate()
        self.migrate_identity()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def migrate(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='app_migrations'").fetchone()
            if exists:
                self._migration_version(db)
                return
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='offers'").fetchone():
                self._backup('przed-panelem')
            statements = [
                'CREATE TABLE app_migrations(version INTEGER PRIMARY KEY, applied_at TEXT)',
                '''CREATE TABLE app_searches(id INTEGER PRIMARY KEY, name TEXT NOT NULL, settings TEXT NOT NULL,
                   saved INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 0,
                   interval_minutes INTEGER NOT NULL DEFAULT 30, next_run TEXT, created_at TEXT, updated_at TEXT)''',
                '''CREATE TABLE app_runs(id INTEGER PRIMARY KEY, search_id INTEGER REFERENCES app_searches(id),
                   status TEXT, settings TEXT, started_at TEXT, finished_at TEXT, total INTEGER DEFAULT 0,
                   accepted INTEGER DEFAULT 0, new_count INTEGER DEFAULT 0, changed_count INTEGER DEFAULT 0,
                   summary_path TEXT, error TEXT DEFAULT '')''',
                '''CREATE TABLE app_source_runs(run_id INTEGER REFERENCES app_runs(id), source TEXT,
                   status TEXT, message TEXT DEFAULT '', fetched INTEGER DEFAULT 0, accepted INTEGER DEFAULT 0,
                   checked_at TEXT, PRIMARY KEY(run_id,source))''',
                '''CREATE TABLE app_listings(id INTEGER PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
                   url TEXT NOT NULL UNIQUE, payload TEXT NOT NULL, first_seen TEXT, last_seen TEXT,
                   UNIQUE(source,external_id))''',
                '''CREATE TABLE app_matches(search_id INTEGER REFERENCES app_searches(id), listing_id INTEGER REFERENCES app_listings(id),
                   last_run_id INTEGER REFERENCES app_runs(id), evaluation TEXT, eligible INTEGER, favorite INTEGER DEFAULT 0,
                   hidden INTEGER DEFAULT 0, PRIMARY KEY(search_id,listing_id))''',
                '''CREATE TABLE app_run_results(run_id INTEGER REFERENCES app_runs(id), listing_id INTEGER REFERENCES app_listings(id),
                   payload TEXT, evaluation TEXT, PRIMARY KEY(run_id,listing_id))''',
                '''CREATE TABLE app_price_history(id INTEGER PRIMARY KEY, listing_id INTEGER REFERENCES app_listings(id),
                   checked_at TEXT, price REAL, shipping_cost REAL, fees REAL, run_id INTEGER REFERENCES app_runs(id))''',
                'CREATE INDEX app_history_listing ON app_price_history(listing_id,checked_at)',
                'CREATE INDEX app_runs_search ON app_runs(search_id,id)',
            ]
            for statement in statements:
                db.execute(statement)
            self._import_legacy(db)
            db.execute('INSERT INTO app_migrations VALUES(1,?)', (now(),))
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')

    @staticmethod
    def _migration_version(db):
        version = db.execute('SELECT MAX(version) FROM app_migrations').fetchone()[0]
        if version and version > 2:
            raise RuntimeError('Baza pochodzi z nowszej wersji aplikacji.')
        return version

    def _backup(self, prefix):
        backups = self.path.parent / 'backups'
        backups.mkdir(exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        path = backups / f'{prefix}-{stamp}.sqlite'
        # Skopiuj ostatni zatwierdzony stan z osobnego połączenia. Połączenie
        # migracji w tym czasie rezerwuje zapis przez BEGIN IMMEDIATE.
        with self.connect() as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)

    def _import_legacy(self, db):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='offers'").fetchone():
            return
        cfg = self.legacy_config
        settings = validate_search({
            'query': 'iPhone 15', 'category': 'phones', 'budget_min': cfg.get('min_price_pln', 700),
            'budget_max': cfg.get('budget_pln', 1500), 'alternatives': ', '.join(cfg.get('variants', [])[1:]),
            'sources': [s for s, on in cfg.get('sources', {'olx': True, 'allegro_lokalnie': True}).items() if on],
        })
        stamp = now()
        sid = db.execute('INSERT INTO app_searches(name,settings,saved,enabled,interval_minutes,created_at,updated_at) VALUES(?,?,1,0,?,?,?)',
            ('Rodzina iPhone 15 · poprzedni monitoring', encode(settings), cfg.get('interval_minutes', 30), stamp, stamp)).lastrowid
        rows = db.execute('SELECT * FROM offers').fetchall()
        last = max((r['last_seen'] for r in rows), default=stamp)
        rid = db.execute('INSERT INTO app_runs(search_id,status,settings,started_at,finished_at) VALUES(?,?,?,?,?)',
            (sid, 'imported', encode(settings), last, last)).lastrowid
        accepted = 0
        for row in rows:
            source = 'olx' if row['source'] == 'OLX' else 'allegro_lokalnie'
            url = canonical_url(row['url'])
            if not url:
                continue
            listing = Listing(source, url.rsplit('/', 1)[-1], row['title'], url, row['price'],
                description=row['description'] or '', location=row['location'] or '', checked_at=row['last_seen'])
            evaluation = evaluate(listing, settings)
            lid = db.execute('INSERT INTO app_listings(source,external_id,url,payload,first_seen,last_seen) VALUES(?,?,?,?,?,?)',
                (source, listing.external_id, url, encode(listing.to_dict()), row['first_seen'], row['last_seen'])).lastrowid
            db.execute('INSERT INTO app_matches(search_id,listing_id,last_run_id,evaluation,eligible) VALUES(?,?,?,?,?)',
                (sid, lid, rid, encode(evaluation), int(evaluation['accepted'])))
            db.execute('INSERT INTO app_run_results VALUES(?,?,?,?)', (rid, lid, encode(listing.to_dict()), encode(evaluation)))
            db.execute('INSERT INTO app_price_history(listing_id,checked_at,price,run_id) VALUES(?,?,?,?)', (lid, row['last_seen'], listing.price, rid))
            accepted += evaluation['accepted']
        db.execute('UPDATE app_runs SET total=?,accepted=? WHERE id=?', (len(rows), accepted, rid))

    def migrate_identity(self):
        """Zmiana tytułu/slug OLX nie tworzy nowego produktu; zachowaj wszystkie migawki."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._migration_version(db) == 2:
                return
            if db.execute('SELECT COUNT(*) FROM app_listings').fetchone()[0]:
                self._backup('przed-migracja-2')
            db.execute('CREATE TABLE IF NOT EXISTS app_settings(key TEXT PRIMARY KEY,value TEXT)')
            groups = {}
            rows = db.execute('SELECT * FROM app_listings ORDER BY last_seen DESC,id DESC').fetchall()
            for row in rows:
                identity = stable_id(row['source'], row['url'], row['external_id'])
                key = row['source'], identity
                if key not in groups:
                    groups[key] = row['id']
                    continue
                keep, old = groups[key], row['id']
                for m in db.execute('SELECT * FROM app_matches WHERE listing_id=?', (old,)).fetchall():
                    existing = db.execute('SELECT * FROM app_matches WHERE search_id=? AND listing_id=?', (m['search_id'], keep)).fetchone()
                    if existing:
                        newest = m if m['last_run_id'] > existing['last_run_id'] else existing
                        db.execute('UPDATE app_matches SET favorite=?,hidden=?,last_run_id=?,evaluation=?,eligible=? WHERE search_id=? AND listing_id=?',
                            (max(m['favorite'], existing['favorite']), max(m['hidden'], existing['hidden']), newest['last_run_id'], newest['evaluation'], newest['eligible'], m['search_id'], keep))
                    else:
                        db.execute('INSERT INTO app_matches VALUES(?,?,?,?,?,?,?)', (m['search_id'],keep,m['last_run_id'],m['evaluation'],m['eligible'],m['favorite'],m['hidden']))
                db.execute('DELETE FROM app_matches WHERE listing_id=?', (old,))
                db.execute('INSERT OR IGNORE INTO app_run_results SELECT run_id,?,payload,evaluation FROM app_run_results WHERE listing_id=?', (keep, old))
                db.execute('DELETE FROM app_run_results WHERE listing_id=?', (old,))
                db.execute('UPDATE app_price_history SET listing_id=? WHERE listing_id=?', (keep, old))
                db.execute('UPDATE app_listings SET first_seen=MIN(first_seen,?) WHERE id=?', (row['first_seen'], keep))
                db.execute('DELETE FROM app_listings WHERE id=?', (old,))
            for (source, identity), lid in groups.items():
                db.execute('UPDATE app_listings SET external_id=? WHERE id=?', (identity,lid))
            db.execute('INSERT INTO app_migrations VALUES(2,?)', (now(),))

    def setting(self, key, value=None):
        with self.connect() as db:
            if value is not None:
                db.execute('INSERT INTO app_settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key,encode(value)))
            row = db.execute('SELECT value FROM app_settings WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else None

    @staticmethod
    def _bump_revision(db, key):
        db.execute('''INSERT INTO app_settings VALUES(?, '1')
            ON CONFLICT(key) DO UPDATE SET value=CAST(app_settings.value AS INTEGER)+1''', (key,))

    @staticmethod
    def _revision(db, key):
        row = db.execute('SELECT value FROM app_settings WHERE key=?', (key,)).fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def _search(db, sid):
        row = db.execute('SELECT * FROM app_searches WHERE id=?', (sid,)).fetchone()
        if row is None:
            raise KeyError('Nie znaleziono wyszukiwania.')
        value = dict(row)
        value['settings'] = json.loads(value['settings'])
        return value

    def search(self, sid):
        with self.connect() as db:
            return self._search(db, sid)

    @staticmethod
    def _searches(db):
        rows = db.execute('''SELECT s.*, (SELECT COUNT(*) FROM app_matches m WHERE m.search_id=s.id AND m.eligible=1 AND m.hidden=0) AS count,
          (SELECT MAX(finished_at) FROM app_runs r WHERE r.search_id=s.id) AS last_run
          FROM app_searches s ORDER BY saved DESC, id DESC''').fetchall()
        return [{**dict(r), 'settings': json.loads(r['settings'])} for r in rows]

    def searches(self):
        with self.connect() as db:
            return self._searches(db)

    def sidebar(self):
        with self.connect() as db:
            db.execute('BEGIN')
            return self._searches(db), self._revision(db, 'panel:sidebar')

    def create_search(self, settings, name, saved=True, enabled=False, interval=30):
        stamp = now()
        with self.connect() as db:
            sid = db.execute('''INSERT INTO app_searches(name,settings,saved,enabled,interval_minutes,next_run,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?)''', (name, encode(settings), int(saved), int(enabled), interval, stamp if enabled else None, stamp, stamp)).lastrowid
            self._bump_revision(db, 'panel:sidebar')
        return self.search(sid)

    def update_search(self, sid, data):
        value = self.search(sid)
        for key in ('name', 'settings', 'saved', 'enabled', 'interval_minutes'):
            if key in data:
                value[key] = data[key]
        with self.connect() as db:
            db.execute('''UPDATE app_searches SET name=?,settings=?,saved=?,enabled=?,interval_minutes=?,
                next_run=?,updated_at=? WHERE id=?''', (value['name'], encode(value['settings']), int(value['saved']), int(value['enabled']),
                value['interval_minutes'], now() if value['enabled'] and not self.search(sid)['enabled'] else value['next_run'], now(), sid))
            self._bump_revision(db, 'panel:sidebar')
        return self.search(sid)

    def create_run(self, sid, settings):
        with self.connect() as db:
            rid = db.execute('INSERT INTO app_runs(search_id,status,settings,started_at) VALUES(?,?,?,?)', (sid, 'queued', encode(settings), now())).lastrowid
            for source in settings['sources']:
                db.execute('INSERT INTO app_source_runs(run_id,source,status) VALUES(?,?,?)', (rid, source, 'queued'))
            self._bump_revision(db, f'panel:history:{sid}')
            return rid

    def update_run(self, rid, **fields):
        allowed = {'status', 'finished_at', 'total', 'accepted', 'new_count', 'changed_count', 'summary_path', 'error'}
        if not fields or not set(fields) <= allowed:
            raise ValueError('Nieprawidłowe pola cyklu.')
        with self.connect() as db:
            db.execute('UPDATE app_runs SET ' + ','.join(k + '=?' for k in fields) + ' WHERE id=?', (*fields.values(), rid))
            self._run_changed(db, rid)
            if 'finished_at' in fields:
                self._bump_revision(db, 'panel:sidebar')

    def _run_changed(self, db, rid):
        row = db.execute('SELECT search_id FROM app_runs WHERE id=?', (rid,)).fetchone()
        if row:
            self._bump_revision(db, f'panel:history:{row[0]}')

    def mark_run_not_started(self, rid, error):
        stamp = now()
        with self.connect() as db:
            db.execute("UPDATE app_runs SET status='not_started', finished_at=?, error=? WHERE id=?",
                       (stamp, error, rid))
            db.execute("UPDATE app_source_runs SET status='not_started', checked_at=?, message=? WHERE run_id=?",
                       (stamp, 'Sprawdzanie źródła nie zostało rozpoczęte.', rid))
            self._run_changed(db, rid)
            self._bump_revision(db, 'panel:sidebar')

    def source_update(self, rid, source, status, message='', fetched=0, accepted=0):
        with self.connect() as db:
            db.execute('UPDATE app_source_runs SET status=?,message=?,fetched=?,accepted=?,checked_at=? WHERE run_id=? AND source=?',
                (status, message, fetched, accepted, now(), rid, source))

    @staticmethod
    def _run_details(db, row):
        result = dict(row)
        result['settings'] = json.loads(result['settings'])
        result['sources'] = [dict(r) for r in db.execute(
            'SELECT * FROM app_source_runs WHERE run_id=? ORDER BY source', (result['id'],))]
        return result

    @staticmethod
    def _run_row(db, rid, sid=None):
        row = db.execute('SELECT * FROM app_runs WHERE id=?', (rid,)).fetchone()
        if not row or (sid is not None and row['search_id'] != sid):
            raise KeyError('Nie znaleziono cyklu.')
        return row

    @staticmethod
    def _latest_result(db, sid):
        return db.execute(f'SELECT * FROM app_runs WHERE search_id=? AND {RESULT_RUN} ORDER BY id DESC LIMIT 1',
                          (sid,)).fetchone()

    def run(self, rid):
        with self.connect() as db:
            return self._run_details(db, self._run_row(db, rid))

    def latest_result_id(self, sid):
        with self.connect() as db:
            row = self._latest_result(db, sid)
            return row['id'] if row else None

    def runs(self, sid):
        with self.connect() as db:
            rows = db.execute('SELECT * FROM app_runs WHERE search_id=? ORDER BY id DESC LIMIT 100', (sid,)).fetchall()
            return [self._run_details(db, row) for row in rows]

    def history_page(self, sid, before, limit):
        with self.connect() as db:
            self._search(db, sid)
            clause, params = (' AND id<?', (before,)) if before is not None else ('', ())
            rows = db.execute('''SELECT id,started_at,status,accepted,total,new_count,changed_count,summary_path
                FROM app_runs WHERE search_id=?''' + clause + ' ORDER BY id DESC LIMIT ?',
                (sid, *params, limit + 1)).fetchall()
            return {'runs': [dict(row) for row in rows[:limit]],
                    'next_before': rows[limit - 1]['id'] if len(rows) > limit else None}

    def _offer_view(self, db, sid, search, latest, run_id):
        viewed = self._run_row(db, run_id, sid) if run_id is not None else latest
        settings_changed = bool(run_id is None and latest and json.loads(latest['settings']) != search['settings'])
        version = [self._revision(db, f'panel:flags:{sid}'), viewed['id'] if viewed else None,
                   viewed['status'] if viewed else None, settings_changed]
        return viewed, settings_changed, version

    def panel_status(self, sid, run_id, active_id):
        with self.connect() as db:
            db.execute('BEGIN')
            status = {'sidebar_revision': self._revision(db, 'panel:sidebar')}
            if sid is None:
                return status
            search = self._search(db, sid)
            latest = self._latest_result(db, sid)
            viewed, settings_changed, version = self._offer_view(db, sid, search, latest, run_id)
            active = self._run_row(db, active_id, sid) if active_id is not None else None
            return {**status, 'search': search, 'settings_changed': settings_changed,
                    'latest': self._run_details(db, latest) if latest else None,
                    'viewed': self._run_details(db, viewed) if run_id is not None else None,
                    'active': self._run_details(db, active) if active else None,
                    'offers_version': version, 'matches_revision': self._revision(db, f'panel:matches:{sid}'),
                    'history_revision': self._revision(db, f'panel:history:{sid}')}

    def recent_price_observations(self, category, sources, since, as_of):
        placeholders = ','.join('?' for _ in sources)
        with self.connect() as db:
            rows = db.execute(f'''WITH observations AS (
                SELECT o.payload,o.evaluation,
                    ROW_NUMBER() OVER (PARTITION BY o.listing_id ORDER BY
                        json_extract(o.payload,'$.checked_at') DESC,o.rowid DESC) AS recency
                FROM app_runs r JOIN app_run_results o ON o.run_id=r.id
                JOIN app_listings l ON l.id=o.listing_id
                WHERE r.status IN ('completed','partial')
                    AND r.finished_at BETWEEN ? AND ?
                    AND json_extract(r.settings,'$.category')=?
                    AND l.source IN ({placeholders})
                    AND json_extract(o.payload,'$.checked_at') BETWEEN ? AND ?
            )
            SELECT payload,evaluation FROM observations WHERE recency=1''',
                (since, as_of, category, *sources, since, as_of)).fetchall()
        result = []
        for row in rows:
            evaluation = json.loads(row['evaluation'])
            listing = Listing.from_dict(json.loads(row['payload']))
            listing.external_id = stable_id(listing.source, listing.url, listing.external_id)
            result.append((listing, evaluation.get('comparable', evaluation['accepted'])))
        return result

    def save_results(self, sid, rid, items):
        new_count, changed_count = 0, 0
        with self.connect() as db:
            for listing, evaluation in items:
                listing.external_id = stable_id(listing.source, listing.url, listing.external_id)
                old = db.execute('SELECT * FROM app_listings WHERE (source=? AND external_id=?) OR url=?', (listing.source, listing.external_id, listing.url)).fetchone()
                payload = encode(listing.to_dict())
                if old:
                    lid = old['id']
                    old_data = json.loads(old['payload'])
                    changed = any(old_data.get(k) != getattr(listing, k) for k in ('price', 'shipping_cost', 'fees'))
                    changed_count += bool(changed)
                    db.execute('UPDATE app_listings SET external_id=?,url=?,payload=?,last_seen=? WHERE id=?', (listing.external_id,listing.url,payload,listing.checked_at,lid))
                else:
                    lid = db.execute('INSERT INTO app_listings(source,external_id,url,payload,first_seen,last_seen) VALUES(?,?,?,?,?,?)',
                        (listing.source, listing.external_id, listing.url, payload, listing.checked_at, listing.checked_at)).lastrowid
                    new_count += 1
                    changed = True
                if changed:
                    db.execute('INSERT INTO app_price_history(listing_id,checked_at,price,shipping_cost,fees,run_id) VALUES(?,?,?,?,?,?)',
                        (lid, listing.checked_at, listing.price, listing.shipping_cost, listing.fees, rid))
                db.execute('''INSERT INTO app_matches(search_id,listing_id,last_run_id,evaluation,eligible) VALUES(?,?,?,?,?)
                    ON CONFLICT(search_id,listing_id) DO UPDATE SET last_run_id=excluded.last_run_id,evaluation=excluded.evaluation,eligible=excluded.eligible''',
                    (sid, lid, rid, encode(evaluation), int(evaluation['accepted'])))
                db.execute('INSERT INTO app_run_results VALUES(?,?,?,?)', (rid, lid, payload, encode(evaluation)))
            if items:
                self._bump_revision(db, f'panel:matches:{sid}')
        return new_count, changed_count

    @staticmethod
    def _listing_query(sid, run_id):
        columns = '''SELECT l.id,l.first_seen,r.payload,r.evaluation,
            COALESCE(m.favorite,0) AS favorite,COALESCE(m.hidden,0) AS hidden,
            r.run_id AS last_run_id,r.rowid AS observation_id'''
        if run_id is not None:
            return columns + '''
                    FROM app_run_results r JOIN app_listings l ON l.id=r.listing_id
                    LEFT JOIN app_matches m ON m.search_id=? AND m.listing_id=l.id WHERE r.run_id=?''', (sid, run_id)
        return columns + '''
                    FROM app_matches m JOIN app_listings l ON l.id=m.listing_id
                    JOIN app_run_results r ON r.run_id=m.last_run_id AND r.listing_id=m.listing_id
                    WHERE m.search_id=?''', (sid,)

    def _listing_values(self, db, query, params, order='id'):
        rows = db.execute(f'''SELECT page.*, (SELECT json_group_array(price) FROM (
            {self._observation_prices_sql('page.id', "json_extract(page.payload,'$.checked_at')", 'page.observation_id')}
            LIMIT 2)) AS prices
            FROM ({query}) AS page ORDER BY {order}''', params)
        result = []
        for row in rows:
            value = {**json.loads(row['payload']), 'id': row['id'], 'first_seen': row['first_seen'],
                     'evaluation': json.loads(row['evaluation']), 'favorite': bool(row['favorite']),
                     'hidden': bool(row['hidden']), 'last_run_id': row['last_run_id']}
            prices = json.loads(row['prices'])
            # Historia zapisuje też zmiany samych kosztów.
            if prices and prices[0] == value['price']:
                prices = prices[1:]
            value['price_change'] = round(value['price'] - prices[0], 2) if prices else None
            result.append(value)
        return result

    def listings(self, sid, run_id=None):
        with self.connect() as db:
            if run_id is not None:
                self._run_row(db, run_id, sid)
            return self._listing_values(db, *self._listing_query(sid, run_id))

    def offer_page(self, sid, run_id, filters, offset, limit):
        with self.connect() as db:
            db.execute('BEGIN')
            search = self._search(db, sid)
            latest = self._latest_result(db, sid)
            viewed, changed, version = self._offer_view(db, sid, search, latest, run_id)
            older = run_id is None and (filters['older'] or filters['favorite'])
            if older:
                version.append(self._revision(db, f'panel:matches:{sid}'))
            empty = {'offers': [], 'models': [], 'total': 0, 'next_offset': None, 'version': version}
            if not older and (viewed is None or changed):
                return empty

            query, params = self._listing_query(sid, None if older else viewed['id'])
            models = [row[0] for row in db.execute(f'''SELECT DISTINCT json_extract(payload,'$.specs.model') AS model
                FROM ({query}) WHERE model IS NOT NULL AND model!='' ORDER BY model''', params)]
            clauses, values = [], list(params)
            for key in ('source', 'condition', 'model'):
                if filters.get(key):
                    path = '$.specs.model' if key == 'model' else '$.' + key
                    clauses.append('json_extract(payload,?)=?')
                    values.extend((path, filters[key]))
            if not filters['rejected']:
                clauses.append("json_extract(evaluation,'$.accepted')=1")
            if not filters['hidden']:
                clauses.append('hidden=0')
            if filters['favorite']:
                clauses.append('favorite=1')
            if filters.get('q'):
                db.create_function('panel_lower', 1, str.lower, deterministic=True)
                clauses.append("""instr(panel_lower(COALESCE(json_extract(payload,'$.title'),'') || ' ' ||
                    COALESCE(json_extract(payload,'$.location'),'') || ' ' ||
                    COALESCE((SELECT group_concat(value,' ') FROM json_each(json_extract(payload,'$.specs'))),'')),?)>0""")
                values.append(filters['q'].lower())
            where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
            filtered = f'SELECT * FROM ({query}){where}'
            total = db.execute(f'SELECT COUNT(*) FROM ({filtered})', values).fetchone()[0]
            order = OFFER_ORDERS.get(filters.get('sort'), OFFER_ORDERS['priority']) + ', id ASC'
            page = f'{filtered} ORDER BY {order} LIMIT ? OFFSET ?'
            offers = self._listing_values(db, page, (*values, limit, offset), order)
            return {'offers': offers, 'models': models, 'total': total,
                    'next_offset': offset + limit if offset + limit < total else None, 'version': version}

    def flags(self, sid, lid, data):
        with self.connect() as db:
            if not db.execute('SELECT 1 FROM app_matches WHERE search_id=? AND listing_id=?', (sid, lid)).fetchone():
                raise KeyError('Nie znaleziono oferty w wyszukiwaniu.')
            for key in ('favorite', 'hidden'):
                if key in data:
                    db.execute(f'UPDATE app_matches SET {key}=? WHERE search_id=? AND listing_id=?', (int(bool(data[key])), sid, lid))
            self._bump_revision(db, f'panel:flags:{sid}')
            if 'hidden' in data:
                self._bump_revision(db, 'panel:sidebar')

    @staticmethod
    def _observation_prices_sql(lid, checked_at, observation_id):
        # Cykle mogą zapisywać wyniki w innej kolejności niż zostały uruchomione.
        # Rowid migawki wyklucza późniejsze zapisy, także z tej samej sekundy.
        return f'''SELECT p.checked_at,p.price,p.shipping_cost,p.fees
            FROM app_price_history p
            JOIN app_run_results r ON r.run_id=p.run_id AND r.listing_id=p.listing_id
            WHERE p.listing_id={lid} AND p.checked_at<={checked_at} AND r.rowid<={observation_id}
            ORDER BY p.checked_at DESC,p.id DESC'''

    def price_history(self, lid, run_id=None):
        with self.connect() as db:
            if run_id is None:
                return [dict(r) for r in db.execute('SELECT checked_at,price,shipping_cost,fees FROM app_price_history WHERE listing_id=? ORDER BY id', (lid,))]
            observation = db.execute('''SELECT rowid,payload FROM app_run_results
                WHERE run_id=? AND listing_id=?''', (run_id, lid)).fetchone()
            if observation is None:
                raise KeyError('Nie znaleziono oferty w tym cyklu.')
            checked_at = json.loads(observation['payload'])['checked_at']
            prices = db.execute(self._observation_prices_sql('?', '?', '?'),
                                (lid, checked_at, observation['rowid'])).fetchall()
            return [dict(price) for price in reversed(prices)]

    def recover(self):
        with self.connect() as db:
            affected = db.execute("SELECT DISTINCT search_id FROM app_runs WHERE status IN ('queued','running')").fetchall()
            db.execute("UPDATE app_runs SET status='interrupted',finished_at=?,error='Proces został przerwany przed ukończeniem cyklu.' WHERE status IN ('queued','running')", (now(),))
            db.execute("UPDATE app_source_runs SET status='interrupted',message='Poprzedni proces został przerwany.' WHERE status IN ('queued','running')")
            for row in affected:
                self._bump_revision(db, f'panel:history:{row[0]}')
            if affected:
                self._bump_revision(db, 'panel:sidebar')
