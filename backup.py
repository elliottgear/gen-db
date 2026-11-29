#!/usr/bin/env python3
"""
Snapshot the Watt Watch database, and keep a copy of every uploaded file.

- Each run writes one .tar.gz holding the database snapshot (SQLite's online backup API, so it's safe
  while the server is up) and manifest.json: every attachment row in that snapshot with its stored file
  name and sha256.
- The files themselves are copied once into BACKUP_DIR/files/. Uploads never change after they're
  stored (new versions are new files), so a file already there is never copied again. Photos don't
  compress, so this keeps one extra copy instead of one per archive.
- Rows and files match: every file the snapshot's rows name is checked to be in files/ (copied now if
  it's new). Files uploaded after the snapshot are left for the next run. A row whose file is missing
  is reported and the run exits with status 1.
- Keeps the newest BACKUP_KEEP archives (default 14). files/ is never pruned, so a deleted
  attachment's file stays in the backup copy.

Restore: extract gen_db.sqlite3 from an archive, then copy the files its manifest.json lists from
BACKUP_DIR/files/ into the uploads folder (see README, Backups).

Usage:  python3 backup.py                 (writes to BACKUP_DIR, default <db folder>/backups)
        railway run python3 backup.py     (against the production volume)

A backup on the same volume protects against bad edits, not against losing the
volume — copy the archives somewhere else too.
"""
import datetime
import hashlib
import json
import os
import shutil
import re
import sqlite3
import sys
import tarfile
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from server import DB_PATH, UPLOADS_DIR  # noqa: E402

BACKUP_DIR = os.environ.get('BACKUP_DIR') or os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), 'backups')
BACKUP_KEEP = int(os.environ.get('BACKUP_KEEP', 14))
PREFIX = 'watt-watch-'
# watt-watch-YYYYmmdd-HHMMSS[-micro][-n].tar.gz (older archives have no microseconds)
ARCHIVE_RE = re.compile(r'^watt-watch-(\d{8}-\d{6})(?:-(\d{6}))?(?:-(\d+))?\.tar\.gz$')


def _archive_path(stamp):
    path = os.path.join(BACKUP_DIR, f'{PREFIX}{stamp}.tar.gz')
    n = 1
    while os.path.exists(path):  # same microsecond (e.g. a frozen clock): never overwrite an archive
        path = os.path.join(BACKUP_DIR, f'{PREFIX}{stamp}-{n}.tar.gz')
        n += 1
    return path


def _age_key(name):
    m = ARCHIVE_RE.match(name)
    return m.group(1), m.group(2) or '000000', int(m.group(3) or 0)


def _sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _manifest(snapshot):
    conn = sqlite3.connect(snapshot)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r['name'] for r in conn.execute('PRAGMA table_info(generator_attachments)')}
        if not cols:
            return []
        sha = 'sha256' if 'sha256' in cols else 'NULL AS sha256'
        return [dict(r) for r in conn.execute(
            f'SELECT id, generator_id, stored_filename, size_bytes, {sha} FROM generator_attachments ORDER BY id')]
    finally:
        conn.close()


def _copy_files(manifest):
    """Copies each listed file into FILES_DIR unless it's already there. Returns the names missing."""
    files_dir = os.path.join(BACKUP_DIR, 'files')
    os.makedirs(files_dir, exist_ok=True)
    missing, copied = [], 0
    for row in manifest:
        name = os.path.basename(row['stored_filename'])
        dest = os.path.join(files_dir, name)
        if os.path.exists(dest):
            continue
        src = os.path.join(UPLOADS_DIR, name)
        if not os.path.isfile(src):
            missing.append(name)
            continue
        tmp = dest + '.part'
        shutil.copyfile(src, tmp)
        if row['sha256'] and _sha256(tmp) != row['sha256']:
            os.remove(tmp)
            missing.append(name)  # changed or damaged on disk: don't keep a bad copy
            continue
        os.replace(tmp, dest)
        copied += 1
    return missing, copied


def main():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    archive = _archive_path(datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = os.path.join(tmp, 'gen_db.sqlite3')
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(snapshot)
        with dst:
            src.backup(dst)
        dst.close()
        src.close()
        manifest = _manifest(snapshot)
        missing, copied = _copy_files(manifest)
        manifest_path = os.path.join(tmp, 'manifest.json')
        with open(manifest_path, 'w') as f:
            json.dump({'attachments': manifest, 'missing': missing}, f, indent=1)
        with tarfile.open(archive, 'w:gz') as tar:
            tar.add(snapshot, arcname='gen_db.sqlite3')
            tar.add(manifest_path, arcname='manifest.json')
    print(f'Backup written: {archive} ({len(manifest)} attachments, {copied} new files copied)')

    archives = sorted((n for n in os.listdir(BACKUP_DIR) if ARCHIVE_RE.match(n)), key=_age_key)
    for old in archives[:-BACKUP_KEEP]:
        os.remove(os.path.join(BACKUP_DIR, old))
        print(f'Removed old backup: {old}')
    if missing:
        print(f'WARNING: {len(missing)} attachment file(s) are missing from {UPLOADS_DIR}: {", ".join(missing)}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
