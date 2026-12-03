# EchoClass 交付说明

## 1. DCU 迁移 checklist

1. 修改 `config/dcu.json`：填入本地 vLLM 的 `base_url` / `model_name`；ASR 与 LLM 分别配置，业务代码不改。
2. 设置环境变量：`ECHOCLASS_PROFILE=dcu`。
3. 在 DCU 机器执行 `python tests/run_all.py`，要求全部通过。
4. 验 `/metrics`：部署层调用 `MetricsRecorder.render()` 的输出挂载到 `/metrics`，确认包含 `windows_total`、`validation_errors_total` 等指标名。

## 2. 离线依赖清单

在联网机执行 `pip download -r requirements.txt -d wheelhouse`，把 wheel 拷入 DCU 内网后离线安装（`pip install --no-index --find-links wheelhouse -r requirements.txt`）。核心六项：

| 依赖 | 版本范围 | 用途 |
|---|---|---|
| `openai` | `>=1.40,<2` | 模型与 ASR 官方 SDK |
| `jsonschema` | `>=4.20,<5` | Draft7 结构校验 |
| `jieba` | `>=0.42,<1` | RAG 预裁剪中文分词 |
| `genanki` | `>=0.13,<1` | `.apkg` 导出 |
| `prometheus_client` | `>=0.20,<1` | 指标文本导出 |
| `pypinyin` | `>=0.51,<1` | P6 无声调多音字拼音距离校验 |

Web 网关与本地 ASR 壳共用 `requirements-asr.txt` 中的 `fastapi` / `uvicorn` / `websockets` / `python-multipart`；完整工作台启动命令：`python scripts/run_server.py --profile dcu --port 8080`。

分片生成默认采用 **每批 3 条笔记（`CARDS_BATCH_SIZE=3`）** 打包调用并支持单条异常隔离回退，同时通过 `CARDS_BUDGET=120.0s` 共享 `deadline` 与 `stop_event` 封顶全部分片和 `top_up` 轮次（防止最坏情况下长时间失控）；实测 `cards_a` 5 条笔记从旧单条目 `15` 次调用 / `120.03s`（触发预算截断）降至 `11~12` 次 / 约 `85s`、`C error=0`。观测看 `cards_sub_calls_total`（Counter，原 Gauge 语义已修正为单调累计总数，对外指标名不变）、`cards_sub_calls_per_build`（Histogram，单次构建子调用分布，原名 `cards_sub_calls` 因与 Counter family 冲突更名）与 `cards_sub_failed_total`。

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

完整 Web 工作台联调快检（启动 `asr_server` 8000 与 `run_server` 8080 后）：

- `GET http://127.0.0.1:8000/health` → 确认 `loaded=true`
- `GET http://127.0.0.1:8080/healthz` → 确认 `status=ok` 且非降级模式
- 浏览器访问 `http://127.0.0.1:8080/` → 验证实时字幕、五类笔记、RAG 追问、卡片与 `.apkg` 导出

## 6. ASR 契约与实测（2026-12-02 已接入 FunASR）

### 契约

`client.transcribe_chunk(wav) -> str` 只认 **OpenAI 兼容的 `/v1/audio/transcriptions`**，
不关心后端是谁。这条契约在两种环境下都成立：

| 环境 | 端点 | 状态 |
|---|---|---|
| 云端百炼 | `POST /compatible-mode/v1/audio/transcriptions` | **不存在，返回 404**。百炼语音识别走 WebSocket 实时接口 / 异步任务，不兼容 OpenAI 协议 |
| 本地 FunASR / Whisper | `scripts/asr_server.py` 提供的 `/v1/audio/transcriptions` | 可用（默认 `--backend funasr`） |

结论：**ASR 必须本地化**，云端 ASR 不进入方案。LLM 侧的 OpenAI 兼容假设成立（`/chat/completions` 已验证）。

### B1 方案：FunASR ONNX 适配器（`paraformer-zh`）

- 底层通过 `funasr-onnx>=0.3.2`（`ContextualParaformer` + 可选 `CT_Transformer` 标点恢复）加载 ModelScope 官方量化 ONNX 权重：
  - ASR：`iic/speech_paraformer-large-contextual_asr_nat-zh-cn-16k-common-vocab8404-onnx`（原生支持热词，通过 `--hotwords-file` 读取 GLOSSARY；兼容 `model_eb.onnx` → `model_eb_quant.onnx`）
  - 标点：`damo/punc_ct-transformer_zh-cn-common-vocab272727-onnx`（支持 `--no-punc` 独立关闭）
- **CPU int8 推理，额外 GPU 显存占用 0 MiB**，避免与本机 8GB 显存上的 7B LLM 抢资源。
- **DCU 交付说明**：海光 DCU 上没有 CUDA（`faster-whisper` / `ctranslate2` 无法加速），FunASR 支持 PyTorch-ROCm（DCU 官方适配）与 CPU ONNXRuntime；**当前仅在本地 Windows CPU 上实测通过，DCU 平台属于「依据文档，未实测」**。
- ASR 与评测依赖独立维护在 `requirements-asr.txt`（核心 `requirements.txt` 保持 6 项不污染），离线打包命令：
  `pip download -r requirements-asr.txt -d wheelhouse && pip install --no-index --find-links wheelhouse -r requirements-asr.txt`。

### 回退后端：为什么保留 `--backend whisper` 而不用 faster-whisper-server

`faster-whisper-server` 走 PyAV 解码音频，而 PyAV 19 删掉了 `metadata_errors` 参数、faster-whisper 1.2.1 仍在传，一调就 `TypeError`。`scripts/asr_server.py` 用标准库 `wave` + `numpy` 解码绕开 PyAV，并在 whisper 路径下用 `opencc` `t2s` 做确定性繁简转换（不用 `initial_prompt`，实测会把「系数」识别成「细数」）。

### 实测对比（3 段干净 TTS 语音，总长 32.98s / 118 字，CPU 推理）

| 后端与配置 | 3 段总耗时 | 逐段耗时 (tts_1/2/3) | 总 CER (`jiwer`) | 逐段 CER | 关键词命中 (`顶点式/大于零/小于零/系数`) | 额外 GPU 显存 |
|---|---|---|---|---|---|---|
| `whisper-small` int8 CPU（基线） | **7.117s** (RTF 0.216) | 2.567s / 2.330s / 2.220s | **13.56%** | 11.90% / 20.00% / 8.33% | **0/4** | — |
| `FunASR` 带标点（无热词） | **1.497s** (RTF 0.045) | 0.800s / 0.380s / 0.318s | **4.24%** | 2.38% / 7.50% / 2.78% | **2/4**（大于零、小于零） | **0 MiB** (199→199 MiB) |
| `FunASR` 不带标点 (`--no-punc`) | **1.570s** (RTF 0.048) | 0.791s / 0.428s / 0.351s | **4.24%** | 2.38% / 7.50% / 2.78% | **2/4**（大于零、小于零） | **0 MiB** |
| `FunASR` 带标点 + 热词 (4词) | **1.490s**（首轮）/ **1.312s**（热态） | 首轮 0.755/0.387/0.348s；热态 0.709/0.317/0.286s | **1.69%** | 0.00% / 2.50% / 2.78% | **4/4**（全部命中） | **0 MiB** |

> 局限声明：以上样本为 3 段干净 TTS 合成语音（约 118 字 / 32.98s），不代表真实课堂噪声与多口音场景（真实课堂样本留占位 `[REAL_CLASSROOM_SAMPLE]`）。

### 端到端冒烟（FunASR CPU + Ollama 7B）

```bash
python scripts/asr_server.py --backend funasr --port 8000   # 终端 A（首次下载模型后约 2.3s 就绪）
python scripts/e2e_audio.py --profile local                 # 终端 B
```

实测（34.0s 拼接音频，`VadConfig(min_chunk=2.0, max_chunk=6.0, silence_run=0.4)`）：ASR 转写 **1.5s** + 7B LLM 重构 **10.3s** = **11.8s / 30s 窗口**（余量 **18.2s**），`errors=0, warnings=2(R8)`，Ollama 加载 7B 后显存 `5084 / 8151 MiB`（FunASR 未占用任何额外显存）。

## 7. 观测挂载与 Prometheus 告警规则

核心包不在内部起监听端口，部署层直接挂载 `service.export_metrics()`（内部调用 `MetricsRecorder.render()`）即可接入 Prometheus。

### 7.1 `/metrics` 挂载样例（可直接复制）

**FastAPI 挂载：**

```python
from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST

def mount_observability(api: FastAPI, service) -> None:
    @api.get("/metrics")
    def metrics() -> Response:
        return Response(content=service.export_metrics(), media_type=CONTENT_TYPE_LATEST)

    @api.get("/healthz")
    def healthz() -> dict:
        return service.healthz()
```

**标准 WSGI 挂载（可直接由 gunicorn / uwsgi 托管）：**

```python
from prometheus_client import CONTENT_TYPE_LATEST

def make_wsgi_app(service):
    def app(environ, start_response):
        if environ.get("PATH_INFO") == "/metrics":
            body = service.export_metrics().encode("utf-8")
            start_response("200 OK", [("Content-Type", CONTENT_TYPE_LATEST),
                                      ("Content-Length", str(len(body)))])
            return [body]
        start_response("404 Not Found", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"not found"]
    return app
```

### 7.2 三条可落地 Prometheus 告警规则（含阈值）

```yaml
groups:
  - name: echoclass-realtime-alerts
    rules:
      # 1. 窗口失败率过高（含 api_error / invalid / degraded）
      - alert: EchoClassWindowFailureRateHigh
        expr: |
          sum(rate(windows_total{result!="ok"}[5m]))
          / clamp_min(sum(rate(windows_total[5m])), 1e-9) > 0.10
        for: 3m
        labels:
          severity: warning
        annotations:
          summary: "EchoClass 5 分钟窗口失败率超过 10%"
          description: "排查 validation_errors_total{code}、模型服务健康状态与 A7 预算超时情况。"

      # 2. 积压淘汰 / dropped_segments 比例过高
      - alert: EchoClassDroppedSegmentsHigh
        expr: |
          (
            sum(rate(segments_dropped_total[5m]))
            / clamp_min(sum(rate(segments_consumed_total[5m])) + sum(rate(segments_dropped_total[5m])), 1e-9)
            > 0.05
          )
          or increase(forced_advances_total[5m]) > 0
        for: 2m
        labels:
          severity: critical
        annotations:
          summary: "EchoClass 积压丢段比例 > 5% 或触发强制推进水位线"
          description: "连续失败且字符积压超 3x 触发了 _force_advance，听障学生字幕出现断档，需立即检查 LLM 可用性。"

      # 3. 服务降级 / ASR 停滞空转告警（含纠错旁路健康观测参考）
      - alert: EchoClassServiceDegradedOrASRIdle
        expr: |
          increase(windows_total{result="degraded"}[5m]) > 0
          or (
            sum(increase(windows_total[5m])) > 0
            and sum(increase(segments_consumed_total[5m])) == 0
          )
        for: 2m
        labels:
          severity: warning
        annotations:
          summary: "EchoClass 处于降级模式或 5 分钟内无有效消费片段（ASR 空转）"
          description: "检查 /healthz degraded 原因（如缺 Key）、ASR 8000 端口连通性与音频输入帧；旁路纠错可另设 correction_total{result!=\"ok\"} 观测（静默降级不阻断主链）。"
```

- 附指标基线参考：纠错旁路静默失败率 `rate(correction_total{result!="ok"}[5m]) / clamp_min(rate(correction_total[5m]), 1e-9)` 建议预警线 `> 0.20`；ASR 去重比例 `deduped / received > 0.35` 时升级增量适配器。



