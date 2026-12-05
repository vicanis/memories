"""Offline lookup of the nearest populated place in a prepared GeoNames catalog."""

from contextlib import contextmanager
import math
import re
import sqlite3

CATALOG_NAME = 'places.sqlite3'
RADIUS_KM = 20
EARTH_KM = 6371.0
MOSCOW_PLACE_ID = 524901
FRENCH_BOROUGH = re.compile(r'^(?:Paris|Lyon|Marseille) [0-9]{1,2}\b')
SCHEMA = """
CREATE TABLE catalog (revision TEXT NOT NULL);
CREATE TABLE place (
    id INTEGER PRIMARY KEY,
    country_code TEXT NOT NULL,
    country TEXT NOT NULL,
    name TEXT NOT NULL,
    latitude REAL NOT NULL,
    longitude REAL NOT NULL,
    group_id INTEGER
);
CREATE INDEX place_latitude ON place (latitude);
"""


class Places:
    def __init__(self, filename):
        self.db = sqlite3.connect(filename.resolve().as_uri() + '?mode=ro', uri=True, check_same_thread=False)
        try:
            self.revision, = self.db.execute('SELECT revision FROM catalog').fetchone()
            columns = {column[1] for column in self.db.execute('PRAGMA table_info(place)')}
            group_id = 'COALESCE(group_id, id)' if 'group_id' in columns else 'id'
            self._select_place = f'SELECT {group_id}, country_code, country, name, latitude, longitude FROM place'
            self.db.execute(self._select_place + ' LIMIT 0')
        except (sqlite3.Error, TypeError):
            self.db.close()
            raise

    def nearby(self, latitude, longitude):
        radius = RADIUS_KM / EARTH_KM
        angle = math.radians(latitude)
        dy = math.degrees(radius)
        cos_lat = math.cos(angle)
        dx = (180 if abs(angle) + radius >= math.pi / 2
              else math.degrees(math.asin(math.sin(radius) / cos_lat)))
        closest, best = None, math.sin(radius / 2) ** 2
        candidates = self.db.execute(
            self._select_place + ' WHERE latitude BETWEEN ? AND ?',
            (latitude - dy, latitude + dy))
        for place_id, code, country, name, lat, lon in candidates:
            delta_longitude = (lon - longitude + 180) % 360 - 180
            if abs(delta_longitude) > dx:
                continue
            distance = (math.sin(math.radians(lat - latitude) / 2) ** 2 +
                        cos_lat * math.cos(math.radians(lat)) *
                        math.sin(math.radians(delta_longitude) / 2) ** 2)
            if distance < best:
                closest, best = (place_id, code, country, name), distance
        return closest


@contextmanager
def geonames_text(filename, member):
    from io import TextIOWrapper
    from zipfile import ZipFile

    with ZipFile(filename) as archive, TextIOWrapper(archive.open(member), encoding='utf-8') as contents:
        yield contents


def russian_names(alternates):
    names = {}
    with geonames_text(alternates, 'RU.txt') as contents:
        for line in contents:
            _, place_id, language, name, preferred, short, colloquial, historic, *_ = line.rstrip('\n').split('\t')
            if language != 'ru' or colloquial or historic:
                continue
            rank = (preferred == '1', short != '1')
            if place_id not in names or rank > names[place_id][0]:
                names[place_id] = rank, name
    return {key: value[1] for key, value in names.items()}


def geonames_rows(cities, names, russian):
    with geonames_text(cities, 'cities500.txt') as contents:
        for line in contents:
            fields = line.rstrip('\n').split('\t')
            place_id, name, _, _, lat, lon, feature, subtype, code, _, region = fields[:11]
            moscow = (code, region) == ('RU', '48')
            if feature != 'P' or subtype in ('PPLH', 'PPLQ', 'PPLW', 'PPLCH', 'PPLS') or not code:
                continue
            # Moscow neighborhoods provide lookup points for the shared city group.
            if subtype == 'PPLX' and not moscow:
                continue
            # GeoNames lists some municipal arrondissements as separate populated places.
            if code == 'FR' and FRENCH_BOROUGH.match(name):
                continue
            name = russian.get(place_id, name)
            if moscow:
                name = 'Москва'
            elif (code, region) == ('RU', '47'):
                name = f'Подмосковье - {name}'
            yield (int(place_id), code, names.get(code, code), name, float(lat), float(lon),
                   MOSCOW_PLACE_ID if moscow else None)


def build_catalog(output, cities, territories, alternates):
    from contextlib import closing
    import json
    import os
    from pathlib import Path
    import tempfile
    import uuid

    names = json.loads(territories.read_text(encoding='utf-8'))['main']['ru']['localeDisplayNames']['territories']
    russian = russian_names(alternates)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix='.places-', delete=False) as file:
        temporary = Path(file.name)
    try:
        with closing(sqlite3.connect(temporary)) as db, db:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO catalog VALUES (?)', (uuid.uuid4().hex,))
            count = db.executemany('INSERT INTO place VALUES (?, ?, ?, ?, ?, ?, ?)',
                                   geonames_rows(cities, names, russian)).rowcount
            if not count:
                raise ValueError('no populated places in GeoNames archive')
        temporary.chmod(0o644)
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return count


if __name__ == '__main__':
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description='Build a local reverse geocoding catalog from GeoNames and CLDR')
    parser.add_argument('--cities', type=Path, required=True, help='GeoNames cities500.zip')
    parser.add_argument('--territories', type=Path, required=True, help='Russian CLDR territories.json')
    parser.add_argument('--russian-names', type=Path, required=True, help='GeoNames alternatenames/RU.zip')
    parser.add_argument('--output', type=Path, required=True, help='places.sqlite3 in the gallery cache directory')
    args = parser.parse_args()
    count = build_catalog(args.output, args.cities, args.territories, args.russian_names)
    print(f'{count} places saved to {args.output}')
