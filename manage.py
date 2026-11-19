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
from urllib.request import urlopen

BASE = Path(__file__).resolve().parent
DATA = BASE / 'storage'


def health(port):
    try:
        with urlopen(f'http://127.0.0.1:{port}/api/health', timeout=2) as response:
            data = json.load(response)
            return data if data.get('root') == str(BASE) else None
    except Exception:
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['start','stop','status'])
    parser.add_argument('--port', type=int, default=None)
    args = parser.parse_args()
    DATA.mkdir(exist_ok=True)
    port = args.port or (int((DATA/'app.port').read_text()) if (DATA/'app.port').exists() else 8765)
    status = health(port)
    if args.action == 'status':
        print(f'Działa: http://127.0.0.1:{port} (PID {status["pid"]})' if status else 'Aplikacja nie działa.')
        return
    if args.action == 'stop':
        if not status:
            print('Brak działającej aplikacji pod tym adresem. Nie zatrzymano innych procesów.')
            return
        pid_path = DATA/'app.pid'
        if not pid_path.exists() or int(pid_path.read_text()) != status['pid']:
            raise SystemExit('PID nie odpowiada uruchomionej aplikacji; nic nie zatrzymano.')
        os.kill(status['pid'], signal.SIGTERM)
        for _ in range(100):
            try:
                os.kill(status['pid'], 0)
            except ProcessLookupError:
                break
            if os.name != 'nt':
                state = subprocess.run(['ps','-p',str(status['pid']),'-o','stat='],capture_output=True,text=True).stdout.strip()
                if not state or state.startswith('Z'):
                    break
            time.sleep(.25)
        else:
            raise SystemExit('Panel został zamknięty; proces kończy rozpoczęte zapytanie. Poczekaj przed ponownym uruchomieniem.')
        print('Zatrzymano aplikację i harmonogram.')
        return
    if status:
        print(f'Aplikacja już działa: http://127.0.0.1:{port}')
        return
    # Poprzedni bot: sprawdzenie pełnej komendy przed jakąkolwiek zmianą.
    old_pid_path = DATA/'monitor.pid'
    if old_pid_path.exists() and os.name != 'nt':
        old = subprocess.run(['ps','-p',old_pid_path.read_text().strip(),'-o','command='], capture_output=True, text=True)
        if str(BASE/'bot.py') in old.stdout and '--loop' in old.stdout:
            raise SystemExit('Poprzedni bot nadal działa. Zatrzymaj go przed uruchomieniem panelu: kill '+old_pid_path.read_text().strip())
    with (DATA/'app.log').open('a', encoding='utf-8') as log:
        proc = subprocess.Popen([sys.executable,'-u',str(BASE/'app.py'),'--port',str(port)], cwd=BASE,
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(40):
        status = health(port)
        if status:
            print(f'Uruchomiono: http://127.0.0.1:{port} (PID {status["pid"]})')
            return
        if proc.poll() is not None:
            raise SystemExit('Aplikacja zakończyła pracę. Zobacz storage/app.log.')
        time.sleep(.25)
    raise SystemExit('Uruchomienie trwa dłużej. Sprawdź storage/app.log.')


if __name__ == '__main__':
    main()
