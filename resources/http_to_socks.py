"""HTTP(S) proxy -> FastABC SOCKS5.

Default: 127.0.0.1:7890 -> 127.0.0.1:51081
Ports can be overridden:
  python http_to_socks.py --listen 7890 --socks 51081
"""
from __future__ import annotations

import argparse
import select
import socket
import struct
import threading

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 7890
SOCKS_HOST = "127.0.0.1"
SOCKS_PORT = 51081
BUF = 65536


def socks5_connect(host: str, port: int, timeout: float = 15) -> socket.socket:
    s = socket.create_connection((SOCKS_HOST, SOCKS_PORT), timeout)
    s.sendall(b"\x05\x01\x00")
    greet = s.recv(16)
    if len(greet) < 2 or greet[0] != 5:
        s.close()
        raise OSError("socks greeting failed")
    hb = host.encode("idna")
    if len(hb) > 255:
        s.close()
        raise OSError("host too long")
    req = b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + struct.pack("!H", port)
    s.sendall(req)
    rep = s.recv(32)
    if len(rep) < 2 or rep[0] != 5 or rep[1] != 0:
        s.close()
        raise OSError("socks connect failed")
    s.settimeout(None)
    return s


def pipe(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            r, _, _ = select.select([a, b], [], [], 300)
            if not r:
                break
            for src in r:
                dst = b if src is a else a
                data = src.recv(BUF)
                if not data:
                    return
                dst.sendall(data)
    except OSError:
        pass
    finally:
        for x in (a, b):
            try:
                x.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                x.close()
            except OSError:
                pass


def handle(c: socket.socket) -> None:
    c.settimeout(20)
    try:
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 65536:
            chunk = c.recv(4096)
            if not chunk:
                c.close()
                return
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        if not lines:
            c.close()
            return
        method, target, *_ = lines[0].decode("latin1", "replace").split(" ")
        method = method.upper()
        if method == "CONNECT":
            host, port_s = target.rsplit(":", 1)
            port = int(port_s)
            remote = socks5_connect(host, port)
            c.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                remote.sendall(rest)
            c.settimeout(None)
            pipe(c, remote)
            return
        # plain HTTP
        if target.startswith("http://"):
            without = target[7:]
            hostport, _, path = without.partition("/")
            path = "/" + path
            if ":" in hostport:
                host, port_s = hostport.rsplit(":", 1)
                port = int(port_s)
            else:
                host, port = hostport, 80
        else:
            host = "localhost"
            port = 80
            path = target
            for line in lines[1:]:
                if line.lower().startswith(b"host:"):
                    hv = line.split(b":", 1)[1].strip().decode("latin1")
                    if ":" in hv:
                        host, port_s = hv.rsplit(":", 1)
                        port = int(port_s)
                    else:
                        host, port = hv, 80
                    break
        remote = socks5_connect(host, port)
        first = f"{method} {path} HTTP/1.1".encode("latin1")
        remote.sendall(first + b"\r\n" + b"\r\n".join(lines[1:]) + b"\r\n\r\n" + rest)
        c.settimeout(None)
        pipe(c, remote)
    except Exception:
        try:
            c.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        except OSError:
            pass
        try:
            c.close()
        except OSError:
            pass


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="HTTP proxy to FastABC SOCKS5")
    ap.add_argument("--listen", type=int, default=7890)
    ap.add_argument("--socks", type=int, default=51081)
    return ap.parse_args()


def main() -> None:
    global LISTEN_PORT, SOCKS_PORT
    args = parse_args()
    LISTEN_PORT = int(args.listen)
    SOCKS_PORT = int(args.socks)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((LISTEN_HOST, LISTEN_PORT))
    srv.listen(128)
    while True:
        c, _ = srv.accept()
        t = threading.Thread(target=handle, args=(c,), daemon=True)
        t.start()


if __name__ == "__main__":
    main()
