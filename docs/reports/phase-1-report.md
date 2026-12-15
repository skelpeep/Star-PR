# Phase 1 阶段报告：基础骨架与 GitHub 适配

- **阶段周期 / 提交基准**：`a0a1d55` → `e3bea98` → `bca1b15`
- **Git 仓库**：`https://github.com/skelpeep/Star-PR.git` (`main`)
- **阶段状态**：✅ 已完成并通过全部离线单测与静态检查

---

## 1. 本阶段做了什么

### 1.1 规格书与工程基线
- 完成 Git 初始化并关联远程仓库，同步基线规格书 [概览.md](../../概览.md)。
- 按讨论完善了**三级风险自动化规则（`LOW / MEDIUM / HIGH` + 单向升危原则）**，新增中风险自动审批条件、高风险人类复核清单与 **Phase 5 可视化治理控制台（React + Vite + Tailwind）** 规划。
- 初始化 Python 工程骨架：[pyproject.toml](../../pyproject.toml)、[.gitignore](../../.gitignore)、[.pr-policy.example.yaml](../../.pr-policy.example.yaml)。

### 1.2 核心模块实现
- **配置与结构化日志**
  - [app/config.py](../../app/config.py)：基于 `pydantic-settings` 加载 `MERGEGATE_*` 环境变量，默认运行在 `observe` 模式。
  - [app/logging.py](../../app/logging.py)：基于 `structlog` 输出 JSON 结构化日志，支持通过 `contextvars` 绑定 `pr_run_id`。
- **数据持久层（SQLAlchemy 2.0）**
  - [app/db/models.py](../../app/db/models.py) & [app/db/session.py](../../app/db/session.py)：建立 `pr_runs`、`agent_traces`、`audit_logs` 三张核心表，支持 SQLite（含内存库测试）与 PostgreSQL 兼容，内置外键级联与 `(provider, repo_full_name, pr_number, head_sha)` 去重唯一约束。
- **代码托管抽象与 GitHub 适配**
  - [app/providers/base.py](../../app/providers/base.py)：定义强类型 DTO（`ChangedFile`、`PRDiff`、`PRComment`、`WebhookEvent`）与 `GitProvider` 抽象基类。
  - [app/providers/github.py](../../app/providers/github.py)：实现 `GitHubProvider`，覆盖 HMAC-SHA256 常量时间验签、PR Webhook 事件解析、分页拉取 PR Diff、发表 PR 评论及读取仓库文件（Base64 解码与 404 容错）。
- **分层模型路由（LiteLLM）**
  - [app/core/llm_router.py](../../app/core/llm_router.py)：实现 `LLMRouter`，按 `fast` / `balanced` / `reasoning` 分层路由模型，自动统计 Prompt/Completion Tokens、成本与耗时，支持 Pydantic 结构化输出解析与 Token 预算熔断。
- **FastAPI 入口与 Webhook 接收**
  - [app/main.py](../../app/main.py)：提供 `create_app()` 依赖注入工厂，实现 `GET /health`、`POST /webhooks/github`（验签 → 解析 → 去重 → 落库 `PRRun` 与 `AuditLog`）以及 `GET /api/v1/runs/{pr_run_id}` 查询接口。

---

## 2. 验收项与验证结果

| 验收项 | 验证方式 | 结果 | 对应测试文件 |
| :--- | :--- | :---: | :--- |
| 数据库建表、外键级联与提交去重唯一约束 | 内存 SQLite 单元测试 | ✅ 通过（3/3） | `tests/test_db.py` |
| GitHub Webhook HMAC-SHA256 验签与事件过滤 | 离线单元测试 | ✅ 通过（2/2） | `tests/test_github_provider.py` |
| GitHub 拉取 Diff、发评论、读文件及异常抛出 | `httpx.MockTransport` 离线测试 | ✅ 通过（1/1） | `tests/test_github_provider.py` |
| 分层模型路由、Token/耗时统计、结构化输出与预算熔断 | 注入 Mock `completion_fn` 测试 | ✅ 通过（3/3） | `tests/test_llm_router.py` |
| FastAPI 健康检查、Webhook 全链路去重落库与查询 API | `TestClient` 集成测试 | ✅ 通过（1/1） | `tests/test_webhook_api.py` |
| 代码规范与静态检查 | `.venv\Scripts\ruff.exe check app tests` | ✅ 0 错误 | 全部源码与测试 |
| 离线可测性要求（无外网、无 API Key） | `.venv\Scripts\pytest.exe -v` | ✅ `10 passed in 0.62s` | 全量测试套件 |

---

## 3. 下一阶段计划（Phase 2：策略引擎与 Reviewer Agent 只读闭环）

1. **策略解析与模型定义（`app/policy/schema.py`）**
   - 用 Pydantic v2 定义 `.pr-policy.yaml` 完整 Schema（含 `limits`、`risk_rules`、`steward`、`approvals`），并支持仓库无配置文件时的安全默认值回退。
2. **两层风险分级引擎与单向升危（`app/policy/engine.py`）**
   - 第一层：确定性规则评估（高危路径 glob、低危路径、业务敏感关键词、行数/文件数阈值）。
   - 第二层：可选轻量模型语义与影响面分类器，严格执行**单向升危（Escalation-Only）**——模型只能升危，不可将硬规则判定的 `HIGH` 降级。
3. **Agent 基类与只读 Reviewer Agent（`app/agents/base.py`、`app/agents/reviewer.py`）**
   - 按风险等级自动匹配审查深度与模型层级：`LOW → Quick (fast)`、`MEDIUM → Standard (balanced)`、`HIGH → Deep (reasoning)`。
   - 强制输出结构化 `ReviewReport`（含 `severity`、`file`、`line`、`category`、`suggestion`、`auto_fixable`），并渲染清晰的 Markdown 审查评论。
4. **串联只读端到端闭环（`observe` 默认模式）**
   - 跑通 `Webhook → 拉取 Diff 与 .pr-policy.yaml → PolicyEngine → ReviewerAgent → 写入 AgentTrace/AuditLog → 发表 Markdown 评论`。
5. **验收交付**
   - 补齐 `PolicyEngine`（含单向升危边界用例）、`ReviewerAgent` 与只读端到端流水线的离线单测，提交推送并输出 **Phase 2 阶段报告**。
