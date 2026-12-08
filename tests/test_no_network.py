"""A13: with NO_NETWORK=1 the test suite cannot open connections to non-loopback addresses.

Seam: `tests.conftest.block_network(monkeypatch)` installs the guard (patches `socket.socket.connect` and
`connect_ex`); the autouse fixture in conftest calls it when NO_NETWORK=1. The test calls it directly, so the
guard is checked whether or not NO_NETWORK is set in the environment. Addresses are TEST-NET literals
(RFC 5737 / RFC 3849): even a broken guard would not reach a real host.
"""
import asyncio
import socket

import pytest

from tests.conftest import block_network

BLOCKED_V4 = ("203.0.113.1", 80)
BLOCKED_V6 = ("2001:db8::1", 80, 0, 0)


def _listener(family=socket.AF_INET, host="127.0.0.1"):
    srv = socket.socket(family, socket.SOCK_STREAM)
    srv.bind((host, 0))
    srv.listen(1)
    return srv


def test_external_connect_blocked(monkeypatch, tmp_path):
    block_network(monkeypatch)

    # connect / connect_ex to a non-loopback IPv4 address: a clear error that names NO_NETWORK
    for method in ("connect", "connect_ex"):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1)
        try:
            with pytest.raises(Exception, match="NO_NETWORK"):
                getattr(s, method)(BLOCKED_V4)
        finally:
            s.close()

    # ... and IPv6
    if socket.has_ipv6:
        s6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s6.settimeout(1)
        try:
            with pytest.raises(Exception, match="NO_NETWORK"):
                s6.connect(BLOCKED_V6)
        finally:
            s6.close()

    # asyncio's selector loop (sock_connect, open_connection) goes through sock.connect: blocked as well
    async def external():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setblocking(False)
        try:
            with pytest.raises(Exception, match="NO_NETWORK"):
                await asyncio.wait_for(asyncio.get_running_loop().sock_connect(s, BLOCKED_V4), 2)
        finally:
            s.close()
        with pytest.raises(Exception, match="NO_NETWORK"):
            await asyncio.wait_for(asyncio.open_connection(*BLOCKED_V4), 2)

    asyncio.run(external())

    # loopback still works: a listener opened by the test accepts a connection (sync and asyncio)
    srv = _listener()
    try:
        c = socket.create_connection(srv.getsockname(), timeout=2)
        conn, _ = srv.accept()
        conn.close()
        c.close()
        c2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        assert c2.connect_ex(srv.getsockname()) == 0
        srv.accept()[0].close()
        c2.close()

        async def local():
            r, w = await asyncio.wait_for(asyncio.open_connection(*srv.getsockname()), 2)
            w.close()
            await w.wait_closed()

        asyncio.run(local())
    finally:
        srv.close()

    # AF_UNIX is not affected
    path = str(tmp_path / "s.sock")
    usrv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    usrv.bind(path)
    usrv.listen(1)
    try:
        uc = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        uc.connect(path)
        uconn, _ = usrv.accept()
        uconn.close()
        uc.close()
    finally:
        usrv.close()
