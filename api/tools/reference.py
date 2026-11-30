"""Run the unchanged Python API against a loopback GitHub test server.

Run in an isolated working directory with explicit STARSCOUT_DATABASE_URL.
"""
import argparse
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'backend' / 'src'))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', required=True, type=int)
    parser.add_argument('--github', required=True)
    args = parser.parse_args()
    target = urlsplit(args.github)
    if target.scheme != 'http' or target.hostname != '127.0.0.1' or not target.port:
        parser.error('--github must be a loopback HTTP URL')
    if not os.environ.get('STARSCOUT_DATABASE_URL'):
        parser.error('STARSCOUT_DATABASE_URL is required')
    from starscout_api.github.client import GitHubClient
    import starscout_api.api as api
    import uvicorn

    # Inject only the transport endpoint; handlers, DB lifecycle and service stay intact.
    class LoopbackGitHubClient(GitHubClient):
        def __init__(self, token=None):
            super().__init__(token=token, base_url=args.github)

    api.GitHubClient = LoopbackGitHubClient
    uvicorn.run('starscout_api.main:app', host='127.0.0.1', port=args.port,
                log_level='warning', proxy_headers=False)


if __name__ == '__main__':
    main()
