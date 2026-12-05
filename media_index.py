"""Persistent catalog of media versions, capture dates and cached previews."""
import sqlite3
import threading
import time

THUMBNAIL_WIDTH = 480
PREVIEW_RETRY_SECONDS = 120

SCHEMA = """
CREATE TABLE IF NOT EXISTS media (
    path TEXT PRIMARY KEY,
    folder TEXT NOT NULL,
    version TEXT NOT NULL,
    shot_at TEXT,
    date_source TEXT,
    retry_at INTEGER NOT NULL DEFAULT 0,
    preview_after INTEGER NOT NULL DEFAULT 0,
    latitude REAL,
    longitude REAL,
    place_id INTEGER,
    country_code TEXT,
    country TEXT,
    locality TEXT,
    location_revision TEXT,
    location_retry_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS media_folder ON media (folder);
CREATE TABLE IF NOT EXISTS preview (
    path TEXT NOT NULL REFERENCES media(path) ON DELETE CASCADE,
    width INTEGER NOT NULL,
    jpeg BLOB,
    stored_at INTEGER NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (path, width)
);
"""


class MediaIndex:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute('PRAGMA auto_vacuum = INCREMENTAL')
        self.db.execute('PRAGMA journal_mode = WAL')
        self.db.execute('PRAGMA foreign_keys = ON')
        self.db.executescript(SCHEMA)
        with self.db:
            columns = {row[1] for row in self.db.execute('PRAGMA table_info(media)')}
            if 'preview_after' not in columns:
                self.db.execute('ALTER TABLE media ADD COLUMN preview_after INTEGER NOT NULL DEFAULT 0')
            if 'date_indexed' not in columns:
                self.db.execute('ALTER TABLE media ADD COLUMN date_indexed INTEGER NOT NULL DEFAULT 0')
            for name, definition in (
                    ('latitude', 'REAL'), ('longitude', 'REAL'),
                    ('place_id', 'INTEGER'), ('country_code', 'TEXT'),
                    ('country', 'TEXT'), ('locality', 'TEXT'),
                    ('location_revision', 'TEXT'), ('location_retry_at', 'INTEGER NOT NULL DEFAULT 0')):
                if name not in columns:
                    self.db.execute(f'ALTER TABLE media ADD COLUMN {name} {definition}')
            if not any(row[1] == 'failures' for row in self.db.execute('PRAGMA table_info(preview)')):
                self.db.execute('ALTER TABLE preview ADD COLUMN failures INTEGER NOT NULL DEFAULT 0')
            self.db.execute('CREATE INDEX IF NOT EXISTS media_preview_after ON media (preview_after)')
            self.db.execute('CREATE INDEX IF NOT EXISTS media_date_order ON media (shot_at DESC, path)')
            self.db.execute('CREATE INDEX IF NOT EXISTS media_date_pending ON media (shot_at IS NOT NULL, retry_at) '
                            'WHERE date_indexed = 0 OR retry_at > 0')
            self.db.execute('DROP INDEX IF EXISTS media_pending')
            self.db.execute('CREATE INDEX IF NOT EXISTS media_place ON media (place_id, shot_at DESC) '
                            'WHERE place_id IS NOT NULL')

    def folder(self, folder):
        with self.lock:
            return dict(self.db.execute('SELECT path, version FROM media WHERE folder = ?', (folder,)))

    def timeline(self, period, place_id=None):
        where, params = '', (THUMBNAIL_WIDTH,)
        if place_id is not None:
            where = 'WHERE place_id = ? '
            params += (place_id,)
        elif period == 'undated':
            where = "WHERE shot_at IS NULL OR shot_at = '' "
        elif period not in ('all', 'months'):
            where = 'WHERE shot_at >= ? AND shot_at < ? '
            params += (period + '-01', period + '-32')
        with self.lock:
            return self.db.execute(
                'SELECT media.path, version, shot_at, jpeg IS NOT NULL, place_id, country_code, country, locality '
                'FROM media '
                'LEFT JOIN preview ON preview.path = media.path AND width = ? '
                + where + 'ORDER BY shot_at DESC, media.path', params).fetchall()

    def locations(self):
        with self.lock:
            return self.db.execute(
                'SELECT place_id, country_code, country, locality, path FROM media '
                'WHERE place_id IS NOT NULL').fetchall()

    def location(self, place_id):
        with self.lock:
            return self.db.execute(
                'SELECT place_id, country_code, country, locality FROM media WHERE place_id = ? LIMIT 1',
                (place_id,)).fetchone()

    def sync_folder(self, folder, before, after):
        removed = [(path,) for path, record in before.items()
                   if path not in after or after[path][0] != record]
        changed = [(path, folder, version, preview_after) for path, (version, preview_after) in after.items()
                   if before.get(path) != version]
        if not removed and not changed:
            return False
        with self.lock, self.db:
            self.db.executemany('DELETE FROM media WHERE path = ?', removed)
            self.db.executemany(
                'INSERT INTO media (path, folder, version, preview_after) VALUES (?, ?, ?, ?)', changed)
        return True

    def prune_folders(self, seen):
        with self.lock, self.db:
            folders = self.db.execute('SELECT DISTINCT folder FROM media').fetchall()
            self.db.executemany('DELETE FROM media WHERE folder = ?', (row for row in folders if row[0] not in seen))

    def pending(self):
        now = int(time.time())
        with self.lock:
            return self.db.execute(
                'SELECT path, version FROM media WHERE (date_indexed = 0 OR retry_at > 0) '
                'AND retry_at <= ? AND preview_after <= ? ORDER BY shot_at IS NOT NULL, retry_at, rowid LIMIT 1',
                (now, now)).fetchone()

    def pending_preview(self):
        now = int(time.time())
        with self.lock:
            return self.db.execute(
                'SELECT media.path, version FROM media '
                'LEFT JOIN preview ON preview.path = media.path AND width = ? '
                'WHERE preview_after <= ? AND (preview.path IS NULL '
                'OR (jpeg IS NULL AND failures < 3 AND stored_at <= ?)) '
                'ORDER BY preview_after DESC, media.rowid DESC LIMIT 1',
                (THUMBNAIL_WIDTH, now, now - PREVIEW_RETRY_SECONDS)).fetchone()

    def pending_location(self, revision):
        now = int(time.time())
        with self.lock:
            return self.db.execute(
                'SELECT path, version FROM media WHERE location_revision IS NOT ? '
                'AND location_retry_at <= ? AND preview_after <= ? ORDER BY rowid LIMIT 1',
                (revision, now, now)).fetchone()

    def retry_location(self, path, version, retry_at):
        with self.lock, self.db:
            self.db.execute('UPDATE media SET location_retry_at = ? WHERE path = ? AND version = ?',
                            (retry_at, path, version))

    def set_location(self, path, version, coordinates, place, revision):
        with self.lock, self.db:
            self.db.execute(
                'UPDATE media SET latitude = ?, longitude = ?, place_id = ?, country_code = ?, '
                'country = ?, locality = ?, location_revision = ?, location_retry_at = 0 '
                'WHERE path = ? AND version = ?', (*coordinates, *place, revision, path, version))

    def retry_date(self, path, version, retry_at):
        with self.lock, self.db:
            self.db.execute('UPDATE media SET retry_at = ? WHERE path = ? AND version = ?',
                            (retry_at, path, version))

    def set_date(self, path, version, date, source):
        with self.lock, self.db:
            self.db.execute(
                'UPDATE media SET shot_at = ?, date_source = ?, retry_at = 0, date_indexed = 1 '
                'WHERE path = ? AND version = ?', (date, source, path, version))

    def preview(self, path, version, width):
        with self.lock:
            return self.db.execute(
                'SELECT jpeg, stored_at FROM preview JOIN media USING (path) '
                'WHERE path = ? AND version = ? AND width = ?', (path, version, width)).fetchone()

    def save_preview(self, path, version, width, jpeg):
        with self.lock, self.db:
            return self.db.execute(
                'INSERT INTO preview (path, width, jpeg, stored_at, failures) '
                'SELECT path, ?, ?, ?, ? FROM media WHERE path = ? AND version = ? '
                'ON CONFLICT(path, width) DO UPDATE SET jpeg = excluded.jpeg, stored_at = excluded.stored_at, '
                'failures = CASE WHEN excluded.jpeg IS NULL THEN preview.failures + 1 ELSE 0 END',
                (width, jpeg, int(time.time()), int(jpeg is None), path, version)).rowcount == 1

    def trim(self):
        with self.lock, self.db:
            self.db.execute('DELETE FROM preview WHERE width <> ? AND jpeg IS NULL AND stored_at < ?',
                            (THUMBNAIL_WIDTH, int(time.time()) - PREVIEW_RETRY_SECONDS))
            total = 0
            extra = []
            for index, (path, width, size) in enumerate(self.db.execute(
                    'SELECT path, width, length(jpeg) FROM preview WHERE width <> ? AND jpeg IS NOT NULL '
                    'ORDER BY stored_at DESC, rowid DESC', (THUMBNAIL_WIDTH,))):
                total += size
                if index >= 12000 or total > 512 * 1024 * 1024:
                    extra.append((path, width))
            self.db.executemany('DELETE FROM preview WHERE path = ? AND width = ?', extra)
            self.db.execute('PRAGMA incremental_vacuum(128)')
