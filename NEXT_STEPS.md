# NEXT_STEPS · 交接任务书（给下一个 Agent）

> 生成于 2026-12-02。上一个 Agent（CodeBuddy）额度用尽，本文件是交接契约。
> 先读：`AGENTS.md`（开发约定）→ `HANDOFF.md`（状态快照）→ 本文件（任务）→ `DELIVERY.md`（交付说明）。

## 0. 交接前的第一件事（必做）

工作区有 9 个未提交改动，先把它们提交，作为你的基线：

```bash
git add -A && git commit -m "第13条 ASR 本地化与端到端联调"
git log --oneline | head -3
```

内容：`scripts/asr_server.py`、`scripts/e2e_audio.py`、`tests/fixtures/tts_*.wav`、
`DELIVERY.md` 第 6 节、`requirements.txt` ASR 依赖注释、`config/local.json` 模型名、`.gitignore` 白名单。

## 1. 现状（已验收的事实，不要重复验证）

- 三份提示词 + 契约 + 校验器 + 业务编排全部完成，`python tests/run_all.py` 14 套件全绿。
- 两套模型后端都真跑通过：云端 `qwen-plus`（三件套 ok）、本机 `qwen2.5:7b-instruct`（三件套 ok）。
- 端到端真链路跑通过：TTS 音频 → 分块 → 真 whisper 转写 → 去重 → 窗口 → 真 7B 重构 → 合法 JSON。
  实测：24.3s 音频，ASR 8.5s + LLM 10.8s = 19.3s，30s 窗口余量 10.7s。
- 云端 ASR **不可用**：百炼 `/compatible-mode/v1/audio/transcriptions` 返回 404。已在 DELIVERY 记录，别再试。

本地服务启动方式：

```bash
python scripts/asr_server.py --model small --port 8000   # 终端 A（首次加载约 25s）
python scripts/e2e_audio.py --profile local              # 终端 B
```

## 2. 审计清单（先检验，不改代码）

按顺序执行，每条给出「通过 / 不通过 + 证据」。不通过先报，不要顺手改。

| # | 审计项 | 判定方式 |
|---|---|---|
| A1 | 门禁是否真绿 | `python tests/run_all.py`，逐个套件看数字，不接受"全部通过"一句话 |
| A2 | 是否有密钥泄漏进仓库历史 | `git log -S "sk-" --oneline`、`git log -S "ark-" --oneline`、`git grep -i "dashscope\|api_key=\|127.0.0.1"` |
| A3 | 硬编码扫描 | `app/` 下不得出现具体地址、厂商名、模型名；`test_prompts_are_portable` 之外再人工过一遍 |
| A4 | 全新环境能否装起来 | 建临时 venv → `pip install -r requirements.txt` → 跑 `run_all`。当前 requirements **不含 ASR 依赖**，判断是否要拆 `requirements-asr.txt` |
| A5 | 临时文件是否清理 | 跑一次 `e2e_audio.py`，看 `%TEMP%` 下有无残留 wav；`AudioSource` 的 TemporaryDirectory 生命周期 |
| A6 | 线程/并发安全 | `MetricsRecorder`、`SchedulerLogEntry` deque、`Service` 三线程在真实 LLM 下是否有竞态；`build_cards` 的 `ThreadPoolExecutor(max_workers=4)` 与 client 是否线程安全 |
| A7 | 超时矩阵是否自洽 | recon 20s / rag 20s / cards 60s；cards 分片最多 4 并发 × 2 次重试 + 补齐轮次，最坏总耗时会到多少 |
| A8 | 错误码覆盖 | 把 `validators.py` 里的 R/G/C 码列全，标注哪些有测试触发、哪些没有。产出覆盖率矩阵 |
| A9 | 隐私 | 日志/指标里是否会打印课堂转写文本、学生提问、音频内容。听障场景对隐私敏感，`print`/`logger` 全查一遍 |
| A10 | 文档一致性 | `HANDOFF.md` 说的与代码实际是否一致（尤其"待办第 10 条已完成"是否已更新） |
| A11 | 真实 service 链路 | `service.py` 三线程目前只在假 client 上测过。用真 ASR + 真 LLM 喂一段音频跑一次，看时序（首窗延迟、水位线、推送队列） |
| A12 | 死代码/占位符 | `TODO`、`FIXME`、`placeholder`、`pass  #` 全仓库扫一遍 |

## 3. 优化清单（审计出报告后再动手，按优先级）

| # | 优化项 | 理由 | 验收 |
|---|---|---|---|
| B1 | ASR 质量：GPU + `medium`，或 FunASR 适配器 | 现为 whisper-small，实测「顶点式→顶点是」「大于零→大鱼鳞」 | 同一段音频错字率下降；DCU 上必须换 FunASR |
| B2 | 混合 profile：本地 ASR + 云端 LLM | 云端 ASR 不可用但云端 LLM 最强，现实中就是混搭 | 新增 `config/mixed.json`，`--profile mixed` 跑通三件套 |
| B3 | 单窗延迟压到 15s 内 | 现在 19.3s/30s，余量只剩 10.7s，抖动会溢出 | 并行 ASR/LLM 或缩短分片；实测记录前后对比 |
| B4 | 卡片分片成本 | 每条目一次调用，5 条笔记实测 10~18 次 | 批量 2~3 条/次，调用次数下降且质量不降 |
| B5 | 观测落地 | metrics 只有导出函数，没有挂载与告警 | `/metrics` 挂载说明 + 三条告警阈值（窗口失败率、dropped 比例、ASR 空转率） |
| B6 | 前端接入样例 | `contracts/index.d.ts` 有了，但没有可运行示例 | 一份最小 HTML/JS 消费 `build_window_view` 输出的静态样例 |

## 4. 红线（违反即返工）

沿用 `AGENTS.md` 七条，另加三条本阶段专用：

1. `prompts/*.md` 只读；要改先写失败 fixture → 改 validators → 改提示词 → 全绿。
2. `validators.py` 的 error 只放机器可判定的，语义问题只能是 warning。
3. 不许把「模型该做的语义判断」挪进代码，也不许把「确定性计算」留给模型——现有分界线见 `pipeline.py` 的规范化层。

## 5. 完成定义

- `python tests/run_all.py` 全绿，新增逻辑有对应测试；
- `scripts/e2e_audio.py --profile local` 真跑通过，`errors=0`；
- 审计报告逐条给出证据，优化项每条有前后对比数字；
- 交接说明写回 `HANDOFF.md`，别只留在对话里。

## 6. 执行授权与检查点

本阶段 Agent **可以写代码**，但受以下节拍约束：

1. **先提交基线**（第 0 节），再动任何文件。
2. **审计与修复分批**：先出完整审计表；其中「一行能修且零风险」的（文档不一致、死代码、配置项写错）
   可直接修并单独 commit，其余进入优化队列。
3. **一次只做一项优化**（B1~B6），每项：先给方案 → 实施 → 跑 `run_all` + 真跑 `e2e_audio` → 报前后数字 → commit。
4. **任何一步 `run_all` 变红立即回滚该步**，不允许"先放着，后面一起修"。
5. **`prompts/*.md` 只读**。确需改动走：失败 fixture → 改 validators → 改提示词 → 全绿。
6. 每完成一档，把结论写回 `HANDOFF.md`；对话里说过的结论不算交付。

