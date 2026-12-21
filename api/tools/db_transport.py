"""A switchable loopback tunnel for synthetic Postgres connection-loss tests."""

import select
import socket
import socketserver
import threading
from contextlib import contextmanager
from urllib.parse import urlsplit

from owned_db import assert_owner


@contextmanager
def through_fixture_tunnel(connection, dsn):
    assert_owner(connection)
    origin = urlsplit(dsn)
    if origin.hostname != "127.0.0.1" or not origin.port:
        raise ValueError("expected the wrapper's loopback Postgres endpoint")

    class Relay(socketserver.BaseRequestHandler):
        def handle(self):
            tunnel = self.server
            tunnel.attempts += 1
            if not tunnel.online.is_set():
                return
            tunnel.drained.clear()
            try:
                with socket.create_connection(
                    (origin.hostname, origin.port), timeout=2
                ) as upstream:
                    self.request.settimeout(2)
                    while tunnel.online.is_set():
                        readable, _, _ = select.select(
                            [self.request, upstream], [], [], 0.05
                        )
                        for src in readable:
                            data = src.recv(65536)
                            if not data:
                                return
                            dst = upstream if src is self.request else self.request
                            dst.sendall(data)
            except OSError:
                pass
            finally:
                tunnel.drained.set()

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Relay) as tunnel:
        tunnel.attempts = 0
        tunnel.online = threading.Event()
        tunnel.online.set()
        tunnel.drained = threading.Event()
        tunnel.drained.set()
        thread = threading.Thread(target=tunnel.serve_forever)
        thread.start()
        try:
            host = origin.netloc.removesuffix(f":{origin.port}")
            relay_dsn = origin._replace(
                netloc=f"{host}:{tunnel.server_address[1]}"
            ).geturl()
            yield tunnel, relay_dsn
        finally:
            tunnel.online.clear()
            tunnel.shutdown()
            thread.join()
