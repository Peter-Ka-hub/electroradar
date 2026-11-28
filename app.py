#!/usr/bin/env python3
"""ElectroRadar: lokalny panel i monitoring niezależny od otwartej przeglądarki."""
import argparse
from contextlib import ExitStack, redirect_stderr, redirect_stdout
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
from market.instance import DataDirectoryBusy, lock_data_directory
from market.models import CATEGORIES, validate_search
from market.providers import source_catalog
from market.service import RunStartError, SearchService

BASE = Path(__file__).resolve().parent
DATA = BASE / 'storage'


def create_app(db_path, start_scheduler=False, providers=None):
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    app.config['MAX_CONTENT_LENGTH'] = 128 * 1024
    legacy = json.loads((BASE / 'config.json').read_text(encoding='utf-8'))
    path = Path(db_path).resolve()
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

    @app.errorhandler(RunStartError)
    def run_not_started(exc):
        return jsonify(error=str(exc)), 503

    @app.get('/')
    def index():
        return render_template('index.html')

    @app.get('/api/health')
    def health():
        return jsonify(status='ok', pid=os.getpid(), monitoring_paused=service.paused,
                       running=dict(service.running), root=str(BASE),
                       scheduler=service.scheduler_status(), data_dir=str(path.parent),
                       shutdown_supported='REQUEST_SHUTDOWN' in app.config)

    @app.post('/api/shutdown')
    def shutdown():
        stop = app.config.get('REQUEST_SHUTDOWN')
        if stop is None:
            return jsonify(error='Zatrzymywanie procesu przez API nie jest dostępne.'), 404
        body = request.get_json()
        if not isinstance(body, dict) or body.get('pid') != os.getpid():
            return jsonify(error='PID nie odpowiada uruchomionej aplikacji.'), 409
        stop()
        return jsonify(ok=True), 202

    @app.get('/api/bootstrap')
    def bootstrap():
        searches, sidebar_revision = store.sidebar()
        return jsonify(categories=CATEGORIES, sources=source_catalog(), searches=searches, sidebar_revision=sidebar_revision,
                       running=dict(service.running), monitoring_paused=service.paused)

    @app.get('/api/panel/status')
    def panel_status():
        sid = request.args.get('search', type=int)
        run_id = request.args.get('run', type=int)
        data = store.panel_status(sid, run_id, service.running.get(sid))
        response = jsonify(**data, monitoring_paused=service.paused, scheduler=service.scheduler_status())
        response.headers['Cache-Control'] = 'no-store'
        return response

    def page_param(name, default, minimum, maximum=2**63 - 1):
        value = request.args.get(name)
        if value is None:
            return default
        try:
            value = int(value)
        except ValueError:
            raise ValueError('Nieprawidłowy parametr strony.') from None
        if not minimum <= value <= maximum:
            raise ValueError('Nieprawidłowy parametr strony.')
        return value

    @app.get('/api/searches/<int:sid>/history')
    def history_page(sid):
        return jsonify(store.history_page(sid, page_param('before', None, 1), page_param('limit', 25, 1, 100)))

    @app.get('/api/searches/<int:sid>/offers')
    def offer_page(sid):
        filters = {key: request.args.get(key, '') for key in ('source', 'condition', 'model', 'sort', 'q')}
        filters.update({key: request.args.get(key) == '1' for key in ('older', 'favorite', 'hidden', 'rejected')})
        return jsonify(store.offer_page(sid, request.args.get('run', type=int), filters,
                                        page_param('offset', 0, 0), page_param('limit', 40, 1, 100)))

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
        latest = next((r for r in runs if r['status'] not in ('queued', 'running', 'not_started')), None)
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
        return jsonify(store.price_history(lid, request.args.get('run', type=int)))

    @app.post('/api/monitoring')
    def monitoring():
        service.set_paused(bool(request.get_json().get('paused')))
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
            run_id = store.latest_result_id(sid)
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


def serve(data_dir, port):
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    app = create_app(data_dir / 'oferty.sqlite')
    server = make_server('127.0.0.1', port, app, threaded=True)
    # Zamknięcie serwera czeka na rozpoczęte żądania, które mogą zapisywać do SQLite.
    server.daemon_threads = False
    service = app.extensions['search_service']
    pid = data_dir / 'app.pid'
    process_id = str(os.getpid())

    def request_shutdown(*_):
        if service.stop_event.is_set():
            return
        service.stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    app.config['REQUEST_SHUTDOWN'] = request_shutdown
    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)
    try:
        service.start()
        (data_dir / 'app.port').write_text(str(server.server_port), encoding='utf-8')
        pid.write_text(process_id, encoding='utf-8')
        print(f'ElectroRadar działa: http://127.0.0.1:{server.server_port}', flush=True)
        server.serve_forever()
    finally:
        service.stop_event.set()
        try:
            server.server_close()
        finally:
            service.stop()
        if pid.exists() and pid.read_text().strip() == process_id:
            pid.unlink()


def main():
    parser = argparse.ArgumentParser(description='Lokalny panel ElectroRadar')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--data-dir', type=Path, default=DATA)
    parser.add_argument('--log-to-file', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    data_dir = args.data_dir.resolve()
    try:
        with lock_data_directory(data_dir), ExitStack() as stack:
            if args.log_to_file:
                log = stack.enter_context((data_dir / 'app.log').open('a', encoding='utf-8', buffering=1))
                stack.enter_context(redirect_stdout(log))
                stack.enter_context(redirect_stderr(log))
            serve(data_dir, args.port)
    except DataDirectoryBusy as exc:
        raise SystemExit(str(exc)) from None


if __name__ == '__main__':
    main()
