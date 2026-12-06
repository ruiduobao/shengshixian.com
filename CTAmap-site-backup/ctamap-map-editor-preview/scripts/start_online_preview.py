"""Serve a frozen editor release with an existing private local D1 database."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT.parent.parent / 'CTAmap_在线编辑私有库'
TOOLS = ROOT.parent / '.tmp' / 'cloud-editor-tools'


def ready(origin, route):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            with urlopen(origin + route, timeout=2) as response:
                return json.load(response)
        except OSError:
            time.sleep(.25)
    raise RuntimeError(f'Preview did not become ready at {origin}{route}')


def prepare_release(args, node, wrangler, env):
    builds = args.private / 'releases'
    builds.mkdir(parents=True, exist_ok=True)
    if args.release:
        if not re.fullmatch(r'open-[a-zA-Z0-9_-]+', args.release):
            raise ValueError('Invalid release name')
        release = builds / args.release
        backend = args.private / 'workers' / release.name
        if not (release / 'index.html').is_file() or not (backend / 'wrangler.toml').is_file():
            raise RuntimeError('This release has no frozen frontend and worker pair.')
        return release, backend
    release = Path(tempfile.mkdtemp(prefix='open-', dir=builds))
    backend = args.private / 'workers' / release.name
    backend.mkdir(parents=True)
    subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(ROOT / 'scripts/build_public_preview.py'), str(release)], check=True, cwd=ROOT, env=env)
    worker_source = ROOT / 'worker'
    config = (worker_source / 'wrangler.toml').read_text(encoding='utf-8')
    entry = Path(tomllib.loads(config)['main'])
    subprocess.run([node, str(wrangler), 'deploy', '--dry-run', '--outdir', str(backend/'bundle')], check=True, cwd=worker_source, env=env)
    bundle = backend / 'bundle' / entry.with_suffix('.js').name
    if not bundle.is_file():
        raise RuntimeError('Wrangler produced no executable bundle')
    config = re.sub(r'(?m)^main\s*=.*$', 'main = '+json.dumps('bundle/'+bundle.name), config, count=1)
    shutil.copytree(worker_source/'migrations', backend/'migrations')
    shutil.copyfile(ROOT/'scripts/serve-online-preview.mjs', backend/'serve-online-preview.mjs')
    (backend / 'wrangler.toml').write_text(config, encoding='utf-8')
    print(f'Release prepared: {release.name}', flush=True)
    return release, backend


def start(args):
    args.private = args.private.resolve()
    node = shutil.which('node')
    wrangler = ROOT / 'worker/node_modules/wrangler/bin/wrangler.js'
    state, secret = args.private / 'state', args.private / '本机审核.env'
    if not node or not wrangler.is_file():
        raise RuntimeError('Install the dependencies in the worker directory first.')
    env = {**os.environ, 'WRANGLER_SEND_METRICS': 'false'}
    if args.prepare_only:
        prepare_release(args, node, wrangler, env)
        return
    if not state.is_dir() or not secret.is_file() or (not args.existing_tunnel and not args.cloudflared.is_file()):
        raise RuntimeError('Supply the existing D1 state, private configuration and tunnel executable.')
    ports = (args.worker_port, args.review_port, args.public_port, args.inspector_port)
    if len(set(ports)) != len(ports) or any(not 0 < port < 65536 for port in ports):
        raise ValueError('Four distinct TCP ports are required')
    for port in ports:
        with socket.socket() as probe:
            if probe.connect_ex(('127.0.0.1', port)) == 0:
                raise RuntimeError(f'Port {port} is already serving a process.')
    release, backend = prepare_release(args, node, wrangler, env)
    worker_url = f'http://127.0.0.1:{args.worker_port}'
    public_url = f'http://127.0.0.1:{args.public_port}'
    env.update(WORKER_URL=worker_url, PUBLIC_PORT=str(args.public_port), REVIEW_PORT=str(args.review_port))
    # Migrations and runtime use the same frozen config, D1 binding and persistence path.
    subprocess.run([node, str(wrangler), 'd1', 'migrations', 'apply', 'DB', '--local', '--persist-to', str(state)], cwd=backend, env=env, check=True)
    children = []
    try:
        children.append(subprocess.Popen([node, str(wrangler), 'dev', '--local', '--ip', '127.0.0.1', '--port', str(args.worker_port), '--inspector-port', str(args.inspector_port), '--persist-to', str(state), '--env-file', str(secret), '--var', 'POSTING_MODE:local', '--show-interactive-dev-session=false'], cwd=backend, env=env))
        if not ready(worker_url, '/api/years').get('years'):
            raise RuntimeError('No published baseline years were found in the selected D1 state.')
        children.append(subprocess.Popen([node, str(backend/'serve-online-preview.mjs'), str(release)], cwd=backend, env=env))
        ready(public_url, '/api/config')
        if not args.existing_tunnel:
            children.append(subprocess.Popen([str(args.cloudflared.resolve()), 'tunnel', '--no-autoupdate', '--protocol', 'http2', '--url', public_url], cwd=args.private))
        print(f'{release.name} ready on {public_url}. Review on http://127.0.0.1:{args.review_port}/.', flush=True)
        while all(child.poll() is None for child in children):
            time.sleep(1)
        raise RuntimeError('A preview service exited. See its diagnostic above.')
    except KeyboardInterrupt:
        pass
    finally:
        for child in reversed(children):
            if child.poll() is None:
                if os.name == 'nt':
                    subprocess.run(['taskkill', '/PID', str(child.pid), '/T', '/F'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    child.terminate()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--existing-tunnel', action='store_true', help='Keep the existing tunnel or run only on loopback')
    parser.add_argument('--prepare-only', action='store_true', help='Freeze frontend and Worker without starting listeners or opening D1')
    parser.add_argument('--release', help='Run an already prepared frontend and Worker pair')
    parser.add_argument('--private', type=Path, default=PRIVATE)
    parser.add_argument('--cloudflared', type=Path, default=TOOLS/'cloudflared-2026.12.0/cloudflared.exe')
    parser.add_argument('--worker-port', type=int, default=8796)
    parser.add_argument('--review-port', type=int, default=8797)
    parser.add_argument('--public-port', type=int, default=8798)
    parser.add_argument('--inspector-port', type=int, default=9796)
    start(parser.parse_args())
