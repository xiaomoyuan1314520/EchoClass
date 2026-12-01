"""契约测试：验证「提示词规则 → 校验器 → 调用层」这条链路自洽。

运行： python tests/test_contracts.py
无第三方依赖；任一用例失败返回退出码 1。
"""
from __future__ import annotations

import copy
import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import payload, prompts, validators  # noqa: E402
from app.client import (ChatOptions, DegradedMode, OpenAIClient, extract_json,  # noqa: E402
                        safe_call)
from app.settings import Endpoint, load_settings  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


def load_json(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8-sig"))


def load_text(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def clone(obj: dict) -> dict:
    return copy.deepcopy(obj)


def expect_error(report: validators.Report, code: str, label: str) -> None:
    hit = [e for e in report.errors if e.startswith(f"[{code}]")]
    assert hit, f"{label}: 期望报出 {code}，实际 errors={report.errors}"


def expect_ok(report: validators.Report, label: str) -> None:
    assert report.ok, f"{label}: 期望通过，实际 errors={report.errors}"


# ---------------------------------------------------------------- 提示词
def test_prompts_are_portable() -> None:
    for name in prompts.PROMPT_FILES:
        text = prompts.load_prompt(name)
        assert len(text) > 1500, f"{name} 内容过短，可能读错文件"
        for section in ("【角色设定】", "【任务目标】", "【输入说明】", "【输出规范】",
                        "【约束与禁止】", "【边界情况处理】", "【示例", "【自检清单】"):
            assert section in text, f"{name} 缺少小节 {section}"
        prompts.assert_portable(text, name)


# ---------------------------------------------------------------- 配置与调用层
def test_profiles_only_differ_in_config() -> None:
    dev = load_settings("dev")
    dcu = load_settings("dcu")
    for settings in (dev, dcu):
        assert settings.llm.model_name and settings.asr.model_name
        assert settings.llm.base_url.startswith("http")
    assert dcu.llm.base_url != dev.llm.base_url
    assert dcu.llm.api_key == "EMPTY"  # 交付环境用字面量占位凭据
    # dev 缺 Key 时不得抛异常，交由调用层降级
    assert isinstance(dev.llm.has_key, bool)


def test_missing_key_degrades_instead_of_crashing() -> None:
    endpoint = Endpoint(base_url="http://example.invalid/v1", model_name="m",
                        api_key="", api_key_env="ECHOCLASS_TEST_KEY")
    client = OpenAIClient(endpoint)
    try:
        client.chat_json("sys", "user", ChatOptions(max_retries=0))
    except DegradedMode as exc:
        assert "暂不可用" in exc.user_message
        assert "ECHOCLASS_TEST_KEY" in exc.user_message
    else:
        raise AssertionError("缺 Key 时应抛 DegradedMode")
    message = safe_call(lambda: client.chat_json("sys", "user", ChatOptions(max_retries=0)))
    assert "暂不可用" in message


def test_extract_json_tolerates_fences() -> None:
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('前言 {"a": 2} 后记') == {"a": 2}


def test_payload_round_trips_into_parsers() -> None:
    segments = [{"start_ts": 128.0, "end_ts": 131.2, "speaker": "老师", "text": "第一句"}]
    raw = payload.compose_window_input(128.0, 158.0, segments)
    assert validators.parse_window(raw) == (128.0, 158.0)
    assert len(validators.parse_segments(raw)) == 1

    notes = load_json("cards_a.notes.json")
    slices = [{"id": "S1", "start_ts": 128.0, "end_ts": 131.2, "speaker": "老师", "text": "第一句"}]
    rag_raw = payload.compose_rag_input("a 是什么？", notes, slices)
    parsed = validators.parse_slices(rag_raw)
    assert "S1" in parsed and parsed["S1"]["text"] == "第一句"
    assert validators.parse_window("WINDOW: 1.0-2.0") == (1.0, 2.0)


# ---------------------------------------------------------------- 用途一
def test_notes_fixture_passes() -> None:
    report = validators.validate_notes(load_text("notes_a.input.txt"), load_json("notes_a.output.json"))
    expect_ok(report, "notes_a")


def test_notes_rejects_tampered_evidence() -> None:
    obj = clone(load_json("notes_a.output.json"))
    obj["key_points"][0]["evidence"] = "这句话原文里根本没有出现过"
    expect_error(validators.validate_notes(load_text("notes_a.input.txt"), obj), "R4", "篡改 evidence")


def test_notes_rejects_window_mismatch() -> None:
    obj = clone(load_json("notes_a.output.json"))
    obj["window_start_ts"] = 120.0
    expect_error(validators.validate_notes(load_text("notes_a.input.txt"), obj), "R1", "窗口不一致")


def test_notes_rejects_null_array_and_bad_ts() -> None:
    obj = clone(load_json("notes_a.output.json"))
    obj["todos"] = None
    expect_error(validators.validate_notes(load_text("notes_a.input.txt"), obj), "R7", "数组写成 null")

    obj = clone(load_json("notes_a.output.json"))
    obj["key_points"][0]["start_ts"] = 130.0   # 不是任何输入片段的起始值
    expect_error(validators.validate_notes(load_text("notes_a.input.txt"), obj), "R2", "伪造时间戳")

    obj = clone(load_json("notes_a.output.json"))
    obj["key_points"][0]["id"] = "kp_9"
    expect_error(validators.validate_notes(load_text("notes_a.input.txt"), obj), "R5", "id 命名")


# ---------------------------------------------------------------- 用途二
def test_rag_fixtures_pass() -> None:
    expect_ok(validators.validate_rag(load_text("rag_a.slices.txt"), load_json("rag_a.answered.json")), "rag_answered")
    expect_ok(validators.validate_rag(load_text("rag_a.slices.txt"), load_json("rag_b.notcovered.json")), "rag_not_covered")
    expect_ok(validators.validate_rag(load_text("rag_c.slices.txt"), load_json("rag_c.partial.json")), "rag_partial")


def test_rag_rejects_fabricated_quote() -> None:
    obj = clone(load_json("rag_a.answered.json"))
    obj["citations"][0]["quote"] = "a 决定开口方向并且决定对称轴位置"
    expect_error(validators.validate_rag(load_text("rag_a.slices.txt"), obj), "G1", "伪造引用")


def test_rag_rejects_wrong_timelabel_and_status() -> None:
    obj = clone(load_json("rag_a.answered.json"))
    obj["citations"][0]["time_label"] = "00:02:14~00:02:20"
    expect_error(validators.validate_rag(load_text("rag_a.slices.txt"), obj), "G3", "时间标签不一致")

    obj = clone(load_json("rag_b.notcovered.json"))
    obj["citations"] = [clone(load_json("rag_a.answered.json"))["citations"][0]]
    expect_error(validators.validate_rag(load_text("rag_a.slices.txt"), obj), "G7", "未讲却给引用")

    obj = clone(load_json("rag_a.answered.json"))
    obj["citations"][0]["relation"] = "supporting"
    expect_error(validators.validate_rag(load_text("rag_a.slices.txt"), obj), "G5", "缺少 direct 引用")


def test_rag_rejects_paste_and_dirty_output() -> None:
    obj = clone(load_json("rag_a.answered.json"))
    obj["answer"] = "a 决定开口方向，a 大于零开口向上，a 小于零开口向下，这一段是整段照抄。" 
    expect_error(validators.validate_rag(load_text("rag_a.slices.txt"), obj), "G9", "整段复制切片")

    obj = load_json("rag_a.answered.json")
    raw = "```json\n" + json.dumps(obj, ensure_ascii=False) + "\n```"
    report = validators.validate_rag(load_text("rag_a.slices.txt"), obj, raw)
    expect_error(report, "G12", "输出带围栏")


# ---------------------------------------------------------------- 用途三
def test_cards_fixtures_pass() -> None:
    expect_ok(validators.validate_cards(load_json("cards_a.notes.json"), load_json("cards_a.output.json")), "cards_a")
    expect_ok(validators.validate_cards(load_json("cards_b.notes.json"), load_json("cards_b.output.json")), "cards_b")


def test_cards_reject_front_leak_and_cloze() -> None:
    obj = clone(load_json("cards_a.output.json"))
    obj["cards"][2]["front"] = "a 的符号决定开口向上还是开口向下？"
    expect_error(validators.validate_cards(load_json("cards_a.notes.json"), obj), "C5", "正面泄题")

    obj = clone(load_json("cards_a.output.json"))
    obj["cards"][0]["front"] = "顶点式的完整表达式是 {{c1::y=a(x-h)^2+k}} 吗？"
    expect_error(validators.validate_cards(load_json("cards_a.notes.json"), obj), "C6", "挖空语法")


def test_cards_reject_bad_counts_and_order() -> None:
    obj = clone(load_json("cards_a.output.json"))
    obj["card_count"] = 12
    expect_error(validators.validate_cards(load_json("cards_a.notes.json"), obj), "C1", "card_count 不符")

    obj = clone(load_json("cards_a.output.json"))
    obj["cards"][0], obj["cards"][3] = obj["cards"][3], obj["cards"][0]
    expect_error(validators.validate_cards(load_json("cards_a.notes.json"), obj), "C10", "未按时间排序")

    obj = clone(load_json("cards_a.output.json"))
    obj["coverage"]["uncovered_refs"] = []
    expect_error(validators.validate_cards(load_json("cards_a.notes.json"), obj), "C8", "覆盖声明不符")


# ---------------------------------------------------------------- 流水线
class StubClient:
    """假的模型客户端：按顺序吐出预设输出，用于验证流水线的回灌重试。"""

    def __init__(self, outputs: list[dict]):
        self.outputs = outputs
        self.calls = 0

    def chat_json(self, system_prompt: str, user_content: str, opts=None) -> dict:
        assert system_prompt.strip(), "系统提示词为空"
        assert user_content.strip(), "用户输入为空"
        out = self.outputs[min(self.calls, len(self.outputs) - 1)]
        self.calls += 1
        return clone(out)


def test_pipeline_roundtrip_and_repair_retry() -> None:
    from app import pipeline

    notes = load_json("cards_a.notes.json")
    good = load_json("cards_a.output.json")
    bad = clone(good)
    bad["card_count"] = 99          # 第一轮必然校验失败

    stub = StubClient([bad, good])
    result = pipeline.build_cards(stub, notes)
    assert result.ok, result.errors
    assert result.attempts == 2, "应在第一次校验失败后回灌重试一次"
    assert stub.calls == 2


def test_pipeline_degrades_without_key() -> None:
    from app import pipeline

    endpoint = Endpoint(base_url="http://example.invalid/v1", model_name="m",
                        api_key="", api_key_env="ECHOCLASS_TEST_KEY")
    result = pipeline.build_cards(OpenAIClient(endpoint), load_json("cards_a.notes.json"))
    assert not result.ok
    assert result.data is None
    assert "暂不可用" in (result.message or "")


# ---------------------------------------------------------------- runner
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
