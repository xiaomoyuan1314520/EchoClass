# HANDOFF · EchoClass 项目状态快照

> 用途：压缩上下文用。新会话只要读这一份 + `AGENTS.md`，就能接着干。
> 更新时间：2026-12-03（全量收尾完成：队列 1~8 + 里程碑 A 工作台 + 活体体验修复）

## 1. 项目是什么

面向听障学生的课堂实时语义重构系统：流式 ASR → 30 秒滚动窗口 → LLM 语义重构（JSON）→ 前端渲染。
本仓库已交付完整端到端闭环：**提示词层 + 调用契约 + 校验器 + 业务编排 + 本地 FunASR 适配 + SQLite/FastAPI/WS 网关 + 零构建无障碍前端 (`web/`)**。
最终交付形态是 **DCU 本地部署（vLLM + 本地 ASR）**，开发期可用云端或本机 Ollama。

## 2. 仓库结构（E:\EchoClass，23 个测试套件 / 152 个用例全绿）

```
prompts/    01 语义重构 / 02 RAG 追问 / 03 复习卡片 / 04 ASR 纠错 ← 只读，单一真相源
contracts/  *.schema.json（由 prompts 抽取生成）+ index.d.ts（由 schema 生成）
app/        settings client payload prompts validators pipeline correction
            asr audio_source scheduler retrieval anki metrics service store web
config/     dev.json（云端+环境变量） local.json（Ollama+FunASR） mixed.json（FunASR+云端LLM） dcu.json（vLLM+FunASR）
scripts/    asr_server.py run_server.py gen_tts_fixtures.py eval_asr.py
            eval_correction.py e2e_audio.py smoke_live.py extract_schemas.py gen_types.mjs
web/        index.html styles.css app.js audio-processor.js（零构建听障无障碍工作台）
tests/      22 个套件（含 test_store / test_web / test_correction / A8 全码覆盖）
DELIVERY.md 迁移 checklist / 离线 wheel / 线程模型 / 已知限制 / ASR 契约实测
AGENTS.md   开发约定（红线 7 条，含"先找现成的"）
NEXT_STEPS.md 第一阶段审计与 B1~B6 优化任务书
requirements.txt     核心运行依赖 6 项（含 pypinyin>=0.51,<1）
requirements-asr.txt ASR 服务与评测依赖（解决 A4）
```

## 3. 铁律（违反即返工）

1. `prompts/*.md` 只读，改动需人工评审；改法：先写失败 fixture → 改 validators → 改提示词 → 全绿。
2. 业务代码不出现具体地址/厂商名/模型名，一律走 `settings.py`。
3. 不许绕过 `client.py` 发 HTTP；不许假设 Key 存在（缺 Key 走 `DegradedMode` → 用户文案）。
4. 语义级问题只能是 warning，不许伪装成 error；确定性计算放代码，语义判断留模型。
5. 先找现成方案：HTTP 用 openai SDK、schema 校验用 jsonschema、Anki 用 genanki、TS 类型生成、指标用 prometheus_client、CER 用 jiwer。
6. 门禁：`python tests/run_all.py` 必须全绿；任何一步变红立即回滚。

## 4. 已完成里程碑（git: e23e0e2 → 316d907 → fb9779c → B1）

| 条目 | 内容 |
|---|---|
| 1~13 基线 | ASR 去重、调度水位线、RAG 预裁剪、Anki 导出、metrics、三线程 service、cards 分片与 C9 校准、local ASR 联调 |
| 14 审计低风险修复 | `11c7f1a`：修复 `Service` 空窗推送风暴与 `Service.stop()` / `e2e_audio.py` 临时目录残留 |
| 15 HANDOFF 同步 | `78bbf62`：同步 A1–A12 审计结论与 B1 选型方案 |
| 16 A9 隐私脱敏 | `32d0e75`：`Report` 双通道（`errors`/`warnings` 供回灌、`log_summary()`/`warning_summary()` 供日志/metrics/对外出口）；新增 `tests/test_privacy.py`（4 用例） |
| 17 A6 并发与 Counter | `98e9496`：`SegmentQueue` 与 `WindowScheduler._logs` 加锁；`cards_sub_calls_total` 改为 `Counter`（直方图更名 `cards_sub_calls_per_build`）；新增 10000 次并发压力测试 |
| 18 A7 实时链路时限 | `5762111`：引入共享 `deadline` 与 `cancel_event`，`RECON_BUDGET=20s` / `RAG_BUDGET=20s` 封顶全部重试；`Service.stop()` 置停机标志防重试且 join 时限 ≥ 剩余预算；新增 `tests/test_deadlines.py`（5 用例） |
| 19 REF_MISSING 停点 | `316d907`：原 `tts_1~3.wav` 原文缺失，经批准改用方案 2 固化参考稿并重新合成 |
| 20 TTS 样本与 whisper 基线 | `fb9779c`：`tests/fixtures/tts_1~3.ref.txt`、`scripts/gen_tts_fixtures.py`（32.98s 16kHz PCM）、`scripts/eval_asr.py`（`jiwer==4.0.0`）、保存 `tests/fixtures/asr_whisper_small_1~3.txt` 基线 |
| 21 B1 FunASR 适配器 | `82f1742`：`scripts/asr_server.py` 抽出 `ASRBackend`，接入 `--backend funasr`（`ContextualParaformer` + `CT_Transformer` ONNX）支持 `--no-punc` 与 `--hotwords-file`；修复 `_decode_wav` 重采样步长 bug；新增 `requirements-asr.txt`（关闭 A4）与 `tests/test_asr_server.py`（6 用例）；更新 `config/local.json`、`config/dcu.json`、`DELIVERY.md` |
| 22~24 批次 3 ASR 纠错 | `4015c13` / `6aa2ef6` / `03972b6`：按附件 A 原文落盘 `prompts/04-asr-correction.md`，新增 `contracts/correction.schema.json` 与 TS 类型、`P1~P9`/`W1~W2` 校验器（`pypinyin==0.55.0` `heteronym=True` + A9 隐私双通道）、`app/correction.py` 补丁引擎、`Segment.raw_text` 与并行旁路（`10s`、`temperature=0`、`max_tokens=600`、失败原文直通无横幅）、`tests/test_correction.py`（7 用例）与 `scripts/eval_correction.py` |
| 25 B3 首窗冷启动门槛 | `07af94c`：`app/scheduler.py` 新增 `DEFAULT_FIRST_WINDOW_MIN_SEGMENTS=2` / `DEFAULT_FIRST_WINDOW_MIN_SECONDS=8.0` / `DEFAULT_FIRST_WINDOW_MAX_WAIT=8.0`；`app/service.py` 默认启用；补充 `test_scheduler.py` / `test_service.py` 用例并完成 FunASR + 7B 实时喂流对比 |
| 26 A11 次窗 R5 定性 | `20141d0`：用 FunASR + Ollama 7B 连续 3 次复现次窗 `(2,3)`，定性为「7B 随机性短句坍缩与跨类改写重合（非 ASR 切分重复 bug）」，严禁擅改 `prompts/01`，将完整证据与提示词人工评审建议落盘 |
| 27 B4 + A7 cards | `864b357`：`app/pipeline.py` 将 `build_cards` 升级为 `CARDS_BATCH_SIZE=3` 分批打包（保留单条异常隔离回退）+ `CARDS_BUDGET=120.0s` 共享 `deadline` 与 `stop_event` 封顶；补齐 `test_cards_sharded.py` 与 `test_deadlines.py`（4 用例）并跑通本机 7B `smoke_live --live` |
| 28 A8 全码测试覆盖 | `03d3bbe`：新增 `tests/test_error_warn_coverage.py` 并注册到 `tests/run_all.py`，精准触发未测的 12 Error 码（`R0, R3, R9, G0, G2, G6, G8, G11, C2, C3, C11, C12`）与 5 Warn 码（`R1, R9, G1, G4, G6`），并通过 AST + Hook 断言 Error/Warn 100% 覆盖 |
| 29 B2 混合 Profile | `9f4fd4a`：新增 `config/mixed.json`（本地 FunASR + 云端 `DASHSCOPE_API_KEY`），扩展 `settings.PROFILES` 与 `smoke_live.py --profile`，新增无 Key `DegradedMode` 降级单测并跑通 `smoke_live --profile mixed` dry-run |
| 30 B5 观测与告警 | `16d79e4`：在 `DELIVERY.md` 新增第 7 节（FastAPI / WSGI `/metrics` 挂载样例与窗口失败率、丢段比例、降级/ASR 空转三条可复制 Prometheus YAML 告警规则） |
| 31 B6 前端最小样例 | `9354e9f`：新增 `examples/sample_window_view.json` 与静态预览页面 `examples/viewer.html` |
| 32 课程持久化与整课聚合 | `c7d5c68`：新增 `app/store.py`（标准库 `sqlite3` WAL 模式、`merge_lesson_notes` 跨窗重编号去重、`build_lesson_slices`）并扩展 `Service.stop(flush=True)` / `segments()` / `tests/test_store.py` |
| 33 WebSocket 网关与动态热词 | `f96a39a`：`client.py` / `asr.py` / `asr_server.py` 支持动态 `prompt` 热词合并透传；新增 `app/web.py`、`scripts/run_server.py`、`tests/test_web.py` |
| 34 教室抗噪自适应 VAD | `f1a4761`：`app/audio_source.py` 支持 `adaptive=True` RMS 动态底噪判定与外部 `vad_fn` 钩子；新增 `web/audio-processor.js` 16kHz PCM 重采样 Worklet |
| 35 无障碍完整前端工作台 | `ea767ec`：新增 `web/index.html`、`web/styles.css`、`web/app.js`（麦克风实时收音/WAV 试跑、实时音量电平条、高对比深浅主题、字号调节、双栏字幕与笔记回跳、RAG 追问、挖空卡片与 `.apkg` 下载）并完成 HTTP 活体联调 |
| 36 跨段 R4 与短切片修复 | `1b2c8de`：在不放宽逐字校验的前提下按 `joined_transcript` 检查跨相邻片段原文 R4，`build_lesson_slices` 支持合并短尾切片，完善 Schema 字符超限与 `[G7]` 回灌提示 |
| 37 快慢双轨与体验修复 | `5c8c0b3`：新增 ASR 完成即推送的 `segment_callback` 秒级快轨，修复 `Service.stop(flush=True)` 并发竞态导致的 `ApiError(0)`；补充 RAG 示例 B 防泄漏与矛盾 `not_covered` 拦截，`_normalize_rag` 确定性重算 `time_label`；新增空笔记触发制卡前自动补跑重构，以及课程删除与问答清空能力 |
| 38 最终收尾与文档同步 | `b9e0eb9`：`_normalize_rag` 新增唯一 `direct` 引用确定性前置排序；完成 `README.md`、`DELIVERY.md`、`HANDOFF.md` 全量收尾同步 |
| 39 实测精度与符号优化 | `1dc64bf`：`_normalize_rag` 按 1 位小数对齐浮点切片戳修复真实录音 `[G3]`；`validate_notes` 兼容切块边界句号消除 `[R4]` 跨段误杀；`max_chunk` 调至 `6.0s`；`asr_server.py` 新增按术语表按需启用的数学口语符号规范化（支持 `lim`/`f(x)`/`θ`/`δ` 等） |
| 40~41 三栏一体化工作台 | `a06c346` / `26c7273`：精简前端为三栏一体化工作台（左实时转写、中结构化总结、右动态生长离线 SVG 思维导图），支持流式绘制、10s 自动同步与节点跳回原话 |
| 42 整课 AI 逻辑导图引擎 | `efcc641`：新增 `app/mindmap.py`、`mindmap_cache` 持久化与 `POST /api/lessons/{id}/mindmap`，通读整课去噪提炼 2~3 层逻辑导图并彻底移除原始 ASR 碎句堆砌；`tests/test_mindmap.py` + `tests/test_web.py` 补充全套单测，并在 21 段高数真录音上由本机 7B 一次跑通 |
| 43 强化中栏核心要点精讲 | 本批：`app/pipeline.py` 新增 `_normalize_notes`（关键词长度/数量与顺序 id 确定性规整，不改动正文与原文），`app/store.py` + `app/web.py` 将 `reconstruct_lesson` 升级为原子替换去重并联动刷新导图；`app/mindmap.py` 增加每分支一句话精讲 `summary`，中栏顶部直接展示整课完整定理/条件/结论精讲与原话回跳 |

## 5. B1 实测对比硬数据（2026-12-02）

> 测试样本：`tests/fixtures/tts_1~3.wav`（Windows SAPI5 `Microsoft Huihui Desktop`，3 段干净 TTS 语音，共 **32.98s / 118 字**（去空白标点），不代表真实课堂噪声/多口音场景，真实课堂样本留占位 `[REAL_CLASSROOM_SAMPLE]`）。
> 平台声明：本机 Windows CPU 实测通过；**DCU 交付路由仅「依据文档，未实测」**。

### 5.1 ASR 离线评测对比（`scripts/eval_asr.py`，归一化去空白标点、保留大小写、不转数字）

| 后端与配置 | 3 段总耗时 | 逐段耗时 (tts_1 / tts_2 / tts_3) | 总 CER (`jiwer`) | 逐段 CER | 关键词命中 (`顶点式 / 大于零 / 小于零 / 系数`) | 额外 GPU 显存 |
|---|---|---|---|---|---|---|
| `whisper-small` int8 CPU（基线） | **7.117s** (RTF 0.216) | 2.567s / 2.330s / 2.220s | **13.56%** | 11.90% / 20.00% / 8.33% | **0/4**（顶点是/细数/大鱼鱼/小鱼鱼） | — |
| `FunASR` 带标点（无热词） | **1.497s** (RTF 0.045) | 0.800s / 0.380s / 0.318s | **4.24%** | 2.38% / 7.50% / 2.78% | **2/4**（大于零✅ 小于零✅ 顶点是❌ 细述❌） | **0 MiB** (199→199 MiB) |
| `FunASR` 不带标点 (`--no-punc`) | **1.570s** (RTF 0.048) | 0.791s / 0.428s / 0.351s | **4.24%** | 2.38% / 7.50% / 2.78% | **2/4**（大于零✅ 小于零✅） | **0 MiB** |
| `FunASR` 带标点 + 热词 (4 词) | **1.490s**（首轮）/ **1.312s**（热态） | 首轮 0.755/0.387/0.348s；热态 0.709/0.317/0.286s | **1.69%** | 0.00% / 2.50% / 2.78% | **4/4**（全部命中） | **0 MiB** |

- 标点单独耗时：`CT_Transformer` 单次推理实测约 **3–8 ms**（总耗时波动主要由 ONNXRuntime 首请求冷启动主导，不加标点 vs 加标点总耗时无明显劣势，建议默认开启标点）。
- 热词能力：`--hotwords-file` **已原生支持**（基于 `funasr_onnx.ContextualParaformer` 加载 `iic/speech_paraformer-large-contextual_asr_nat-zh-cn-16k-common-vocab8404-onnx`，读取 GLOSSARY 文件并注入 `hotwords` 参数）。

### 5.2 端到端全链路实测（`python scripts/e2e_audio.py --profile local`）

| 路径 | 音频总长 | ASR 耗时 | LLM 耗时 | 合计 / 30s 窗余量 | 校验结果 |
|---|---|---|---|---|---|
| `whisper-small` 基线 (`max_chunk=10s`) | 34.0s (6 块, emitted=5) | 25.7s | 18.8s | 44.5s (溢出) | `ok=False, errors=4 [R0 evidence too long]` |
| `FunASR` 带标点 (`max_chunk=10s`, 7B冷加载) | 34.0s (6 块, emitted=6) | **1.7s** | 20.0s (超时) | 21.7s | `ok=False, errors=2`（10s块劈断短尾句 + 首加载20s耗尽） |
| `FunASR` 带标点 (`max_chunk=6.0s`, 7B热态) | 34.0s (7 块, emitted=7) | **1.5s** | **10.3s** | **11.8s / 余量 18.2s** | **`ok=True, errors=0, warnings=2(R8)`** |

- 显存读数（`nvidia-smi`）：初始 `199 / 8151 MiB` → FunASR 加载并推理后 `199 / 8151 MiB`（**额外显存 +0 MiB**）→ Ollama 加载 `qwen2.5:7b-instruct` 后 `5084 / 8151 MiB`（剩余 `2815 MiB`）。

## 6. 新增依赖与本机环境事实

- 核心依赖 `requirements.txt` 共 6 项：`jsonschema`、`openai`、`jieba`、`genanki`、`prometheus_client`、`pypinyin>=0.51,<1`（实装 `pypinyin==0.55.0`，纯 Python wheel `py2.py3-none-any`，用途：P6 无声调多音字拼音距离校验；离线安装：`pip download -r requirements.txt -d wheelhouse && pip install --no-index --find-links wheelhouse -r requirements.txt`）。
- ASR 与评测新增依赖已独立写入 `requirements-asr.txt`（全部通过 `--only-binary=:all:` 零源码编译安装于 Python 3.14.7）：
  - `jiwer==4.0.0`（+ `rapidfuzz==3.14.7`）：`eval_asr.py` 与 `eval_correction.py` 计算标准 CER；
  - `funasr-onnx==0.3.2` + `onnxruntime==1.32.0`：Paraformer ONNX 含热词推理与 CT-Transformer 标点推理；
  - `modelscope==1.40.3`：拉取并本地缓存官方量化 ONNX 模型；
  - `fastapi==0.165.0`、`uvicorn==0.55.0`、`numpy==2.5.5`。
- 离线安装：`pip download -r requirements-asr.txt -d wheelhouse && pip install --no-index --find-links wheelhouse -r requirements-asr.txt`。

## 7. 批次 3 本机 7B 3×3 真跑与三档 CER 对比（2026-12-02）

> 模型：`qwen2.5:7b-instruct`（`ECHOCLASS_PROFILE=local`），术语表 `GLOSSARY: 二次函数|顶点式|对称轴|系数|开口方向`，语料：`tests/fixtures/asr_whisper_small_1~3.txt`。

| 样本 | 3 次运行 `ok` / `P_err` | 纠错耗时 (3次) vs 同窗 `recon` | 通过补丁 | 首轮拦截明细（未放宽 P6） | 原文 CER | 仅有锚 CER | 全部补丁 CER |
|---|---|---|---|---|---|---|---|
| `asr_whisper_small_1.txt` | 3/3 `ok=True`, `P_err=0` (attempts=2) | `1.559~1.686s` vs `10.782s` | `顶点是→顶点式` (`glossary`) | `h·k→h,k` 被 `P6 ③`（非汉字记号须逐字一致）拦截并在重试中剔除 | 11.90% | **9.52%** | 9.52% |
| `asr_whisper_small_2.txt` | 3/3 `ok=True`, `P_err=0` (attempts=2) | `1.189~1.351s` vs `5.136s` | `[]`（原文直通） | `大鱼鱼→大于零`、`小鱼鱼→小于零` 被 `P6 ②`（`yu`↔`ling` 距离 4>2）拦截并在重试中剔除（7B 未召回 `细数→系数`） | 20.00% | **20.00%** | 20.00% |
| `asr_whisper_small_3.txt` | 3/3 `ok=True`, `P_err=0` (attempts=1) | `0.280~0.408s` vs `11.232s` | `[]` | 无 | 8.33% | **8.33%** | 8.33% |
| **合计 (118 字)** | **9/9 `ok=True`, `P_err=0`** | 均远低于同窗 `recon` | 1 条有锚补丁 | 零违规放行 | **13.56%** | **12.71%** | **12.71%** |

- 结论：所有样本满足 `仅有锚 CER ≤ 原文 CER`、`P_err=0`、纠错耗时 ≤ 同窗 `recon` 耗时；`大鱼鱼→大于零` 按规则被 P6 严格拦下（严禁放宽 P6）。

## 8. B3 首窗优化前后真链路实测（2026-12-02，FunASR + 7B 实时喂流）

> 测试条件：`build_service` 实时（1x）喂入 34.03s `tts_1~3.wav`，`VadConfig(min_chunk=2.0, max_chunk=6.0, silence_run=0.4)`，`HOP_SECONDS=30.0s`。

| 配置 | 首窗覆盖 `seq_range` | 首窗延迟 (`first_lat`) | 30s 窗余量 | 次窗覆盖与延迟 (`second_lat`) | 推送事件数 |
|---|---|---|---|---|---|
| 改前 (`min_seg=1, min_sec=0, max_wait=0`) | `(1, 1)`（6s 碎片单段抢发） | `+10.55s`（`ok=True`） | `19.45s` | `(2, 6)` at `+46.04s`（`ok=False`, watermark=1） | 2 |
| **改后 (B3 默认 `min_seg=2, 8s, 8s`)** | **`(1, 2)`（双段 12s 合批）** | **`+16.76s`（热态）/ `+22.91s`（首轮）**（`ok=True`） | **`13.24s` / `7.09s`** | `(3, 6)` at `+59.00s`（`ok=False`, watermark=2） | 2 |

- 结论：首窗不再在 6s 首块后抢发单条短段，首窗有效覆盖与水位线推进均由 `1` 提升至 `2`（翻倍），首拍 30s 窗内完成重构（余量 `7.09~13.24s`）。

## 9. A11 次窗 `(2,3)` R5 失败复现与定性结论（2026-12-02）

- **复现输入**（FunASR 真实切分次窗 `WINDOW: 6.0-18.0`，两段原文毫无重叠）：
  - `[6.0-12.0] x减h的平方加k它的顶点坐标就是h逗号k。`
  - `[12.0-18.0] 这里系数a决定抛物线的开口方向，a大于零开口向上。`
- **连续 3 次 `qwen2.5:7b-instruct` 实测**：
  - Run 1 / Run 2：`ok=True, attempts=1, sec=7.50s / 7.61s`（`kp_01.text="顶点式 y=a(x-h)^2+k 的顶点坐标是 (h,k)"` 与 `df_01.statement="y=a(x-h)^2+k 形式的二次函数表达式"` 改写区分充分，4-gram 重合率 ≤60%，通过 R5）；
  - Run 3：`ok=False, reason="invalid", attempts=2, sec=11.61s`。两轮尝试均给出同一短语：
    `kp_01.text="顶点坐标是h,k"` 且 `df_01.statement="顶点坐标是h,k"`，触发 `[R0] minLength=10`（7 字）与 `[R5] definitions[1].text 与 key_points[1].text 跨类别改写重合率 100%`，单次重试未能修正。
- **定性结论**：**非代码切分/重叠输入缺陷**，属于 `7B` 模型在 `temperature=0.2` 下对短片段进行双类别抽取时的**随机性指令遵从边界**（同时 B3 合并首窗为 `(1,2)` 后已消除了 `(1,1)` 单段碎片并减少孤立短段窗口）。
- **合规处置（未改 `prompts/01`）**：严守红线未修改 `prompts/01-realtime-semantic-recon.md`。留待后续提示词人工评审建议：① 在约束 6 补充说明「同一原句同时进入 key_points 与 definitions 时，两类表述须从不同角度改写且各自 ≥10 字」；② 当连续出现短段重合错误时可考虑在重试提示中显式点明 `kp_01` 与 `df_01` 正文不可雷同。

## 10. B4 + A7(cards) 卡片分批与总预算实测（2026-12-02，本机 Ollama 7B）

> 样本：`tests/fixtures/cards_a.notes.json`（5 条笔记），`ECHOCLASS_PROFILE=local`，`CARDS_BUDGET=120.0s`。

| 模式 (`batch_size`) | `ok` | `sub_calls` | `sub_failed` | 生成卡片数 | 总耗时 | C 规则 error | 备注 |
|---|---|---|---|---|---|---|---|
| 改前 (`batch_size=1`) | `True` | `15` | `1` | `5` | `120.03s` | `0` | 触发 `cards_budget_exhausted` 总预算兜底 |
| 试验 (`batch_size=2`) | `True` | `13` (`-13.3%`) | `1` | `5` | `84.44s` (`-29.7%`) | `0` | 单条缺失自动回退隔离 |
| **定稿 (`batch_size=3`)** | **`True`** | **`11`** (`-26.7%`) | **`0`** | `5` | **`85.11s`** (`-29.1%`) | **`0`** | `smoke_live --live` 亦全绿 (`attempts=12, errors=0, warnings=0`) |

## 11. 自治队列进度（队列 1~8）
- [x] 1. 批次 3：`prompts/04` ASR 错字纠正并行旁路
- [x] 2. B3：单窗延迟与首窗抢发优化
- [x] 3. A11 遗留：次窗 R5 失败定性
- [x] 4. B4 + A7（cards）：卡片分批打包与总预算
- [x] 5. A8：补齐全部校验 Error/Warn 码 100% 覆盖
- [x] 6. B2：混合 Profile（`config/mixed.json`）
- [x] 7. B5：观测挂载与 Prometheus 告警规则
- [x] 8. B6：前端接入最小可运行静态样例

## 12. 收尾状态与人工待决项

- **本地工程收尾已完成**：全量回归门禁通过，工作台后端 (`app/store.py` + `app/web.py`) 与零构建无障碍前端 (`web/`) 已完整闭环。
- **本机实时启动命令**：
  - `python scripts/asr_server.py --backend funasr --port 8000`
  - `python scripts/run_server.py --profile local --port 8080`（浏览器访问 `http://127.0.0.1:8080/`）
- **仍需外部条件或人工拍板的遗留项**：
  1. **DCU 实机硬件验证**：在海光 DCU 环境验证 `config/dcu.json` + vLLM + FunASR 路由与离线 wheel 安装；
  2. **真实嘈杂课堂音频评测**：补齐真实课堂多口音/混响样本（替代当前 `[REAL_CLASSROOM_SAMPLE]` 占位与合成语音）；
  3. **云端真模型活体实测**：提供真实 `DASHSCOPE_API_KEY` 后执行 `--profile dev --live` 与 `--profile mixed --live`；
  4. **`prompts/01` 人工评审（可选）**：按第 9 节 A11 定性建议决定是否人工调整约束 6，以进一步降低 7B 短段 R5 重合概率。
