# HANDOFF · EchoClass 项目状态快照

> 用途：压缩上下文用。新会话只要读这一份 + `AGENTS.md`，就能接着干。
> 更新时间：2026-12-02（已完成批次 1：A9/A6/A7 三个独立 commit；批次 2 步骤 0 因 `tts_*.wav` 原文缺失写入 `[REF_MISSING]` 停点待确认）

## 1. 项目是什么

面向听障学生的课堂实时语义重构系统：流式 ASR → 30 秒滚动窗口 → LLM 语义重构（JSON）→ 前端渲染。
本仓库交付：**提示词层 + 调用契约 + 校验器 + 业务编排**，不含前端 UI、不含真实麦克风驱动。
最终交付形态是 **DCU 本地部署（vLLM + 本地 ASR）**，开发期可用云端或本机 Ollama。

## 2. 仓库结构（E:\EchoClass，17 个测试套件 / 104 个用例全绿）

```
prompts/    01 语义重构 / 02 RAG 追问 / 03 复习卡片   ← 只读，单一真相源
contracts/  *.schema.json（由 prompts 抽取生成）+ index.d.ts（由 schema 生成）
app/        settings client payload prompts validators pipeline
            asr audio_source scheduler retrieval anki metrics service
config/     dev.json（云端+环境变量） local.json（Ollama+本地ASR） dcu.json（vLLM）
scripts/    asr_server.py e2e_audio.py smoke_live.py extract_schemas.py gen_types.mjs
tests/      15 个套件（契约/SDK/卡片规范化/卡片分片/真模型回归/检索/Anki/
            metrics/service/schema/校验器回归/TS类型/ASR/调度/端到端冒烟）
DELIVERY.md 迁移 checklist / 离线 wheel / 线程模型 / 已知限制 / ASR 契约实测
AGENTS.md   开发约定（红线 7 条，含"先找现成的"）
NEXT_STEPS.md 本阶段审计与 B1~B6 优化任务书
```

## 3. 铁律（违反即返工）

1. `prompts/*.md` 只读，改动需人工评审；改法：先写失败 fixture → 改 validators → 改提示词 → 全绿。
2. 业务代码不出现具体地址/厂商名/模型名，一律走 `settings.py`。
3. 不许绕过 `client.py` 发 HTTP；不许假设 Key 存在（缺 Key 走 `DegradedMode` → 用户文案）。
4. 语义级问题只能是 warning，不许伪装成 error；确定性计算放代码，语义判断留模型。
5. 先找现成方案：HTTP 用 openai SDK、schema 校验用 jsonschema、Anki 用 genanki、TS 类型生成、指标用 prometheus_client。
6. 门禁：`python tests/run_all.py` 必须全绿；任何一步变红立即回滚。

## 4. 已完成里程碑（git: e23e0e2 → 7ba23d1 → 11c7f1a）

| 条目 | 内容 |
|---|---|
| 1 ASR 采集 | `audio_source.py` VAD/固定分块、`asr.py` Segment 队列 + 单向尾→头去重（k≥8、时间差≤1s、90s/256 条观察窗）+ stats |
| 2 窗口调度 | `scheduler.py` 按 seq 水位线、预算取前缀（30s/1200 字）、节拍 HOP、连续失败 3 次才强制丢前缀、空 tick 不占节拍 |
| 3 渲染契约 | contracts 三份 schema + 生成的 `index.d.ts`，UI 归前端仓库 |
| 4 RAG 预裁剪 | `retrieval.py` jieba + 两窗口检索，零命中走两级降级**永不交空集** |
| 5 卡片导出 | `anki.py` genanki，GUID=guid_for(lesson_id, card_id) 跨进程稳定 |
| 6 观测 | `metrics.py` prometheus_client 文本导出，调用方显式记录，三层不埋点 |
| 7 服务装配 | `service.py` 三线程（采集/调度/推送）+ healthz + 优雅停止 |
| 8 真模型回归 | R5 放宽到同类内唯一、prompts/03 back.minLength 15→10、超时按用途分层 |
| 9 规范化 + 预热 | `build_cards` 输出规范化（排序/重编号/重算 card_count·sufficient·refs），`was_normalized` 标记；service 启动 warmup |
| 10~12 卡片分片与校准 | `prompts/03`【单条目模式】、`build_cards` 按条目 4 线程分片 + 单片救援 + todos 模板兜底 + C9 difficulty 确定性校准 + 观测指标 |
| 13 ASR 本地化联调 | `scripts/asr_server.py`（wave+numpy 绕开 PyAV 19 + opencc t2s）、`scripts/e2e_audio.py` 与 `tests/fixtures/tts_1~3.wav` 端到端真跑通过 |
| 14 审计低风险修复 | `11c7f1a`：修复 `Service` 空窗每 50ms 刷屏推送（`result.pipeline is not None`）与 `Service.stop()` / `e2e_audio.py` 未调用 `AudioSource.close()` 导致临时目录残留 |
| 15 HANDOFF 同步 | `78bbf62`：同步 A1–A12 审计结论与 B1 选型方案 |
| 16 A9 隐私脱敏 | `32d0e75`：`Report` 双通道（`errors`/`warnings` 供回灌、`log_summary()`/`warning_summary()` 供日志/metrics/对外出口）；`_check_schema` 用 `json_path+validator`；`extract_json` 仅报 `len+pos`；新增 `tests/test_privacy.py` 哨兵测试（4 用例） |
| 17 A6 并发与 Counter | `98e9496`：`SegmentQueue` 与 `WindowScheduler._logs` 加 `threading.Lock` 返回副本；`cards_sub_calls_total` 改为 `Counter`（直方图更名为 `cards_sub_calls_per_build` 防 family 冲突）；新增 10000 次并发压力测试与 Counter 类型测试 |
| 18 A7 实时链路时限 | `5762111`：引入共享 `deadline` 与 `cancel_event`，`RECON_BUDGET=20s` / `RAG_BUDGET=20s` 封顶全部内外层重试；`Service.stop()` 置停机标志不再重试且 join 时限 ≥ 在飞剩余预算；新增 `tests/test_deadlines.py`（5 用例） |

## 5. 真模型与端到端验证现状

| 路径 | 结果 |
|---|---|
| 云端 `qwen-plus`（百炼） | 三件套 ok；云端 ASR `/compatible-mode/v1/audio/transcriptions` 返回 404（不可用） |
| 本机 `qwen2.5:7b-instruct`（Ollama, Q4_K_M 4.4GB） | 三件套 ok；加载后 GPU 显存占用 `5084 / 8151 MiB`（仅余 `2815 MiB`） |
| 本机端到端（`e2e_audio.py --profile local`） | 24.3s 音频：whisper-small CPU 转写 **6.3s** + 7B 重构 **16.8s** = **23.1s**，校验 `errors=0, warnings=1(R8)`；存在「顶点式→顶点是」「大于零→大鱼鳞」「小于零→小鱼鳞」等 7 处错字（CER ≈ 8.5%） |
| 真实三线程 Service（A11 实测） | warmup `0.68s`；实测暴露空窗推送风暴（已于 `11c7f1a` 修复）、首窗 9.14s 仅含 1 段抢发、次窗 R5 重试导致 `stop()` 阻塞 `14.86s` |

## 6. 本机环境事实

```
Python 3.14.7 · Node v26（npm 需经 cmd /c 调用，PowerShell 禁止 npm.ps1）
GPU RTX 5060 Laptop 8GB（8151 MiB；加载 7B LLM 后剩余 2815 MiB）· RAM 31GB
已装关键库：openai 1.109.1 / jsonschema 4.26.0 / jieba 0.42.1 / genanki 0.13.1 /
           prometheus_client / torch 2.15.0+cu132 / faster_whisper 1.2.1 /
           ctranslate2 4.9.1 (cuda_device_count=1) / onnxruntime 1.32.0 / fastapi / uvicorn / opencc
未装：funasr / modelscope
Ollama 0.40.19 在 127.0.0.1:11434，模型 qwen2.5:7b-instruct 已就绪
网络：Ollama 官方 registry 仅 250KB/s，拉模型一律走 ModelScope
```

## 7. A1–A12 审计摘要（2026-12-02）

| 编号 | 结论 | 严重度 | 处置去向 |
|---|---|---|---|
| A1 门禁 | 通过（实际 **15 个套件、92 个用例**全部通过，而非 14 套件） | 低 | 已同步文档 |
| A2 密钥泄漏 | 通过（`sk-`/`ark-` 历史仅命中 `NEXT_STEPS.md:40` 审计指令文本；正则扫描全历史 0 命中） | 无 | 结案 |
| A3 硬编码 | 通过（`app/` 全部字符串字面量仅 docstring 与 `FORBIDDEN_LITERALS` 守卫名单，零业务硬编码） | 无 | 结案 |
| A4 干净环境 | 有条件通过（全新 venv 装 `requirements.txt` 可跑通 15 套件，但跑 `e2e_audio.py`/`asr_server.py` 缺 `numpy` 等） | 中 | 随 B1 拆分 `requirements-asr.txt` |
| A5 临时文件 | 不通过 → **已修**（`Service.stop()` 与 `e2e_audio.py` 原未调 `source.close()`，A11 证实 `echoclass_pcm_*` 残留） | 中 | 已于 `11c7f1a` 修复 |
| A6 并发安全 | 不通过（`SegmentQueue.items` 与 `WindowScheduler._logs` 无锁，跨线程迭代有 `deque mutated during iteration` 竞态；`MetricsRecorder.cards_sub_calls_total` Gauge 误用 `.inc()`；`OpenAIClient.with_options` 经源码确认线程安全） | 高 | 入稳定性修复队列 |
| A7 超时矩阵 | 不通过（`cards` 实际已为 120s 而非 60s；单分片无独立超时且 `chat_json max_retries=2` × 外层 `max_attempts=2` + 2 轮串行补齐，5 条笔记最坏可达 2160~6480s；`Service.stop(10s)` 小于单次 LLM/warmup 超时） | 高 | 入 B4 / 超时治理队列 |
| A8 错误码覆盖 | 不通过（32 个静态 error 码仅覆盖 20 个，12 个未测：`R0/R3/R9/G0/G2/G6/G8/G11/C2/C3/C11/C12`；7 个 warn 码 5 个未测） | 中 | 入测试加固队列 |
| A9 隐私日志 | 不通过（`validators.py` R4/G1/C2/C5 与 `jsonschema` `error.message` 直接拼接课堂原文/违规值进入 `report.errors` → `SchedulerLogEntry`；`client.py:53` `text[:120]` 在 cards 分片失败时进入 `report.warnings`；`metrics.py` 安全仅记规则码） | **高（P1）** | 入优先隐私脱敏队列 |
| A10 文档一致性 | 不通过 → **已修**（原 `HANDOFF.md` 停留在第 9 条、套件数写 11、仍标第 10 条待实施与 ASR 零验证） | 低 | 本次提交已同步 |
| A11 真实 service | 不通过（部分已修：空窗 8.5s 推送 137 条空 view 已于 `11c7f1a` 修复；待优：首窗 9.14s 仅含 1 段抢发、次窗 7B 触发 R5 失败、停机阻塞 14.86s） | 高 | 空窗风暴已修；首窗与延迟入 B3 |
| A12 死代码/占位符 | 通过（精确扫 `TODO/FIXME/XXX/HACK/placeholder/pass #` 仅命中 `NEXT_STEPS.md:50`） | 无 | 结案 |

## 8. 批次 2（B1 FunASR）当前停点：`[REF_MISSING]`

- **停点原因**：按第二阶段任务书批次 2 步骤 0 要求核查全仓、全部 git 提交历史、`.claude/handoffs/`、`META_PROMPT.md` 与 `tts_1~3.wav` RIFF 头，**未找到生成 `tts_1.wav` / `tts_2.wav` / `tts_3.wav` 时使用的原始文本或生成脚本**（`tests/fixtures/notes_a.input.txt` 与音频实际词句存在多处差异，不可充当 TTS 原文）。
- **已执行动作**：按规则不凭听写编造，已写入 `tests/fixtures/tts_1.ref.txt`、`tts_2.ref.txt`、`tts_3.ref.txt` 为 `[REF_MISSING]` 占位并停下等待用户提供原文（或确认用指定原文重新合成测试音频）。
- **B1 选型已定**：FunASR（`paraformer-zh`）适配器路线（待参考文本确认后立即执行步骤 0 `eval_asr.py` + whisper 基线采样 → 步骤 1 FunASR 适配器与对比验收）。

## 9. 已知限制（照实记录，别美化）

- ASR 若返回累积文本，去重会漏（阈值：`deduped/received > 0.35` 判为累积，需上增量适配器）
- `index.d.ts` 因 `ignoreMinAndMaxItems` 只把 maxItems 写进 JSDoc，前端不要当无长度约束
- 难度标签 C9 的语义一致性机器判不了，只验数量分布
- R8 / G4 / G10 是 warning，不构成机器保证
- 分片生成会让云端调用成本 × 笔记条目数（实测 5 条笔记 10~18 次子调用），待 B4 批量优化（cards 总预算同步并入 B4）
- A9 / A6 / A7(实时部分) 已于 `32d0e75` / `98e9496` / `5762111` 闭环；剩余待排期：B1（等 `tts_*.ref.txt` 原文确认）→ 附件 A `prompts/04` → B3 首窗抢发 → A11 次窗 R5 定性 → B4 + A7 cards 总预算 → A8 补测 → B2 → B5 → B6
