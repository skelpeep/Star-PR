# MergeGate（Star-PR）项目架构与全流程文档

> **项目定位**：开源、模型中立、支持私有化部署的 **Multi-Agent PR 自动化治理与合入网关（Merge Gatekeeper）**。  
> 基于「**执行与审批严格分离**」「**默认观测先行（Observe-First）**」「**确定性优先 + 单向升危**」「**隔离沙箱 + 防测试作弊护栏**」五大核心原则，实现 PR 审查、受限自动修复、审批决策与全链路可视化审计闭环。

---

## 1. 整体架构总览

MergeGate 采用 **FastAPI 后端 + 异步状态机编排 + Docker 无凭据沙箱 + SQLite/PostgreSQL 审计库 + React 治理控制台** 的分层架构：

```mermaid
flowchart LR
    GH["GitHub / Git Provider"] -->|"Webhook (HMAC-SHA256)"| API["FastAPI 入口 (app/main.py)"]
    API -->|"去重 & 建单"| DB[("SQLAlchemy DB\npr_runs / agent_traces / audit_logs")]
    API -->|"BackgroundTask"| SM["PRStateMachine 状态机\n(app/core/state_machine.py)"]

    SM --> PE["1. PolicyEngine\n确定性规则 + 语义单向升危"]
    SM --> RV["2. ReviewerAgent\n风险分级只读审查"]
    SM --> ST["3. StewardAgent\nReAct 受限自动修复"]
    SM --> AP["4. ApproverAgent\n确定性门禁 + 复核清单"]

    ST --> WS["GitProviderWorkspaceFactory\n临时无凭据工作区"]
    ST --> GR["TestTamperingGuardrail\n防测试作弊确定性护栏"]
    ST --> SB["SandboxRunner\n断网/非特权/只读根FS Docker"]

    PE & RV & ST & AP --> LLM["LLMRouter (LiteLLM)\nfast / balanced / reasoning 分层路由"]
    SM -->|"observe 评论 / enforce 审批与标签"| GH
    SM -->|"Trace / Audit / Cost 持久化"| DB

    UI["React 治理控制台 (web/)"] -->|"Bearer Token / RBAC"| DAPI["Dashboard API\n(app/api/dashboard.py)"]
    DAPI --> DB
    DAPI --> EVAL["Offline Evals Runner\n(evals/runner.py)"]
```

### 目录与核心模块映射

| 模块路径 | 核心职责 |
| :--- | :--- |
| `app/main.py` | FastAPI 应用装配、`/health`、`/webhooks/github` 验签/去重/入队、单条 run 查询 |
| `app/config.py` | `MERGEGATE_*` 环境变量配置（DB、GitHub、分层模型、安全底线、控制台鉴权） |
| `app/api/auth.py` | 控制台 fail-closed Bearer Token 认证与 RBAC（`read` / `eval` 权限分级） |
| `app/api/dashboard.py` | 控制台治理 API：SQL 聚合看板、PR 列表、单 PR 轨迹回放、策略校验、离线影子回测 |
| `app/providers/base.py` & `github.py` | `GitProvider` 抽象与 GitHub 实现（Webhook 验签/解析、PR Diff/Files、文件内容、分页 Check Runs、评论/Approve/Request Changes/Labels） |
| `app/policy/schema.py` & `engine.py` | `.pr-policy.yaml` Pydantic Schema、POSIX Glob 路径匹配、敏感词与行数阈值评估、Escalation-Only 语义分类器 |
| `app/core/llm_router.py` | LiteLLM 分层路由（`fast`/`balanced`/`reasoning`）、结构化 JSON 输出校验、Token 预算拦截、耗时与 USD 成本统计 |
| `app/core/state_machine.py` | `PRStateMachine` 全生命周期编排、per-run 并发锁、基于数据库 `external_actions` 唯一约束的跨进程原子幂等抢占、FAILED 断点恢复、Token 预算熔断 |
| `app/core/sandbox.py` | 加固 Docker 沙箱执行器（非特权、断网、只读根 FS、`cap_drop=ALL`、argv 白名单、超时与取消清理） |
| `app/core/guardrails.py` | 四类防测试作弊 + 策略文件保护确定性 Diff 护栏（`TestTamperingGuardrail`） |
| `app/core/workspace_factory.py` | 从固定 `head_sha` 下载完整仓库 tarball 归档并在临时目录安全解包（防路径穿越/软链/归档炸弹，不含 `.git` 与凭据），结束后自动删除 |
| `app/agents/reviewer.py` | 只读代码审查 Agent（按风险映射 `quick`/`standard`/`deep` 深度与模型层级） |
| `app/agents/steward.py` | 受限自动修复 Agent（ReAct 工具循环：`read_file` / `apply_patch` / `run_command` / `finish` / `escalate`） |
| `app/agents/approver.py` | 只读审批门禁 Agent（6 层确定性门禁 + 高风险人类复核清单 + MEDIUM 边界裁决） |
| `app/db/models.py` / `session.py` / `migrations.py` | SQLAlchemy 2.0 表模型（`pr_runs`、`agent_traces`、`audit_logs`、`external_actions`）与版本化幂等迁移 |
| `evals/runner.py` & `sample_prs.json` | 离线回测引擎（准确率、高风险召回率、误报率、自动审批率、平均 Token/成本） |
| `web/src/` | React + Vite + Tailwind 可视化治理控制台（总览看板、PR 轨迹回放、策略沙盒与回测） |

---

## 2. 核心设计铁律与权限边界

### 2.1 Multi-Agent 职责分离（Separation of Duties）

| 角色 | 写代码权限 | 审批/打标权限 | 模型路由层级 | 越权防护机制 |
| :--- | :---: | :---: | :--- | :--- |
| **PolicyEngine** | 无 | 无 | 确定性规则 + `fast`（仅语义升危） | 强制从 `base_sha`/`base_branch` 读取策略；`.pr-policy.yaml` 为服务端不可覆盖高危路径 |
| **ReviewerAgent** | 无（只读） | 无 | `LOW→fast` / `MEDIUM→balanced` / `HIGH→reasoning` | 仅输出结构化 `ReviewReport`，不具备任何写/审批工具 |
| **StewardAgent** | 仅隔离临时工作区 | **严禁 Approve / Merge / Push** | `balanced` | 沙箱断网且无 Git/API 凭据；补丁先过 `TestTamperingGuardrail` 才可验证；失败/违规立即 `discard_changes()` 并直达 `ESCALATE_TO_HUMAN` |
| **ApproverAgent** | **严禁修改代码** | 决策（由状态机幂等执行） | 确定性门禁为主；仅高风险清单与 MEDIUM 边界调用 `reasoning` | `HIGH` 风险绝不落入自动审批（即使策略关闭 `require_human_on_high_risk`） |

### 2.2 服务端安全底线（仓库配置不可削弱）
1. **可信策略锚定**：`.pr-policy.yaml` 必须从受信任的 `base_sha`（缺失时回退 `base_branch`）读取，绝不读取待审 PR 的 `head_sha`，防止攻击者在同一 PR 中篡改风控策略。
2. **策略文件不可变高危**：`IMMUTABLE_HIGH_RISK_PATHS = (".pr-policy.yaml",)` 由服务端硬编码注入，任何修改策略文件的 PR 必然判定为 `HIGH` 风险。
3. **防测试作弊底线**：`MERGEGATE_ENFORCE_FORBID_TEST_DELETION=true` 默认由服务端强制开启，即便仓库策略设为 `false` 也会被服务端兜底覆盖。
4. **默认观测先行**：未配置策略或默认配置下 `mode="observe"`，只发表结构化 Markdown 评论与记录审计日志，不执行 `APPROVE` / `REQUEST_CHANGES` / 自动打标。

---

## 3. 端到端 PR 治理主流程

### 3.1 状态机流转图

```mermaid
stateDiagram-v2
    [*] --> RECEIVED: GitHub Webhook 验签 & 去重入库
    RECEIVED --> POLICY_EVAL: 拉取 Diff / Trusted Policy / 远端 CI
    POLICY_EVAL --> REVIEWING: 确定性规则 + 单向升危语义分类

    REVIEWING --> STEWARD_FIXING: policy.steward.enabled 且 (有 auto_fixable 或 CI failure)
    REVIEWING --> DECIDING: 无需 Steward 修复

    STEWARD_FIXING --> REVIEWING: 补丁通过护栏 + 沙箱验证通过 (FIXED)
    STEWARD_FIXING --> ESCALATE_TO_HUMAN: 护栏拦截 / 预算耗尽 / 超重试上限 / 主动升级 (不进 Approver)

    DECIDING --> COMPLETED: AUTO_APPROVE 或 REQUEST_CHANGES
    DECIDING --> ESCALATE_TO_HUMAN: HIGH 风险 / CI 未就绪 / 策略禁止自动审批

    RECEIVED --> FAILED: 未预期运行时异常
    POLICY_EVAL --> FAILED: 异常
    REVIEWING --> FAILED: 异常
    STEWARD_FIXING --> FAILED: 异常
    DECIDING --> FAILED: 异常
    FAILED --> COMPLETED: 幂等恢复 (复用已决策结果补齐外部动作)
    FAILED --> ESCALATE_TO_HUMAN: 幂等恢复 (补齐升级评论/标签)

    ESCALATE_TO_HUMAN --> RECEIVED: 仅因 CI pending/unknown 挂起的非高风险 PR 收到 CI completed
```

### 3.2 分阶段详细时序

```mermaid
sequenceDiagram
    participant GH as GitHub
    participant WH as FastAPI Webhook
    participant DB as SQLite / Postgres
    participant SM as PRStateMachine
    participant PE as PolicyEngine
    participant RV as ReviewerAgent
    participant ST as Steward + Guardrail + Sandbox
    participant AP as ApproverAgent

    GH->>WH: POST /webhooks/github (pull_request / check_suite / workflow_run)
    WH->>WH: HMAC-SHA256 验签 & 解析多事件
    WH->>DB: 按 delivery_id + (provider, repo, pr, head_sha) 去重入库
    WH-->>GH: 202 Accepted
    WH->>SM: BackgroundTasks.add_task(state_machine.execute, pr_run_id)

    SM->>GH: get_pr_diff / get_file_content(.pr-policy.yaml @ base_sha) / get_ci_status(@ head_sha)
    SM->>PE: evaluate(diff, policy)
    PE-->>SM: PolicyEvaluationResult (LOW / MEDIUM / HIGH, review_depth)
    SM->>DB: 更新 risk_level/mode，写入 AgentTrace + AuditLog

    SM->>RV: review(diff, policy_result)
    RV-->>SM: ReviewReport (issues, blocking_count, auto_fixable)
    SM->>DB: 累加 Token/Cost，写入 AgentTrace + AuditLog

    opt 需要自动修复 (steward.enabled && (auto_fixable || ci == failure))
        SM->>ST: 物化无凭据临时工作区 -> ReAct 修复循环
        ST->>ST: TestTamperingGuardrail.inspect(unified_diff)
        alt 护栏拦截 / 预算耗尽 / 超 max_steward_retries
            ST-->>SM: ESCALATE_TO_HUMAN (已 discard_changes)
            SM->>GH: 幂等发表人工升级评论 (+ enforce 标签)
            SM->>DB: 标记 ESCALATE_TO_HUMAN 并终止 (跳过 Approver)
        else 护栏放行 & Docker 沙箱验证全部通过
            ST-->>SM: FIXED (exported_patch)
            SM->>RV: 使用合并补丁后的 effective_diff 重新复审
        end
    end

    SM->>AP: decide(effective_diff, policy, policy_result, review_report, ci_status)
    AP-->>SM: ApprovalDecision (AUTO_APPROVE / REQUEST_CHANGES / ESCALATE_TO_HUMAN)
    SM->>DB: 写入 decision_made (含 decision_payload & summary_markdown)

    alt mode == "observe"
        SM->>GH: 幂等 post_comment (附 idempotency-key)
    else mode == "enforce"
        SM->>GH: 幂等 approve_pr / request_changes / post_comment + add_labels
    end
    SM->>DB: 更新最终状态 COMPLETED / ESCALATE_TO_HUMAN
```

---

## 4. 关键子系统深度解析

### 4.1 Webhook 接入、去重与 CI 重检（`app/main.py` & `app/providers/github.py`）
1. **签名校验**：使用 `hmac.compare_digest` 校验 `X-Hub-Signature-256`，未配置 `MERGEGATE_GITHUB_WEBHOOK_SECRET` 时默认拒绝（fail-closed）。
2. **支持事件**：
   - `pull_request`：`opened`、`synchronize`、`reopened`
   - `check_suite` / `workflow_run`：`action == "completed"`（支持单次 CI 事件关联多个 PR 拆分处理）
3. **三层幂等去重**：
   - `delivery_id` 去重（多 PR 共享 `delivery_id` 时作用域化为 `{delivery_id}#pr{pr_number}`，并交叉校验 `pr_received` / `ci_event_received` 审计记录）。
   - 数据库联合唯一约束 `(provider, repo_full_name, pr_number, head_sha)`，并发重复投递捕获 `IntegrityError` 回退为 `duplicate`。
   - **Pending CI 自动重评估**：PR 刚打开时 CI 往往处于 `pending`/`unknown`，首轮会暂挂为 `ESCALATE_TO_HUMAN`；当后续收到 `check_suite`/`workflow_run` 完成事件且确认非 `HIGH` 风险、非 Steward/预算升级时，自动将状态重置为 `RECEIVED` 重新跑完整评估。

### 4.2 两层风险分级引擎（`app/policy/engine.py`）
1. **第一层：确定性规则（`evaluate_deterministic`）**
   - **高危路径**：`IMMUTABLE_HIGH_RISK_PATHS` + `policy.risk_rules.high_risk_paths`（支持 `**`、`/**/`、`*`、`?` POSIX Glob），同时检查变更文件的 `filename` 与重命名前的 `previous_filename`。
   - **高危关键词**：扫描 PR 标题与实际增删代码行（如 `payment`、`refund`、`DROP TABLE`、`ALTER TABLE` 等）。
   - **规模阈值**：变更行数 `> medium_risk_max_lines`（默认 400）或变更文件数 `> medium_risk_max_files`（默认 10）。
   - 任一命中 → `HIGH`；否则若全部文件（含重命名原路径）均命中 `low_risk_paths` 且变更行数 `<= auto_approve_max_lines`（默认 100）→ `LOW`；其余 → `MEDIUM`。
2. **第二层：语义影响面分类（`SemanticRiskAssessment`，仅升不降）**
   - 当确定性结果为 `LOW` 或 `MEDIUM` 且开启语义分类时，调用 `fast` 模型识别隐含的业务核心逻辑、安全、并发或破坏性 API 变更。
   - **单向升危铁律（`apply_escalation_only`）**：只允许 `LOW → MEDIUM/HIGH` 或 `MEDIUM → HIGH`；若模型试图降级（如 `MEDIUM → LOW` 或 `HIGH → LOW`），直接阻断并记录 `downgrade_blocked=True`。

### 4.3 PR Steward 自动修复与安全防线（`steward.py` + `guardrails.py` + `sandbox.py`）
1. **隔离工作区（`GitProviderWorkspaceFactory` & `IsolatedWorkspace`）**：
   - 在临时目录按 `head_sha` 物化代码文件，不含 `.git` 目录与任何 Token；所有读写强制 `safe_resolve()` 阻断绝对路径、`..` 路径穿越、`.git` 访问及 `.pr-policy.yaml` 写入；限制单次与累计补丁字节数。
2. **有界 ReAct 修复循环**：
   - 外层按完整「补丁 → 护栏 → 沙箱验证」轮次受 `max_steward_retries`（默认 3）限制；内层每轮最多 `max_steps_per_attempt`（默认 8）次工具调用；全程受 `max_tokens_per_pr`（默认 150,000）约束。
3. **防测试作弊确定性护栏（`TestTamperingGuardrail`）**：
   - 在执行 `run_command` 与每轮结束验证前，对工作区 `compute_unified_diff()` 进行严格检查，覆盖 5 大类违规：
     1. `policy_file_modified`：禁止修改 `.pr-policy.yaml`。
     2. `test_config_modified`：禁止修改 `pytest.ini` / `conftest.py` / `jest.config.*` / `vitest.config.*` 以及 `pyproject.toml`/`setup.cfg` 中的测试与覆盖率段落。
     3. `skip_marker_added`：禁止新增 `@pytest.mark.skip/skipif/xfail`、`@unittest.skip`、`it.skip`、`t.Skip` 等跳过标记。
     4. `test_file_change`：禁止删除、重命名或掏空测试文件。
     5. `test_logic_weakened`：禁止删除/改名测试函数、注释测试或断言、替换为 `assert True` 等恒真断言、净减少断言数量。
   - 解析器按 `in_hunk` 状态隔离文件头与 hunk 内容，免疫 `---`/`+++` 内容行伪造与无尾随换行拼接绕过。
   - 任一违规立即整份 `discard_changes()` 丢弃补丁，保留违规规则与 Diff 快照审计记录，直接终结并转 `ESCALATE_TO_HUMAN`。
4. **加固 Docker 沙箱（`SandboxRunner`）**：
   - `user="1000:1000"`（禁止 root）、`privileged=False`、`cap_drop=["ALL"]`、`security_opt=["no-new-privileges:true"]`、`network_mode="none"`、`read_only=True`、`pids_limit=64`、`mem_limit="512m"`、`nano_cpus=1e9`、`/tmp` 以 `noexec,nosuid` tmpfs 挂载。
   - 拒绝挂载宿主机 `.ssh` / `.aws` / `docker.sock` 等敏感路径；拒绝透传含 `TOKEN` / `SECRET` / `API_KEY` / `GITHUB_` 等凭据环境变量；仅允许白名单 `argv` 数组执行（禁用 `sh`/`bash` 与 `python -c`）。
   - 统一识别 `TimeoutError` 与 `requests.ReadTimeout`，超限时强制 `kill + remove`，取消时通过 `asyncio.shield` 保障容器不泄漏。

### 4.4 ApproverAgent 六层审批门禁（`app/agents/approver.py`）
按优先级依次执行：
1. **Gate 1（Steward 升级）**：Steward 返回 `ESCALATE_TO_HUMAN` → 直接人工升级。
2. **Gate 2（HIGH 风险强制人工）**：`risk == HIGH` 且 `require_human_on_high_risk=true` → 禁止自动审批，调用 `reasoning` 模型生成 `HumanChecklistItem` 深度复核清单（预算不足时降级为确定性清单）→ `ESCALATE_TO_HUMAN`。
3. **Gate 3（阻断级审查问题）**：存在 `high`/`critical` 级别问题 → `REQUEST_CHANGES`。
4. **Gate 4（远端 CI 校验）**：开启 `require_ci_pass_for_auto_approve` 时，CI `failure` → `REQUEST_CHANGES`；CI `pending`/`unknown` → `ESCALATE_TO_HUMAN`。
5. **Gate 5（LOW 风险 & HIGH 兜底）**：
   - `LOW` 风险且满足 `auto_approve_low_risk` 与 `auto_approve_max_lines` → `AUTO_APPROVE`，否则 `ESCALATE_TO_HUMAN`。
   - `HIGH` 风险（即使策略关闭了 `require_human_on_high_risk`）绝不落入 MEDIUM 自动审批，统一走 `_escalate_high_risk()` 转 `ESCALATE_TO_HUMAN` 并打 `risk:high` 标签。
6. **Gate 6（MEDIUM 风险）**：
   - 未开启 `auto_approve_medium_risk` → `ESCALATE_TO_HUMAN`。
   - 无 `medium` 级别问题 → 确定性 `AUTO_APPROVE`。
   - 存在 `medium` 级别问题 → 调用 `reasoning` 模型进行边界裁决（`AUTO_APPROVE` / `REQUEST_CHANGES` / `ESCALATE_TO_HUMAN`），无 LLM 或预算耗尽时保守升级人工。

### 4.5 幂等外部动作与失败恢复（`app/core/state_machine.py`）
- 每次调用 GitHub 写操作（评论、`approve_pr`、`request_changes`、`add_labels`）前先以 `action_key` 检查 `AuditLog` 中是否已有 `external_action_succeeded`；评论正文同时附带 `<!-- mergegate:idempotency-key:... -->`。
- 若 `approve_pr` 成功但 `add_labels` 因网络抖动失败导致运行进入 `FAILED`，再次执行 `state_machine.execute(pr_run_id)` 会直接复用已持久化的 `decision_made`（或 `steward_escalated`）结果，**跳过全部 LLM 调用与已成功的外部操作**，仅补齐失败的动作。

---

## 5. 数据模型与可视化治理控制台

### 5.1 数据库表（`app/db/models.py`）
- **`pr_runs`**：单次 `(provider, repo_full_name, pr_number, head_sha)` 的治理主记录，含 `base_sha`、`mode`、`status`、`risk_level`、`decision`、`steward_retries`、累计 `prompt/completion_tokens` 与 `total_cost_usd`。
- **`agent_traces`**：每次 LLM/Agent 调用明细（`agent_name`、`stage`、`model_tier`、`model_name`、Token、费用、延迟、结构化输出）。
- **`audit_logs`**：不可变治理审计事件流（Webhook 接入、策略评估、CI 快照、沙箱执行、护栏拦截与被丢弃 Diff 快照、决策详情、外部动作幂等回执）。

### 5.2 API 与 RBAC 权限矩阵

| 端点 | 方法 | 权限要求 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `/health` | `GET` | 公开 | 存活探针（返回 provider 与 default_mode） |
| `/webhooks/github` | `POST` | HMAC-SHA256 验签 | 接收 GitHub PR / CI Webhook |
| `/api/v1/dashboard/summary` | `GET` | `read`（只读或操作员 Token） | SQL 聚合 KPI、风险/决策/模式分布、Token 成本、按仓库统计（支持 `days` 与 `repo_limit`） |
| `/api/v1/runs` | `GET` | `read` | 分页/多条件筛选 PR 运行列表（支持 `risk_level`/`status`/`decision`/`mode`/`repo`/`days`） |
| `/api/v1/runs/{id}` | `GET` | `read` | 单条 PR 运行基础详情 |
| `/api/v1/runs/{id}/timeline` | `GET` | `read` | 完整轨迹回放：Traces、AuditLogs、策略理由、人工复核清单、护栏违规与被丢弃 Diff |
| `/api/v1/policy/example` | `GET` | `read` | 获取本地 `.pr-policy.example.yaml` 模板与服务端安全底线 |
| `/api/v1/policy/validate` | `POST` | `read` | 校验自定义 `.pr-policy.yaml` 语法、Schema 及安全警告 |
| `/api/v1/evals/latest` | `GET` | `read` | 获取最近一次离线回测报告 |
| `/api/v1/evals/run` | `POST` | **`eval`（仅操作员 Token）** | 使用自定义策略 YAML 执行离线影子回测 |

### 5.3 前端控制台三大视图（`web/src/`）
1. **Governance Dashboard（治理总览看板）**：KPI 卡片、风险等级与决策结果分布条、接入仓库治理明细、最近 PR 运行表（支持 `All / 30d / 7d` 联动过滤）。
2. **PR Trajectory Replay（PR 轨迹回放页）**：左侧按风险/关键词检索，右侧呈现 6 阶段状态机进度条、Policy 理由、防作弊护栏红框告警与语法高亮 `DiffViewer`、交互式 `@CodeOwner` 人工复核清单、Agent Traces 折叠详情与不可变审计时间线。
3. **Policy & Offline Evals（策略沙盒与影子回测页）**：在线编辑并校验 `.pr-policy.yaml`、查看服务端不可覆盖底线，一键基于历史 PR 基准集（`evals/sample_prs.json`）跑影子回测并实时对比准确率、高风险召回率、误报率与自动审批率。

---

## 6. 本地运行与测试速查

```bash
# 1. 启动后端 API（开发模式可设 MERGEGATE_DASHBOARD_AUTH_ENABLED=false 或配置 Token）
export MERGEGATE_DASHBOARD_API_TOKEN="dev-operator-token"
export MERGEGATE_GITHUB_WEBHOOK_SECRET="dev-webhook-secret"
uvicorn app.main:app --reload --port 8000

# 2. 启动前端治理控制台（Vite 自动代理 /api 与 /health 到 127.0.0.1:8000）
cd web && npm install && npm run dev

# 3. 运行离线影子回测 CLI
python -m evals.runner --dataset evals/sample_prs.json --output evals/latest_report.json

# 4. 运行全部质量门禁
ruff check .
pytest -q
cd web && npx tsc --noEmit && npm run build
```
