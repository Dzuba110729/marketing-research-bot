"""Private local operations. No provider/model calls or queue consumption here."""
import fcntl
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time
from contextlib import contextmanager, closing

from configuration import private_file


def safe_path(path):
    path = Path(os.path.abspath(Path(path).expanduser()))
    if any(p.is_symlink() and p.lstat().st_uid != 0 for p in (path, *path.parents)):
        raise ValueError('symlink_path')
    return path


def private_dir(path):
    path = safe_path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('directory_requires_700')
    return path


def write_private(path, data):
    path = safe_path(path)
    private_dir(path.parent)
    if path.exists():
        private_file(path)
    if not isinstance(data, bytes):
        data = (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()
    fd, name = tempfile.mkstemp(prefix='.write-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        if os.path.exists(name): os.unlink(name)


@contextmanager
def exclusive(path):
    path = safe_path(path)
    private_dir(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        private_file(path)
        try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: raise ValueError('process_running_or_operation_busy') from None
        yield
    finally:
        os.close(fd)


class RedactedFormatter(logging.Formatter):
    def format(self, record):
        # Do not serialize tracebacks, exception bodies or arbitrary URLs.
        value = record.getMessage()
        for key, secret in os.environ.items():
            if any(k in key for k in ('TOKEN', 'SECRET', 'API_KEY')) and len(secret) >= 4:
                value = value.replace(secret, '[redacted]')
        value = re.sub(r'https?://\S+', '[url]', value)
        value = re.sub(r'\b\d{5,}:[\w-]+', '[redacted]', value)
        value = re.sub(r'(?i)(bearer\s+|(?:token|secret|password|api[_-]?key)[\s\"\x27:=]+)[^\s,;}]+',
                       r'\1[redacted]', value)
        value = re.sub(r'[\r\n\x00-\x1f]', ' ', value)[:1000]
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(record.created)) + ' ' + record.levelname + ' ' + value


def configure_logging(directory, max_bytes=1_000_000, backups=3):
    os.umask(0o077)
    directory = private_dir(directory)
    logfile = directory / 'operation.log'
    for path in directory.glob('operation.log*'):
        private_file(path)
    logger = logging.getLogger('rea-bot')
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)
    handler = RotatingFileHandler(logfile, maxBytes=max_bytes, backupCount=backups, encoding='utf-8')
    handler.setFormatter(RedactedFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def read_db(path):
    path = safe_path(path)
    private_file(path)
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    return db


def verify_database(path):
    from durable import SCHEMA_VERSION
    with closing(read_db(path)) as db:
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('database_integrity')
        if db.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
            raise ValueError('database_schema')
        required = {'jobs', 'tasks', 'checkpoints', 'artifacts', 'sources', 'approvals', 'pilot',
                    'paid_calls', 'events', 'decisions', 'controls', 'schema_migrations'}
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not required <= tables or db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('database_contract')
        for row in db.execute('SELECT content,sha256 FROM artifacts'):
            if hashlib.sha256(row['content']).hexdigest() != row['sha256']:
                raise ValueError('artifact_integrity')
        return {table: db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0] for table in sorted(required)}


def sqlite_snapshot(source, destination):
    """SQLite backup API includes committed WAL frames; never copy a live DB file."""
    destination = safe_path(destination)
    private_dir(destination.parent)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    source_db = read_db(source)
    target = sqlite3.connect(destination)
    try:
        source_db.backup(target)
        target.execute('PRAGMA journal_mode=DELETE')
    finally:
        source_db.close()
        target.close()
    return verify_database(destination)


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''): h.update(chunk)
    return h.hexdigest()


def backup(root, destination, db_path=None, token_path=None):
    root, destination = safe_path(root), safe_path(destination)
    db_path = safe_path(db_path or root / 'data/jobs.sqlite3')
    token_path = safe_path(token_path or root / 'data/google-token.json')
    if (root / 'budget-change-required.json').exists(): raise ValueError('finish_incomplete_budget_change_before_backup')
    if destination.exists(): raise ValueError('backup_destination_exists')
    with exclusive(db_path.with_suffix(db_path.suffix + '.lock')):
        private_dir(destination)
        counts = sqlite_snapshot(db_path, destination / 'jobs.sqlite3')
        for source, name in ((root / '.env', 'config.env'), (token_path, 'google-token.json')):
            if source.exists():
                private_file(source)
                write_private(destination / name, source.read_bytes())
        files = {p.name: sha(p) for p in destination.iterdir() if p.is_file()}
        manifest = {'schema': 'rea.backup.v1', 'created': time.time(), 'files': files, 'counts': counts,
                    'mandatory': 'SQLite contains ALL checkpoints, artifacts, holds, approvals, receipts and journal',
                    'excluded_cache': ['browsers', 'wheelhouse', 'previews', 'demo renders', 'logs', 'venv'],
                    'recovery': 'old snapshots may omit remote paid/publication outcomes; reconcile before activation'}
        write_private(destination / 'manifest.json', manifest)
    return manifest


def verify_backup(directory):
    directory = safe_path(directory)
    private_file(directory / 'manifest.json')
    manifest = json.loads((directory / 'manifest.json').read_text())
    allowed = {'jobs.sqlite3', 'config.env', 'google-token.json'}
    if (manifest.get('schema') != 'rea.backup.v1' or not isinstance(manifest.get('files'), dict)
            or not {'jobs.sqlite3'} <= manifest['files'].keys() <= allowed):
        raise ValueError('backup_manifest')
    for name, checksum in manifest['files'].items():
        private_file(directory / name)
        if sha(directory / name) != checksum: raise ValueError('backup_checksum')
    if verify_database(directory / 'jobs.sqlite3') != manifest['counts']:
        raise ValueError('backup_counts')
    return manifest


def restore(root, directory, quarantine_existing=False):
    root = private_dir(root)
    manifest = verify_backup(directory)  # validate everything BEFORE mutation
    directory = safe_path(directory)
    dest = private_dir(root / 'data') / 'jobs.sqlite3'
    with exclusive(dest.with_suffix(dest.suffix + '.lock')):
        if dest.exists() and not quarantine_existing:
            raise ValueError('restore_requires_empty_target_or_explicit_quarantine')
        # The gate persists even if power fails in the middle of file replacement.
        write_private(root / 'recovery-required.json', {'schema': 'rea.recovery.v1', 'created': time.time(),
                      'backup_sha': sha(directory / 'manifest.json'), 'state': 'requires_remote_outcome_reconciliation'})
        if dest.exists() or any(Path(str(dest) + suffix).exists() for suffix in ('-wal', '-shm')):
            saved = private_dir(root / ('quarantine-' + str(time.time_ns())))
            for file in (dest, Path(str(dest) + '-wal'), Path(str(dest) + '-shm')):
                if file.exists():
                    private_file(file)
                    os.replace(file, saved / file.name)
        temporary = dest.parent / ('.restore-' + str(time.time_ns()))
        sqlite_snapshot(directory / 'jobs.sqlite3', temporary)
        os.replace(temporary, dest)
        # Current configuration/approval and credentials always win over the archive.
        for name, target in (('config.env', root / '.env'), ('google-token.json', dest.parent / 'google-token.json')):
            if name in manifest['files'] and not target.exists():
                write_private(target, (directory / name).read_bytes())
        write_private(root / 'restore-receipt.json', {'created': time.time(), 'counts': manifest['counts'],
                      'activation': 'blocked_pending_reconciliation'})
    return {'restored': True, 'activation': 'blocked_pending_reconciliation', 'counts': manifest['counts']}


def recovery_review(root, proof_file, acknowledge=False):
    """An explicit owner attestation, NEVER automatic paid-outcome reconciliation."""
    root, proof_file = safe_path(root), safe_path(proof_file)
    with exclusive(root / 'operation.lock'), exclusive(root / 'supervisor.lock'), exclusive(root / 'data/jobs.sqlite3.lock'):
        private_file(root / 'recovery-required.json')
        gate = json.loads((root / 'recovery-required.json').read_text())
        snapshot = root / 'data' / ('.review-' + str(time.time_ns()))
        try:
            counts = sqlite_snapshot(root / 'data/jobs.sqlite3', snapshot)
            checksum = sha(snapshot)
        finally:
            if snapshot.exists(): snapshot.unlink()
        expected = {'schema': 'rea.recovery-review.v1', 'backup_manifest_sha': gate['backup_sha'],
                    'current_database_sha': checksum, 'counts': counts}
        fields = ('post_backup_remote_outcomes_reviewed', 'budget_exposure_reconciled',
                  'publication_and_delivery_outcomes_reconciled')
        if not acknowledge:
            if proof_file.exists(): raise ValueError('review_file_exists')
            write_private(proof_file, {**expected, **{k: 'no' for k in fields}, 'proof_reference': ''})
            return {'review_template': str(proof_file), 'activation': 'still_blocked'}
        private_file(proof_file)
        proof = json.loads(proof_file.read_text())
        if (any(proof.get(k) != v for k, v in expected.items()) or any(proof.get(k) != 'yes' for k in fields)
                or not isinstance(proof.get('proof_reference'), str) or not proof['proof_reference'].strip()):
            raise ValueError('owner_recovery_review_incomplete_or_database_changed')
        write_private(root / 'recovery-review-receipt.json', {'reviewed': time.time(), 'proof': proof,
                      'meaning': 'explicit operator attestation; no remote/model verification performed here'})
        (root / 'recovery-required.json').unlink()
        return {'recovery_gate': 'cleared_by_explicit_owner_review', 'active': False, 'budget': 'unchanged'}
