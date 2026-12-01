# EchoClass 交付说明

## 1. DCU 迁移 checklist

1. 修改 `config/dcu.json`：填入本地 vLLM 的 `base_url` / `model_name`；ASR 与 LLM 分别配置，业务代码不改。
2. 设置环境变量：`ECHOCLASS_PROFILE=dcu`。
3. 在 DCU 机器执行 `python tests/run_all.py`，要求全部通过。
4. 验 `/metrics`：部署层调用 `MetricsRecorder.render()` 的输出挂载到 `/metrics`，确认包含 `windows_total`、`validation_errors_total` 等指标名。

## 2. 离线依赖清单

在联网机执行 `pip download -r requirements.txt`，把 wheel 拷入 DCU 内网后离线安装。核心五项：

| 依赖 | 版本范围 | 用途 |
|---|---|---|
| `openai` | `>=1.40,<2` | 模型与 ASR 官方 SDK |
| `jsonschema` | `>=4.20,<5` | Draft7 结构校验 |
| `jieba` | `>=0.42,<1` | RAG 预裁剪中文分词 |
| `genanki` | `>=0.13,<1` | `.apkg` 导出 |
| `prometheus_client` | `>=0.20,<1` | 指标文本导出 |

分片生成使云端调用次数约等于笔记条目数，成本随条目数线性增长；实测 5 条笔记约 10~18 次子调用，预算按「条目数 × 3」估上限。观测看 `cards_sub_calls_total`、`cards_sub_calls` 直方图与 `cards_sub_failed_total`。

## 3. 线程模型

- **音频采集线程**：只做 PCM 分块、ASR 转写与 segment 入队；不调用 `WindowScheduler.tick()`。
- **调度线程**：唯一调用 `tick()` 的线程；`tick()` 同步阻塞并发起模型请求。
- **前端推送线程/协程**：消费 `WindowResult.data` 与 `banners`；不反过来驱动采集或调度。

三条线不许混用；尤其不得在音频回调里直接调 `tick()`。

## 4. 已知限制

- ASR 若返回累积文本，跨窗去重会漏；观测阈值 `deduped / received > 0.35` 时需上增量适配器。
- `contracts/index.d.ts` 因 `ignoreMinAndMaxItems` 只把 `maxItems` 写进 JSDoc，前端不要当作无长度约束使用。
- 难度标签 C9 的语义一致性机器判不了，只有数量分布能验。
- R8 / G4 / G10 是 warning 不是 error，不构成机器保证。

## 5. 一键验收

```bash
pip install -r requirements.txt
python tests/run_all.py
```
