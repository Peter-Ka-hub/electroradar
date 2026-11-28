from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.request import ProxyHandler, Request, build_opener

from market.database import Store
from market.instance import lock_data_directory


ROOT = Path(__file__).resolve().parents[1]
ENV = {**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONDONTWRITEBYTECODE': '1'}

BLOCKING_PANEL = """
from pathlib import Path
import sys
import time
import app
from market.providers.base import SourceResult

directory = Path(sys.argv[sys.argv.index('--data-dir') + 1])
create_app = app.create_app

class Provider:
    def search(self, settings, progress, options):
        (directory / 'worker.started').touch()
        if not options['cancel_event'].wait(15):
            raise TimeoutError('Test nie zlecił zatrzymania.')
        (directory / 'worker.draining').touch()
        deadline = time.monotonic() + 15
        while not (directory / 'worker.release').exists() and time.monotonic() < deadline:
            time.sleep(.02)
        return SourceResult()

app.create_app = lambda path: create_app(path, providers={'olx': Provider()})
app.main()
"""

PANEL_WITHOUT_SQLITE = """
import app
import sqlite3

def unexpected_open(*args, **kwargs):
    raise AssertionError('Druga instancja próbowała otworzyć SQLite')

sqlite3.connect = unexpected_open
app.main()
"""


def command(*args):
    return [sys.executable, '-B', *args]


def invoke(*args):
    return subprocess.run(command(*args), cwd=ROOT, env=ENV, capture_output=True,
                          text=True, encoding='utf-8', timeout=10)


class DirectoryLockTests(unittest.TestCase):
    def test_legacy_writing_modes_respect_same_directory_lock(self):
        with tempfile.TemporaryDirectory() as folder, lock_data_directory(folder):
            for mode in ('--once', '--loop'):
                with self.subTest(mode=mode):
                    result = invoke('bot.py', mode, '--data-dir', folder)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn('Katalog danych jest zajęty', result.stderr)
                    self.assertEqual({p.name for p in Path(folder).iterdir()}, {'instance.lock'})

    def test_migration_checks_versions_under_write_reservation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'migration.sqlite'
            connect = sqlite3.connect
            statements = []

            def trace(*args, **kwargs):
                db = connect(*args, **kwargs)
                db.set_trace_callback(statements.append)
                return db

            with patch('market.database.sqlite3.connect', side_effect=trace):
                Store(path)
                Store(path)
            in_write_transaction = False
            version_checks = 0
            for sql in statements:
                if sql == 'BEGIN IMMEDIATE':
                    in_write_transaction = True
                elif sql in ('COMMIT', 'ROLLBACK'):
                    in_write_transaction = False
                elif sql.startswith('SELECT') and 'app_migrations' in sql:
                    self.assertTrue(in_write_transaction, sql)
                    version_checks += 1
            self.assertGreaterEqual(version_checks, 4)

            with closing(connect(path)) as db, db:
                db.execute("INSERT INTO app_migrations VALUES (3, 'future')")
            with self.assertRaisesRegex(RuntimeError, 'nowszej wersji'):
                Store(path)
            with closing(connect(path)) as db:
                self.assertEqual(db.execute('SELECT version FROM app_migrations').fetchall(),
                                 [(1,), (2,), (3,)])


class PanelProcessTests(unittest.TestCase):
    def setUp(self):
        try:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
        except PermissionError as exc:
            self.skipTest(f'Środowisko blokuje lokalny port testowy: {exc}')
        self.directory = Path(self.enter_directory())
        self.opener = build_opener(ProxyHandler({}))

    def enter_directory(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return temp.name

    def wait_for(self, check):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                value = check()
                if value:
                    return value
            except (OSError, ValueError):
                pass
            time.sleep(.03)
        self.fail('Nie osiągnięto oczekiwanego stanu procesu testowego')

    def start(self, *args):
        process = subprocess.Popen(command(*args), cwd=ROOT, env=ENV,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        self.addCleanup(self.reap, process)
        return process

    @staticmethod
    def reap(process):
        if process.poll() is None:
            process.kill()
        process.wait(5)

    def api(self, port, path, data=None):
        headers = {'X-Local-App': '1', 'Content-Type': 'application/json'}
        body = None if data is None else json.dumps(data).encode()
        request = Request(f'http://127.0.0.1:{port}{path}', data=body, headers=headers)
        with self.opener.open(request, timeout=1) as response:
            return json.load(response)

    def ready(self, directory, pid):
        def port_if_ready():
            port = int((directory / 'app.port').read_text())
            if self.api(port, '/api/health')['pid'] == pid:
                return port
        return self.wait_for(port_if_ready)

    def launch_panel(self, directory, stub=False):
        entry = ('-c', BLOCKING_PANEL) if stub else ('app.py',)
        process = self.start(*entry, '--data-dir', str(directory), '--port', '0')
        return process, self.ready(directory, process.pid)

    def active_run(self, directory, port):
        saved = self.api(port, '/api/searches', {'settings': {'query': 'iPhone 15', 'sources': ['olx']}})
        run = self.api(port, f'/api/searches/{saved["id"]}/run', {})['run_id']
        self.wait_for((directory / 'worker.started').exists)
        self.assertEqual(self.api(port, f'/api/runs/{run}')['status'], 'running')
        return run

    def test_second_port_rejected_before_sqlite_and_during_draining(self):
        owner, port = self.launch_panel(self.directory, stub=True)
        rid = self.active_run(self.directory, port)
        pid_file = self.directory / 'app.pid'
        port_file = self.directory / 'app.port'
        state = [(p.read_bytes(), p.stat().st_mtime_ns) for p in (pid_file, port_file)]
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            other_port = sock.getsockname()[1]
        self.assertNotEqual(port, other_port)
        args = ('--data-dir', str(self.directory), '--port', str(other_port))

        def check_rejection():
            result = invoke('-c', PANEL_WITHOUT_SQLITE, *args)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('Katalog danych jest zajęty', result.stderr)
            self.assertNotIn('próbowała otworzyć SQLite', result.stderr)
            self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in (pid_file, port_file)], state)

        check_rejection()
        self.assertEqual(self.api(port, f'/api/runs/{rid}')['status'], 'running')
        manager = invoke('manage.py', 'start', *args)
        self.assertEqual(manager.returncode, 1, manager.stderr)
        self.assertIn('Katalog danych jest zajęty', manager.stderr)
        self.assertFalse((self.directory / 'app.log').exists())

        stop = self.start('manage.py', 'stop', '--data-dir', str(self.directory))
        self.wait_for((self.directory / 'worker.draining').exists)
        check_rejection()
        self.assertIsNone(stop.poll())
        self.assertIsNone(owner.poll())
        (self.directory / 'worker.release').touch()
        self.assertEqual(stop.wait(8), 0)
        self.assertEqual(owner.wait(8), 0)
        self.assertFalse(pid_file.exists())

        replacement, port = self.launch_panel(self.directory)
        self.assertEqual(self.api(port, f'/api/runs/{rid}')['status'], 'completed')
        self.api(port, '/api/shutdown', {'pid': replacement.pid})
        self.assertEqual(replacement.wait(8), 0)

    def test_independent_directories_and_takeover_after_forced_exit(self):
        owner, port = self.launch_panel(self.directory, stub=True)
        rid = self.active_run(self.directory, port)
        other_dir = Path(self.enter_directory())
        args = ('--data-dir', str(other_dir))
        start = invoke('manage.py', 'start', *args, '--port', '0')
        try:
            self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
            other_port = int((other_dir / 'app.port').read_text())
            self.assertNotEqual(port, other_port)
            status = invoke('manage.py', 'status', *args)
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertIn(f'127.0.0.1:{other_port}', status.stdout)
            self.assertEqual(self.api(other_port, '/api/health')['data_dir'], str(other_dir.resolve()))
            self.assertEqual(self.api(port, f'/api/runs/{rid}')['status'], 'running')

            owner.kill()
            owner.wait(8)
            self.assertEqual(int((self.directory / 'app.pid').read_text()), owner.pid)
            replacement, port = self.launch_panel(self.directory)
            self.assertEqual(self.api(port, f'/api/runs/{rid}')['status'], 'interrupted')
            self.api(port, '/api/shutdown', {'pid': replacement.pid})
            self.assertEqual(replacement.wait(8), 0)
        finally:
            stop = invoke('manage.py', 'stop', *args)
            if start.returncode == 0:
                self.assertEqual(stop.returncode, 0, stop.stderr)
                self.assertFalse((other_dir / 'app.pid').exists())


if __name__ == '__main__':
    unittest.main()
