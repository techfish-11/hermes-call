import asyncio
import base64
import json
import struct
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from hermes_call.audio import BYTES_PER_SECOND, AudioBuffer
from hermes_call.live import GoogleLive, LiveBridge, LiveError, PCMDecoder
from hermes_call.sip import CallSession


def audio_content(pcm):
    return {
        "modelTurn": {
            "parts": [
                {
                    "inlineData": {
                        "mimeType": "audio/pcm;rate=24000",
                        "data": base64.b64encode(pcm).decode(),
                    }
                }
            ]
        }
    }


def tool(call_id="one", request="101番へ伝言してください"):
    return {"id": call_id, "name": "ask_hermes", "args": {"request": request}}


def test_live_config_needs_no_groq_and_hides_credentials(config):
    cfg = replace(config, voice_backend="google_live", google_api_key="g" * 39, stt_api_key="")
    assert cfg.stt_api_key == ""
    assert cfg.google_api_key not in repr(cfg)
    for changes in (
        {"google_api_key": ""},
        {"google_api_key": "key\r\nheader"},
        {"google_live_model": "models/bad"},
        {"live_silence_ms": True},
        {"live_progress_interval_seconds": True},
        {"live_progress_interval_seconds": 0},
        {"live_progress_interval_seconds": 61},
        {"max_concurrent_calls": 5},
        {"voice_backend": "unknown"},
    ):
        with pytest.raises(ValueError):
            replace(cfg, **changes)


@pytest.mark.parametrize("key", ["AQ." + "x" * 40, "opaque.key+/=", "x" * 4096])
def test_live_accepts_opaque_header_safe_keys(config, key):
    cfg = replace(config, voice_backend="google_live", google_api_key=key)
    assert cfg.google_api_key == key
    assert key not in repr(cfg)


@pytest.mark.parametrize(
    "key",
    [None, "", " ", "key ", "key\n", "key\x00", "鍵", "x" * 4097, "REPLACE_WITH_GOOGLE_API_KEY"],
)
def test_live_rejects_unsafe_or_placeholder_keys(config, key):
    with pytest.raises(ValueError, match="google_api_key"):
        replace(config, voice_backend="google_live", google_api_key=key)


def test_resampling_is_continuous_across_chunks_and_rejects_invalid_audio():
    pcm = struct.pack("<2400h", *range(2400))
    complete = PCMDecoder().decode(audio_content(pcm))
    decoder = PCMDecoder()
    streamed = b"".join(
        decoder.decode(audio_content(pcm[start : start + 318])) for start in range(0, len(pcm), 318)
    )
    assert complete == streamed
    assert len(complete) == 3200
    for invalid in (
        {"modelTurn": {"parts": "bad"}},
        audio_content(b"x"),
        {
            "modelTurn": {
                "parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": "bad!"}}]
            }
        },
    ):
        with pytest.raises(LiveError):
            PCMDecoder().decode(invalid)


def test_duplex_audio_capture_continues_during_playback_and_interruption():
    audio = AudioBuffer()
    audio.start_stream()
    audio.enqueue_stream(b"\x01\x00" * 640)
    audio.receive(b"\x02\x00" * 320)
    assert audio.provide(640) == b"\x01\x00" * 320
    assert audio.read_stream() == b"\x02\x00" * 320
    audio.interrupt_stream()
    assert audio.provide(640) == b"\0" * 640
    audio.receive(b"\x03\x00")
    assert audio.read_stream() == b"\x03\x00"
    with pytest.raises(ValueError):
        audio.enqueue_stream(b"x")
    audio.receive(b"\0" * (BYTES_PER_SECOND * 2 + 2))
    with pytest.raises(RuntimeError, match="fell behind"):
        audio.read_stream()
    audio.end_stream()
    assert not audio.capture


def test_tools_validate_deduplicate_bound_queue_and_cancel_before_execution(config):
    async def scenario():
        voice = SimpleNamespace(reply=AsyncMock(return_value="accepted"))
        provider = GoogleLive(config, None, voice)
        ws = SimpleNamespace(send_json=AsyncMock())
        call = CallSession("a" * 32, "1001", "", False)
        bridge = LiveBridge(provider, ws, call)
        await bridge.accept_tool(tool())
        await bridge.accept_tool(tool(request="changed instruction"))
        await bridge.accept_tool(tool("invalid", ""))
        for i in range(4):
            await bridge.accept_tool(tool(str(i)))
        assert bridge.queue.qsize() == 4
        responses = [item.args[0] for item in ws.send_json.call_args_list]
        assert len(responses) == 6  # Four acknowledgements, invalid request and full queue.
        assert (
            sum(
                "error" in item["toolResponse"]["functionResponses"][0]["response"]
                for item in responses
            )
            == 2
        )
        bridge.cancelled.add("one")
        worker = asyncio.create_task(bridge.run_tools())
        await asyncio.wait_for(bridge.queue.join(), 1)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        assert voice.reply.await_count == 3
        assert all(
            c.args[:2] == ("hermes-phone-1001", "1001") and c.kwargs["live"] is True
            for c in voice.reply.call_args_list
        )

    asyncio.run(scenario())


def test_audio_and_interruptions_continue_while_hermes_is_running(config, monkeypatch):
    async def scenario():
        started, finish, audio_sent, result_received = (asyncio.Event() for _ in range(4))
        captured = []
        playback_received = asyncio.Event()
        hold_started = asyncio.Event()
        call = CallSession("b" * 32, "1001", "", False)
        call.chat_ref = "linked-chat"
        enqueue = call.audio.enqueue_stream
        set_effect = call.audio.set_effect

        def observe_effect(intro, loop=b""):
            set_effect(intro, loop)
            if loop:
                hold_started.set()

        call.audio.set_effect = observe_effect

        def observe_playback(pcm):
            enqueue(pcm)
            if pcm == b"\x05\x00" * 320:
                playback_received.set()

        call.audio.enqueue_stream = observe_playback

        async def reply(*args, **kwargs):
            started.set()
            await finish.wait()
            return "発信を受け付けました。伝言完了はまだ確認できません。"

        async def handler(request):
            assert request.headers["x-goog-api-key"] == "g" * 39
            assert "key" not in request.query
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            setup = (await ws.receive_json())["setup"]
            captured.append(setup)
            await ws.send_json({"setupComplete": {}})
            assert "clientContent" in await ws.receive_json()
            await ws.send_json({"toolCall": {"functionCalls": [tool()]}})
            await started.wait()
            # Use binary JSON too: Google transports may return either frame type.
            await ws.send_bytes(json.dumps({"serverContent": {"interrupted": True}}).encode())
            await ws.send_json({"serverContent": audio_content(b"\x05\x00" * 480)})
            await ws.send_json({"serverContent": {"turnComplete": True}})
            async for message in ws:
                value = json.loads(message.data)
                if "realtimeInput" in value:
                    audio_sent.set()
                if "toolResponse" in value:
                    captured.append(value)
                    if value["toolResponse"]["functionResponses"][0]["willContinue"] is False:
                        result_received.set()
            return ws

        app = web.Application()
        app.router.add_get("/live", handler)
        async with TestServer(app) as server, aiohttp.ClientSession() as http:
            endpoint = str(server.make_url("/live")).replace("http:", "ws:")
            monkeypatch.setattr("hermes_call.live.ENDPOINT", endpoint)
            cfg = replace(
                config, voice_backend="google_live", google_api_key="g" * 39, sound_effects=True
            )
            voice = SimpleNamespace(reply=AsyncMock(side_effect=reply))
            live = GoogleLive(cfg, http, voice)
            task = asyncio.create_task(live.talk(call))
            try:
                await asyncio.wait_for(started.wait(), 2)
                call.audio.receive(b"\x06\x00" * 320)
                await asyncio.wait_for(audio_sent.wait(), 2)
                # Receive path remains live before Hermes returns.
                await asyncio.wait_for(playback_received.wait(), 2)
                assert call.audio.provide(640) == b"\x05\x00" * 320
                await asyncio.wait_for(hold_started.wait(), 2)
                assert any(call.audio.provide(BYTES_PER_SECOND))
                assert not result_received.is_set()
                finish.set()
                await asyncio.wait_for(result_received.wait(), 2)
                assert call.audio.provide(640) == bytes(640)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            assert not call.audio.capture
            assert voice.reply.await_count == 1
            assert voice.reply.call_args.args[:2] == ("linked-chat", "1001")
            assert voice.reply.call_args.kwargs["linked"] is True
            declaration = captured[0]["tools"][0]["functionDeclarations"][0]
            assert declaration["behavior"] == "NON_BLOCKING"
            instruction = captured[0]["systemInstruction"]["parts"][0]["text"]
            assert "コールセンター" in instruction
            assert "VOICEVOX" not in instruction
            assert "ずんだもん" not in instruction
            response = captured[-1]["toolResponse"]["functionResponses"][0]
            assert response["scheduling"] == "WHEN_IDLE"
            assert response["id"] == "one"

    asyncio.run(scenario())


def test_periodic_progress_precedes_result_is_private_and_stops_on_completion(config):
    async def scenario():
        started, finish, notified = asyncio.Event(), asyncio.Event(), asyncio.Event()
        sent = []

        async def reply(*args, on_event, **kwargs):
            on_event({"type": "tool_use", "name": "private-tool", "args": "private-input"})
            on_event({"type": "tool_result", "is_error": True, "result": "private-result"})
            started.set()
            await finish.wait()
            return "結果です。"

        async def send_json(message):
            response = message["toolResponse"]["functionResponses"][0]
            sent.append(response)
            if response["response"].get("status") == "in_progress":
                notified.set()

        cfg = replace(config, live_progress_interval_seconds=2, sound_effects=True)
        provider = GoogleLive(cfg, None, SimpleNamespace(reply=AsyncMock(side_effect=reply)))
        ws = SimpleNamespace(send_json=send_json)
        bridge = LiveBridge(provider, ws, CallSession("f" * 32, "1001", "", False))
        await bridge.accept_tool(tool())
        assert sent[0]["response"]["status"] == "accepted"
        assert sent[0]["scheduling"] == "SILENT"
        assert sent[0]["willContinue"] is True
        worker = asyncio.create_task(bridge.run_tools())
        try:
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.wait_for(notified.wait(), 4)
            update = sent[-1]
            assert update["willContinue"] is True
            assert update["scheduling"] == "SILENT"
            assert update["response"]["stage"] == "awaiting_result"
            assert update["response"]["tools_started"] == 1
            assert update["response"]["tools_failed"] == 1
            assert "private" not in json.dumps(sent)
            finish.set()
            await asyncio.wait_for(bridge.queue.join(), 1)
            assert bridge.audio.provide(640) == bytes(640)
            assert sent[-1]["willContinue"] is False
            assert sent[-1]["response"] == {"output": "結果です。"}
            count = len(sent)
            await asyncio.sleep(2.05)
            assert len(sent) == count  # No progress can follow the terminal result.
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("outbound", [False, True])
def test_live_greeting_streams_on_the_conversation_connection(config, monkeypatch, outbound):
    async def scenario():
        first_audio, second_audio = asyncio.Event(), asyncio.Event()
        connections = 0
        call = CallSession("c" * 32, "1001", "こちらへ来てください。", outbound)
        enqueue = call.audio.enqueue_stream

        def observe_playback(pcm):
            enqueue(pcm)
            if pcm == b"\x01\x00" * 320:
                first_audio.set()
            elif pcm == b"\x02\x00" * 320:
                second_audio.set()

        call.audio.enqueue_stream = observe_playback

        async def handler(request):
            nonlocal connections
            connections += 1
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            setup = (await ws.receive_json())["setup"]
            assert "tools" in setup
            instruction = setup["systemInstruction"]["parts"][0]["text"]
            opening = call.message if outbound else config.incoming_message
            assert opening in instruction
            assert "VOICEVOX" not in instruction and "ずんだもん" not in instruction
            await ws.send_json({"setupComplete": {}})
            content = (await ws.receive_json())["clientContent"]
            assert content["turnComplete"] is True
            await ws.send_json({"serverContent": audio_content(b"\x01\x00" * 480)})
            # Playback must start before the greeting's turn has finished generating.
            await first_audio.wait()
            await ws.send_json({"serverContent": {"turnComplete": True}})
            async for message in ws:
                if "realtimeInput" in json.loads(message.data):
                    await ws.send_json({"serverContent": audio_content(b"\x02\x00" * 480)})
            return ws

        app = web.Application()
        app.router.add_get("/live", handler)
        async with TestServer(app) as server, aiohttp.ClientSession() as http:
            monkeypatch.setattr(
                "hermes_call.live.ENDPOINT", str(server.make_url("/live")).replace("http:", "ws:")
            )
            cfg = replace(config, voice_backend="google_live", google_api_key="g" * 39)
            voice = SimpleNamespace(reply=AsyncMock())
            task = asyncio.create_task(GoogleLive(cfg, http, voice).talk(call))
            try:
                await asyncio.wait_for(first_audio.wait(), 2)
                assert call.audio.provide(640) == b"\x01\x00" * 320
                call.audio.receive(b"\x03\x00" * 320)
                await asyncio.wait_for(second_audio.wait(), 2)
                assert call.audio.provide(640) == b"\x02\x00" * 320
                assert connections == 1
                assert not task.done()
                voice.reply.assert_not_called()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            assert not call.audio.capture

    asyncio.run(scenario())


def test_provider_errors_do_not_expose_bodies_or_retry():
    async def scenario():
        ws = SimpleNamespace(
            receive=AsyncMock(
                return_value=SimpleNamespace(
                    type=aiohttp.WSMsgType.TEXT, data='{"error":{"message":"private secret"}}'
                )
            )
        )
        with pytest.raises(LiveError) as exc:
            await GoogleLive.receive(ws)
        assert "private secret" not in str(exc.value)
        assert ws.receive.await_count == 1

    asyncio.run(scenario())


def test_live_conversation_needs_no_prepared_audio_or_media_files(config, tmp_path):
    from hermes_call.conversation import Conversations

    async def scenario():
        cfg = replace(config, voice_backend="google_live", google_api_key="g" * 39)
        voice = SimpleNamespace(http=None, synthesize=AsyncMock(), transcribe=AsyncMock())
        calls = Conversations(cfg, None, voice)
        calls.live.talk = AsyncMock()
        call = CallSession("d" * 32, "1001", "", False)
        call.confirmed = True
        call.confirmed_at = asyncio.get_running_loop().time() - 2
        call.answered.set()
        call.ready.set()
        call.audio.play = AsyncMock()
        assert call.initial_audio is None
        await calls.talk(call, tmp_path / "media" / call.id)
        calls.live.talk.assert_awaited_once_with(call)
        call.audio.play.assert_not_called()
        voice.synthesize.assert_not_called()
        voice.transcribe.assert_not_called()
        assert not (tmp_path / "media").exists()

    asyncio.run(scenario())
