"""Install as /opt/memories/deploy.py on the Entware host."""

import argparse
from contextlib import closing, contextmanager
import fcntl
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4


TAG = re.compile(r'v[0-9]+\.[0-9]+\.[0-9]+')
ORIGIN = 'https://github.com/vicanis/memories.git'
INIT_NAME = 'S88keenetic-media'


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_file(path, data, mode=0o600):
    temporary = path.with_name('.' + path.name + '.new')
    temporary.unlink(missing_ok=True)
    with temporary.open('xb') as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    sync_directory(path.parent)


class Deployment:
    def __init__(self, base):
        self.base = base
        self.env = base / 'shared' / '.env'
        self.state_file = base / 'state.json'
        self.repository = base / 'repository.git'
        self.releases = base / 'releases'
        self.backups = base / 'backups'
        self.current = base / 'current'
        self.init = base.parent / 'etc' / 'init.d' / INIT_NAME
        self.legacy = self.init.with_name('.memories-legacy-init')

    @contextmanager
    def locked(self):
        with (self.base / 'deploy.lock').open('ab') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def read_state(self):
        return json.loads(self.state_file.read_text())

    def save(self, state):
        write_file(self.state_file, (json.dumps(state) + '\n').encode())

    def git(self, *args):
        return subprocess.check_output(
            ['git', '--git-dir', str(self.repository), *args], text=True
        ).strip()

    def prepare(self, tag):
        if not TAG.fullmatch(tag):
            raise ValueError('expected a release tag such as v0.1.0')
        ref = f'refs/tags/{tag}'
        self.git('fetch', '--no-tags', 'origin', f'{ref}:{ref}')
        sha = self.git('rev-parse', '--verify', ref + '^{commit}')
        checkout = self.releases / sha
        if not checkout.exists():
            self.git('worktree', 'add', '--detach', str(checkout), sha)
        self.verify_checkout(checkout, sha)
        if not os.access(checkout / INIT_NAME, os.X_OK):
            raise ValueError(f'release {tag} has no executable {INIT_NAME}')
        subprocess.run(['sh', '-n', str(checkout / INIT_NAME)], check=True)
        return {'tag': tag, 'sha': sha}

    def verify_checkout(self, checkout, sha):
        command = ['git', '-C', str(checkout)]
        head = subprocess.check_output(command + ['rev-parse', 'HEAD'], text=True).strip()
        changes = subprocess.check_output(command + [
            'status', '--porcelain', '--untracked-files=all', '--ignored'
        ])
        if head != sha or changes:
            raise ValueError(f'release checkout has unexpected changes: {checkout}')

    def service(self, release, action):
        env = os.environ.copy()
        env.pop('MEMORIES_ENV_FILE', None)
        if release['sha'] is None:
            script = self.legacy
        else:
            script = self.releases / release['sha'] / INIT_NAME
            env['MEMORIES_ENV_FILE'] = str(self.env)
        return subprocess.run([str(script), action], env=env, check=action != 'status',
                              stdout=subprocess.DEVNULL if action == 'status' else None)

    def point_current(self, release):
        temporary = self.base / '.current.new'
        temporary.unlink(missing_ok=True)
        if release['sha'] is None:
            self.current.unlink(missing_ok=True)
        else:
            temporary.symlink_to(Path('releases') / release['sha'])
            temporary.replace(self.current)
        sync_directory(self.base)

    def settings(self, release, health_host=None):
        namespace = runpy.run_path(str(self.releases / release['sha'] / 'configuration.py'))
        config = namespace['Configuration'](self.env)
        host, network, port = config.network()
        for key in ('ROOT', 'CACHE', 'MOUNTPOINT', 'PID_FILE', 'LOG_FILE'):
            if not Path(config.require('MEMORIES_' + key)).is_absolute():
                raise ValueError(f'MEMORIES_{key} must be absolute in {self.env}')
        ffmpeg = config.ffmpeg()
        configured_ffmpeg = config.get('MEMORIES_FFMPEG', default='ffmpeg')
        if '/' in configured_ffmpeg and not Path(configured_ffmpeg).is_absolute():
            raise ValueError(f'MEMORIES_FFMPEG must be absolute in {self.env}')
        if not shutil.which(ffmpeg):
            raise ValueError(f'FFmpeg is unavailable: {ffmpeg}')
        if not Path(config.absolute('MEMORIES_ROOT')).is_dir():
            raise ValueError('media archive is unavailable')
        subprocess.run([sys.executable, '-B', str(self.releases / release['sha'] / 'configuration.py'),
                        '--env-file', str(self.env)], stdout=subprocess.DEVNULL, check=True)
        address = ipaddress.IPv4Address(health_host or (str(host) if int(host) else '127.0.0.1'))
        if address not in network or (int(host) and address != host):
            raise ValueError('HTTP check needs an address on the configured listener and subnet')
        return Path(config.absolute('MEMORIES_CACHE')) / 'index.sqlite3', (str(address), port)

    def check_http(self, endpoint):
        deadline = time.monotonic() + 15
        while True:
            try:
                with closing(http.client.HTTPConnection(*endpoint, timeout=3)) as connection:
                    connection.request('GET', '/')
                    response = connection.getresponse()
                    if response.status != 200:
                        raise ValueError(f'/ returned HTTP {response.status}')
                    response.read()
                    connection.request('GET', '/api/list')
                    response = connection.getresponse()
                    if response.status != 200:
                        raise ValueError(f'/api/list returned HTTP {response.status}')
                    json.loads(response.read())
                return
            except (OSError, ValueError, http.client.HTTPException) as error:
                if time.monotonic() >= deadline:
                    raise RuntimeError(f'HTTP checks failed: {error}') from error
                time.sleep(1)

    def snapshot(self, database):
        backup = self.backups / uuid4().hex
        backup.mkdir(mode=0o700)
        try:
            if database.exists():
                metadata = database.stat()
                if shutil.disk_usage(backup).free <= metadata.st_size:
                    raise RuntimeError('insufficient space for the SQLite snapshot')
                destination = backup / 'index.sqlite3'
                deadline = time.monotonic() + 300

                def check_deadline(*_):
                    if time.monotonic() >= deadline:
                        raise RuntimeError('SQLite snapshot timed out')

                with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as source:
                    with closing(sqlite3.connect(destination)) as target:
                        source.backup(target, pages=256, progress=check_deadline)
                        target.execute('PRAGMA journal_mode=DELETE')
                os.chown(destination, metadata.st_uid, metadata.st_gid)
                os.chmod(destination, metadata.st_mode & 0o777)
                with destination.open('rb') as stream:
                    os.fsync(stream.fileno())
            sync_directory(backup)
            sync_directory(self.backups)
        except BaseException:
            shutil.rmtree(backup)
            raise
        return backup.name

    def restore(self, database, snapshot):
        backup = self.backups / snapshot
        if not backup.is_dir():
            raise RuntimeError(f'SQLite snapshot is missing: {backup}')
        source = backup / database.name
        temporary = database.with_name('.index.sqlite3.restore')
        temporary.unlink(missing_ok=True)
        # The service is stopped and the durable snapshot can be restored again.
        # Reclaim space from the failed release before copying a potentially large index.
        for suffix in ('-wal', '-shm', '-journal', ''):
            database.with_name(database.name + suffix).unlink(missing_ok=True)
        if source.exists():
            metadata = source.stat()
            with source.open('rb') as original, temporary.open('xb') as destination:
                os.fchown(destination.fileno(), metadata.st_uid, metadata.st_gid)
                os.fchmod(destination.fileno(), metadata.st_mode & 0o777)
                shutil.copyfileobj(original, destination)
                destination.flush()
                os.fsync(destination.fileno())
            temporary.replace(database)
        if database.parent.is_dir():
            sync_directory(database.parent)

    def recover(self, state):
        pending = state.get('pending')
        if not pending:
            return
        old = state['active']
        print(f"Restoring {old['tag']}", file=sys.stderr, flush=True)
        if pending['old_stopped']:
            # Releases share the same PID file and mount. Recover using the
            # confirmed script even when the rejected script cannot run.
            self.service(old, 'stop')
            self.restore(Path(pending['database']), pending['snapshot'])
        self.point_current(old)
        self.service(old, 'start')
        del state['pending']
        self.save(state)
        self.discard_snapshot(pending['snapshot'])

    def discard_snapshot(self, name):
        if name:
            try:
                shutil.rmtree(self.backups / name)
            except OSError as error:
                print(f'Could not remove obsolete snapshot {name}: {error}', file=sys.stderr)

    def switch(self, state, candidate, database, endpoint, restore_snapshot=None):
        old = state['active']
        obsolete = state.get('previous')
        retained = obsolete['snapshot'] if obsolete else None
        for entry in self.backups.iterdir():
            if re.fullmatch(r'[0-9a-f]{32}', entry.name) and entry.name != retained:
                self.discard_snapshot(entry.name)
        snapshot = self.snapshot(database)
        pending = {
            'database': str(database), 'snapshot': snapshot, 'old_stopped': False,
        }
        self.save({**state, 'pending': pending})
        try:
            self.service(old, 'stop')
            pending['old_stopped'] = True
            self.save({**state, 'pending': pending})
            if restore_snapshot:
                self.restore(database, restore_snapshot)
            self.service(candidate, 'start')
            self.check_http(endpoint)
            self.point_current(candidate)
            previous = None if restore_snapshot else {
                'release': old, 'snapshot': snapshot, 'database': str(database),
            }
            self.save({**state, 'active': candidate, 'previous': previous})
        except (Exception, KeyboardInterrupt):
            self.recover(self.read_state())
            raise
        if obsolete:
            self.discard_snapshot(obsolete['snapshot'])
        if restore_snapshot:
            self.discard_snapshot(snapshot)
        print(candidate['tag'], candidate['sha'] or '(original installation)')

    def bootstrap(self, options):
        if not self.env.is_file():
            raise ValueError(f'prepare {self.env} before bootstrap')
        for directory in (self.releases, self.backups):
            directory.mkdir(mode=0o700 if directory == self.backups else 0o755, exist_ok=True)
        if not self.repository.is_dir():
            subprocess.run(['git', 'init', '--bare', str(self.repository)], check=True)
        version = re.search(r'\b(\d+)\.(\d+)', self.git('version'))
        if version is None or tuple(map(int, version.groups())) < (2, 20):
            raise ValueError('Git 2.20 or newer is required')
        if not self.git('remote'):
            self.git('remote', 'add', 'origin', options.origin)
        elif self.git('remote', 'get-url', 'origin') != options.origin:
            raise ValueError('configured origin differs from the supplied origin')
        candidate = self.prepare(options.tag)
        database, endpoint = self.settings(candidate, options.health_host)
        if self.state_file.exists():
            state = self.read_state()
            if state['active']['sha'] is not None:
                raise ValueError('installation already managed; use deploy')
            self.recover(state)
        else:
            if not self.init.is_file():
                raise ValueError(f'original Entware script is missing: {self.init}')
            if not self.legacy.is_file():
                if self.init.is_symlink():
                    self.legacy.symlink_to(os.readlink(self.init))
                    sync_directory(self.init.parent)
                else:
                    write_file(self.legacy, self.init.read_bytes(), self.init.stat().st_mode & 0o777)
            state = {'active': {'tag': 'legacy', 'sha': None}, 'previous': None}
        state['health_host'] = options.health_host
        self.save(state)
        launcher = (f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -B '
                    f'{shlex.quote(str(Path(__file__).resolve()))} service "$@"\n')
        write_file(self.init, launcher.encode(), mode=0o755)
        self.switch(state, candidate, database, endpoint)

    def run(self, options):
        with self.locked():
            if options.command == 'bootstrap':
                self.bootstrap(options)
                return 0
            state = self.read_state()
            self.recover(state)
            active = state['active']
            if options.command in ('status', 'service'):
                action = 'status' if options.command == 'status' else options.action
                result = self.service(active, action)
                if action == 'status':
                    print(active['tag'], active['sha'] or '(original installation)',
                          'running' if result.returncode == 0 else 'stopped')
                return result.returncode
            if options.command == 'deploy':
                candidate = self.prepare(options.tag)
                if candidate == active:
                    print(active['tag'], active['sha'], 'already active')
                    return 0
                database, endpoint = self.settings(candidate, state['health_host'])
                self.switch(state, candidate, database, endpoint)
            else:
                previous = state['previous']
                if previous is None:
                    raise ValueError('no previous release to restore')
                candidate = previous['release']
                if candidate['sha'] is not None:
                    self.verify_checkout(self.releases / candidate['sha'], candidate['sha'])
                database, endpoint = self.settings(
                    candidate if candidate['sha'] else active, state['health_host']
                )
                if str(database) != previous['database']:
                    raise ValueError('cache path changed since the previous deployment')
                self.switch(state, candidate, database, endpoint, previous['snapshot'])
        return 0


def main():
    os.environ['PATH'] = '/opt/bin:/opt/sbin:' + os.environ.get('PATH', os.defpath)
    os.environ['GIT_TERMINAL_PROMPT'] = '0'
    os.umask(0o022)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    bootstrap = commands.add_parser('bootstrap')
    bootstrap.add_argument('tag')
    bootstrap.add_argument('--origin', default=ORIGIN)
    bootstrap.add_argument('--health-host')
    commands.add_parser('deploy').add_argument('tag')
    commands.add_parser('status')
    commands.add_parser('rollback')
    commands.add_parser('service').add_argument(
        'action', choices=('start', 'stop', 'restart', 'status', 'check')
    )
    try:
        return Deployment(Path(__file__).resolve().parent).run(parser.parse_args())
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f'Memories: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
