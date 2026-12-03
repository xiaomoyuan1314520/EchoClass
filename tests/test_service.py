"""服务装配测试：三线程生命周期、降级启动与停止时不丢在飞窗口。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

import httpx
import openai

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import pipeline, validators  # noqa: E402
from app.audio_source import AudioChunk  # noqa: E402
from app.client import build_clients  # noqa: E402
from app.service import build_service  # noqa: E402
from app.settings import Endpoint, Settings, load_settings  # noqa: E402


def make_settings(api_key: str = "unit-key") -> Settings:
    endpoint = Endpoint(
        base_url="https://unit.invalid/v1",
        model_name="unit-model",
        api_key=api_key,
        api_key_env=None if api_key else "ECHOCLASS_TEST_KEY",
    )
    return Settings(profile="test", llm=endpoint, asr=endpoint)


def empty_notes(start: float, end: float) -> dict:
    return {
        "schema_version": "1.0",
        "window_start_ts": start,
        "window_end_ts": end,
        "coverage": "empty",
        "key_points": [],
        "definitions": [],
        "emphasis": [],
        "todos": [],
        "prequestion": [],
    }


class StubClient:
    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        bounds = validators.parse_window(user_content)
        assert bounds is not None
        return empty_notes(*bounds)

    def transcribe_chunk(self, wav_path, language: str = "zh") -> str:
        return "课堂转写片段"


class BlockingClient:
    def __init__(self):
        self.called = threading.Event()
        self.release = threading.Event()

    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        self.called.set()
        assert self.release.wait(5), "测试未释放阻塞的模型调用"
        bounds = validators.parse_window(user_content)
        assert bounds is not None
        return empty_notes(*bounds)


class WarmupClient:
    def __init__(self, fail_times: int):
        self.fail_times = fail_times
        self.calls = 0
        self.opts = []

    def chat(self, messages: list[dict], opts=None) -> str:
        self.calls += 1
        self.opts.append(opts)
        if self.calls <= self.fail_times:
            request = httpx.Request("POST", "https://unit.invalid/v1/chat/completions")
            raise openai.APITimeoutError(request)
        return "pong"


class OneChunkSource:
    def __init__(self, directory: str):
        path = Path(directory) / "chunk.wav"
        path.write_bytes(b"RIFF")
        self.chunk = AudioChunk("c0001", 0.0, 1.0, "", path)
        self.sent = False
        self.closed = False

    def push(self, _frame: bytes) -> list[AudioChunk]:
        if self.sent:
            return []
        self.sent = True
        return [self.chunk]

    def close(self) -> None:
        self.closed = True


def test_build_service_starts_and_stops_cleanly() -> None:
    service = build_service(make_settings(), llm_client=StubClient(), asr_client=StubClient())
    tmp_dir = service._source._dir
    service.start()
    time.sleep(0.15)
    health = service.healthz()
    assert health["degraded"] is False
    assert all(health["threads"].values())
    assert service.delivered == []
    service.stop(timeout=3)
    assert not any(thread.is_alive() for thread in service._threads)
    assert not tmp_dir.exists()


def test_missing_key_starts_in_degraded_mode() -> None:
    service = build_service(make_settings(""), llm_client=StubClient(), asr_client=StubClient())
    service.start()
    time.sleep(0.1)
    health = service.healthz()
    assert health["degraded"] is True
    assert "缺少访问凭据" in health["reason"]
    service.stop(timeout=3)


def test_stop_keeps_inflight_window() -> None:
    with tempfile.TemporaryDirectory() as directory:
        client = BlockingClient()
        source = OneChunkSource(directory)
        service = build_service(
            make_settings(), llm_client=client, asr_client=StubClient(),
            source=source,
            first_window_min_segments=1,
            first_window_min_seconds=0.0,
            first_window_max_wait=0.0,
        )
        service.start()
        service.feed_pcm(b"pcm")
        assert client.called.wait(3)

        stopper = threading.Thread(target=service.stop, kwargs={"timeout": 5})
        stopper.start()
        time.sleep(0.1)
        client.release.set()
        stopper.join(6)

        assert not stopper.is_alive()
        assert any(view["data"] is not None for view in service.delivered)
        assert not any(thread.is_alive() for thread in service._threads)
        assert source.closed is True


def test_warmup_recovers_after_one_timeout() -> None:
    client = WarmupClient(fail_times=1)
    service = build_service(make_settings(), llm_client=client, asr_client=StubClient())
    service.start()
    deadline = time.time() + 3
    while service.healthz()["warmup_state"] == "pending" and time.time() < deadline:
        time.sleep(0.05)
    health = service.healthz()
    assert health["warmup_state"] == "ready"
    assert client.calls == 2
    assert client.opts[-1].max_tokens == 1
    assert client.opts[-1].timeout_sec == 120.0
    service.stop(timeout=3)


def test_warmup_failure_does_not_block_start() -> None:
    client = WarmupClient(fail_times=2)
    service = build_service(make_settings(), llm_client=client, asr_client=StubClient())
    service.start()
    deadline = time.time() + 3
    while service.healthz()["warmup_state"] == "pending" and time.time() < deadline:
        time.sleep(0.05)
    health = service.healthz()
    assert health["warmup_state"] == "failed"
    assert "APITimeoutError" in health["warmup_warning"]
    assert all(health["threads"].values())
    service.stop(timeout=3)


def test_service_first_window_waits_for_second_segment() -> None:
    with tempfile.TemporaryDirectory() as directory:
        class TwoChunkSource:
            def __init__(self) -> None:
                self.chunks = []
                for idx in (1, 2):
                    path = Path(directory) / f"c{idx}.wav"
                    path.write_bytes(b"RIFF")
                    self.chunks.append(AudioChunk(f"c000{idx}", (idx - 1) * 2.0, idx * 2.0, "", path))
                self.pos = 0

            def push(self, _frame: bytes) -> list[AudioChunk]:
                if self.pos < len(self.chunks):
                    item = self.chunks[self.pos]
                    self.pos += 1
                    return [item]
                return []

            def close(self) -> None:
                pass

        service = build_service(make_settings(), llm_client=StubClient(), asr_client=StubClient(), source=TwoChunkSource())
        service.start()
        service.feed_pcm(b"pcm1")
        time.sleep(0.25)
        assert service.delivered == []
        service.feed_pcm(b"pcm2")
        deadline = time.time() + 3.0
        while not service.delivered and time.time() < deadline:
            time.sleep(0.05)
        assert service.delivered
        assert service.delivered[0]["seq_range"] == (1, 2)
        service.stop(timeout=3)


def test_mixed_profile_loads_and_degrades_without_llm_key() -> None:
    prev = os.environ.pop("DASHSCOPE_API_KEY", None)
    try:
        settings = load_settings("mixed")
        assert settings.profile == "mixed"
        assert settings.asr.has_key is True
        assert settings.asr.api_key == "EMPTY"
        assert settings.asr.model_name == "paraformer-zh"
        assert settings.llm.has_key is False
        assert settings.llm.api_key_env == "DASHSCOPE_API_KEY"

        client_llm, _ = build_clients(settings.llm, settings.asr)
        res = pipeline.recon_window(
            client_llm, 0.0, 4.0, [{"start_ts": 0.0, "end_ts": 4.0, "speaker": "", "text": "二次函数"}]
        )
        assert not res.ok and res.reason == "degraded"
        assert "DASHSCOPE_API_KEY" in (res.message or "")

        service = build_service(settings, llm_client=client_llm, asr_client=StubClient())
        health = service.healthz()
        assert health["degraded"] is True
        assert "LLM 缺少访问凭据" in (health["reason"] or "")
        assert "ASR 缺少访问凭据" not in (health["reason"] or "")
        service.stop(timeout=2)
    finally:
        if prev is not None:
            os.environ["DASHSCOPE_API_KEY"] = prev


def test_segment_callback_emits_before_window_and_stop_flush_safe() -> None:
    with tempfile.TemporaryDirectory() as directory:
        seen_segments: list[int] = []
        service = build_service(
            make_settings(),
            llm_client=StubClient(),
            asr_client=StubClient(),
            source=OneChunkSource(directory),
            segment_callback=lambda seg: seen_segments.append(seg.seq),
        )
        service.start()
        service.feed_pcm(b"pcm")
        deadline = time.time() + 2.0
        while not seen_segments and time.time() < deadline:
            time.sleep(0.03)
        assert seen_segments == [1]
        service.stop(timeout=3, flush=True)
        assert service.delivered and service.delivered[0]["seq_range"] == (1, 1)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    failures = 0
    for name, fn in tests:
        try:
            fn()
        except Exception:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}")
            traceback.print_exc()
        else:
            print(f"ok   {name}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
