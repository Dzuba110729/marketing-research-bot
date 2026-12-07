"""Idempotent offline setup. Does not install packages, authorize or start services."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

from configuration import ROOT, private_file, require_runtime


def setup(root=ROOT, create_venv=True):
    require_runtime()
    root = Path(root)
    os.umask(0o077)
    env = root / '.env'
    if env.exists() or env.is_symlink():
        private_file(env)
    else:
        fd = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write((root / '.env.example').read_text(encoding='utf-8'))
    data = root / 'data'
    if data.is_symlink():
        raise ValueError('data не должен быть symlink.')
    data.mkdir(mode=0o700, exist_ok=True)
    if data.stat().st_mode & 0o077:
        raise ValueError('Установите для data права 700.')
    venv = root / '.venv'
    if venv.is_symlink():
        raise ValueError('.venv не должен быть symlink.')
    if create_venv and not venv.exists():
        subprocess.run([sys.executable, '-m', 'venv', str(venv)], check=True)
    return {'env': 'preserved_or_created_private', 'data': 'private', 'venv': 'available' if venv.exists() else 'not_requested'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--no-venv', action='store_true')
    args = parser.parse_args()
    try:
        print(setup(create_venv=not args.no_venv))
    except (OSError, ValueError, subprocess.CalledProcessError):
        raise SystemExit('Setup не завершён: проверьте Python 3.11–3.14 и права .env/data/.venv.') from None
