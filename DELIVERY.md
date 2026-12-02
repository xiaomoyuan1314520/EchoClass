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

分片生成使云端调用次数约等于笔记条目数，成本随条目数线性增长；实测 5 条笔记约 10~18 次子调用，预算按「条目数 × 3」估上限。观测看 `cards_sub_calls_total`（Counter，原 Gauge 语义已修正为单调累计总数，对外指标名不变）、`cards_sub_calls_per_build`（Histogram，单次构建子调用分布，原名 `cards_sub_calls` 因与 Counter family 冲突更名）与 `cards_sub_failed_total`。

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

## 6. ASR 契约与实测（2026-12-01）

### 契约

`client.transcribe_chunk(wav) -> str` 只认 **OpenAI 兼容的 `/v1/audio/transcriptions`**，
不关心后端是谁。这条契约在两种环境下都成立：

| 环境 | 端点 | 状态 |
|---|---|---|
| 云端百炼 | `POST /compatible-mode/v1/audio/transcriptions` | **不存在，返回 404**。百炼语音识别走 WebSocket 实时接口 / 异步任务，不兼容 OpenAI 协议 |
| 本地 whisper | `scripts/asr_server.py` 提供的 `/v1/audio/transcriptions` | 可用 |

结论：**ASR 必须本地化**，云端 ASR 不进入方案。LLM 侧的 OpenAI 兼容假设成立（`/chat/completions` 已验证）。

### 为什么不直接用 faster-whisper-server

它用 PyAV 解码音频，而 PyAV 19 删掉了 `metadata_errors` 参数、faster-whisper 1.2.1 仍在传，
一调就 `TypeError`。上游未修期间用 `scripts/asr_server.py`：标准库 `wave` + numpy 解码，
不经 PyAV，接口与 OpenAI 一致。

### 实测数字（RTX 5060 / CPU 推理 / whisper-small int8）

| 指标 | 数值 | 说明 |
|---|---|---|
| 转写吞吐 | 24.3s 音频 → **8.5s** | 2.9 倍实时 |
| 窗口重构 | 24.3s 窗口 → **10.8s** | 本地 7B（Ollama），含校验与规范化 |
| 单窗合计 | **19.3s / 30s 窗口** | 余量 10.7s |
| 中文识别 | 「顶点式→顶点是」「大于零→大鱼鳞」 | whisper-small 上限，需 medium / FunASR |

速度结论：**分块粒度比模型大小更影响吞吐**。同样音频，min 1s / max 8s / 静音 0.25s
配 `beam_size=5` 时 31.3s；改成 min 2s / max 10s / 静音 0.4s 配 `beam_size=1` 后 8.5s。

### 繁简问题

whisper 在 `language="zh"` 下会随机输出繁体。**不要用 `initial_prompt` 纠正**——实测会把
「系数」识别成「细数」，引入新错。用 `opencc` 的 `t2s` 做确定性转换。

### 端到端冒烟

```bash
python scripts/asr_server.py --model small --port 8000   # 终端 A
python scripts/e2e_audio.py --profile local              # 终端 B
```

`scripts/e2e_audio.py` 用三段 TTS 合成音频走完整链路（分块→转写→去重→窗口→重构→校验），
时间戳由喂入音频的累计时长驱动，可重复运行。

