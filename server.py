#!/usr/bin/env python3
import argparse
import hashlib
from io import BytesIO
import ipaddress
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from configuration import Configuration, integer
from media_index import MediaIndex, PREVIEW_RETRY_SECONDS, THUMBNAIL_WIDTH
from media_location import media_gps
from media_metadata import jpeg_edge, media_date
from places import CATALOG_NAME, Places

PHOTOS = dict.fromkeys(('jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'avif'))
CONVERT = dict.fromkeys(('heic', 'heif', 'tif', 'tiff'))
VIDEOS = {'mp4': 'video/mp4', 'm4v': 'video/mp4', 'mov': 'video/quicktime',
          'webm': 'video/webm', 'ogv': 'video/ogg'}
DEMUXERS = {'jpg': 'jpeg_pipe,image2', 'jpeg': 'jpeg_pipe,image2', 'png': 'png_pipe',
            'gif': 'gif', 'webp': 'webp_pipe', 'bmp': 'bmp_pipe', 'avif': 'mov',
            'heic': 'mov', 'heif': 'mov', 'tif': 'tiff_pipe', 'tiff': 'tiff_pipe',
            'mp4': 'mov', 'm4v': 'mov', 'mov': 'mov', 'webm': 'matroska,webm', 'ogv': 'ogg'}
STATIC = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
          '/style.css': ('style.css', 'text/css; charset=utf-8')}
FD_PATH = '/proc/self/fd/%d' if os.path.isdir('/proc/self/fd') else '/dev/fd/%d'
SCAN_INTERVAL = 10
FILE_SETTLE_SECONDS = 10


def extension(path):
    return path.rsplit('.', 1)[-1].lower() if '.' in path else ''


def media_kind(path):
    return 'video' if extension(path) in VIDEOS else 'photo'


def location_label(country_code, country, locality):
    return locality if country_code == 'RU' else f'{country} - {locality}'


def location_entry(place_id, country_code, country, locality):
    return {'id': place_id, 'label': location_label(country_code, country, locality)}


def version(info):
    # The timeline reads the hex byte size from the second field of this stored key.
    return '%x-%x-%x-%x' % (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def open_path(root, path, directory=False):
    parts = path.split('/') if path else []
    if any(not part or part.startswith('.') or '\0' in part for part in parts):
        raise ValueError('invalid path')
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for index, part in enumerate(parts):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if directory or index < len(parts) - 1:
                flags |= os.O_DIRECTORY
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        if not directory and not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('not a file')
        return fd
    except BaseException:
        os.close(fd)
        raise


class Archive:
    def __init__(self, root, cache, ffmpeg):
        self.root, self.cache, self.ffmpeg = root, Path(cache), ffmpeg
        nice = shutil.which('nice')
        self.background_ffmpeg = [nice, '-n', '10', ffmpeg] if nice else [ffmpeg]
        self.device = os.stat(root).st_dev
        self.previews = threading.Lock()
        self.catalog = MediaIndex(self.cache / 'index.sqlite3')
        self.places = None
        gazetteer = self.cache / CATALOG_NAME
        if gazetteer.is_file():
            try:
                self.places = Places(gazetteer)
            except (OSError, sqlite3.Error, TypeError) as error:
                print('Location catalog:', error, file=sys.stderr, flush=True)
        self.scan_requested = threading.Event()
        self.index_ready = threading.Event()
        threading.Thread(target=self.scan, daemon=True).start()
        threading.Thread(target=self.index_media, daemon=True).start()

    def input(self, fd, ext):
        return ['-protocol_whitelist', 'file', '-format_whitelist', DEMUXERS[ext],
                '-max_streams', '32', '-i', FD_PATH % fd]

    def metadata_probe(self, fd, ext):
        return self.background_ffmpeg + ['-nostdin', '-hide_banner',
                                         '-probesize', '1048576', '-analyzeduration', '1000000'] + self.input(fd, ext)

    def index_media(self):
        while True:
            self.index_ready.clear()
            date_task = self.catalog.pending()
            if date_task:
                self.index_date(*date_task)
            location_task = self.catalog.pending_location(self.places.revision) if self.places else None
            if location_task:
                self.index_location(*location_task)
            preview_task = self.catalog.pending_preview()
            if preview_task:
                delay = 0.25 if self.index_preview(*preview_task) else 1
                time.sleep(delay)
            elif not date_task and not location_task:
                self.index_ready.wait(2)

    def index_date(self, path, key):
        try:
            with os.fdopen(open_path(self.root, path), 'rb') as file:
                info = os.fstat(file.fileno())
                if version(info) != key:
                    raise FileNotFoundError()
                ext = extension(path)
                value, source = media_date(
                    file, info.st_size, ext, self.metadata_probe(file.fileno(), ext))
                if version(os.fstat(file.fileno())) != key:
                    raise FileNotFoundError()
        except FileNotFoundError:
            self.scan_requested.set()
            self.catalog.retry_date(path, key, int(time.time()) + SCAN_INTERVAL)
        except (OSError, ValueError, subprocess.SubprocessError):
            self.catalog.retry_date(path, key, int(time.time()) + 300)
        else:
            self.catalog.set_date(path, key, value, source)

    def index_location(self, path, key):
        try:
            with os.fdopen(open_path(self.root, path), 'rb') as file:
                info = os.fstat(file.fileno())
                if version(info) != key:
                    raise FileNotFoundError()
                ext = extension(path)
                coordinates = media_gps(file, info.st_size, ext, self.metadata_probe(file.fileno(), ext))
                if version(os.fstat(file.fileno())) != key:
                    raise FileNotFoundError()
            place = self.places.nearby(*coordinates) if coordinates is not None else None
        except FileNotFoundError:
            self.scan_requested.set()
            self.catalog.retry_location(path, key, int(time.time()) + SCAN_INTERVAL)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            self.catalog.retry_location(path, key, int(time.time()) + 300)
        else:
            self.catalog.set_location(path, key, coordinates or (None, None),
                                      place or (None, None, None, None), self.places.revision)

    def index_preview(self, path, key):
        try:
            with os.fdopen(open_path(self.root, path), 'rb') as file:
                info = os.fstat(file.fileno())
                if version(info) != key:
                    raise FileNotFoundError()
                self.preview(file, info, path, False, extension(path), background=True)
        except FileNotFoundError:
            self.scan_requested.set()
            return False
        except BlockingIOError:
            return False
        except ValueError:
            pass
        except OSError:
            self.catalog.save_preview(path, key, THUMBNAIL_WIDTH, None)
        return True

    @staticmethod
    def child_path(folder, name):
        return folder + '/' + name if folder else name

    def scan(self):
        next_trim = 0
        while True:
            self.scan_requested.clear()
            try:
                if os.stat(self.root).st_dev == self.device:
                    self.scan_tree()
                    if time.monotonic() >= next_trim:
                        self.catalog.trim()
                        next_trim = time.monotonic() + 300
            except OSError as error:
                print('Index scan:', error, file=sys.stderr, flush=True)
            self.scan_requested.wait(SCAN_INTERVAL)

    def scan_tree(self):
        remaining = ['']
        seen = set()
        complete = True
        while remaining:
            folder = remaining.pop()
            try:
                entries = self.entries(folder)
            except FileNotFoundError:
                continue
            except OSError:
                complete = False
                continue
            seen.add(folder)
            snapshots = {}
            for item in entries:
                path = self.child_path(folder, item['name'])
                if item['kind'] == 'folder':
                    remaining.append(path)
                else:
                    snapshots[path] = (item['version'], item['_preview_after'])
            if self.catalog.sync_folder(folder, self.catalog.folder(folder), snapshots):
                self.index_ready.set()
        if complete and '' in seen and os.stat(self.root).st_dev == self.device:
            self.catalog.prune_folders(seen)

    def entries(self, path):
        entries = []
        now = time.time()
        fd = open_path(self.root, path, directory=True)
        try:
            with os.scandir(fd) as listing:
                for item in listing:
                    if item.name.startswith('.') or item.is_symlink():
                        continue
                    try:
                        item.name.encode('utf-8')
                        if item.is_dir(follow_symlinks=False):
                            entries.append({'name': item.name, 'kind': 'folder'})
                            continue
                        ext = extension(item.name)
                        if ext not in PHOTOS and ext not in CONVERT and ext not in VIDEOS:
                            continue
                        info = item.stat(follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode) or not info.st_size:
                            continue
                    except (FileNotFoundError, UnicodeError):
                        continue
                    entries.append({'name': item.name, 'kind': 'video' if ext in VIDEOS else 'photo',
                                    'version': version(info),
                                    '_preview_after': int(min(info.st_ctime, now)) + FILE_SETTLE_SECONDS + 1})
        finally:
            os.close(fd)
        return entries

    def list(self, kind, period, place_id=None):
        if period == 'locations':
            locations = {}
            for key, code, country, locality, path in self.catalog.locations():
                if key not in locations and (kind == 'all' or kind == media_kind(path)):
                    locations[key] = location_entry(key, code, country, locality)
            return {'locations': sorted(locations.values(), key=lambda entry: (entry['label'].casefold(), entry['id'])),
                    'location_configured': self.places is not None}
        items = []
        months = {}
        for path, key, date, ready, location_id, code, country, locality in self.catalog.timeline(period, place_id):
            name = path.rsplit('/', 1)[-1]
            ext = extension(name)
            category = media_kind(name)
            if kind != 'all' and category != kind:
                continue
            if period == 'months':
                months[date[:7] if date else 'undated'] = None
            else:
                label = location_label(code, country, locality) if location_id is not None else None
                items.append({'path': path, 'name': name, 'kind': category, 'version': key,
                              'date': date, 'location_label': label, 'preview_ready': bool(ready), 'convert': ext in CONVERT,
                              'size': int(key.split('-')[1], 16)})
        if period == 'months':
            return {'months': list(months)}
        result = {'items': items}
        if place_id is not None:
            place = self.catalog.location(place_id)
            result['location'] = location_entry(*place) if place else None
        return result

    def preview(self, file, info, path, full, ext, background=False):
        fd = file.fileno()
        width = 1920 if full else THUMBNAIL_WIDTH
        key = version(info)
        cached = self.catalog.preview(path, key, width)
        if cached:
            jpeg, stored_at = cached
            if jpeg is not None:
                return jpeg
            if time.time() - stored_at < PREVIEW_RETRY_SECONDS:
                raise ValueError('preview unavailable')
        if 0 <= time.time() - info.st_ctime < FILE_SETTLE_SECONDS:
            raise BlockingIOError()
        if not self.previews.acquire(blocking=False):
            raise BlockingIOError()
        try:
            cached = self.catalog.preview(path, key, width)
            if cached:
                jpeg, stored_at = cached
                if jpeg is not None:
                    return jpeg
                if time.time() - stored_at < PREVIEW_RETRY_SECONDS:
                    raise ValueError('preview unavailable')
            # Reuse thumbnails already produced by the previous file-based cache.
            legacy_key = hashlib.sha256(('v5:%d:%s:%s' % (width, key, ext)).encode()).hexdigest()
            legacy = self.cache / (legacy_key + '.jpg')
            if legacy.is_file():
                jpeg = legacy.read_bytes()
                if self.catalog.save_preview(path, key, width, jpeg):
                    legacy.unlink(missing_ok=True)
                return jpeg
            dimensions = "scale=w='min(%d,iw)':h='min(%d,ih)':force_original_aspect_ratio=decrease" % (width, width)
            is_video = ext in VIDEOS
            ffmpeg = self.background_ffmpeg if background else [self.ffmpeg]
            command = ffmpeg + ['-nostdin', '-v', 'error', '-y', '-threads', '1', '-filter_threads', '1']
            output = ['-map', '0:V:0' if is_video else '0:v:0', '-frames:v', '1',
                      '-vf', dimensions, '-c:v', 'mjpeg', '-threads', '1', '-q:v', '4',
                      '-f', 'image2pipe', '-']
            input_options = self.input(fd, ext)
            variants = [[]] if not is_video else [
                ['-probesize', '1048576', '-analyzeduration', '1000000', '-skip_frame', 'nokey'],
                [],
            ]
            if ext in ('jpg', 'jpeg') and width == THUMBNAIL_WIDTH:
                edge = jpeg_edge(file)
                if edge >= 4 * width:
                    variants.insert(0, ['-lowres', '2'])
                elif edge >= 2 * width:
                    variants.insert(0, ['-lowres', '1'])
            try:
                deadline = time.monotonic() + 18
                for options in variants:
                    file.seek(0)
                    result = subprocess.run(command + options + input_options + output,
                                            pass_fds=(fd,), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                            timeout=max(0.1, deadline - time.monotonic()))
                    if not result.returncode and result.stdout.startswith(b'\xff\xd8'):
                        break
                else:
                    raise ValueError('empty preview')
                if version(os.fstat(fd)) != key:
                    raise BlockingIOError()
                jpeg = result.stdout
                self.catalog.save_preview(path, key, width, jpeg)
                return jpeg
            except (subprocess.SubprocessError, FileNotFoundError, ValueError):
                self.catalog.save_preview(path, key, width, None)
                raise ValueError('preview unavailable') from None
        finally:
            self.previews.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def setup(self):
        super().setup()
        self.connection.settimeout(25)

    def log_message(self, format, *args):
        if isinstance(args[-1], str) and args[-1].startswith('5') and args[-1] != '503':
            super().log_message(format, *args)

    def send_headers(self, code, content_type, length, cache='no-cache', extra=None):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(length))
        self.send_header('Cache-Control', cache)
        self.send_header('X-Content-Type-Options', 'nosniff')
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def response(self, code, data=b'', content_type='text/plain; charset=utf-8', extra=None):
        self.send_headers(code, content_type, len(data), 'no-store', extra)
        if self.command != 'HEAD' and data:
            self.wfile.write(data)

    def stream(self, file, size, content_type, key, requested_version, ranges=False):
        immutable = requested_version == key
        cache = 'private, max-age=31536000, immutable' if immutable else 'no-cache'
        extra = {'ETag': '"%s"' % key}
        if ranges:
            extra['Accept-Ranges'] = 'bytes'
        if self.headers_map('If-None-Match') in (extra['ETag'], '*'):
            self.send_headers(304, content_type, 0, cache, extra)
            return
        start, end = 0, size - 1
        code = 200
        span = self.headers_map('Range') if ranges else None
        if span and self.headers_map('If-Range') in (None, extra['ETag']):
            match = re.fullmatch(r'bytes=(\d{0,19})-(\d{0,19})', span)
            if match and any(match.groups()) and size:
                left, right = match.groups()
                if left:
                    start = int(left)
                    if right:
                        end = min(end, int(right))
                else:
                    start = max(0, size - int(right))
            else:
                start = size
            if start > end:
                extra['Content-Range'] = 'bytes */%d' % size
                self.response(416, extra=extra)
                return
            code = 206
            extra['Content-Range'] = 'bytes %d-%d/%d' % (start, end, size)
        remaining = end - start + 1
        self.send_headers(code, content_type, remaining, cache, extra)
        if self.command == 'HEAD':
            return
        file.seek(start)
        while remaining:
            block = file.read(min(256 * 1024, remaining))
            if not block:
                self.close_connection = True
                return
            self.wfile.write(block)
            remaining -= len(block)

    def headers_map(self, name):
        return self.headers.get(name)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self.serve()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def serve(self):
        try:
            url = urlsplit(self.path)
            query = parse_qs(url.query, max_num_fields=8)
        except ValueError:
            self.response(400)
            return
        if url.path in STATIC:
            name, content_type = STATIC[url.path]
            data = (Path(__file__).parent / 'web' / name).read_bytes()
            if name == 'index.html':
                data = data.replace(b'{{ROOT_LABEL}}', self.server.root_label)
            self.response(200, data, content_type)
            return
        path = query.get('path', [''])[0]
        archive = self.server.archive
        if url.path == '/api/list':
            kind = query.get('kind', ['all'])[0]
            period = query.get('period', ['all'])[0]
            location = query.get('location', [None])[0]
            if kind not in ('all', 'photo', 'video') or (
                    period not in ('all', 'months', 'undated', 'locations') and
                    not re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', period)) or (
                    location is not None and (period != 'all' or not re.fullmatch(r'[1-9][0-9]{0,9}', location))):
                self.response(400)
                return
            data = json.dumps(archive.list(kind, period, int(location) if location else None),
                              ensure_ascii=False).encode()
            self.response(200, data, 'application/json; charset=utf-8')
            return
        ext = extension(path)
        if url.path not in ('/media', '/thumb', '/photo') or not (
                ext in PHOTOS or ext in VIDEOS or ext in CONVERT):
            self.response(404)
            return
        if (url.path == '/media' and ext in CONVERT) or (url.path == '/photo' and ext not in CONVERT):
            self.response(404)
            return
        try:
            file = os.fdopen(open_path(archive.root, path), 'rb')
        except (OSError, ValueError):
            self.response(404)
            return
        with file:
            info = os.fstat(file.fileno())
            key = version(info)
            requested = query.get('v', [''])[0]
            if requested and requested != key:
                self.response(404)
                return
            if url.path == '/media':
                mime = VIDEOS.get(ext) or ('image/avif' if ext == 'avif' else mimetypes.guess_type(path)[0]) or 'application/octet-stream'
                self.stream(file, info.st_size, mime, key, requested, ranges=True)
                return
            try:
                jpeg = archive.preview(file, info, path, url.path == '/photo', ext)
                self.stream(BytesIO(jpeg), len(jpeg), 'image/jpeg', key, requested)
            except BlockingIOError:
                self.response(503, extra={'Retry-After': '2'})
            except (FileNotFoundError, ValueError):
                self.response(404)


class Server(ThreadingHTTPServer):
    slots = threading.BoundedSemaphore(32)

    def verify_request(self, request, address):
        return ipaddress.ip_address(address[0]) in self.network

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def main():
    parser = argparse.ArgumentParser(description='Serve the Memories media gallery')
    parser.add_argument('--env-file', type=Path)
    parser.add_argument('--root')
    parser.add_argument('--cache')
    parser.add_argument('--ffmpeg')
    parser.add_argument('--host')
    parser.add_argument('--network')
    parser.add_argument('--run-as', type=int)
    parser.add_argument('--port', type=int)
    args = parser.parse_args()
    try:
        config = Configuration(args.env_file)
        host, network, port = config.network(args.host, args.network, args.port, allow_ephemeral=True)
        root = config.absolute('MEMORIES_ROOT', args.root)
        cache = config.absolute('MEMORIES_CACHE', args.cache)
        ffmpeg = config.ffmpeg(args.ffmpeg)
        root_label = config.get('MEMORIES_ROOT_LABEL') or 'Архив'
        run_as = config.get('MEMORIES_RUN_AS', args.run_as)
        if run_as is not None:
            run_as = integer(run_as, 'MEMORIES_RUN_AS', 1)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    with Server((str(host), port), Handler) as server:
        server.network = network
        server.root_label = escape(root_label).encode()
        if run_as is not None:
            os.setgroups([])
            os.setgid(run_as)
            os.setuid(run_as)
        server.archive = Archive(root, cache, ffmpeg)
        print(f'http://{host}:{server.server_port}', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    main()
