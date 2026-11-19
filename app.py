#!/usr/bin/env python3
"""ElectroRadar: lokalny panel i monitoring niezależny od otwartej przeglądarki."""
import argparse
import csv
import io
import json
import logging
import os
from pathlib import Path
import signal
import threading

from flask import Flask, jsonify, request, render_template, send_file, Response
from werkzeug.serving import make_server

from market.database import Store
from market.models import CATEGORIES, validate_search
from market.providers import source_catalog
from market.service import SearchService

BASE = Path(__file__).resolve().parent
DATA = BASE / 'storage'


def create_app(db_path=None, start_scheduler=False, providers=None):
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    app.config['MAX_CONTENT_LENGTH'] = 128 * 1024
    legacy = json.loads((BASE / 'config.json').read_text(encoding='utf-8'))
    path = Path(db_path) if db_path else DATA / 'oferty.sqlite'
    store = Store(path, legacy)
    service = SearchService(store, path.parent, options=legacy, providers=providers)
    app.extensions.update(store=store, search_service=service)
    if start_scheduler:
        service.start()

    @app.before_request
    def local_only():
        if request.host.split(':')[0] not in ('127.0.0.1', 'localhost'):
            return jsonify(error='Panel jest dostępny wyłącznie lokalnie.'), 403
        if request.method in ('POST', 'PATCH', 'DELETE') and request.headers.get('X-Local-App') != '1':
            return jsonify(error='Brak nagłówka lokalnej aplikacji.'), 403

    @app.errorhandler(ValueError)
    def invalid(exc):
        return jsonify(error=str(exc)), 400

    @app.errorhandler(KeyError)
    def missing(exc):
        return jsonify(error=str(exc).strip("'")), 404

    @app.get('/')
    def index():
        return render_template('index.html')

    @app.get('/api/health')
    def health():
        return jsonify(status='ok', pid=os.getpid(), monitoring_paused=service.paused,
                       running=dict(service.running), root=str(BASE))

    @app.get('/api/bootstrap')
    def bootstrap():
        return jsonify(categories=CATEGORIES, sources=source_catalog(), searches=store.searches(),
                       running=dict(service.running), monitoring_paused=service.paused)

    def interval(value):
        try:
            val = int(value)
        except (ValueError, TypeError):
            raise ValueError('Odstęp musi być liczbą minut.')
        if not 5 <= val <= 1440:
            raise ValueError('Odstęp monitoringu: od 5 do 1440 minut.')
        return val

    @app.post('/api/searches')
    def add_search():
        body = request.get_json()
        settings = validate_search(body.get('settings', body))
        value = store.create_search(settings, str(body.get('name') or settings['query'])[:120],
            saved=bool(body.get('saved', True)), enabled=bool(body.get('enabled', False)),
            interval=interval(body.get('interval_minutes', 30)))
        return jsonify(value), 201

    @app.patch('/api/searches/<int:sid>')
    def edit_search(sid):
        body = request.get_json()
        data = {k: body[k] for k in ('name', 'saved', 'enabled') if k in body}
        if 'name' in data:
            data['name'] = str(data['name']).strip()[:120]
            if not data['name']:
                raise ValueError('Wpisz nazwę wyszukiwania.')
        if 'settings' in body:
            data['settings'] = validate_search(body['settings'])
        if 'interval_minutes' in body:
            data['interval_minutes'] = interval(body['interval_minutes'])
        value = store.update_search(sid, data)
        if body.get('enabled'):
            service.trigger(sid)
        return jsonify(value)

    @app.post('/api/searches/<int:sid>/run')
    def run_search(sid):
        return jsonify(run_id=service.trigger(sid)), 202

    @app.get('/api/searches/<int:sid>/results')
    def results(sid):
        search = store.search(sid)
        run_id = request.args.get('run', type=int)
        runs = store.runs(sid)
        latest = next((r for r in runs if r['status'] not in ('queued', 'running')), None)
        offers = store.listings(sid, run_id)
        settings_changed = bool(latest and latest['settings'] != search['settings'] and not run_id)
        return jsonify(search=search, offers=offers, runs=runs, latest=latest,
                       running=service.running.get(sid), settings_changed=settings_changed,
                       monitoring_paused=service.paused)

    @app.get('/api/runs/<int:rid>')
    def get_run(rid):
        return jsonify(store.run(rid))

    @app.patch('/api/searches/<int:sid>/offers/<int:lid>')
    def offer_flags(sid, lid):
        store.flags(sid, lid, request.get_json())
        return jsonify(ok=True)

    @app.get('/api/offers/<int:lid>/prices')
    def prices(lid):
        return jsonify(store.price_history(lid))

    @app.post('/api/monitoring')
    def monitoring():
        service.paused = bool(request.get_json().get('paused'))
        store.setting('monitoring_paused', service.paused)
        return jsonify(paused=service.paused)

    @app.get('/api/runs/<int:rid>/summary')
    def summary(rid):
        run = store.run(rid)
        if not run['summary_path']:
            raise KeyError('Ten cykl nie ma podsumowania (np. import starej historii).')
        path = (store.path.parent / run['summary_path']).resolve()
        if not path.is_relative_to(store.path.parent.resolve()) or not path.exists():
            raise KeyError('Podsumowanie niedostępne.')
        return send_file(path, mimetype='text/plain; charset=utf-8', as_attachment=True)

    @app.get('/api/searches/<int:sid>/export.csv')
    def export(sid):
        store.search(sid)
        run_id = request.args.get('run', type=int)
        if run_id is None:
            latest = next((r for r in store.runs(sid) if r['status'] not in ('queued', 'running')), None)
            run_id = latest['id'] if latest else None
        offers = store.listings(sid, run_id)
        stream = io.StringIO()
        writer = csv.writer(stream, delimiter=';')
        writer.writerow(['Tytuł', 'Model', 'Cena PLN', 'Koszt całkowity PLN', 'Źródło', 'Lokalizacja', 'Sprawdzono', 'Link'])
        def cell(value):
            text = str(value if value is not None else 'nieznany')
            return "'" + text if text.startswith(('=', '+', '-', '@')) else text
        for offer in offers:
            if offer['evaluation']['accepted']:
                writer.writerow([cell(v) for v in (offer['title'], offer['specs'].get('model'), offer['price'], offer['total_cost'], offer['source'], offer['location'], offer['checked_at'], offer['url'])])
        return Response('\ufeff' + stream.getvalue(), mimetype='text/csv; charset=utf-8', headers={'Content-Disposition': 'attachment; filename=oferty.csv'})

    return app


def main():
    parser = argparse.ArgumentParser(description='Lokalny panel ElectroRadar')
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    DATA.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    app = create_app()
    # Zajmij port przed uruchomieniem harmonogramu: druga instancja nie skanuje w tle.
    server = make_server('127.0.0.1', args.port, app, threaded=True)
    service = app.extensions['search_service']
    service.start()
    (DATA / 'app.pid').write_text(str(os.getpid()), encoding='utf-8')
    (DATA / 'app.port').write_text(str(args.port), encoding='utf-8')
    def shutdown(signum, frame):
        service.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    print(f'ElectroRadar działa: http://127.0.0.1:{args.port}', flush=True)
    try:
        server.serve_forever()
    finally:
        service.stop()
        server.server_close()
        pid = DATA / 'app.pid'
        if pid.exists() and pid.read_text().strip() == str(os.getpid()):
            pid.unlink()


if __name__ == '__main__':
    main()
