"""Capture or verify synthetic wire fixtures. Requires an owned disposable DB."""
import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / 'api/tests/fixtures/wire.json'
sys.path.insert(0, str(ROOT / 'backend/src'))
from starscout_api.persistence.postgres.schema import SCHEMA_SQL  # noqa: E402

# Each scenario gets a clean seed. Cases are independent except limiter steps.
CASES = [
    ('health', 'GET', '/health', {}),
    ('fresh', 'GET', '/repos/Owner/fresh/star-integrity', {}),
    ('missing', 'GET', '/repos/Owner/missing/star-integrity', {}),
    ('case_sensitive', 'GET', '/repos/owner/fresh/star-integrity', {}),
    ('cold', 'GET', '/repos/Owner/cold/star-integrity', {}),
    ('stale', 'GET', '/repos/Owner/stale/star-integrity', {}),
    *[(f'github_{code}', 'GET', f'/repos/Owner/status{code}/star-integrity', {}) for code in (404, 403, 429, 500)],
    ('invalid_github_payload', 'GET', '/repos/Owner/invalidpayload/star-integrity', {}),
    ('mismatch', 'GET', '/repos/Owner/mismatch/star-integrity', {}),
    ('zero', 'GET', '/repos/Owner/zero/star-integrity', {}),
    *[(f'round_{n}_{d}', 'GET', f'/repos/Owner/round{n}x{d}/star-integrity', {}) for n, d in ((1, 32), (1, 160), (1000000000, 3))],
    ('owner_invalid', 'GET', '/repos/bad%20owner/repo/star-integrity', {}),
    ('owner_long', 'GET', '/repos/' + 'a' * 40 + '/repo/star-integrity', {}),
    ('repo_invalid', 'GET', '/repos/Owner/bad%20repo/star-integrity', {}),
    ('repo_long', 'GET', '/repos/Owner/' + 'a' * 101 + '/star-integrity', {}),
    ('preflight_allowed', 'OPTIONS', '/repos/Owner/fresh/star-integrity', {'Origin': 'https://github.com', 'Access-Control-Request-Method': 'GET', 'Access-Control-Request-Headers': 'content-type'}),
    ('preflight_denied', 'OPTIONS', '/repos/Owner/fresh/star-integrity', {'Origin': 'https://evil.example', 'Access-Control-Request-Method': 'GET'}),
    ('cors_get', 'GET', '/health', {'Origin': 'https://github.com'}),
    ('not_found', 'GET', '/missing', {}),
    ('method', 'POST', '/health', {}),
    ('head', 'HEAD', '/health', {}),
    ('slash', 'GET', '/health/', {}),
    ('encoded', 'GET', '/repos/%4Fwner/fresh/star-integrity', {}),
    ('encoded_slash', 'GET', '/repos/Owner%2Ffresh/star-integrity', {}),
    ('openapi', 'GET', '/openapi.json', {}),
    ('docs', 'GET', '/docs', {}),
    ('redoc', 'GET', '/redoc', {}),
]


def owned_connection():
    dsn = os.environ.get('STARSCOUT_DATABASE_URL')
    name = os.environ.get('TEST_POSTGRES_DB')
    identity = os.environ.get('TEST_POSTGRES_IDENTITY')
    if not all((dsn, name, identity)):
        raise RuntimeError('STARSCOUT_DATABASE_URL, TEST_POSTGRES_DB and TEST_POSTGRES_IDENTITY are required')
    conn = psycopg.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT current_database()')
            if cur.fetchone()[0] != name:
                raise RuntimeError('test database name mismatch')
            cur.execute('SELECT identity FROM public.starscout_test_owner')
            if cur.fetchall() != [(identity,)]:
                raise RuntimeError('test database identity mismatch')
        return conn
    except BaseException:
        conn.close()
        raise


def seed():
    with owned_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)
            cur.execute('DELETE FROM github_repo_cache')
            cur.execute('DELETE FROM repo_aggregates')
            repos = ['fresh', 'cold', 'stale', 'status404', 'status403', 'status429', 'status500', 'invalidpayload', 'mismatch', 'zero', 'round1x32', 'round1x160', 'round1000000000x3']
            for repo in repos:
                count = 25
                if repo == 'zero': count = 0
                if repo.startswith('round'): count = int(repo[5:].split('x')[0])
                cur.execute('INSERT INTO repo_aggregates VALUES (%s,%s,%s,%s,%s,%s)',
                            ('Owner/' + repo, count, 20, 10, 5, '2025-01-01'))
            for repo, stars, age in [('fresh', 100, '0 seconds'), ('stale', 10, '2 hours'), ('mismatch', 10, '0 seconds'), ('zero', 0, '0 seconds'), ('round1x32', 32, '0 seconds'), ('round1x160', 160, '0 seconds'), ('round1000000000x3', 3, '0 seconds')]:
                cur.execute("INSERT INTO github_repo_cache VALUES (%s,%s,%s,%s,%s,now() - %s::interval)",
                            ('Owner/' + repo, 'Canonical/' + repo, 12345678901, 'node', stars, age))


class Stub(BaseHTTPRequestHandler):
    calls = []
    def log_message(self, *args): pass
    def do_GET(self):
        self.server.calls.append(self.path)
        repo = self.path.rsplit('/', 1)[-1]
        status = int(repo[6:]) if repo.startswith('status') else 200
        body = json.dumps({'full_name': 'Canonical/' + repo, 'id': 12345678901, 'node_id': 'node', 'stargazers_count': 100}).encode()
        if repo == 'invalidpayload':
            body = b'{'
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@contextmanager
def server(command, env, port):
    process = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError('server exited: ' + process.stderr.read().decode(errors='replace'))
            try:
                response = httpx.get(f'http://127.0.0.1:{port}/health', timeout=0.2, trust_env=False)
                if response.status_code == 200: break
            except httpx.TransportError:
                pass
            time.sleep(0.05)
        else: raise RuntimeError('server did not start')
        yield
    finally:
        process.terminate()
        try: process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill(); process.wait()
        process.stderr.close()


def wire(response, port):
    headers = {}
    for name in ('cache-control', 'content-type', 'access-control-allow-origin', 'access-control-allow-methods', 'access-control-allow-headers', 'access-control-allow-credentials', 'access-control-max-age', 'vary', 'allow', 'location', 'retry-after'):
        if name in response.headers:
            value = response.headers[name].replace(f'127.0.0.1:{port}', '127.0.0.1:<PORT>')
            if name == 'retry-after':
                if not value.isdigit() or int(value) < 1: raise AssertionError('invalid Retry-After')
                value = '<positive-integer>'
            headers[name] = value
    body = response.text
    if 'application/json' in response.headers.get('content-type', '') and body:
        body = response.json()
    # Docs contain a CDN script and dynamic whitespace, but their existence is the contract.
    elif response.request.url.path in ('/docs', '/redoc') and response.status_code == 200:
        body = '<html>'
    return {'status': response.status_code, 'headers': headers, 'body': body}


def run(binary=None):
    seed()
    stub = ThreadingHTTPServer(('127.0.0.1', 0), Stub)
    stub.calls = []
    thread = threading.Thread(target=stub.serve_forever, daemon=True)
    thread.start()
    port = free_port()
    env = os.environ.copy()
    env.update(STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE='0', STARSCOUT_GITHUB_TOKEN='', STARSCOUT_ENABLE_DOCS='true', STARSCOUT_GITHUB_BASE_URL=f'http://127.0.0.1:{stub.server_port}', STARSCOUT_HOST='127.0.0.1', STARSCOUT_PORT=str(port))
    command = [str(binary)] if binary else [sys.executable, str(ROOT / 'api/tools/reference.py'), '--port', str(port), '--github', env['STARSCOUT_GITHUB_BASE_URL']]
    result = {}
    try:
        with server(command, env, port), httpx.Client(base_url=f'http://127.0.0.1:{port}', follow_redirects=False, trust_env=False, timeout=15) as client:
            for name, method, path, headers in CASES:
                before = len(stub.calls)
                response = client.request(method, path, headers=headers)
                result[name] = wire(response, port)
                result[name]['github_calls'] = stub.calls[before:]
        # Verify persistent cache under the aggregate key after cold and stale lookups.
        with owned_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT repo, canonical_full_name, github_repo_id, github_node_id, stargazers_count FROM github_repo_cache WHERE repo IN ('Owner/cold','Owner/stale') ORDER BY repo")
            result['cache_writes'] = [list(row) for row in cur.fetchall()]
            cur.execute("SELECT repo FROM github_repo_cache WHERE repo IN ('Owner/missing', 'owner/fresh', 'Owner/invalidpayload')")
            result['unexpected_cache_writes'] = [list(row) for row in cur.fetchall()]
        env['STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE'] = '1'
        with server(command, env, port), httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False) as client:
            result['limiter_unmatched'] = wire(client.get('/unmatched/star-integrity'), port)
            result['limiter_rejected'] = wire(client.get('/repos/Owner/fresh/star-integrity', headers={'Origin': 'https://github.com'}), port)
        env['STARSCOUT_ENABLE_DOCS'] = 'false'
        env['STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE'] = '0'
        with server(command, env, port), httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False) as client:
            for path in ('docs', 'redoc', 'openapi.json'):
                result['disabled_' + path] = wire(client.get('/' + path), port)
    finally:
        stub.shutdown(); thread.join(); stub.server_close()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['reference', 'all'])
    parser.add_argument('--capture', action='store_true')
    parser.add_argument('--rust', type=Path)
    args = parser.parse_args()
    if args.capture and args.mode != 'reference': parser.error('--capture requires reference mode')
    if args.mode == 'all' and not args.rust: parser.error('all requires --rust')
    if args.rust and not args.rust.is_absolute(): args.rust = args.rust.resolve()
    actual = run()
    if args.capture:
        if FIXTURE.exists(): raise RuntimeError('fixture already exists; remove deliberately before recapture')
        FIXTURE.write_text(json.dumps(actual, indent=2, sort_keys=True) + '\n')
        print('captured', FIXTURE)
        return
    expected = json.loads(FIXTURE.read_text())
    if actual != expected:
        raise AssertionError('Python reference differs from fixed fixtures:\n' + json.dumps({'expected': expected, 'actual': actual}, indent=2))
    if args.mode == 'all':
        actual = run(args.rust)
        # The new CORS guarantee intentionally adds headers to limiter errors.
        if actual['limiter_rejected']['headers'].get('access-control-allow-origin') != 'https://github.com':
            raise AssertionError('Rust 429 must include allowed-origin CORS')
        actual['limiter_rejected']['headers'].pop('access-control-allow-origin', None)
        actual['limiter_rejected']['headers'].pop('vary', None)
        # Invalid upstream JSON is intentionally mapped to the existing fallback.
        fallback = json.loads(json.dumps(expected['github_500']))
        fallback['body']['repo'] = 'Owner/invalidpayload'
        fallback['github_calls'] = ['/repos/Owner/invalidpayload']
        expected['invalid_github_payload'] = fallback
        if actual != expected:
            raise AssertionError('Rust differs from fixed fixtures:\n' + json.dumps({'expected': expected, 'actual': actual}, indent=2))
    print('fixture verification passed:', args.mode)


if __name__ == '__main__': main()
