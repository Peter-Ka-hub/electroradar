#!/usr/bin/env python3
"""Start/stop/status lokalnej aplikacji bez dodatkowego menedżera usług."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from urllib.request import Request, urlopen

BASE = Path(__file__).resolve().parent
DATA = BASE / 'storage'


def health(port, data_dir=DATA):
    try:
        with urlopen(f'http://127.0.0.1:{port}/api/health', timeout=2) as response:
            data = json.load(response)
            if data.get('root') == str(BASE) and data.get('data_dir', str(DATA)) == str(data_dir):
                return data
    except Exception:
        return None


def read_int(path):
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def stop(port, data_dir, status):
    pid = status['pid']
    pid_path = data_dir / 'app.pid'
    if read_int(pid_path) != pid:
        raise SystemExit('PID nie odpowiada uruchomionej aplikacji; nic nie zatrzymano.')

    graceful = status.get('shutdown_supported', False)
    if graceful:
        request = Request(f'http://127.0.0.1:{port}/api/shutdown',
                          data=json.dumps({'pid': pid}).encode(),
                          headers={'X-Local-App': '1', 'Content-Type': 'application/json'})
        try:
            with urlopen(request, timeout=2):
                pass
        except OSError as exc:
            raise SystemExit(f'Nie udało się zlecić zamknięcia aplikacji: {exc}') from None
    else:
        # Zgodność z panelem uruchomionym jeszcze przed aktualizacją.
        os.kill(pid, signal.SIGTERM)
        if os.name == 'nt':
            print('Wysłano sygnał zatrzymania poprzedniej wersji aplikacji.')
            return

    for _ in range(100):
        if graceful:
            # Właściciel usuwa PID dopiero po zakończeniu wszystkich zapisów.
            if read_int(pid_path) != pid:
                break
        else:
            state = subprocess.run(['ps', '-p', str(pid), '-o', 'stat='],
                                   capture_output=True, text=True).stdout.strip()
            if not state or state.startswith('Z'):
                break
        time.sleep(.25)
    else:
        raise SystemExit('Panel został zamknięty; proces kończy rozpoczęte zapytanie. Poczekaj przed ponownym uruchomieniem.')
    print('Zatrzymano aplikację i harmonogram.')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['start','stop','status'])
    parser.add_argument('--port', type=int, default=None)
    parser.add_argument('--data-dir', type=Path, default=DATA)
    args = parser.parse_args()
    data_dir = args.data_dir.resolve()
    port_path = data_dir / 'app.port'
    port = args.port if args.port is not None else (read_int(port_path) or 8765)
    status = health(port, data_dir) if port else None
    if args.action == 'status':
        print(f'Działa: http://127.0.0.1:{port} (PID {status["pid"]})' if status else 'Aplikacja nie działa.')
        return
    if args.action == 'stop':
        if not status:
            print('Brak działającej aplikacji pod tym adresem. Nie zatrzymano innych procesów.')
            return
        stop(port, data_dir, status)
        return
    if status:
        print(f'Aplikacja już działa: http://127.0.0.1:{port}')
        return
    # Poprzedni bot: sprawdzenie pełnej komendy przed jakąkolwiek zmianą.
    old_pid_path = data_dir / 'monitor.pid'
    if old_pid_path.exists() and os.name != 'nt':
        old = subprocess.run(['ps','-p',old_pid_path.read_text().strip(),'-o','command='], capture_output=True, text=True)
        if str(BASE/'bot.py') in old.stdout and '--loop' in old.stdout:
            raise SystemExit('Poprzedni bot nadal działa. Zatrzymaj go przed uruchomieniem panelu: kill '+old_pid_path.read_text().strip())
    background = ({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt'
                  else {'start_new_session': True})
    proc = subprocess.Popen(
        [sys.executable, '-u', str(BASE / 'app.py'), '--port', str(port),
         '--data-dir', str(data_dir), '--log-to-file'],
        cwd=BASE, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding='utf-8', errors='replace',
        env={**os.environ, 'PYTHONIOENCODING': 'utf-8'}, **background,
    )
    with proc.stdout as startup_output:
        for _ in range(40):
            if proc.poll() is not None:
                detail = startup_output.read().strip()
                raise SystemExit(detail or f'Aplikacja zakończyła pracę. Zobacz {data_dir / "app.log"}.')
            actual_port = port or read_int(port_path)
            status = health(actual_port, data_dir) if actual_port else None
            if status and status['pid'] == proc.pid:
                print(f'Uruchomiono: http://127.0.0.1:{actual_port} (PID {status["pid"]})')
                return
            time.sleep(.25)
    raise SystemExit(f'Uruchomienie trwa dłużej. Sprawdź {data_dir / "app.log"}.')


if __name__ == '__main__':
    main()
