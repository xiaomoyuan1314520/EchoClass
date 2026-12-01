# HANDOFF · EchoClass 项目状态快照

> 用途：压缩上下文用。新会话只要读这一份 + `AGENTS.md`，就能接着干。
> 生成时间：2026-12-01 22:3x（本地 7B 已验证可用）

## 1. 项目是什么

面向听障学生的课堂实时语义重构系统：流式 ASR → 30 秒滚动窗口 → LLM 语义重构（JSON）→ 前端渲染。
本仓库交付：**提示词层 + 调用契约 + 校验器 + 业务编排**，不含前端 UI、不含真实麦克风驱动。
最终交付形态是 **DCU 本地部署（vLLM + 本地 ASR）**，开发期可用云端或本机 Ollama。

## 2. 仓库结构（E:\EchoClass，53+ 文件，11 个测试套件全绿）

```
prompts/    01 语义重构 / 02 RAG 追问 / 03 复习卡片   ← 只读，单一真相源
contracts/  *.schema.json（由 prompts 抽取生成）+ index.d.ts（由 schema 生成）
app/        settings client payload prompts validators pipeline
            asr audio_source scheduler retrieval anki metrics service
config/     dev.json（云端+环境变量） local.json（Ollama） dcu.json（vLLM）
tests/      契约·SDK·检索·Anki·metrics·service·schema·R6·TS·ASR·调度·e2e·规范化
DELIVERY.md 迁移 checklist / 离线 wheel / 线程模型 / 已知限制
AGENTS.md   开发约定（红线 7 条，含"先找现成的"）
```

## 3. 铁律（违反即返工）

1. `prompts/*.md` 只读，改动需人工评审；改法：先写失败 fixture → 改 validators → 改提示词 → 全绿。
2. 业务代码不出现具体地址/厂商名/模型名，一律走 `settings.py`。
3. 不许绕过 `client.py` 发 HTTP；不许假设 Key 存在（缺 Key 走 `DegradedMode` → 用户文案）。
4. 语义级问题只能是 warning，不许伪装成 error。
5. 先找现成方案：HTTP 用 openai SDK、schema 校验用 jsonschema、Anki 用 genanki、TS 类型生成、指标用 prometheus_client。
6. 门禁：`python tests/run_all.py` 必须全绿。

## 4. 已完成（git: e23e0e2 → b571aca → ca63c57）

| 条目 | 内容 |
|---|---|
| 1 ASR 采集 | `audio_source.py` VAD/固定分块、`asr.py` Segment 队列 + 单向尾→头去重（k≥8、时间差≤1s、90s/256 条观察窗）+ stats |
| 2 窗口调度 | `scheduler.py` 按 seq 水位线、预算取前缀（30s/1200 字）、节拍 HOP、连续失败 3 次才强制丢前缀、空 tick 不占节拍 |
| 3 渲染契约 | contracts 三份 schema + 生成的 `index.d.ts`，UI 归前端仓库 |
| 4 RAG 预裁剪 | `retrieval.py` jieba + 两窗口检索，零命中走两级降级**永不交空集** |
| 5 卡片导出 | `anki.py` genanki，GUID=guid_for(lesson_id, card_id) 跨进程稳定 |
| 6 观测 | `metrics.py` prometheus_client 文本导出，调用方显式记录，三层不埋点 |
| 7 服务装配 | `service.py` 三线程（采集/调度/推送）+ healthz + 优雅停止 |
| 8 真模型回归 | R5 放宽到同类内唯一、prompts/03 back.minLength 15→10、超时按用途 20/20/60 |
| 9 规范化 + 预热 | `build_cards` 输出规范化（排序/重编号/重算 card_count·sufficient·refs），`was_normalized` 标记；service 启动 warmup |

## 5. 真模型验证现状

| 路径 | 结果 |
|---|---|
| 云端 qwen-plus（百炼） | recon 一度挂 R5（已修）、rag 一次过、cards 20s 超时（已改 60s）；**后因账号 Arrearage 欠费停用** |
| 本机 qwen2.5:7b-instruct（Ollama, GGUF Q4_K_M 4.4GB） | recon ✅ ok / rag ✅ ok / cards ❌ 19 条 error（C5/C6/C7） |

**cards 在 7B 上的失败已定性：模型能力边界，不是提示词缺陷。** 证据：一次生成 10 张卡，`df_01` 占 4 张且全是同一句话的换问法；加"多侧面"约束后反而生成更多（kp_02 出 6 张）。云端强模型只挂长度，7B 挂结构。

**已定方案（第 10 条，待实施）**：分片生成——每条笔记单独一次调用（只出 1~3 张不同侧面），跨条目去重、数量补齐、排序重编号全部由代码做。

## 6. 本机环境事实

```
Python 3.14.7 · Node v26（npm 需经 cmd /c 调用，PowerShell 执行策略禁止 npm.ps1）
GPU RTX 5060 Laptop 8GB · RAM 31GB
Ollama 0.40.19 服务在 127.0.0.1:11434，CLI 在 %LOCALAPPDATA%\Programs\Ollama\ollama.exe（未进 PATH）
模型 qwen2.5:7b-instruct 已注册（由 ModelScope GGUF + .models/Modelfile 创建）
网络：Ollama 官方 registry 仅 250KB/s，ModelScope ~13MB/s → 以后拉模型一律走 ModelScope
```

常用命令：

```powershell
cd E:\EchoClass
python tests/run_all.py                                  # 门禁
$env:ECHOCLASS_PROFILE="local"; python scripts/smoke_live.py --live   # 本机真模型冒烟
$env:ECHOCLASS_PROFILE="dev";   python scripts/smoke_live.py --live   # 云端（需 Key + 不欠费）
```

## 7. 下一步（第 10 条，指令已发给 CodeBuddy）

1. prompts/03 新增【单条目模式】一节（人工评审已通过）
2. `pipeline.build_cards` 改分片：按条目并发 4 线程调用 → 合并 → 4-gram 去重 → 不足 10 张追加 → 交给规范化层
3. cards 超时提到 120s；`PipelineResult` 增加 `sub_calls` / `dropped_cards`
4. 测试：单条目模式、合并去重、并发失败隔离、数量补齐、端到端真跑
5. metrics 增加 `sub_calls_total` / `dropped_cards_total`

验收标准：本地 7B 真跑后 **C7 归零、C5 显著下降**；分片必须真的每片只喂一条笔记。

## 8. 已知限制（照实记录，别美化）

- ASR 若返回累积文本，去重会漏（阈值：`deduped/received > 0.35` 判为累积，需上增量适配器）
- `index.d.ts` 因 `ignoreMinAndMaxItems` 只把 maxItems 写进 JSDoc，前端不要当无长度约束
- 难度标签 C9 的语义一致性机器判不了，只验数量分布
- R8 / G4 / G10 是 warning，不构成机器保证
- 分片生成会让云端调用成本 × 笔记条目数（5 条 → 5 次），课后场景可接受，需写进 DELIVERY
- ASR 的 `/v1/audio/transcriptions` 路径**至今零真实验证**（本地无 whisper 服务）
