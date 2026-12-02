"""隐私哨兵测试（A9）：课堂原文、学生提问、模型输出原文绝不进入日志/指标/对外摘要。

同时验证回灌给模型的重试消息保留详细错误信息，不影响自修复质量。
"""
from __future__ import annotations

import contextlib
import io
import logging
import sys
import traceback
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import client as app_client  # noqa: E402
from app import pipeline, validators  # noqa: E402
from app.asr import Segment, SegmentQueue  # noqa: E402
from app.client import ApiError, ChatOptions, OpenAIClient, extract_json  # noqa: E402
from app.metrics import MetricsRecorder  # noqa: E402
from app.scheduler import WindowScheduler  # noqa: E402
from app.settings import Endpoint  # noqa: E402

SENTINEL = "隐私哨兵ZQX7"


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(self.format(record))


@contextlib.contextmanager
def _capture_io():
    stdout_buf = io.StringIO()
    handler = _LogCapture()
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    try:
        with contextlib.redirect_stdout(stdout_buf):
            yield stdout_buf, handler
    finally:
        root_logger.removeHandler(handler)


class _FixedClient:
    def __init__(self, output: dict | None = None, exc: Exception | None = None) -> None:
        self.output = output
        self.exc = exc
        self.prompts_seen: list[str] = []

    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        self.prompts_seen.append(user_content)
        if self.exc is not None:
            raise self.exc
        return self.output


def _assert_no_sentinel(label: str, *blobs: object) -> None:
    for blob in blobs:
        text = str(blob)
        assert SENTINEL not in text, f"{label} 泄露哨兵串: {text[:200]}"


def test_r4_and_schema_privacy_and_feedback() -> None:
    """触发 R4（假 evidence）与 schema 失败（含哨兵非法字段值），验日志脱敏且回灌保留详情。"""
    queue = SegmentQueue()
    queue.append(Segment(1, "c0001", 0.0, 5.0, "", f"老师讲解{SENTINEL}的二次函数", f"老师讲解{SENTINEL}的二次函数"))

    bad_notes = {
        "schema_version": "1.0",
        "window_start_ts": 0.0,
        "window_end_ts": 5.0,
        "coverage": f"非法枚举_{SENTINEL}",  # 触发 jsonschema enum 错误（error.message 会含哨兵）
        "key_points": [{
            "id": "kp_01",
            "text": f"知识点含{SENTINEL}",
            "evidence": f"编造片段_{SENTINEL}_不在原文",  # 触发 R4 错误
            "keywords": ["二次函数"],
            "start_ts": 0.0,
            "end_ts": 5.0,
        }],
        "definitions": [],
        "emphasis": [],
        "todos": [],
        "prequestion": [],
    }

    client = _FixedClient(output=bad_notes)
    scheduler = WindowScheduler(client, queue)
    recorder = MetricsRecorder()

    with _capture_io() as (stdout_buf, log_handler):
        result = scheduler.tick(0.0, force=True)
        assert result is not None and result.pipeline is not None
        assert not result.pipeline.ok
        recorder.record_window(result)
        metrics_text = recorder.render()

    # 对外出口不得含哨兵
    _assert_no_sentinel(
        "R4+schema",
        scheduler.logs(),
        result.logs,
        result.banners,
        result.pipeline.report.log_summary(),
        result.pipeline.report.warning_summary(),
        result.pipeline.report.warnings,
        metrics_text,
        log_handler.records,
        stdout_buf.getvalue(),
    )
    # 摘要必须包含规则码、路径与 validator
    summaries = "\n".join(result.logs[0].errors)
    assert "[R4]" in summaries and "key_points[1].evidence not_substring len=" in summaries
    assert "[R0]" in summaries and "$.coverage validator=enum" in summaries
    # 回灌给模型的第二次调用必须保留详细错误信息
    assert len(client.prompts_seen) == 2
    retry_prompt = client.prompts_seen[1]
    assert "[R4]" in retry_prompt and "不是输入原文的连续子串" in retry_prompt
    assert f"编造片段_{SENTINEL}" in retry_prompt


def test_rag_g1_privacy_and_feedback() -> None:
    """触发 RAG G1（quote 不匹配且含哨兵、slice_id 含哨兵），验摘要脱敏且回灌保留详情。"""
    slices = [{"id": "S1", "start_ts": 10.0, "end_ts": 15.0, "speaker": "", "text": f"课堂内容包含{SENTINEL}"}]
    bad_rag = {
        "schema_version": "1.0",
        "status": "answered",
        "answer_type": "definition",
        "answer": f"回答关于{SENTINEL}的问题",
        "citations": [{
            "slice_id": "S1",
            "start_ts": 10.0,
            "end_ts": 15.0,
            "time_label": "00:00:10~00:00:15",
            "quote": f"伪造引用_{SENTINEL}_不存在",
            "relation": "direct",
        }],
        "missing": None,
        "conflict": False,
        "followups": ["追问一？"],
    }
    client = _FixedClient(output=bad_rag)
    with _capture_io() as (stdout_buf, log_handler):
        result = pipeline.answer_question(client, f"请问{SENTINEL}是什么意思？", {}, slices)

    assert not result.ok
    _assert_no_sentinel(
        "RAG G1",
        result.report.log_summary(),
        result.report.warning_summary(),
        result.report.warnings,
        result.message,
        log_handler.records,
        stdout_buf.getvalue(),
    )
    assert any("citations[0].quote not_substring slice=S1 len=" in s for s in result.report.log_summary())
    assert len(client.prompts_seen) == 2
    assert f"伪造引用_{SENTINEL}" in client.prompts_seen[1]


def test_cards_c2_c5_privacy_and_feedback() -> None:
    """触发 cards C2（evidence 不匹配）与 C5（front 泄题共享哨兵短语），验摘要与 warnings 脱敏。"""
    notes = {
        "definitions": [{
            "id": "df_01",
            "term": "顶点式",
            "statement": f"二次函数顶点式说明与{SENTINEL}原文定义",
            "formula_or_latex": "y=a(x-h)^2+k",
            "evidence": f"顶点式说明与{SENTINEL}",
            "start_ts": 0.0,
            "end_ts": 5.0,
        }]
    }
    bad_cards = {
        "schema_version": "1.0",
        "card_count": 1,
        "cards": [{
            "id": "c01",
            "type": "definition",
            "front": f"关于{SENTINEL}顶点式是什么？",
            "back": f"答案包含{SENTINEL}顶点式的完整定义说明。",
            "difficulty": "easy",
            "note_ref": "df_01",
            "evidence": f"编造证据_{SENTINEL}_不在笔记",
            "start_ts": 0.0,
            "end_ts": 5.0,
        }],
        "coverage": {
            "sufficient": False,
            "covered_refs": ["df_01"],
            "uncovered_refs": [],
            "shortfall_reason": "单条目模式",
        },
    }
    client = _FixedClient(output=bad_cards)
    recorder = MetricsRecorder()
    with _capture_io() as (stdout_buf, log_handler):
        result = pipeline.build_cards(client, notes)
        recorder.record_cards(result)
        metrics_text = recorder.render()

    _assert_no_sentinel(
        "cards C2+C5",
        result.report.log_summary(),
        result.report.warning_summary(),
        result.report.warnings,
        result.message,
        metrics_text,
        log_handler.records,
        stdout_buf.getvalue(),
    )
    assert any("C2" in w or "C5" in w for w in result.report.warnings)
    assert len(client.prompts_seen) == 2
    assert f"编造证据_{SENTINEL}" in client.prompts_seen[1]
    assert "共享汉字短语" in client.prompts_seen[1]


def test_extract_json_and_client_exception_privacy() -> None:
    """extract_json 与 chat_json 非 JSON 失败异常仅含长度与位置，不含模型输出原文。"""
    dirty_no_brace = f"模型胡说八道：{SENTINEL} 根本没有花括号"
    try:
        extract_json(dirty_no_brace)
    except ValueError as exc:
        _assert_no_sentinel("extract_json no brace", str(exc))
        assert f"len={len(dirty_no_brace)}" in str(exc)
    else:
        raise AssertionError("应抛出 ValueError")

    dirty_bad_json = f'{{"broken": "{SENTINEL}"' + " invalid}"
    try:
        extract_json(dirty_bad_json)
    except ValueError as exc:
        _assert_no_sentinel("extract_json bad json", str(exc))
        assert f"len={len(dirty_bad_json)}" in str(exc)
        assert "pos=" in str(exc)
    else:
        raise AssertionError("应抛出 ValueError")

    # 端到端 chat_json 连续非 JSON 输出，进 build_cards warnings 也不泄漏
    class _DirtySDK:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
            self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=lambda **_: SimpleNamespace(text="")))

        def with_options(self, **_):
            return self

        def _create(self, **_):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=dirty_no_brace))])

    orig_openai = app_client.OpenAI
    app_client.OpenAI = lambda **_: _DirtySDK()
    try:
        endpoint = Endpoint("https://unit.invalid/v1", "m", "k", None)
        client = OpenAIClient(endpoint)
        try:
            client.chat_json("sys", f"课堂原文{SENTINEL}", ChatOptions(max_retries=0))
        except ApiError as exc:
            _assert_no_sentinel("chat_json ApiError", str(exc), exc.body)
        else:
            raise AssertionError("应抛出 ApiError")
    finally:
        app_client.OpenAI = orig_openai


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
