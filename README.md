# EchoClass — 面向听障学生的课堂实时语义重构与动态思维导图工作台

| 参赛信息项 | 内容 |
|---|---|
| **参赛编号** | `DCU2026-036`（项目标识：`tool-036`） |
| **参赛赛道** | 第三赛道 · AI 作品创新应用 |
| **提交阶段** | 预赛 |
| **所在学院** | 计算机科学与工程学院（软件工程鸿蒙） |
| **队伍名称** | `Participation counts` |
| **团队成员** | 肖佳旺（队长） |
| **指导教师** | 何大成 |
| **作品名称** | EchoClass — 面向听障学生的课堂实时语义重构与动态思维导图工作台 |

面向听障与重听学生的课堂实时语义重构工作台。本仓库包含**提示词层 + 调用契约 + 校验器 + ASR 采集层 + 窗口调度层 + Web 服务网关 + 无障碍前端工作台 + 参赛文档**。

```
EchoClass/
├─ prompts/                     四份定稿系统提示词（只读，单一真相源）
│   ├─ 01-realtime-semantic-recon.md    流式窗口 → 结构化笔记 JSON
│   ├─ 02-post-class-rag.md             课后追问 → 带时间戳回链的答案
│   ├─ 03-review-cards.md               整课笔记 → Anki 问答卡片
│   └─ 04-asr-correction.md             ASR 同音错字并行纠错旁路
├─ contracts/                   四份 JSON Schema + index.d.ts 类型定义
├─ config/
│   ├─ dev.json                 开发阶段：云端 OpenAI 兼容接口 + 环境变量鉴权
│   ├─ local.json               本机联调：Ollama 7B + 本地 FunASR
│   ├─ mixed.json               混合模式：本地 FunASR + 云端 LLM
│   ├─ dcu.json                 交付阶段：本地 vLLM + 本地 FunASR
│   └─ presets.json             前端「模型设置」弹窗可选 LLM 与 ASR 引擎预设
├─ app/
│   ├─ settings.py              配置装载（dev / local / mixed / dcu + 用户热配置）
│   ├─ client.py                唯一的模型调用层（chat_json / transcribe_chunk）
│   ├─ audio_source.py          自适应抗噪 VAD / 静音过滤 / PCM 分块
│   ├─ asr.py                   segment 队列、跨窗去重与统计
│   ├─ scheduler.py             节拍、首窗冷启动门槛、预算选段、水位线与降级横幅
│   ├─ correction.py            纠错锚点分类、安全打补丁与无锚建议后缀
│   ├─ mindmap.py               增量动态思维导图提炼、历史分支保留与左栏顺句润色
│   ├─ retrieval.py             基于 jieba 的 RAG 服务端预裁剪与两级降级
│   ├─ anki.py                  Anki `.apkg` 导出（稳定 GUID 与 tag）
│   ├─ metrics.py               Prometheus 文本指标导出
│   ├─ payload.py               四份提示词的输入格式拼装
│   ├─ prompts.py               提示词装载 + 硬编码地址守卫
│   ├─ validators.py            R / G / C / P 规则的可执行实现（含脱敏双通道）
│   ├─ pipeline.py              三用途 + 纠错旁路流水线（含确定性规范化与预算封顶）
│   ├─ service.py               三线程并发编排（含秒级快轨段回调与平滑停机）
│   ├─ store.py                 SQLite WAL 课程持久化、整课合并与短切片合并
│   └─ web.py                   FastAPI REST + WebSocket 实时网关
├─ docs/
│   ├─ 作品说明书.md                    第三赛道预赛《作品说明书》（Markdown 原稿）
│   ├─ 作品说明书-DCU2026-036-EchoClass.docx  可直接打印签名的 Word 版《作品说明书》
│   ├─ 报名表-tool-036-DCU2026-036.docx       校赛官方报名表（含 Markdown 原稿）
│   ├─ GitLab提交说明.md                学校 GitLab 仓库简介、LFS 推送与最终提交 Issue 模板
│   └─ images/                          高数/英语课堂实测运行截图
├─ demo/                        课堂演示录屏与实拍视频（由 Git LFS 提交至比赛仓库）
├─ release/                     Windows 离线发行包 EchoClass-win64.zip（由 Git LFS 提交至比赛仓库）
├─ scripts/                     ASR 服务（含远场高通与响度归一化）、桌面启动器与 PyInstaller 打包脚本
├─ web/                         零构建听障无障碍前端工作台（三栏布局 + 移动端自适应）
├─ examples/                    前端静态预览最小样例（viewer.html + 示例 JSON）
└─ tests/                       25 个测试套件
    └─ run_all.py               汇总测试入口
```

## 评审快速运行与核验入口

1. **方式一：Windows 离线桌面发行包（免配环境，推荐评审直接使用）**
   - 解压分发包 `EchoClass-win64.zip`，双击目录内的 `EchoClass.exe` 启动；
   - 安装包已内置 FunASR Paraformer-zh 与 CT-Transformer ONNX 离线权重，语音识别在本地 CPU 运行；
   - 首次启动会自动弹出「⚙ 模型设置」，填入 DeepSeek / 阿里云百炼 / 智谱 / 硅基流动等任意 OpenAI 兼容 API Key，或点击「🔍 检测本机 Ollama」即可启用实时语义总结与动态思维导图；若暂不配 Key，软件将优雅降级展示缺失提示并正常提供本地实时语音字幕。
2. **方式二：源码运行与自动化测试核验**
   - 环境要求：Python 3.10+（开发验证环境为 Python 3.14.7），依赖见 `requirements.txt` 与 `requirements-asr.txt`；
   - 运行全部 25 组自动化契约与单元测试：`python tests/run_all.py`；
   - 一键启动桌面工作台：`python scripts/desktop_app.py`（默认仅监听 `127.0.0.1`）。

## 软硬件环境、依赖版本、安装步骤与模型获取

- **软硬件环境**：Windows 10/11 64 位（源码运行亦支持 Linux / macOS），x86_64 CPU，建议 ≥ 8 GB 内存、可用磁盘空间 ≥ 3 GB；**无需独立 GPU**（本地 FunASR ONNX 推理全程在 CPU 运行，0 MiB 显存占用）；现代浏览器（Chrome / Edge）。
- **核心依赖版本**：
  - Python `>=3.10`（当前开发与打包验证版本：`Python 3.14.7`）
  - 核心契约与网关依赖（[requirements.txt](requirements.txt)）：`openai>=1.40,<2`、`jsonschema>=4.20,<5`、`jieba>=0.42,<1`、`genanki>=0.13,<1`、`prometheus_client>=0.20,<1`、`pypinyin>=0.51,<1`
  - 本地 ASR 与 Web 网关依赖（[requirements-asr.txt](requirements-asr.txt)）：`funasr-onnx>=0.3.2,<1`、`onnxruntime>=1.20,<2`、`modelscope>=1.20,<2`、`numpy>=1.26,<3`、`fastapi>=0.115,<1`、`uvicorn>=0.30,<1`、`jiwer>=4.0,<5`
  - 桌面打包依赖（仅重新构建 `.exe` 时需要）：`pyinstaller>=6.10,<7`
- **安装步骤**：
  ```bash
  pip install -r requirements.txt
  pip install -r requirements-asr.txt   # 启用本地 FunASR 与完整工作台时安装
  ```
  离线环境可先在联网机执行 `pip download -r requirements.txt -r requirements-asr.txt -d wheelhouse`，再在离线环境执行 `pip install --no-index --find-links wheelhouse -r requirements.txt -r requirements-asr.txt`。
- **公共模型版本与获取方式**：
  - 语音识别模型：`iic/speech_paraformer-large-contextual_asr_nat-zh-cn-16k-common-vocab8404-onnx`（ModelScope `master` 分支 ONNX 量化版，支持课程热词偏置）
  - 标点恢复模型：`damo/punc_ct-transformer_zh-cn-common-vocab272727-onnx`（ModelScope `master` 分支 ONNX 量化版）
  - 获取方式：Windows 离线发行包 `EchoClass-win64.zip` 已内置上述模型至 `models/asr` 与 `models/punc` 目录，解压即用；源码模式首次启动时由 `modelscope` 自动拉取并缓存至本机。大语言模型通过标准 OpenAI 兼容协议接入，用户在界面填写自备 API Key 或连接本机 Ollama（仓库不内置任何密钥）。

## 迁移约定（交付阶段只改配置）

| | dev | dcu |
|---|---|---|
| base_url | 云端兼容接口 | 本地 vLLM |
| api_key | `DASHSCOPE_API_KEY` 环境变量 | 字面量 `EMPTY` |
| 切换方式 | `ECHOCLASS_PROFILE=dev`（默认） | `ECHOCLASS_PROFILE=dcu` |

DCU 离线环境需要预下载 `openai` / `jsonschema` / `jieba` / `genanki` / `prometheus_client` / `pypinyin` 及其依赖 wheel（见 `requirements.txt`），完整 Web 网关与本地 FunASR 还需按 `requirements-asr.txt` 预下载 wheel，再离线安装。

业务代码中：

- 不出现任何具体地址、厂商名、模型名 → `tests/test_prompts_are_portable` 与 `test_profiles_only_differ_in_config` 守护；
- 只调 `pipeline.recon_window / answer_question / build_cards`；
- Key 缺失时抛 `DegradedMode`，`pipeline` 把它转成 `PipelineResult.message` 的直接展示文案，不抛崩、不静默。

## 跑测试与启动完整工作台

```bash
python tests/run_all.py          # 全部通过才算可交付
```

一键体验完整课堂工作台（local / mixed / dcu）：

```bash
python scripts/asr_server.py --backend funasr --port 8000   # 终端 A（本地 ASR）
python scripts/run_server.py --profile local --port 8080    # 终端 B（打开 http://127.0.0.1:8080/）
```

桌面单文件启动与 Windows 打包分发（本机 CPU 语音转写 + 应用内填任意 OpenAI 兼容 API Key 或自动检测本机 Ollama；服务只监听本机 127.0.0.1）：

```bash
python scripts/desktop_app.py                               # 源码态一键拉起 ASR + Web + 控制面板
python scripts/build_windows.py --zip                       # 打包生成 dist/EchoClass/EchoClass.exe 与分发 zip
python scripts/build_windows.py --bundle-models --zip       # 附带本机缓存的 FunASR ONNX 离线权重一起打包
```

运行时依赖见 `requirements.txt`（完整网关与本地 ASR 依赖见 `requirements-asr.txt`，桌面打包还需安装 `pyinstaller>=6.10,<7`）；模型调用已走 `openai` 官方 SDK，结构校验走 `jsonschema`，指标导出走 `prometheus_client`。

### 工作台使用速览

1. **模型与 API 设置（开箱即用）**：点击右上角「⚙ 模型设置」或状态胶囊即可选择 DeepSeek、阿里云百炼、智谱、硅基流动或自定义 OpenAI 兼容接口并填写 API Key，也可点击「🔍 检测本机 Ollama」免 Key 运行；同时支持在设置页「5. 语音识别引擎（ASR）」切换**本机离线 FunASR**（含远场零相位高通滤波与响度归一化预处理）或**云端高精度 ASR**（如硅基流动 SenseVoiceSmall），保存后持久化到 `user_settings.json`（打包版位于 `%LOCALAPPDATA%\EchoClass\user_settings.json`）并实时热生效。
2. **建课与按课名生成术语**：在工作台输入课程名称（默认留空，可点击「✨ 按课名生成术语」一键匹配专业术语表），点击「创建课堂并进入」，系统会自动把热词透传至 FunASR 与纠错旁路。
3. **三栏实时工作台**：支持浏览器麦克风 `AudioWorklet`（跨回调箱式滤波抗混叠重采样）实时收音与「系统内录（网课）」无损采音。左栏秒级推送实时字幕（纠错展示自动顺句润色，同时保留原话可切换对比），中栏为核心要点精讲（点击时间标签跳回对应字幕），右栏为每 20 秒增量生长的思维导图（自动保留早期分支，支持缩放/重播/SVG 导出）；支持高对比主题与三档字号调节，窗口拉窄时自动切换为底部三页签布局。
4. **历史记录管理**：支持在课程列表删除历史课程（级联清理音频分段/笔记/问答/卡片）。

## 真模型冒烟

默认 dry-run，只打印将要发送的 prompt/user_content 与打码配置，不发请求、不打印 Key：

```bash
python scripts/smoke_live.py
```

真发请求必须显式加 `--live`：

```bash
ECHOCLASS_PROFILE=dev python scripts/smoke_live.py --live
```

脚本依次跑一次 recon、rag、cards，并打印每个结果的 `reason`、`attempts` 与完整 `validate_*` report（errors + warnings）。

## 四份提示词与校验器的对应关系

| 用途 | 提示词 | 校验函数 | 后校验规则 |
|---|---|---|---|
| 实时语义重构 | `01-realtime-semantic-recon.md` | `validate_notes(raw_input, obj)` | R1~R10 |
| 课后 RAG 追问 | `02-post-class-rag.md` | `validate_rag(slices_text, obj)` | G1~G12 |
| 复习卡片 | `03-review-cards.md` | `validate_cards(notes, obj)` | C1~C12 |
| ASR 错字纠正 | `04-asr-correction.md` | `validate_correction(raw_input, obj)` | P1~P9 / W1~W2 |

校验器分两档：

- **errors**：机器可判定（evidence 子串命中、时间戳来源、id 序列、数量上限、固定拒答句式、
  正面泄题、挖空语法、排序…）→ 直接卡住并触发一次回灌重试；
- **warnings**：语义级、机器判不准（是否真的没编造、难度是否贴切、coverage=full 是否成立、
  汉字重合率偏高…）→ 只记录，交给灰度比对或人工抽检。

## 核心模块演进与实现记录

1. ~~**ASR 流**：把麦克风/PCM 切块送 `OpenAIClient.transcribe_chunk`，维护带时间戳的 segment 队列；
   注意 30 秒滚动窗口的推进与跨窗口去重（提示词已声明"本窗口不跨窗去重"，去重应在上游做）。~~
   已完成：`app/audio_source.py` 做 VAD/静音分块（无 VAD 退化为固定 5 秒，不感知窗口）；`app/asr.py` 生成真实时间戳 segment，在采集层做单向尾部→头部边界去重（90 秒 / 256 条观察窗），缺 Key 与接口错误走 `DegradedNotice` 和 `stats()`，不抛崩、不静默。`speaker` 恒为空，由 `payload.compose_window_input` 省略说话人前缀。窗口边界取选中片段的 min start / max end，留给第 2 步调度层。
2. ~~**窗口调度**：每 30 秒取尾部窗口，调 `pipeline.recon_window`，把 `PipelineResult.data` 直推前端；
   `ok=False` 时用 `PipelineResult.message` 做降级横幅。~~
   已完成：`app/scheduler.py` 的 `tick(now_ts, force=False)` 按节拍返回窗口；按 `Segment.seq` 升序取前缀，任一时间/字数预算先到即停，窗口边界仍取选中段 min start / max end。`watermark` 成功才推进；连续失败达到 3 次且字符积压超 3 倍预算才丢最新窗口之前的前缀，`dropped_segments` 暴露丢弃内容；正常积压逐窗排空，空 tick 不占节拍。`PipelineResult.reason` 映射 `Banner.level`，`report.errors` 写入 200 条有界日志。`compose_rag_input` 与 `compose_window_input` 已统一省略空/未知说话人前缀。
3. ~~**前端渲染**：按 schema 渲染五类卡片；`coverage` 与 `prequestion.basis` 可直接驱动 UI 状态。~~
   已完成：零构建原生无障碍工作台位于 `web/`（`index.html` / `styles.css` / `app.js` / `audio-processor.js`），由 `app/web.py` + `scripts/run_server.py` 托管；支持浏览器麦克风 `AudioWorklet`（16kHz PCM + 实时音量电平条）与「系统内录（网课）」双路采音、抗噪自适应 VAD、高对比主题与三档字号调节、实时纠错润色/原始转写双视角字幕、evidence 点击回跳、每 20 秒增量动态生长思维导图、课后 RAG 追问与挖空卡片 `.apkg` 导出，跨窗持久化由标准库 `sqlite3` (`app/store.py`) 支撑。
4. ~~**RAG 检索**：`slices` 超过 60 条或 6000 字时按提示词【检索裁剪规则】在服务端预裁剪，
   把裁剪结果作为 `slices` 传入 `pipeline.answer_question`（提示词内的裁剪规则是兜底，不是主路径）。~~
   已完成：`app/retrieval.py` 的 `select_slices(question, notes, slices)` 是纯函数，按 jieba 分词做字面重叠，严格对齐提示词 1~5 步；`RetrievalResult` 暴露 `selected` 与 `debug(matched_notes / matched_slice_ids / total_slices / total_chars / kept_chars / bypass)`，服务端预裁剪永不交空集：零命中走 L1 单字动作词宽松召回与 L2 最近/字符共现降级；`not_found` 仅用于观测与 debug，prompts/02 规则 5 的 not_covered 由模型依据切片内容自行判断。`jieba` 在模块导入时预热一次，首个请求不再承担建词典开销。`pipeline.answer_question(..., pretrim=True)` 默认先裁剪再拼 `compose_rag_input`，裁剪逻辑不写在 pipeline 内。引入 `jieba>=0.42,<1` 是因为它是社区成熟中文分词方案，避免自造 tokenizer；DCU 需预下载 wheel。
5. ~~**卡片导出**：`cards[].id` 作 Anki GUID、`note_ref` 作 tag，重复生成不会产生重复卡片。~~
   已完成：`app/anki.py` 用 `genanki.guid_for(lesson_id, card.id)` 生成稳定 GUID，同一课重跑不重复；tags 含 `note_ref` 与 `type`；front/back 为两字段，`time_label` 由 `start_ts/end_ts` 换算后放第三字段，不进入复习模板。空 cards 直接抛 `ValueError`。DCU 离线需预下载 `genanki` wheel。
6. ~~**观测**：记录 `PipelineResult.attempts`、`report.errors` 频次，作为提示词迭代的输入。~~
   已完成：`app/metrics.py` 用 `prometheus_client` 的 `CollectorRegistry` + `generate_latest()` 导出文本指标，不起 HTTP server；记录由调用方在拿到结果后调用，scheduler / pipeline / asr 保持纯净。DCU 迁移、线程模型、已知限制与一键验收见 `DELIVERY.md`。

## 前端接入

- `contracts/notes.schema.json` → 实时窗口页，对应 `Notes`；五组 sections 固定顺序为 `key_points` / `definitions` / `emphasis` / `todos` / `prequestion`。
- `contracts/rag.schema.json` → 课后追问页，对应 `Rag`。
- `contracts/cards.schema.json` → 复习卡片页，对应 `Cards`。
- `contracts/correction.schema.json` → ASR 纠错旁路，对应 `Correction`。
- `contracts/index.d.ts` 由 `node scripts/gen_types.mjs` 从四份 schema 生成；改 schema 后必须重跑并提交。生成器启用 `ignoreMinAndMaxItems`，`maxItems` 只写进 JSDoc，前端不要当作无长度约束使用。
- `WindowResult.banners[].level` 只传语义 token：`degraded` / `error` / `dropped`；前端自行映射样式，不传颜色值或 CSS。
- 最小静态预览样例：`examples/viewer.html` + `examples/sample_window_view.json`（零构建依赖，浏览器直接打开即可预览 `Service._to_view` 五类笔记、降级横幅与 `原文〔建议：to〕` 纠错高亮，亦可通过文件选择器加载自定义窗口 JSON）。

## 为什么没有现成方案

先找现成方案：结构判断直接用 `jsonschema` Draft7；模型调用已换 `openai` 官方 SDK；`contracts/*.json` 由 `python scripts/extract_schemas.py` 从 `prompts/*.md` 抽取，`test_schemas_match_prompts` 防止提示词与 schema 漂移。仍自研的只剩：

- `app/retrieval.py` 的裁剪编排：`jieba` 负责分词，但提示词 1~5 步的时间窗、字数/条数预算与邻居回补是业务规则，无现成方案。
- `validators.py` 的跨字段规则：evidence 子串命中、时间戳来源、id 序列、覆盖度一致性等 schema 表达不了，只能自研。
- `app/scheduler.py` / `asr.py`：节拍、水位线、去重、积压淘汰是业务编排，没有现成替代。
- `app/correction.py`：按 GLOSSARY / 上下文锚点分类、无锚建议后缀渲染与 notes evidence 展示映射属于产品特定旁路规则，无现成通用库。
- `app/store.py` / `app/web.py`：复用 Python 标准库 `sqlite3` 与已装 `fastapi` / `uvicorn` 做轻量会话落盘与 WebSocket 转发，不引入重量级 ORM，整课跨窗去重与重编号 (`merge_lesson_notes`) 为 EchoClass 契约特定编排。
- `app/mindmap.py`：整课连续转写上下文去噪拼接、时间戳边界裁剪与 2~3 层主题结构树清洗属于 EchoClass 课堂导图特定编排，底层模型调用统一复用 `OpenAIClient.chat_json`，前端导出与渲染采用离线原生 SVG，无外部 CDN 依赖。
- viewmodel / TS 类型：已由 schema 生成，不自研；`contracts/index.d.ts` 是交付产物，改 schema 后重跑 `node scripts/gen_types.mjs`。

## 已知取舍

- 提示词里三处示例为了让校验器可跑通都收敛成了短样例（`card_count=4/3`、`sufficient=false`），
  真实运行时按【数量与选择规则】输出 10~20 张。
- `C4 / G4 / G10`（是否编造、是否有外部知识）依赖语义判断，校验器只给 warning，
  不假装能机器证明。
- 2026-12-01 真模型回归留痕：`prompts/03` 的 `back.minLength` 从 15 降到 10，因为「顶点式是什么」的合法答案是 `y=a(x-h)^2+k。`（13 字）；`prompts/01` 约束 6 补充跨类别 evidence 共用例外；`validators.py` 的 R5 改为同类 evidence 唯一、跨类别允许共用但 text 汉字 4-gram 重合率 >60% 仍报 R5。
