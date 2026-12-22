# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Network exposure, handshake hardening, token comparison, venv location and a real
send between two agents on an isolated bus."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest
import websockets
from bin import client as client_mod
from bin import send, shared
from bin import server as server_mod
from bin.server import Server

from tests.test_disconnect_agent import REQUESTER_KEY, _agent, _requester, bus  # noqa: F401

SKILL_DIR = shared.Path(__file__).resolve().parent.parent / "skills" / "interagents"


@pytest.mark.parametrize("host", ["127.0.0.1", "127.1.2.3", "::1", "localhost"])
def test_loopback_hosts_are_accepted_without_opt_in(host):
    assert shared.is_loopback_host(host) is True
    assert shared.remote_host_problem(host, allowed=False) is None


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::", "bus.example.test"])
def test_non_loopback_hosts_are_refused_without_opt_in(host):
    problem = shared.remote_host_problem(host, allowed=False)

    assert shared.is_loopback_host(host) is False
    assert problem is not None
    assert repr(host) in problem
    assert "unencrypted ws://" in problem


def test_a_non_loopback_host_is_accepted_with_explicit_opt_in():
    assert shared.remote_host_problem("0.0.0.0", allowed=True) is None


def test_the_server_refuses_to_start_on_a_non_loopback_host(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["server.py", "--host", "0.0.0.0"])
    monkeypatch.delenv(shared.ALLOW_REMOTE_HOST_ENV, raising=False)

    assert server_mod.main() == 2
    assert "refusing non-loopback host '0.0.0.0'" in capsys.readouterr().err


def test_the_client_refuses_a_non_loopback_host(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["client.py", "--host", "192.168.1.20"])
    monkeypatch.delenv(shared.ALLOW_REMOTE_HOST_ENV, raising=False)

    assert client_mod.main() == 2
    assert "refusing non-loopback host '192.168.1.20'" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("offered", "expected"),
    [
        ("s3cret-token", True),
        ("s3cret-tokeN", False),
        ("", False),
        (None, False),
        (12345, False),
        ("sécret-tökën", False),
    ],
)
def test_only_the_exact_token_is_accepted(offered, expected):
    srv = Server(host="127.0.0.1", port=1, idle_shutdown_minutes=10)
    srv._token = "s3cret-token"

    assert srv._token_matches(offered) is expected


async def test_a_handshake_carrying_an_origin_is_rejected(bus):
    _srv, port, _token = bus

    with pytest.raises(websockets.exceptions.InvalidHandshake):
        await websockets.connect(
            f"ws://127.0.0.1:{port}/", origin="https://evil.example"
        )


async def test_a_handshake_without_an_origin_still_registers(bus):
    _srv, port, token = bus

    ws, _sid, _nonce = await _agent(port, token, "plain-cli")
    await ws.close()


def test_the_runtime_venv_follows_the_data_directory(tmp_path):
    data = tmp_path / "custom-data"
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "from bin import interagents; print(interagents.VENV)",
        ],
        cwd=SKILL_DIR,
        env={
            "PATH": "/usr/bin:/bin",
            "INTERAGENTS_DATA_DIR": str(data),
            "HOME": str(tmp_path),
        },
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    assert out == str(data / "venv")


async def test_send_delivers_a_message_between_two_agents(bus, monkeypatch):
    _srv, port, token = bus
    receiver, _rsid, _rnonce = await _agent(port, token, "receiver")
    sender, _ssid = await _requester(port, token, "sender")
    monkeypatch.setattr(
        sys, "argv", ["send.py", "--to", "receiver", "--text", "hello receiver"]
    )

    code = await asyncio.to_thread(send.main)

    frame = None
    while frame is None or frame.get("op") != "msg":
        frame = json.loads(await asyncio.wait_for(receiver.recv(), timeout=3.0))
    assert code == 0
    assert frame["text"] == "hello receiver"
    assert frame["from_name"] == "sender"
    await receiver.close()
    await sender.close()
