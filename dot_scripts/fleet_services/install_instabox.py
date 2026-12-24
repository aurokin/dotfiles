#!/usr/bin/env python3
"""Install the pinned native CLI only. No npm hooks, onboarding, auth or skills."""
import argparse
from contextlib import contextmanager
import base64
import hashlib
import io
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile


@contextmanager
def exclusive(target):
    lock = target.with_name('.instabox-install.lock')
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise SystemExit(f'Installer locked: {lock}; check for an active installer before clearing a stale lock')
    try:
        yield
    finally:
        lock.rmdir()


def digest(path):
    if path.is_symlink() or not path.is_file():
        raise SystemExit(f'Not a regular binary: {path}')
    return hashlib.sha256(path.read_bytes()).hexdigest()


def same_dir(left, right):
    # Directory aliases are fine; never dereference a launcher symlink here.
    return Path(os.path.realpath(left)) == Path(os.path.realpath(right))


def check_launcher(target, required=False):
    # PowerShell considers scripts even when PATHEXT does not. Refuse mixed
    # owners rather than guessing precedence; verify the real shell separately.
    extensions = ['']
    if target.suffix == '.exe':
        extensions = ['.ps1', '.exe', '.bat', '.cmd', '.com'] + os.environ.get('PATHEXT', '').split(';')
    for directory in os.get_exec_path():
        for ext in set(extensions):
            path = Path(directory).absolute() / ('instabox' + ext)
            if Path(path.name) == Path(target.name) and same_dir(path.parent, target.parent):
                continue
            if path.is_file() and (ext or os.access(path, os.X_OK)):
                raise SystemExit(f'Competing launcher on PATH: {path}')
    other = shutil.which('instabox')
    if target.is_symlink() or (other and (Path(other).name.lower() != target.name.lower() or not same_dir(Path(other).parent, target.parent))):
        raise SystemExit('Refusing competing launcher or symlink')
    if required and not other:
        raise SystemExit('Installed executable not selected on PATH')


def probe(path, version):
    env = {k: v for k, v in os.environ.items() if not k.startswith('INSTABOX_')}
    env['INSTABOX_NO_UPDATE_CHECK'] = '1'
    text = subprocess.check_output([str(path), '--version'], env=env, text=True, timeout=10)
    # Native builds append +<commit> to the npm release version.
    if not re.fullmatch(r'instabox v?' + re.escape(version) + r'(?:\+[\w.-]+)?', text.strip()):
        raise SystemExit('Unexpected InstaBox version')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='default: plan only')
    parser.add_argument('--replace-sha256', help='allow replacing this exact existing binary only')
    args = parser.parse_args()
    pins = dict(line.split('=', 1) for line in Path(__file__).with_name('versions.env').read_text().splitlines()
                if line.startswith('INSTABOX_'))
    version = pins['INSTABOX_VERSION']
    if not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise SystemExit('Invalid InstaBox version pin')
    system = platform.system().lower()
    arch = {'arm64': 'arm64', 'aarch64': 'arm64', 'x86_64': 'amd64', 'amd64': 'amd64'}.get(platform.machine().lower())
    if system not in ('windows', 'linux', 'darwin') or not arch:
        raise SystemExit('Unsupported platform')
    suffix = '.exe' if system == 'windows' else ''
    member = f'package/cli/instabox-{system}-{arch}{suffix}'
    target = Path.home() / '.local' / 'bin' / ('instabox' + suffix)
    print(f'InstaBox {version}: {member} -> {target}')
    check_launcher(target)
    old = digest(target) if target.exists() else None
    if old:
        print('Existing binary SHA256:', old)
    if not args.apply:
        return
    if not any(same_dir(p, target.parent) for p in os.get_exec_path()):
        raise SystemExit(f'Add {target.parent} to PATH before installation')
    url = f'https://registry.npmjs.org/instabox/-/instabox-{version}.tgz'
    curl = str(Path(os.environ['SystemRoot']) / 'System32' / 'curl.exe') if suffix else 'curl'
    blob = subprocess.check_output([curl, '-q', '-fsS', '--max-time', '90', url])
    if hashlib.sha512(blob).digest() != base64.b64decode(pins['INSTABOX_SHA512'], validate=True):
        raise SystemExit('Package integrity mismatch')
    target.parent.mkdir(parents=True, exist_ok=True)
    with exclusive(target), tempfile.TemporaryDirectory(dir=target.parent, prefix='.instabox-') as temp:
        if target.is_symlink() or (digest(target) if target.exists() else None) != old:
            raise SystemExit('Target changed during staging')
        candidate = Path(temp) / target.name
        with tarfile.open(fileobj=io.BytesIO(blob), mode='r:gz') as archive:
            entry = archive.getmember(member)
            if not entry.isfile():
                raise SystemExit('Expected regular binary')
            stream = archive.extractfile(entry)
            if stream is None:
                raise SystemExit('Missing binary')
            binary = stream.read()
            expected = hashlib.sha256(binary).hexdigest()
            candidate.write_bytes(binary)
        candidate.chmod(0o755)
        if digest(candidate) != expected:
            raise SystemExit('Staged binary differs from archive')
        probe(candidate, version)
        if digest(candidate) != expected:
            raise SystemExit('Staged binary changed during version check')
        check_launcher(target)
        if old is None:
            # Hard link gives atomic first install without clobbering a new owner.
            os.link(candidate, target)
        elif old != expected:
            if args.replace_sha256 != old or target.is_symlink() or digest(target) != old:
                raise SystemExit('Review existing owner and use --replace-sha256 for an upgrade')
            # Prove the filesystem supports hard links before moving an old binary.
            os.link(candidate, Path(temp) / 'link-test')
            # Preserve whatever was actually displaced, even if a non-cooperating
            # updater won the race. Neither promotion nor recovery may clobber it.
            backup = Path(tempfile.mkdtemp(dir=target.parent, prefix='.instabox-rollback-')) / target.name
            print('Rollback:', backup, flush=True)
            os.replace(target, backup)
            try:
                if digest(backup) != old:
                    raise SystemExit('Displaced launcher did not match reviewed digest')
                os.link(candidate, target)
            except BaseException:
                if not os.path.lexists(target):
                    if backup.is_symlink():
                        os.symlink(os.readlink(backup), target)
                    elif not backup.is_dir():
                        os.link(backup, target)
                raise
        # Only execute the verified private candidate. Public PATH can change
        # independently; verify selection, permissions and bytes, not by launch.
        check_launcher(target, required=True)
        if digest(target) != expected:
            raise SystemExit('Installed bytes differ from package')
        print('Verified SHA256:', expected)


if __name__ == '__main__':
    main()
