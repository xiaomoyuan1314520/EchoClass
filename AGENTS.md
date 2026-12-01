# AGENTS.md · EchoClass 开发约定（CodeBuddy / 任何编码 Agent 先读这个）

## 项目一句话

面向听障学生的课堂实时语义重构系统：流式 ASR → 30 秒滚动窗口 → LLM 语义重构（结构化 JSON）→ 前端实时渲染。
本仓库已包含**提示词层 + 调用契约 + 契约测试**，缺少的是采集层、调度层、渲染层。

## 先读什么

1. `README.md` —— 目录结构、双 profile 迁移约定、待实现清单
2. `app/pipeline.py` —— 业务代码唯一入口
3. `app/validators.py` —— 提示词规则的可执行版本（改提示词必须同步改这里）
4. `prompts/01~03-*.md` —— **只读**，见下方红线

## 跑起来

```bash
pip install -r requirements.txt   # 依赖见下，DCU 内网需配镜像
python tests/run_all.py           # 全部通过，你的改动不许把它跑挂
```

Python 3.10+。当前依赖：`jsonschema`（结构校验）。历史遗留的自研模块（HTTP 客户端、结构校验）按第 7 条逐步替换，
替换时必须保持接口不变、测试全绿。

## 红线（违反即返工）

1. **不许改 `prompts/*.md` 的语义**。这三份是已定稿的运行时系统提示词，改动要人工评审；需要调整行为时先改 `validators.py` 对应的 R/G/C 规则并补测试，再谈提示词。
2. **不许在业务代码里出现具体地址、厂商名、模型名**（`dashscope`、`127.0.0.1`、`qwen-*` 之类）。一律走 `app/settings.py` 的 `Settings/Endpoint`。
3. **不许绕过 `app/client.py` 直接发 HTTP**。ASR 与 LLM 都必须经过这一个调用层，否则交付阶段切不到本地 vLLM。
4. **不许假设 API Key 存在**。缺 Key 走 `DegradedMode` → `PipelineResult.message` 展示文案，不许抛崩、不许静默吞掉。
5. **不许把校验器判不了的事写成 error**。语义级问题（是否编造、难度是否贴切）只能是 warning，不许假装能机器证明。
6. **不许提交 `__pycache__`、临时脚本、密钥文件**（加 `.gitignore`）。
7. **先找现成的，再考虑自己写**。新增能力前按顺序查：
   ① 项目已装依赖 → ② 官方 SDK / 事实标准库 → ③ 社区成熟方案（看维护活跃度与 issue 质量）→ ④ 最后才自己写。
   - 禁止重复造轮子：不许自写 HTTP 客户端（用 `openai` 官方 SDK，它同样支持自定义 `base_url` 指向本地 vLLM）、
     不许自写 JSON Schema 结构校验（用 `jsonschema`）、不许手抄 schema 里的字段成 Python 类
     （用 `datamodel-code-generator` 从 schema 生成）、不许自写 Anki 打包（用 `genanki`）、
     不许手写前端类型定义（用 `json-schema-to-typescript` 从同一份 schema 生成）。
   - 每个自研模块必须在 `README.md` 的「为什么没有现成方案」一节写一句理由。写不出理由，就是该用现成的。
   - 新增依赖必须同步 `requirements.txt`，并在同一轮汇报里说明版本、用途、离线安装方式（DCU 内网需镜像）。
   - 用现成库不等于放弃红线：地址/凭据仍只在 `settings.py`，模型调用仍只经 `client.py`，提示词仍只读。

## 待实现顺序（做完一条报一条，别一次全铺开）

1. **ASR 采集**：麦克风/PCM 分块 → `OpenAIClient.transcribe_chunk` → 带 `start_ts/end_ts/speaker` 的 segment 队列。
   注意：**跨窗口去重必须在这一层做**（提示词已声明"本窗口不做跨窗去重"，不能塞给模型）。
2. ~~**窗口调度**：每 30 秒取尾部窗口 → `pipeline.recon_window(...)` → `PipelineResult.data` 直推前端；
   `ok=False` 时用 `message` 做降级横幅，并把 `report.errors` 记入日志。~~
   已完成：`app/scheduler.py` 按节拍/预算取 seq 前缀，水位线成功才推进；连续失败达到 3 次且字符积压超限才强制丢前缀并暴露 `dropped_segments`，正常积压逐窗排空；空 tick 不占节拍。`PipelineResult.reason` 映射前端横幅，`report.errors` 进有界结构化日志。
3. **前端渲染**：按 `prompts/01` 的 schema 渲染五类卡片；`coverage`、`prequestion.basis` 可直接驱动 UI 状态。
4. ~~**RAG 检索预裁剪**：切片 >60 条或 >6000 字时，在服务端按 `prompts/02`【检索裁剪规则】预裁剪后再调 `pipeline.answer_question`（提示词内规则是兜底，不是主路径）。~~
   已完成：`app/retrieval.py` 用预热的 jieba 做字面重叠分词，纯函数 `select_slices` 对齐提示词 1~5 步，返回 `selected` / `debug` / `not_found`；零命中走两级降级且永不交空集，not_covered 由模型判断；`pipeline.answer_question(pretrim=True)` 默认先裁剪再拼输入。
5. ~~**卡片导出**：`cards[].id` 作 Anki GUID、`note_ref` 作 tag。~~
   已完成：`app/anki.py` 用 `genanki.guid_for(lesson_id, card.id)` 生成稳定 GUID，tags 含 `note_ref` 与 `type`，时间戳进入第三字段不污染复习面；空 cards 直接报错。
6. ~~**观测**：统计 `PipelineResult.attempts` 与 `report.errors` 频次，作为提示词迭代依据。~~
   已完成：`app/metrics.py` 用 `prometheus_client` 的 `CollectorRegistry` 与 `generate_latest()` 文本导出，记录器由调用方显式调用，不在 scheduler / pipeline / asr 插埋点。交付说明见 `DELIVERY.md`。

## 完成定义（DoD）

- 新增逻辑有对应测试，`python tests/run_all.py` 全部通过；
- 没有新增硬编码地址/模型名（`test_prompts_are_portable` 会拦）；
- dev / dcu 两个 profile 下行为一致，只差配置；
- 交接说明写进 `README.md` 的待实现清单，划掉已完成项。

## 改提示词时的正确姿势

1. 先写一个让当前输出失败的 fixture（放 `tests/fixtures/`）；
2. 在 `validators.py` 加规则并让该 fixture 失败；
3. 再改 `prompts/*.md` 的对应约束，让模型能通过；
4. 全量测试绿了才算改完。
