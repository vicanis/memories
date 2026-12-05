from io import BytesIO
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest

from media_index import MediaIndex
from media_location import media_gps
from media_metadata import media_date
from server import Archive


def box(kind, body):
    return struct.pack('>I4s', len(body) + 8, kind) + body


class MediaLocationTest(unittest.TestCase):
    def test_jpeg_exif_coordinates(self):
        fields = struct.pack('<H', 4)
        for tag, kind, count, value in ((1, 2, 2, 78), (2, 5, 3, 80),
                                         (3, 2, 2, 87), (4, 5, 3, 104)):
            fields += struct.pack('<HHII', tag, kind, count, value)
        exif = (b'Exif\0\0II' + struct.pack('<HIH', 42, 8, 1) +
                struct.pack('<HHII', 0x8825, 4, 1, 26) + bytes(4) + fields + bytes(4) +
                struct.pack('<12I', 53, 1, 12, 1, 0, 1, 50, 1, 6, 1, 0, 1))
        jpeg = b'\xff\xd8\xff\xe1' + struct.pack('>H', len(exif) + 2) + exif + b'\xff\xd9'
        self.assertEqual(media_gps(BytesIO(jpeg), len(jpeg), 'jpg', ()), (53.2, -50.1))

    def test_jpeg_xmp_keeps_capture_date(self):
        xmp = (b'http://ns.adobe.com/xap/1.0/\0<rdf:Description '
               b'exif:GPSLatitude="53,12.0N" exif:GPSLongitude="50,06.0E" '
               b'exif:DateTimeOriginal="2024-09-01T12:00:00" />')
        jpeg = b'\xff\xd8\xff\xe1' + struct.pack('>H', len(xmp) + 2) + xmp + b'\xff\xd9'
        self.assertEqual(media_gps(BytesIO(jpeg), len(jpeg), 'jpg', ()), (53.2, 50.1))
        self.assertEqual(media_date(BytesIO(jpeg), len(jpeg), 'jpg', ()),
                         ('2024-09-01T12:00:00', 'exif:DateTimeOriginal'))

    def test_mp4_location_metadata(self):
        loci = bytes(6) + b'\0\0' + struct.pack('>iii', 50 * 65536, 53 * 65536, 0)
        keys = box(b'keys', bytes(4) + struct.pack('>I', 1) + box(b'mdta', b'com.apple.quicktime.location.ISO6709'))
        entry = box(struct.pack('>I', 1), box(b'data', bytes(8) + b'+53.0000+050.0000/'))
        values = (
            box(b'loci', loci),
            box(b'\xa9xyz', bytes(4) + b'+53.0000+050.0000/'),
            box(b'XMP_', b'<rdf:Description exif:GPSLatitude="53N" exif:GPSLongitude="50E" />'),
            box(b'meta', bytes(4) + keys + box(b'ilst', entry)),
        )
        for value in values:
            with self.subTest(kind=value[4:8]):
                movie = box(b'moov', box(b'udta', value))
                self.assertEqual(media_gps(BytesIO(movie), len(movie), 'mp4', ()), (53, 50))

    def test_existing_index_backfill_and_group_routes(self):
        with tempfile.TemporaryDirectory() as temporary:
            index = Path(temporary) / 'index.sqlite3'
            db = sqlite3.connect(index)
            with db:
                db.execute("""CREATE TABLE media (
                    path TEXT PRIMARY KEY, folder TEXT NOT NULL, version TEXT NOT NULL, shot_at TEXT,
                    date_source TEXT, retry_at INTEGER NOT NULL DEFAULT 0
                )""")
                db.execute("INSERT INTO media (path, folder, version, shot_at) VALUES "
                           "('one.jpg', '', '1-1-1-1', '2024-03-01')")
            db.close()
            archive = Archive.__new__(Archive)
            archive.catalog = catalog = MediaIndex(index)
            self.addCleanup(catalog.db.close)
            archive.places = object()
            self.assertEqual(catalog.pending_location('revision'), ('one.jpg', '1-1-1-1'))
            catalog.sync_folder('', {}, {'two.mp4': ('2-1-1-1', 0), 'unknown.jpg': ('3-1-1-1', 0)})
            catalog.set_location('one.jpg', '1-1-1-1', (53.2, 50.1), (1, 'RU', 'Россия', 'Самара'), 'revision')
            catalog.set_location('two.mp4', '2-1-1-1', (48.9, 2.35), (2, 'FR', 'Франция', 'Paris'), 'revision')
            catalog.set_location('unknown.jpg', '3-1-1-1', (None, None), (None,) * 4, 'revision')
            self.assertIsNone(catalog.pending_location('revision'))
            self.assertEqual(archive.list('all', 'months')['months'], ['2024-03', 'undated'])
            self.assertEqual(archive.list('all', 'locations')['locations'],
                             [{'id': 1, 'label': 'Самара'}, {'id': 2, 'label': 'Франция - Paris'}])
            self.assertEqual(archive.list('video', 'locations')['locations'], [{'id': 2, 'label': 'Франция - Paris'}])
            self.assertEqual([item['path'] for item in archive.list('all', 'all', 1)['items']], ['one.jpg'])
            self.assertEqual(archive.list('video', 'all', 1), {'items': [], 'location': {'id': 1, 'label': 'Самара'}})
            catalog.sync_folder('', {'one.jpg': '1-1-1-1'}, {'one.jpg': ('4-1-1-1', 0)})
            self.assertEqual(catalog.pending_location('revision'), ('one.jpg', '4-1-1-1'))
            self.assertEqual(archive.list('all', 'all', 1), {'items': [], 'location': None})
