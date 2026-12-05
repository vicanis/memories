from io import BytesIO
import json
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from zipfile import ZipFile

from media_index import MediaIndex
from media_location import media_gps
from media_metadata import media_date
from places import Places, build_catalog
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

    def test_moscow_groups_and_moscow_oblast_prefix(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            cities = directory / 'cities500.zip'
            with ZipFile(cities, 'w') as archive:
                archive.writestr('cities500.txt', '\n'.join((
                    '524901\tMoscow\t\t\t55.75204\t37.61781\tP\tPPLC\tRU\t\t48',
                    '487150\tStrogino\t\t\t55.81838\t37.41224\tP\tPPLX\tRU\t\t48',
                    '569273\tCheremushki\t\t\t55.66473\t37.56135\tP\tPPLA3\tRU\t\t48',
                    '542374\tKrasnogorsk\t\t\t55.81904\t37.32984\tP\tPPLA2\tRU\t\t47',
                    '499099\tSamara\t\t\t53.2\t50.1\tP\tPPLA\tRU\t\t65',
                    '1\tOther\t\t\t48.9\t2.35\tP\tPPL\tFR\t\t47',
                )))
            alternates = directory / 'RU.zip'
            with ZipFile(alternates, 'w') as archive:
                archive.writestr('RU.txt', '1\t542374\tru\tКрасногорск\t1\t\t\t\n'
                                 '2\t499099\tru\tСамара\t1\t\t\t\n')
            territories = directory / 'territories.json'
            territories.write_text(json.dumps({'main': {'ru': {'localeDisplayNames': {
                'territories': {'RU': 'Россия', 'FR': 'Франция'}}}}}), encoding='utf-8')
            filename = directory / 'places.sqlite3'
            build_catalog(filename, cities, territories, alternates)
            places = Places(filename)
            try:
                moscow = (524901, 'RU', 'Россия', 'Москва')
                self.assertEqual(places.nearby(55.75204, 37.61781), moscow)
                self.assertEqual(places.nearby(55.81838, 37.41224), moscow)
                self.assertEqual(places.nearby(55.66473, 37.56135), moscow)
                self.assertEqual(places.nearby(55.81904, 37.32984),
                                 (542374, 'RU', 'Россия', 'Подмосковье - Красногорск'))
                self.assertEqual(places.nearby(53.2, 50.1), (499099, 'RU', 'Россия', 'Самара'))
                self.assertEqual(places.nearby(48.9, 2.35), (1, 'FR', 'Франция', 'Other'))
            finally:
                places.db.close()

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
            items = archive.list('all', 'all')['items']
            self.assertEqual({item['path']: item['location_label'] for item in items},
                             {'one.jpg': 'Самара', 'two.mp4': 'Франция - Paris', 'unknown.jpg': None})
            self.assertEqual([(item['path'], item['location_label'])
                              for item in archive.list('all', 'all', 1)['items']], [('one.jpg', 'Самара')])
            self.assertEqual(archive.list('video', 'all', 1), {'items': [], 'location': {'id': 1, 'label': 'Самара'}})
            catalog.sync_folder('', {'one.jpg': '1-1-1-1'}, {'one.jpg': ('4-1-1-1', 0)})
            self.assertEqual(catalog.pending_location('revision'), ('one.jpg', '4-1-1-1'))
            self.assertEqual(archive.list('all', 'all', 1), {'items': [], 'location': None})
