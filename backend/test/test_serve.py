"""Tests for listening on several addresses (and for refusing to half-start)."""

from __future__ import annotations

import asyncio
import socket
import threading
import time

import httpx
import pytest
from fastapi import FastAPI

from double_touch.serve import build_server, hosts_from_env, run


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_default_is_loopback_only():
    assert hosts_from_env({}) == ["127.0.0.1"]


def test_a_single_host_is_unchanged():
    assert hosts_from_env({"DOUBLE_TOUCH_HOST": "0.0.0.0"}) == ["0.0.0.0"]


def test_a_comma_list_is_split_trimmed_and_deduplicated_in_order():
    env = {"DOUBLE_TOUCH_HOST": " 127.0.0.1 , 100.64.12.34,127.0.0.1,, "}
    assert hosts_from_env(env) == ["127.0.0.1", "100.64.12.34"]


def test_blank_falls_back_to_loopback():
    assert hosts_from_env({"DOUBLE_TOUCH_HOST": " , "}) == ["127.0.0.1"]


def test_reload_with_several_hosts_is_refused():
    with pytest.raises(SystemExit):
        run("x:y", ["127.0.0.1", "127.0.0.2"], 1, reload=True)


def test_one_server_answers_on_every_address():
    app = FastAPI()

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    port = _free_port()
    # 127.0.0.2 is a second loopback address on Linux, standing in for a VPN IP.
    server, sockets = build_server(app, ["127.0.0.1", "127.0.0.2"], port)
    assert [s.getsockname()[0] for s in sockets] == ["127.0.0.1", "127.0.0.2"]

    thread = threading.Thread(
        target=lambda: asyncio.run(server.serve(sockets=sockets)), daemon=True
    )
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        for host in ("127.0.0.1", "127.0.0.2"):
            r = httpx.get(f"http://{host}:{port}/health", timeout=5)
            assert r.status_code == 200 and r.json() == {"status": "ok"}, host
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_a_host_name_that_does_not_resolve_says_to_use_a_numeric_ip():
    # The reported failure: a VPN device name given instead of an IP address.
    port = _free_port()
    with pytest.raises(OSError) as info:
        build_server(FastAPI(), ["127.0.0.1", "no-such-device.invalid"], port)
    message = str(info.value)
    assert "no-such-device.invalid" in message
    assert "numeric IP" in message
    # Not uvicorn's bare exit code.
    assert message.strip()[-1] != "3"
    # The first socket was released.
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


def test_an_unavailable_address_fails_up_front_and_names_the_address():
    # TEST-NET-1 (192.0.2.0/24) is reserved and never assigned to a local interface.
    port = _free_port()
    with pytest.raises(OSError, match=r"192\.0\.2\.1"):
        build_server(FastAPI(), ["127.0.0.1", "192.0.2.1"], port)
    # The first socket was closed, so the port is free again.
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))
