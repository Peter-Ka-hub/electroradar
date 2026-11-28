"""Blokada systemowa dla procesów zapisujących w katalogu danych."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path


class DataDirectoryBusy(RuntimeError):
    pass


@contextmanager
def lock_data_directory(directory):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    # Plik pozostaje po wyjściu, aby wszystkie procesy blokowały ten sam plik.
    with (directory / 'instance.lock').open('a+b') as handle:
        try:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise DataDirectoryBusy(
                    f'Katalog danych jest zajęty przez inną instancję ElectroRadar: {directory}'
                ) from exc
            raise
        yield
