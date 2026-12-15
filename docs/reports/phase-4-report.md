# Phase 4 阶段报告：远程 CI 接入、Approver Agent、完整状态机与离线评测

- **前序基线提交**：`a624235`
- **Git 仓库**：`https://github.com/skelpeep/Star-PR.git` (`main`)
- **阶段状态**：✅ 已完成全部 Phase 4 交付，59 项离线单测/E2E/冷启动测试通过，静态检查 0 错误，离线回测 CLI 跑通

---

## 1. 本阶段做了什么

### 1.1 远程 CI 状态与审批动作扩展
- [app/providers/base.py](../../app/providers/base.py) & [app/providers/github.py](../../app/providers/github.py)：
  - 新增 `CICheckItem`、`CIStatus`、`PRReviewActionResult` 强类型 DTO；扩展 `WebhookEvent` 支持 `ci_conclusion`。
  - 实现 GitHub `check_suite`（`completed`）与 `workflow_run`（`completed`）Webhook 解析（自动忽略非 PR 触发事件）。
  - 实现 `get_ci_status()`（聚合 `/commits/{ref}/check-runs` 为 `success`/`failure`/`pending`/`unknown`）、`approve_pr()`、`request_changes()` 与 `add_labels()`。

### 1.2 只读 Approver Agent 与人类深度复核清单
- [app/agents/approver.py](../../app/agents/approver.py)：
  - 严格遵守执行与审批分离（只读决策权，无任何写代码/沙箱/Push 能力）。
  - **确定性硬门禁优先**：
    1. Steward 已升级人工 → 强制 `ESCALATE_TO_HUMAN`；
    2. `HIGH` 风险 PR（开启 `require_human_on_high_risk`）→ **严禁 `AUTO_APPROVE`**，调用 `reasoning` 模型生成结构化**人类深度复核清单（`HumanChecklistItem`）**（Token 预算不足时自动回退至确定性清单）；
    3. 存在阻断性审查问题（`high`/`critical`）→ `REQUEST_CHANGES`；
    4. 远端 CI 未通过 → `failure` 转 `REQUEST_CHANGES`，`pending`/`unknown` 保守转 `ESCALATE_TO_HUMAN`；
    5. `LOW` 风险与无中等以上问题的 `MEDIUM` 风险在策略允许且 CI 全绿时直接确定性 `AUTO_APPROVE`（零额外推理 Token 消耗）；
    6. `MEDIUM` 风险存在非阻断 `medium` 级问题（边界情况）→ 调用 `reasoning` 模型裁决。
  - 实现 `render_decision_markdown()`：输出包含决策结果、`observe`/`enforce` 说明、风险等级、远端 CI 状态、Steward 修复摘要、人类复核清单（`@CodeOwner`）与审计注脚的完整总结评论。

### 1.3 完整 PR 生命周期状态机与 Webhook 集成
- [app/core/state_machine.py](../../app/core/state_machine.py)：实现 `PRStateMachine`，串联完整生命周期：
  `RECEIVED → POLICY_EVAL → REVIEWING → [STEWARD_FIXING → REVIEWING] → DECIDING → COMPLETED | ESCALATE_TO_HUMAN | FAILED`。
  - 严格执行终态幂等守卫（`COMPLETED` / `ESCALATE_TO_HUMAN` 不重复执行）、不可变 `base_sha` 读取策略、Steward 修复后自动复审、Token 预算熔断自动安全转人工。
  - 严格区分 `observe` 模式（仅发评论与审计日志，绝不调用 Approve/Request Changes/Labels）与 `enforce` 模式（执行真实审批/请求修改/贴标签）。
  - 不在 `app/core/__init__.py` 中急切导出，保持零循环导入架构约束。
- [app/main.py](../../app/main.py)：默认切换为 `PRStateMachine` 编排（保留 `orchestrator_mode="read_only"` 兼容模式），同时支持 `check_suite` / `workflow_run` CI Webhook 的去重、审计记录与非终态触发。

### 1.4 离线回测与评测套件（`evals/`）
- [evals/sample_prs.json](../../evals/sample_prs.json)：内置 8 条覆盖低/中/高风险（含文档修正、非核心缓存优化、CI 失败、支付网关、隐含 `refund` 关键词、破坏性 `DROP TABLE` 迁移、篡改 `.pr-policy.yaml`）的历史 PR 基准样本。
- [evals/runner.py](../../evals/runner.py)：实现离线回测引擎与 CLI（`python -m evals.runner --dataset evals/sample_prs.json --output evals/latest_report.json`），输出风险分级准确率、决策准确率、高危召回率、误报率、自动审批覆盖率、单 PR 平均 Token 与估算成本，并导出 JSON 报告供 Phase 5 控制台直接展示。

---

## 2. 验收项与验证结果

| 验收项 | 验证方式 | 结果 | 对应测试文件 |
| :--- | :--- | :---: | :--- |
| GitHub `check_suite`/`workflow_run` 解析、`get_ci_status`、`approve_pr`、`add_labels` | 离线 `MockTransport` 单测 | ✅ 通过（2/2） | `tests/test_github_provider.py` |
| `ApproverAgent` 确定性门禁（LOW/MEDIUM 自动审批、CI 失败/待定拦截、HIGH 强制清单、Steward 升级、边界推理） | 单元测试 + Mock LLM | ✅ 通过（3/3） | `tests/test_approver_agent.py` |
| `PRStateMachine` 全链路 E2E（`observe` 不越权、`enforce` 自动审批与高危转人工、CI Webhook 终态去重、Steward 修复→复审→审批闭环） | `TestClient` + SQLite 端到端测试 | ✅ 通过（2/2） | `tests/test_state_machine_e2e.py` |
| 离线回测数据集指标统计与 CLI JSON/Markdown 输出 | 离线测试 + CLI 实测 | ✅ 准确率 100%、高危召回 100%、误报率 0%、均耗 158 Tokens | `tests/test_evals.py` |
| 13 个核心模块独立子进程冷启动导入（新增 `approver`、`state_machine`、`evals.runner`） | 子进程冷启动回归 | ✅ 13/13 通过，无循环导入 | `tests/test_imports.py` |
| 全量测试与静态检查（含 Phase 1–3 全部回归） | `pytest -q` & `ruff check app evals tests` | ✅ `59 passed, 1 skipped`，0 Lint 错误，0 CLI Warning | 全量测试套件 |

---

## 3. 下一阶段计划（Phase 5：可视化治理控制台 — React + Vite + Tailwind）

1. **后端管理与审计 REST API（`app/api/dashboard.py`）**
   - `GET /api/v1/dashboard/summary`：聚合 PR 总数、`LOW/MEDIUM/HIGH` 风险分布、自动审批率、人工拦截数、Token 与成本统计、`observe`/`enforce` 模式分布。
   - `GET /api/v1/runs` & `GET /api/v1/runs/{pr_run_id}/detail`：支持分页/筛选的 PR 列表，以及单次 PR 的完整状态机轨迹（`AgentTrace` + `AuditLog` + 人类复核清单 + 违规 Diff 快照）。
   - `POST /api/v1/policy/validate` & `GET /api/v1/evals/latest`：在线校验 `.pr-policy.yaml` 规则、展示离线回测报告（直接读取 `evals/latest_report.json` 或按需触发离线评测）。
2. **React + Vite + Tailwind 前端控制台（`web/`）**
   - **治理总览看板（Dashboard）**：核心 KPI 卡片、风险分布与决策漏斗可视化、成本与自动化覆盖率统计。
   - **PR 轨迹回放页（PR Run Detail）**：可视化时间轴展示 `PolicyEngine → Reviewer → Steward → 护栏检测 → Approver` 每步耗时、Token 账单、护栏拦截 Diff 与高风险人类复核清单。
   - **策略与回测面板（Policy & Evals）**：`.pr-policy.yaml` 实时校验器与 `evals/` 离线回测指标/逐条样本对比表。
3. **验收交付**
   - 补齐后端控制台 API 全量单测、前端生产构建（`npm run build`）及浏览器可视化巡检，提交推送并输出 **Phase 5 最终阶段报告**。
