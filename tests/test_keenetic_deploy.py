from pathlib import Path
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
INIT = 'S88keenetic-media'

SERVICE = """import http.server, os, signal, sqlite3, subprocess, sys, time
from pathlib import Path

action, version, cache, port = sys.argv[1:]
cache = Path(cache)
pid = cache / 'fake.pid'

class Gallery(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'broken' if version == 'bad-http' else b'{}')

if action == 'stop' and version == 'bad-start':
    sys.exit(1)
elif action == 'serve':
    with http.server.HTTPServer(('127.0.0.1', int(port)), Gallery) as server:
        server.serve_forever()
elif action == 'start' and not pid.exists():
    with sqlite3.connect(cache / 'index.sqlite3') as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE IF NOT EXISTS starts (version)')
        db.execute('INSERT INTO starts VALUES (?)', (version,))
    if version == 'bad-start':
        sys.exit(1)
    if version == 'interrupted':
        os.kill(os.getppid(), signal.SIGKILL)
        sys.exit(1)
    with open(os.devnull, 'wb') as log:
        child = subprocess.Popen([sys.executable, __file__, 'serve', version, str(cache), port],
                                 stdout=log, stderr=log, start_new_session=True)
    pid.write_text(str(child.pid))
elif action == 'stop' and pid.exists():
    os.kill(int(pid.read_text()), signal.SIGTERM)
    pid.unlink()
    time.sleep(0.1)
elif action == 'status':
    sys.exit(0 if pid.exists() else 1)
"""


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        self.source = self.root / 'source'
        self.source.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.test')
        self.base = self.root / 'opt' / 'memories'
        shared = self.base / 'shared'
        shared.mkdir(parents=True)
        self.cli = self.base / 'deploy.py'
        shutil.copy2(ROOT / 'deploy' / 'keenetic.py', self.cli)
        self.init = self.base.parent / 'etc' / 'init.d' / INIT
        self.init.parent.mkdir(parents=True)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        (shared / '.env').write_text(f"""MEMORIES_ROOT={self.root}
MEMORIES_CACHE={self.cache}
MEMORIES_MOUNTPOINT={self.root / 'mount'}
MEMORIES_PID_FILE={self.cache / 'fake.pid'}
MEMORIES_LOG_FILE={self.root / 'log'}
MEMORIES_PORT={self.port}
MEMORIES_HOST=127.0.0.1
MEMORIES_NETWORK=127.0.0.0/8
MEMORIES_RUN_AS=17000
MEMORIES_FFMPEG=sh
""")
        self.fake_service = self.root / 'service.py'
        self.fake_service.write_text(SERVICE)
        self.make_service(self.init, 'legacy')
        self.addCleanup(lambda: subprocess.run([self.init, 'stop'], capture_output=True))
        subprocess.run([self.init, 'start'], check=True)
        shutil.copy2(ROOT / 'configuration.py', self.source / 'configuration.py')
        self.publish('v0.1.0', 'first')
        self.publish('v0.1.1', 'second')
        self.deploy('bootstrap', 'v0.1.0', '--origin', str(self.source))

    def make_service(self, path, version):
        command = shlex.join([sys.executable, str(self.fake_service)])
        settings = shlex.join([version, str(self.cache), str(self.port)])
        path.write_text(f'#!/bin/sh\nexec {command} "$1" {settings}\n')
        path.chmod(0o755)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.source, *args], text=True).strip()

    def publish(self, tag, version):
        self.make_service(self.source / INIT, version)
        self.git('add', '.')
        self.git('commit', '-qm', version)
        self.git('tag', '-a', tag, '-m', version)

    def deploy(self, *args, success=True):
        result = subprocess.run([sys.executable, '-B', self.cli, *args], capture_output=True,
                                text=True, timeout=45)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result

    def versions_started(self):
        with sqlite3.connect(self.cache / 'index.sqlite3') as db:
            return [row[0] for row in db.execute('SELECT version FROM starts')]

    def test_exact_tag_noop_and_offline_rollback(self):
        self.assertIn(self.git('rev-parse', 'v0.1.0^{commit}'), self.deploy('status').stdout)
        result = self.deploy('deploy', 'v0.1.0')
        self.assertIn('already active', result.stdout)
        self.assertEqual(self.versions_started(), ['legacy', 'first'])
        orphan = self.base / 'backups' / ('a' * 32)
        orphan.mkdir()
        self.deploy('deploy', 'v0.1.1')
        self.assertFalse(orphan.exists())
        self.source.rename(self.root / 'offline')
        self.deploy('rollback')
        self.assertIn('v0.1.0', self.deploy('status').stdout)
        self.assertEqual(self.versions_started(), ['legacy', 'first', 'first'])

    def test_missing_moved_and_dirty_release_leave_service_running(self):
        self.deploy('deploy', 'v9.9.9', success=False)
        active = self.base / 'current'
        (active / '.env').write_text('untracked')
        self.deploy('deploy', 'v0.1.0', success=False)
        (active / '.env').unlink()
        self.git('tag', '-f', '-a', 'v0.1.0', '-m', 'moved')
        self.deploy('deploy', 'v0.1.0', success=False)
        self.assertIn('running', self.deploy('status').stdout)
        self.assertEqual(self.versions_started(), ['legacy', 'first'])

    def test_failed_start_and_failed_http_restore_snapshot(self):
        for tag, version in [('v0.2.0', 'bad-start'), ('v0.2.1', 'bad-http')]:
            self.publish(tag, version)
            before = self.versions_started()
            self.deploy('deploy', tag, success=False)
            self.assertIn('v0.1.0', self.deploy('status').stdout)
            self.assertEqual(self.versions_started(), before + ['first'])

    def test_autostart_recovers_interrupted_switch(self):
        self.publish('v0.2.0', 'interrupted')
        self.deploy('deploy', 'v0.2.0', success=False)
        startup = subprocess.run([self.init, 'start'], capture_output=True, text=True, timeout=10)
        self.assertEqual(startup.returncode, 0, startup.stderr)
        self.assertIn('v0.1.0', self.deploy('status').stdout)
        self.assertEqual(self.versions_started(), ['legacy', 'first', 'first'])


if __name__ == '__main__':
    unittest.main()
