"""Read embedded GPS coordinates without decoding photos or MP4 video."""

import math
import re
import struct
import subprocess

from media_metadata import (MAX_METADATA, XMP_UUID, boxes, heif_metadata, photo_metadata,
                            quicktime_tags, read_at, tiff_header, tiff_tags, xmp_value)

LOCATION_TAGS = ('location', 'com.apple.quicktime.location.iso6709', 'gpscoordinates')
ISO6709 = re.compile(r'^([+-]\d{1,2}(?:\.\d+)?)([+-]\d{1,3}(?:\.\d+)?)'
                     r'(?:[+-]\d+(?:\.\d+)?)?(?:/.*)?$')


def coordinates(latitude, longitude):
    if math.isfinite(latitude) and math.isfinite(longitude):
        if abs(latitude) <= 90 and abs(longitude) <= 180 and (latitude or longitude):
            return latitude, longitude
    return None


def iso6709(value):
    match = ISO6709.fullmatch(value.strip('\x00 \t\r\n'))
    if match:
        return coordinates(float(match[1]), float(match[2]))
    return None


def exif_gps(blob):
    try:
        order, offset = tiff_header(blob)
        pointer = next((value for tag, kind, count, value, _ in tiff_tags(blob, order, offset)
                        if (tag, kind, count) == (0x8825, 4, 1)), None)
        if pointer is None:
            return None
        tags = {tag: (kind, count, value, inline)
                for tag, kind, count, value, inline in tiff_tags(blob, order, pointer)}
        result = []
        for number, positive, negative in ((2, b'N', b'S'), (4, b'E', b'W')):
            ref_kind, ref_count, _, inline = tags[number - 1]
            kind, count, start, _ = tags[number]
            direction = blob[inline:inline + 1]
            if (ref_kind, ref_count, kind, count) != (2, 2, 5, 3) or direction not in (positive, negative):
                return None
            d, divisor_d, m, divisor_m, s, divisor_s = struct.unpack_from(order + '6I', blob, start)
            minutes, seconds = m / divisor_m, s / divisor_s
            if minutes >= 60 or seconds >= 60:
                return None
            value = d / divisor_d + minutes / 60 + seconds / 3600
            result.append(-value if direction == negative else value)
        return coordinates(*result)
    except (KeyError, struct.error, ZeroDivisionError):
        return None


def xmp_gps(block):
    result = []
    for tag, directions in (('exif:GPSLatitude', 'NS'), ('exif:GPSLongitude', 'EW')):
        value = xmp_value(block, tag)
        if not value:
            return None
        try:
            if value[-1] in directions:
                units = [float(part) for part in value[:-1].split(',')]
                if len(units) > 3 or units[0] < 0 or any(not 0 <= part < 60 for part in units[1:]):
                    return None
                degrees = sum(part / (60 ** index) for index, part in enumerate(units))
                result.append(-degrees if value[-1] == directions[1] else degrees)
            else:
                result.append(float(value))
        except ValueError:
            return None
    return coordinates(*result)


def movie_gps(file, size):
    def find(start, end, depth=0):
        for kind, begin, stop in boxes(file, start, end):
            length = stop - begin
            result = None
            if kind in (b'moov', b'udta', b'trak', b'mdia') and depth < 4:
                result = find(begin, stop, depth + 1)
            elif kind == b'meta':
                for _, value in quicktime_tags(file, begin, stop, LOCATION_TAGS):
                    result = iso6709(value)
                    if result is not None:
                        break
            elif kind == b'\xa9xyz':
                # Older QuickTime atoms start with the string length and language.
                data = read_at(file, begin, min(length, 256))
                result = iso6709(data[4:].decode('ascii', 'ignore'))
            elif kind == b'loci' and length >= 20:
                # 3GPP stores signed 16.16 fixed-point longitude and latitude.
                data = read_at(file, begin + 6, min(length - 6, 1024))
                name_end = data.find(b'\0')
                if name_end >= 0 and name_end + 14 <= len(data):
                    longitude, latitude = struct.unpack_from('>ii', data, name_end + 2)
                    result = coordinates(latitude / 65536, longitude / 65536)
            elif kind == b'XMP_' and length <= MAX_METADATA:
                result = xmp_gps(read_at(file, begin, length))
            elif kind == b'uuid' and 16 < length <= MAX_METADATA:
                if read_at(file, begin, 16) == XMP_UUID:
                    result = xmp_gps(file.read(length - 16))
            if result is not None:
                return result
        return None

    return find(0, size)


def media_gps(file, size, ext, probe):
    if ext in ('mp4', 'm4v', 'mov'):
        return movie_gps(file, size)
    if ext in ('webm', 'ogv'):
        fd = file.fileno()
        result = subprocess.run(probe, pass_fds=(fd,), stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, timeout=18)
        tags = '|'.join(re.escape(tag) for tag in LOCATION_TAGS)
        for match in re.finditer(r'^\s*(?:' + tags + r')\s*:\s*(.+)$',
                                 result.stderr.decode('utf-8', 'replace'), re.MULTILINE | re.IGNORECASE):
            value = iso6709(match[1])
            if value is not None:
                return value
        return None
    metadata = heif_metadata(file, size) if ext in ('heic', 'heif', 'avif') else photo_metadata(file, ext)
    for kind, data in metadata:
        result = exif_gps(data) if kind == 'exif' else xmp_gps(data)
        if result is not None:
            return result
    return None
