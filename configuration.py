"""Configuration shared by the HTTP server and the Entware service."""

import argparse
import ipaddress
import os
from pathlib import Path
import re
import shlex

DEFAULT_ENV_FILE = Path(__file__).resolve().with_name('.env')
KEY = re.compile(r'[A-Za-z_][A-Za-z_0-9]*')


def read_env(path):
    settings = {}
    with path.open(encoding='utf-8') as source:
        for number, line in enumerate(source, 1):
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            key, separator, value = line.partition('=')
            if not separator or not KEY.fullmatch(key.strip()):
                raise ValueError(f'{path}:{number}: expected KEY=value')
            try:
                parts = shlex.split(value, comments=True)
            except ValueError:
                raise ValueError(f'{path}:{number}: invalid quoting') from None
            if len(parts) > 1:
                raise ValueError(f'{path}:{number}: quote values containing spaces')
            settings[key.strip()] = parts[0] if parts else ''
    return settings


class Configuration:
    def __init__(self, filename=None):
        requested = filename or os.environ.get('MEMORIES_ENV_FILE')
        self.path = Path(requested or DEFAULT_ENV_FILE).resolve()
        try:
            self.settings = read_env(self.path)
        except FileNotFoundError:
            if requested:
                raise
            self.settings = {}

    def get(self, key, override=None, default=None):
        return override if override is not None else self.settings.get(key, default)

    def require(self, key, override=None):
        value = self.get(key, override)
        if value is None or value == '':
            raise ValueError(f'set {key} in {self.path}')
        return value

    def absolute(self, key, override=None):
        value = Path(self.require(key, override))
        base = Path.cwd() if override is not None else self.path.parent
        return str((base / value).resolve())

    def network(self, host=None, network=None, port=None, allow_ephemeral=False):
        address = ipaddress.IPv4Address(self.require('MEMORIES_HOST', host))
        subnet = ipaddress.IPv4Network(self.require('MEMORIES_NETWORK', network))
        number = integer(self.require('MEMORIES_PORT', port), 'MEMORIES_PORT', int(not allow_ephemeral), 65535)
        return address, subnet, number

    def ffmpeg(self, override=None):
        command = self.get('MEMORIES_FFMPEG', override, 'ffmpeg')
        if '/' in command and not os.path.isabs(command):
            base = Path.cwd() if override is not None else self.path.parent
            return str(base / command)
        return command or 'ffmpeg'


def integer(value, key, minimum, maximum=None):
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = minimum - 1
    if result < minimum or (maximum is not None and result > maximum):
        bounds = f'{minimum}..{maximum}' if maximum is not None else str(minimum) + ' or higher'
        raise ValueError(f'{key} must be an integer in {bounds}')
    return result


def print_entware_settings(config):
    host, _, port = config.network()
    names = ('ROOT', 'CACHE', 'MOUNTPOINT', 'PID_FILE', 'LOG_FILE')
    values = {name.lower(): config.absolute('MEMORIES_' + name) for name in names}
    values['uid'] = integer(config.require('MEMORIES_RUN_AS'), 'MEMORIES_RUN_AS', 1)
    values['listener'] = f'{host}:{port}'
    if Path(values['root']).resolve() == Path(values['mountpoint']).resolve():
        raise ValueError('MEMORIES_ROOT and MEMORIES_MOUNTPOINT must be different')
    values['mount_field'] = (values['mountpoint'].replace('\\', r'\134').replace(' ', r'\040')
                             .replace('\t', r'\011').replace('\n', r'\012'))
    # The service evaluates fixed variable names with POSIX shell-quoted values.
    for variable, value in values.items():
        print(f'{variable}={shlex.quote(str(value))}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Print checked shell assignments for the Entware service')
    parser.add_argument('--env-file', type=Path, required=True)
    args = parser.parse_args()
    try:
        print_entware_settings(Configuration(args.env_file))
    except (OSError, ValueError) as error:
        parser.error(str(error))
