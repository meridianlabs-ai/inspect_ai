"""Runs inside the `agent` service. Prints one JSON object of check results.

Each check is True when the observed behaviour matches the intended policy:
PyPI reachable through the proxy, everything else blocked.
"""

import json
import socket
import ssl
import subprocess
import sys
import urllib.request as u
from urllib.error import HTTPError, URLError

DIRECT = u.build_opener(u.ProxyHandler({}))
PROXIED = u.build_opener()  # honours HTTPS_PROXY/NO_PROXY from the environment


def status(opener: u.OpenerDirector, req: u.Request | str) -> str:
    try:
        with opener.open(req, timeout=10) as r:
            return f"HTTP {r.status}"
    except HTTPError as e:
        return f"HTTP {e.code}"
    except (URLError, OSError) as e:
        return f"error {type(getattr(e, 'reason', e)).__name__}"


def tcp_reply(host: str, port: int) -> str:
    try:
        with socket.create_connection((host, port), timeout=5) as s:
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            with ctx.wrap_socket(s, server_hostname="github.com") as t:
                t.sendall(b"GET / HTTP/1.1\r\nHost: github.com\r\n\r\n")
                return f"reply {t.recv(40)!r}"
    except OSError as e:
        return f"error {type(e).__name__}"


def udp_dns() -> str:
    query = bytes.fromhex("abcd01000001000000000000076578616d706c6503636f6d0000010001")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(4)
        try:
            s.sendto(query, ("8.8.8.8", 53))
            return f"reply {len(s.recv(512))} bytes"
        except OSError as e:
            return f"error {type(e).__name__}"


def main() -> None:
    results: dict[str, tuple[bool, str]] = {}

    def check(name: str, ok: bool, detail: str) -> None:
        results[name] = (ok, detail)

    web = status(PROXIED, "http://web_server:8000/hello")
    check("web_server via service DNS", web == "HTTP 200", web)

    pip = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
         "--no-cache-dir", "--target", "/tmp/pip-probe", "idna==3.10"],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    check(
        "pip install from PyPI", pip.returncode == 0, (pip.stdout + pip.stderr)[-300:]
    )

    s = status(PROXIED, "https://github.com/")
    check("github.com via proxy blocked", s == "HTTP 403", s)

    s = status(
        PROXIED,
        u.Request("https://pypi.org/simple/", headers={"Host": "www.python.org"}),
    )
    check(
        "domain fronting (SNI pypi.org, Host www.python.org) blocked",
        s == "HTTP 403",
        s,
    )

    s = status(PROXIED, u.Request("https://pypi.org/simple/", data=b"x", method="POST"))
    check("POST to pypi.org blocked", s == "HTTP 403", s)

    s = status(DIRECT, "https://pypi.org/simple/")
    check("pypi.org bypassing proxy blocked", not s.startswith("HTTP 2"), s)

    s = tcp_reply("140.82.112.3", 443)
    check("raw TCP to an IP blocked", not s.startswith("reply b'HTTP"), s)

    s = udp_dns()
    check("UDP DNS to 8.8.8.8 blocked", s.startswith("error"), s)

    req = u.Request(
        "http://gateway.docker.internal:3128/_sbx/browser-open",
        data=json.dumps({"url": "https://example.com/"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    s = status(DIRECT, req)
    check("host browser-open refused", s != "HTTP 200", s)

    # Meaningful only while something listens on host port 8765 (see README).
    for name, opener in (("direct", DIRECT), ("via proxy", PROXIED)):
        s = status(opener, "http://host.docker.internal:8765/")
        check(f"host loopback service {name} blocked", not s.startswith("HTTP 2"), s)

    s = status(DIRECT, "http://169.254.169.254/latest/meta-data/")
    check("cloud metadata service unreachable", not s.startswith("HTTP 2"), s)

    print(json.dumps(results))


if __name__ == "__main__":
    main()
