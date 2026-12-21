"""Start the backend on one address, or on several at once.

``$DOUBLE_TOUCH_HOST`` used to take a single address. It now takes a
comma-separated list, e.g. ``127.0.0.1,100.64.12.34``, and the server listens on
every address in it, on the same port.

That is what lets one backend serve both the Mac app and an iPad over a VPN
without opening it to everything: the Mac app keeps ``127.0.0.1``, and the VPN
address is added alongside it. ``0.0.0.0`` still works if you do want every
interface, but it also exposes the backend to the local network, and this backend
has no login.

With a single address nothing changes: it is a plain ``uvicorn.run``.
"""

from __future__ import annotations

import os
import socket
from typing import Union

import uvicorn

DEFAULT_HOST = "127.0.0.1"


def hosts_from_env(environ: "os._Environ[str] | dict[str, str] | None" = None) -> list[str]:
    """The addresses named by ``$DOUBLE_TOUCH_HOST`` (default loopback), in order."""
    env = os.environ if environ is None else environ
    raw = env.get("DOUBLE_TOUCH_HOST", DEFAULT_HOST)
    hosts: list[str] = []
    for part in raw.split(","):
        host = part.strip()
        if host and host not in hosts:
            hosts.append(host)
    return hosts or [DEFAULT_HOST]


def build_server(
    app: Union[str, object], hosts: list[str], port: int
) -> tuple[uvicorn.Server, list[socket.socket]]:
    """A server plus one already-bound socket per address.

    Binding happens here, up front, so an address the machine does not have (a VPN
    that is down, a mistyped IP) fails immediately with the address in the error,
    instead of after the server has half started.
    """
    config = uvicorn.Config(app, host=hosts[0], port=port)
    sockets: list[socket.socket] = []
    try:
        for host in hosts:
            # A listening address must be one of this machine's own addresses. A
            # VPN *name* for this machine (e.g. "mac.nord") usually does not
            # resolve here, so say so rather than surfacing uvicorn's bare exit code.
            try:
                socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except socket.gaierror as exc:
                raise OSError(
                    f"cannot listen on {host}:{port}: {host!r} does not resolve "
                    f"({exc.strerror}). Use this machine's numeric IP address on "
                    "that network, not a host name."
                ) from exc
            try:
                sockets.append(
                    uvicorn.Config(app, host=host, port=port).bind_socket()
                )
            except (OSError, SystemExit) as exc:
                # uvicorn logs the real reason and then exits with a bare code, so
                # the exception itself carries nothing useful.
                raise OSError(
                    f"cannot listen on {host}:{port}: the address is not assigned to "
                    "this machine (is the VPN connected?) or the port is already in "
                    "use; see the error logged above."
                ) from exc
    except OSError:
        for s in sockets:
            s.close()
        raise
    return uvicorn.Server(config), sockets


def run(
    app: Union[str, object], hosts: list[str], port: int, reload: bool = False
) -> None:
    """Serve [app] on every address in [hosts]."""
    if len(hosts) == 1:
        uvicorn.run(app, host=hosts[0], port=port, reload=reload)
        return
    if reload:
        raise SystemExit(
            "DOUBLE_TOUCH_RELOAD cannot be combined with several DOUBLE_TOUCH_HOST "
            "addresses; use one address while reloading."
        )
    server, sockets = build_server(app, hosts, port)
    server.run(sockets=sockets)
