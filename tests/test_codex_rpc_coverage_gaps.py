# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Behaviour of the Codex app-server transport against a real stdio child."""

import asyncio
import importlib.util
import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.waiting import wait_until_async

ADAPTER = Path(__file__).resolve().parents[1] / "adapters/codex/rpc.py"
spec = importlib.util.spec_from_file_location("codex_rpc_under_test", ADAPTER)
rpc_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rpc_module)

FAKE_SERVER = """#!{python}
import json
import sys

LOG = {log!r}


def say(message):
    print(json.dumps(message), flush=True)


for line in sys.stdin:
    message = json.loads(line)
    with open(LOG, "a") as stream:
        stream.write(json.dumps({{"argv": sys.argv[1:], "message": message}}) + "\\n")
    method = message.get("method")
    if method == "initialize":
        say({{"id": message["id"], "result": {{"userAgent": "fake"}}}})
    elif method == "echo":
        say({{"id": message["id"], "result": message["params"]}})
    elif method == "reject":
        say({{"id": message["id"], "error": {{"message": "private detail"}}}})
    elif method == "ask-approval":
        say({{"id": "srv-1", "method": "item/commandExecution/requestApproval"}})
        say({{"id": message["id"], "result": {{}}}})
    elif method == "hang-up":
        sys.exit(0)
"""


@pytest.fixture
def fake_codex(tmp_path):
    log = tmp_path / "server.log"
    script = tmp_path / "fake-codex"
    script.write_text(FAKE_SERVER.format(python=sys.executable, log=str(log)))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)

    def received():
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    return SimpleNamespace(path=str(script), received=received)


@pytest.fixture
async def started(fake_codex):
    rpc = rpc_module.CodexRPC(fake_codex.path)
    await rpc.start()
    yield rpc
    await rpc.close()


async def test_start_launches_app_server_over_stdio_and_handshakes(fake_codex):
    rpc = rpc_module.CodexRPC(fake_codex.path)
    await rpc.start()
    try:
        await wait_until_async(
            lambda: len(fake_codex.received()) == 2,
            "handshake never reached the server",
        )
        first, second = fake_codex.received()
        assert first["argv"] == ["app-server", "--listen", "stdio://"]
        assert first["message"] == {
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "interagents_monitor", "version": "0.1.0"}
            },
        }
        assert second["message"] == {"method": "initialized", "params": {}}
    finally:
        await rpc.close()


async def test_request_returns_the_result_addressed_to_it_and_forgets_it(started):
    first = await started.request("echo", {"n": 1})
    second = await started.request("echo", {"n": 2})
    assert (first, second) == ({"n": 1}, {"n": 2})
    assert started.pending == {}, "answered requests must not accumulate"


async def test_request_rejected_by_server_hides_the_server_message(started):
    with pytest.raises(RuntimeError, match="^app-server rejected request$"):
        await started.request("reject", {})
    assert started.pending == {}, "a rejected request must also be forgotten"


async def test_interactive_request_from_server_is_declined_over_the_wire(
    started, fake_codex
):
    await started.request("ask-approval", {})
    await wait_until_async(
        lambda: any(r["message"].get("id") == "srv-1" for r in fake_codex.received()),
        "the decline never reached the server",
    )
    answer = next(
        r["message"] for r in fake_codex.received() if r["message"].get("id") == "srv-1"
    )
    assert answer == {"id": "srv-1", "result": {"decision": "decline"}}
    assert started.blocked is True


async def test_server_exit_fails_waiting_requests_and_announces_disconnect(started):
    waiting = asyncio.create_task(started.request("hang-up", {}))
    with pytest.raises(RuntimeError, match="^app-server disconnected$"):
        await waiting
    assert await started.events.get() == {"method": "bridge/disconnected"}


async def test_close_terminates_a_running_server(fake_codex):
    rpc = rpc_module.CodexRPC(fake_codex.path)
    await rpc.start()
    await rpc.close()
    assert rpc.process.returncode is not None, "close must reap the child"
    assert rpc.reader.done(), "close must stop the reader"


async def test_close_after_the_server_already_exited_does_not_signal_it(started):
    started.process.terminate()
    await started.process.wait()
    terminate = AsyncMock()
    started.process.terminate = terminate
    await started.close()
    terminate.assert_not_called()


async def test_close_before_start_is_a_noop():
    await rpc_module.CodexRPC().close()


async def test_close_kills_a_server_that_ignores_terminate():
    calls = []

    class StubbornProcess:
        returncode = None

        def terminate(self):
            calls.append("terminate")

        def kill(self):
            calls.append("kill")

        async def wait(self):
            if "kill" not in calls:
                raise asyncio.TimeoutError
            calls.append("reaped")

    rpc = rpc_module.CodexRPC()
    rpc.process = StubbornProcess()
    rpc.reader = asyncio.create_task(asyncio.sleep(0))
    await rpc.close()
    assert calls == ["terminate", "kill", "reaped"]


def feeding(lines):
    stream = asyncio.StreamReader()
    for line in lines:
        stream.feed_data(line)
    stream.feed_eof()
    return stream


async def test_reader_dispatches_every_line_and_then_signals_disconnect():
    rpc = rpc_module.CodexRPC()
    answered = asyncio.get_running_loop().create_future()
    finished = asyncio.get_running_loop().create_future()
    finished.set_result("already")
    rpc.pending.update({1: answered, 2: finished})
    rpc.process = SimpleNamespace(
        stdout=feeding([b'{"id": 1, "result": {"ok": true}}\n'])
    )
    await rpc.read()
    assert answered.result() == {"ok": True}
    assert finished.result() == "already", "a settled future must be left alone"
    assert await rpc.events.get() == {"method": "bridge/disconnected"}


async def test_reader_failing_on_garbage_still_releases_waiters():
    rpc = rpc_module.CodexRPC()
    waiter = asyncio.get_running_loop().create_future()
    rpc.pending[7] = waiter
    rpc.process = SimpleNamespace(stdout=feeding([b"not json\n"]))
    with pytest.raises(ValueError):
        await rpc.read()
    with pytest.raises(RuntimeError, match="^app-server disconnected$"):
        waiter.result()
    assert await rpc.events.get() == {"method": "bridge/disconnected"}


async def test_unmatched_and_duplicate_responses_are_ignored():
    rpc = rpc_module.CodexRPC()
    future = asyncio.get_running_loop().create_future()
    future.set_result("first")
    rpc.pending[1] = future
    await rpc.dispatch({"id": 1, "result": "second"})
    await rpc.dispatch({"id": 99, "result": "nobody"})
    assert future.result() == "first", "a settled request keeps its first answer"


async def test_unrelated_notifications_are_not_queued():
    rpc = rpc_module.CodexRPC()
    await rpc.dispatch({"method": "thread/started", "params": {}})
    assert rpc.events.empty()


def message(phase, text=None, turn="turn", kind="agentMessage"):
    item = {"type": kind, "phase": phase}
    if text is not None:
        item["text"] = text
    return {
        "method": "item/completed",
        "params": {"threadId": "thread", "turnId": turn, "item": item},
    }


def completed(status="completed", turn="turn"):
    return {
        "method": "turn/completed",
        "params": {"threadId": "thread", "turn": {"id": turn, "status": status}},
    }


@pytest.mark.parametrize(
    "events,expected",
    [
        pytest.param(
            [message("commentary", "a"), message("commentary", "b"), completed()],
            "b",
            id="without_final_answer_the_last_message_is_used",
        ),
        pytest.param(
            [
                message("final_answer", "one"),
                message("final_answer", "two"),
                completed(),
            ],
            "one\ntwo",
            id="several_final_answers_are_joined",
        ),
        pytest.param(
            [completed()],
            "Turno completado sin respuesta de texto.",
            id="no_message_gives_the_placeholder",
        ),
        pytest.param(
            [message("final_answer"), completed()],
            "Turno completado sin respuesta de texto.",
            id="final_answer_without_text_gives_the_placeholder",
        ),
        pytest.param(
            [message("final_answer", "thought", kind="reasoning"), completed()],
            "Turno completado sin respuesta de texto.",
            id="non_message_items_are_not_answers",
        ),
        pytest.param(
            [
                message("final_answer", "stale", turn="older"),
                completed(turn="older"),
                {"method": "item/completed"},
                message("final_answer", "mine"),
                completed(),
            ],
            "mine",
            id="other_turns_and_malformed_events_are_skipped",
        ),
    ],
)
async def test_turn_answer_selection(events, expected):
    rpc = rpc_module.CodexRPC()
    rpc.request = AsyncMock(return_value={"turn": {"id": "turn"}})
    for event in events:
        await rpc.dispatch(event)
    assert await rpc.run_turn("thread", "prompt") == expected


async def test_turn_that_did_not_complete_raises():
    rpc = rpc_module.CodexRPC()
    rpc.request = AsyncMock(return_value={"turn": {"id": "turn"}})
    await rpc.dispatch(completed(status="failed"))
    with pytest.raises(RuntimeError, match="^Codex turn did not complete$"):
        await rpc.run_turn("thread", "prompt")


async def test_turn_start_sends_the_prompt_as_text_input():
    rpc = rpc_module.CodexRPC()
    rpc.request = AsyncMock(return_value={"turn": {"id": "turn"}})
    await rpc.dispatch(completed())
    await rpc.run_turn("thread", "do it")
    rpc.request.assert_awaited_once_with(
        "turn/start",
        {"threadId": "thread", "input": [{"type": "text", "text": "do it"}]},
    )


async def test_turn_answer_warns_when_an_interaction_was_declined():
    rpc = rpc_module.CodexRPC()
    rpc.write = AsyncMock()

    async def request(method, params):
        await rpc.dispatch({"id": "ask", "method": "item/fileChange/requestApproval"})
        return {"turn": {"id": "turn"}}

    rpc.request = request
    await rpc.dispatch(message("final_answer", "partial"))
    await rpc.dispatch(completed())
    answer = await rpc.run_turn("thread", "prompt")
    assert answer == (
        "Requiere intervención: se denegó una solicitud interactiva o de permisos.\n"
        "partial"
    )


async def test_a_new_turn_forgets_the_previous_turns_interaction_flag():
    rpc = rpc_module.CodexRPC()
    rpc.blocked = True
    rpc.request = AsyncMock(return_value={"turn": {"id": "turn"}})
    await rpc.dispatch(message("final_answer", "clean"))
    await rpc.dispatch(completed())
    assert await rpc.run_turn("thread", "prompt") == "clean"
