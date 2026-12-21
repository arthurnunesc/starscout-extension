"""Issue short-lived TLS credentials in the wrapper's private run directory."""

import ssl
import subprocess
from pathlib import Path


def tls_fixture():
    root = Path("fixture-tls").resolve()
    root.mkdir(mode=0o700)
    ca, cert, key = (root / name for name in ("ca.pem", "server.pem", "server.key"))

    def openssl(*args):
        subprocess.run(
            ["openssl", *map(str, args)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        1,
        "-subj",
        "/CN=StarScout disposable fixture CA",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-keyout",
        root / "ca.key",
        "-out",
        ca,
    )
    openssl(
        "req",
        "-new",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-subj",
        "/CN=StarScout fixture",
        "-keyout",
        key,
        "-out",
        root / "server.csr",
    )
    ext = root / "server.ext"
    ext.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=IP:127.0.0.1,DNS:github.com\n"
    )
    openssl(
        "x509",
        "-req",
        "-days",
        1,
        "-in",
        root / "server.csr",
        "-CA",
        ca,
        "-CAkey",
        root / "ca.key",
        "-CAcreateserial",
        "-extfile",
        ext,
        "-out",
        cert,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return context, ca, cert
