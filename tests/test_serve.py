# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The real program, stopped as systemd stops it (SIGTERM)."""
import signal
import socket
import subprocess
import sys
import time

import httpx
import pytest
import yaml

from omniacli.auth import hash_password, hash_token
from omniacli.cli import STOP_WAIT

TOKEN = "stop-test-token"


@pytest.fixture
def served(tmp_path):
    """OmniaCLI on a free port: (its process, its address, its log)."""
    (tmp_path / "servers.yaml").write_text("servers: {}\n")
    (tmp_path / "omniacli.yaml").write_text(yaml.safe_dump({
        "auth": {"users": {"admin": hash_password("admin", 1000)}, "tokens": {"tester": hash_token(TOKEN)}},
        "backup_dir": str(tmp_path / "backups"), "jobs_dir": str(tmp_path / "jobs"),
        "servers_file": str(tmp_path / "servers.yaml")}))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    log = tmp_path / "serve.log"
    with log.open("w") as out:
        process = subprocess.Popen([sys.executable, "-c", "import sys; from omniacli.cli import main; sys.exit(main())",
                                    "serve", "-c", str(tmp_path / "omniacli.yaml"), "--port", str(port)],
                                   stdout=out, stderr=out)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(150):
            if process.poll() is not None:
                break
            try:
                httpx.get(url + "/login")
                break
            except httpx.HTTPError:
                time.sleep(0.2)
        assert process.poll() is None, log.read_text()
        yield process, url, log
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


def stop(process) -> float:
    began = time.monotonic()
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=STOP_WAIT + 15)
    return time.monotonic() - began


def mcp_call(url: str, method: str, params: dict) -> httpx.Response:
    version = "2026-07-28"
    return httpx.post(url + "/mcp", timeout=5, headers={
        "Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": version, "Mcp-Method": method}, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {}}}})


def test_mcp_offers_no_stream_that_never_ends(served):
    """subscriptions/listen (protocol 2026-07-28) stays open for as long as
    the client runs, and held the stop until systemd killed the service: it
    is not offered, and a client that asks it anyway is answered at once."""
    pytest.importorskip("mcp")
    _, url, _ = served
    found = mcp_call(url, "server/discover", {}).json()["result"]["capabilities"]
    assert "tools" in found and not found["tools"].get("listChanged")
    assert mcp_call(url, "tools/list", {}).json()["result"]["tools"]
    assert "error" in mcp_call(url, "subscriptions/listen", {"notifications": {"toolsListChanged": True}}).json()


def test_a_request_that_never_ends_holds_the_stop_for_stop_wait_only(served):
    process, url, log = served
    host, port = url.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port))) as sock:
        # a form whose body never comes
        sock.sendall(f"POST /login HTTP/1.1\r\nHost: {host}:{port}\r\nOrigin: {url}\r\n".encode() +
                     b"Content-Type: application/x-www-form-urlencoded\r\n"
                     b"Content-Length: 100\r\n\r\nuser")
        time.sleep(0.5)
        assert STOP_WAIT - 1 < stop(process) < STOP_WAIT + 8
    # ended by itself, to the end: what the lifespan closes is closed
    assert "Application shutdown complete" in log.read_text()


def test_with_nothing_open_the_stop_is_at_once(served):
    process, _, log = served
    assert stop(process) < 5
    assert "Application shutdown complete" in log.read_text()
