"""Read capture and creation tags without decoding the media."""
from datetime import date, datetime, time, timedelta
import os
import re
import struct
import subprocess

DATE = re.compile(r'(?<!\d)(\d{4})[-:](\d{2})[-:](\d{2})(?=[^\d]|$)'
                  r'(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?)?')
QUICKTIME_EPOCH = datetime(1904, 1, 1)
DATE_TAGS = ('exif:DateTimeOriginal', 'DateTimeOriginal', 'date_time_original',
             'com.apple.quicktime.creationdate', 'photoshop:DateCreated', 'date_recorded',
             'recording_time', 'xmp:CreateDate', 'date_created', 'creation_time')
XMP_TAGS = ('exif:DateTimeOriginal', 'photoshop:DateCreated', 'xmp:CreateDate')
MAX_METADATA = 1024 * 1024
XMP_UUID = bytes.fromhex('be7acfcb97a942e89c71999491e3afac')


def capture_date(value, subseconds=''):
    match = DATE.search(value)
    if not match:
        return ''
    year, month, day, hour, minute, second, fraction = match.groups()
    try:
        calendar_date = date(int(year), int(month), int(day))
    except ValueError:
        return ''
    if hour is not None:
        try:
            fraction = fraction or (subseconds if re.fullmatch(r'[0-9]+', subseconds) else '')
            clock = time(int(hour), int(minute), int(second or '0'),
                         int(fraction[:6].ljust(6, '0')))
            return datetime.combine(calendar_date, clock).isoformat()
        except ValueError:
            pass
    return calendar_date.isoformat()


def xmp_value(block, tag):
    key = re.escape(tag.encode())
    match = re.search(rb'(?:\b' + key + rb'''\s*=\s*["']([^"']+)|<''' +
                      key + rb'>\s*([^<]+))', block)
    return (match[1] or match[2]).decode('utf-8', 'replace').strip() if match else ''


def xmp_dates(block):
    for tag in XMP_TAGS:
        value = capture_date(xmp_value(block, tag))
        if value:
            yield value, tag


def tiff_header(blob):
    if len(blob) >= 8 and blob[:2] in (b'II', b'MM'):
        order = '<' if blob[:2] == b'II' else '>'
        magic, offset = struct.unpack_from(order + 'HI', blob, 2)
        if magic == 42:
            return order, offset
    raise struct.error('invalid TIFF header')


def tiff_tags(blob, order, offset):
    count = struct.unpack_from(order + 'H', blob, offset)[0]
    for n in range(min(count, 1024)):
        spot = offset + 2 + n * 12
        tag, kind, size, pointer = struct.unpack_from(order + 'HHII', blob, spot)
        yield tag, kind, size, pointer, spot + 8


def exif_date(blob):
    def tags(offset):
        for tag, kind, size, pointer, inline in tiff_tags(blob, order, offset):
            if tag in (36867, 36868) and kind == 2 and 10 <= size <= 64:
                yield tag, blob[pointer:pointer + size].decode('ascii', 'ignore').strip('\x00')
            elif tag in (37521, 37522) and kind == 2 and 1 <= size <= 64:
                start = inline if size <= 4 else pointer
                yield tag, blob[start:start + size].decode('ascii', 'replace').strip('\x00')
            elif tag == 34665 and kind == 4 and size == 1:
                yield tag, pointer

    try:
        order, offset = tiff_header(blob)
        first = dict(tags(offset))
        if 34665 in first:
            first.update(tags(first[34665]))
        for tag, subsecond_tag, source in ((36867, 37521, 'EXIF DateTimeOriginal'),
                                           (36868, 37522, 'EXIF DateTimeDigitized')):
            value = capture_date(first.get(tag, ''), first.get(subsecond_tag, ''))
            if value:
                return value, source
    except struct.error:
        pass
    return None


def jpeg_segments(file):
    if file.read(2) != b'\xff\xd8':
        return
    for _ in range(128):
        mark = file.read(4)
        if len(mark) != 4 or mark[0] != 255 or mark[1] in (218, 217):
            break
        size = int.from_bytes(mark[2:], 'big') - 2
        if size < 0:
            break
        end = file.tell() + size
        yield mark[1], size
        file.seek(end)


def jpeg_edge(file):
    for marker, size in jpeg_segments(file):
        if 192 <= marker <= 207 and marker not in (196, 200, 204) and size >= 5:
            header = file.read(5)
            if len(header) == 5:
                return max(struct.unpack('>BHH', header)[1:])
            break
    return 0


def photo_metadata(file, ext):
    if ext in ('tif', 'tiff'):
        yield 'exif', file.read(MAX_METADATA)
    if ext in ('jpg', 'jpeg'):
        for marker, size in jpeg_segments(file):
            if marker != 225:
                continue
            block = file.read(size)
            if block.startswith(b'Exif\0\0'):
                yield 'exif', block[6:]
            elif block.startswith(b'http://ns.adobe.com/xap/1.0/\0'):
                yield 'xmp', block
    if ext in ('png', 'webp'):
        file.seek(8 if ext == 'png' else 12)
        for _ in range(512):
            header = file.read(8)
            if len(header) != 8:
                break
            if ext == 'png':
                size, kind = struct.unpack('>I4s', header)
                extra = 4
            else:
                kind, size = struct.unpack('<4sI', header)
                extra = size % 2
            if kind in (b'eXIf', b'EXIF', b'iTXt', b'XMP ') and size <= MAX_METADATA:
                block = file.read(size)
                if kind in (b'eXIf', b'EXIF'):
                    yield 'exif', block[6:] if block.startswith(b'Exif\0\0') else block
                elif kind == b'XMP ' or block.startswith(b'XML:com.adobe.xmp\0\0'):
                    yield 'xmp', block
                file.seek(extra, os.SEEK_CUR)
            else:
                file.seek(size + extra, os.SEEK_CUR)


def boxes(file, start, end):
    """Yield a box's type, payload start and end while skipping large payloads."""
    while start + 8 <= end:
        file.seek(start)
        header = file.read(8)
        if len(header) != 8:
            break
        size, kind = struct.unpack('>I4s', header)
        length = 8
        if size == 1:
            size = int.from_bytes(file.read(8), 'big')
            length = 16
        elif size == 0:
            size = end - start
        if size < length or start + size > end:
            break
        yield kind, start + length, start + size
        start += size


def read_at(file, start, count):
    file.seek(start)
    return file.read(count)


def item_locations(data, wanted):
    if len(data) < 8 or data[0] not in (0, 1, 2):
        return
    version = data[0]
    offset_size, length_size = divmod(data[4], 16)
    base_size, index_size = divmod(data[5], 16)
    id_size = 4 if version == 2 else 2
    cursor = 6

    def read(width):
        nonlocal cursor
        end = cursor + width
        if end > len(data):
            raise EOFError()
        value = int.from_bytes(data[cursor:end], 'big')
        cursor = end
        return value

    try:
        for _ in range(min(read(id_size), 4096)):
            item_id = read(id_size)
            method = read(2) & 15 if version else 0
            reference = read(2)
            base = read(base_size)
            count = read(2)
            if item_id not in wanted or reference or method not in (0, 1) or count > 32:
                cursor += count * (offset_size + length_size + (index_size if version else 0))
                continue
            ranges = []
            for _ in range(count):
                if version:
                    read(index_size)
                ranges.append((base + read(offset_size), read(length_size)))
            yield item_id, method, ranges
    except EOFError:
        return


def heif_metadata(file, size):
    for kind, start, end in boxes(file, 0, size):
        if kind != b'meta':
            continue
        items, locations, inline = {}, None, None
        for kind, begin, stop in boxes(file, start + 4, end):
            if kind == b'iinf' and stop - begin >= 6:
                count_size = 2 if read_at(file, begin, 1) == b'\0' else 4
                for kind, left, right in boxes(file, begin + 4 + count_size, stop):
                    if kind != b'infe':
                        continue
                    entry = read_at(file, left, min(120, right - left))
                    if not entry or entry[0] not in (2, 3):
                        continue
                    width = 2 if entry[0] == 2 else 4
                    item_type = entry[6 + width:10 + width]
                    fields = entry[10 + width:].split(b'\0')
                    if item_type == b'Exif' or (item_type == b'mime' and b'application/rdf+xml' in fields[1:2]):
                        items[int.from_bytes(entry[4:4 + width], 'big')] = item_type
            elif kind == b'iloc' and stop - begin <= MAX_METADATA:
                locations = read_at(file, begin, stop - begin)
            elif kind == b'idat':
                inline = begin, stop - begin
        if not items or locations is None:
            continue
        for item_id, method, ranges in item_locations(locations, items):
            origin = inline if method else (0, size)
            if not origin or not ranges or sum(length for _, length in ranges) > MAX_METADATA:
                continue
            base, extent = origin
            if any(not length or offset + length > extent for offset, length in ranges):
                continue
            value = b''.join(read_at(file, base + offset, length) for offset, length in ranges)
            if items[item_id] == b'Exif':
                start = 4 + int.from_bytes(value[:4], 'big')
                yield 'exif', value[start:]
            else:
                yield 'xmp', value


def still_dates(metadata):
    for kind, data in metadata:
        if kind == 'exif':
            result = exif_date(data)
            if result:
                yield result
        else:
            yield from xmp_dates(data)


def quicktime_tags(file, start, end, wanted):
    # ISO metadata has version/flags before the first atom. QuickTime may omit them.
    if read_at(file, start + 4, 4) != b'hdlr':
        start += 4
    keys, items = [], None
    for kind, begin, stop in boxes(file, start, end):
        if kind == b'keys':
            for _, left, right in boxes(file, begin + 8, stop):
                keys.append(read_at(file, left, min(right - left, 120)))
                if len(keys) >= 1024:
                    break
        elif kind == b'ilst':
            items = (begin, stop)
    if items is None:
        return
    for key, begin, stop in boxes(file, *items):
        index = int.from_bytes(key, 'big')
        tag = keys[index - 1].decode('ascii', 'ignore') if 0 < index <= len(keys) else ''
        tag = {b'\xa9day': 'QuickTime ©day', b'\xa9xyz': 'location'}.get(key, tag)
        if tag.lower() not in wanted:
            continue
        for kind, left, right in boxes(file, begin, stop):
            if kind == b'data' and right - left > 8:
                yield tag, read_at(file, left + 8, min(right - left - 8, 120)).decode('utf-8', 'replace')


def movie_dates(file, size):
    def atoms(start, end, depth=0):
        for kind, begin, stop in boxes(file, start, end):
            if kind in (b'moov', b'udta', b'trak', b'mdia') and depth < 4:
                yield from atoms(begin, stop, depth + 1)
            elif kind == b'meta':
                for tag, text in quicktime_tags(file, begin, stop, ('com.apple.quicktime.creationdate', 'quicktime ©day')):
                    value = capture_date(text)
                    if value:
                        yield value, tag
            elif kind == b'uuid' and 16 < stop - begin <= MAX_METADATA:
                if read_at(file, begin, 16) == XMP_UUID:
                    yield from xmp_dates(file.read(stop - begin - 16))
            elif kind == b'\xa9day':
                value = capture_date(read_at(file, begin, min(stop - begin, 120)).decode('utf-8', 'replace'))
                if value:
                    yield value, 'QuickTime ©day'
            elif kind in (b'mvhd', b'mdhd', b'tkhd') and stop - begin >= 8:
                header = read_at(file, begin, min(12, stop - begin))
                if not header:
                    continue
                width = {0: 4, 1: 8}.get(header[0])
                if width and len(header) >= 4 + width:
                    seconds = int.from_bytes(header[4:4 + width], 'big')
                    if seconds:
                        try:
                            value = QUICKTIME_EPOCH + timedelta(seconds=seconds)
                            yield value.isoformat(), 'QuickTime ' + kind.decode('ascii')
                        except OverflowError:
                            pass

    yield from atoms(0, size)


def rank(pair):
    source = pair[1]
    if source in ('EXIF DateTimeOriginal', 'exif:DateTimeOriginal', 'DateTimeOriginal', 'date_time_original'):
        return 0
    if source in ('com.apple.quicktime.creationdate', 'photoshop:DateCreated', 'date_recorded', 'recording_time'):
        return 1
    if source in ('QuickTime mvhd', 'creation_time'):
        return 3
    if source in ('QuickTime mdhd', 'QuickTime tkhd'):
        return 4
    return 2


def media_date(file, size, ext, probe):
    if ext in ('mp4', 'm4v', 'mov'):
        result = min(movie_dates(file, size), key=rank, default=None)
    elif ext in ('heic', 'heif', 'avif'):
        result = min(still_dates(heif_metadata(file, size)), key=rank, default=None)
    else:
        result = min(still_dates(photo_metadata(file, ext)), key=rank, default=None)
    if result:
        return result
    if ext not in ('mp4', 'm4v', 'mov', 'webm', 'ogv', 'heic', 'heif', 'avif'):
        return '', ''

    file.seek(0)
    fd = file.fileno()
    result = subprocess.run(probe, pass_fds=(fd,), stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, timeout=18)
    stderr = result.stderr.decode('utf-8', 'replace')
    for tag in DATE_TAGS:
        for match in re.finditer(r'^\s*' + re.escape(tag) + r'\s*:\s*(.+)$',
                                 stderr, re.MULTILINE | re.IGNORECASE):
            value = capture_date(match[1])
            if value:
                return value, tag
    return '', ''
