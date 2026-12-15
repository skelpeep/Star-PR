# Phase 2 阶段报告：策略引擎与 Reviewer Agent（只读闭环）

- **前序基线提交**：`59285e8`
- **Git 仓库**：`https://github.com/skelpeep/Star-PR.git` (`main`)
- **阶段状态**：✅ 已完成并通过全部离线单元测试、端到端集成测试与静态检查

---

## 1. 本阶段做了什么

### 1.1 策略 Schema 与 `.pr-policy.yaml` 解析
- [app/policy/schema.py](../../app/policy/schema.py)：使用 Pydantic v2 定义完整仓库级策略模型 `PRPolicy`（包含 `PolicyLimits`、`RiskRules`、`StewardPolicy`、`ApprovalPolicy`）。
- 提供 `load_policy_yaml()`：安全解析 YAML，并在仓库未提供 `.pr-policy.yaml`（HTTP 404）或内容为空时自动回退至安全的 `observe` 默认策略。

### 1.2 两层风险分级引擎与“单向升危”护栏
- [app/policy/engine.py](../../app/policy/engine.py)：实现 `PolicyEngine`：
  - **第一层（确定性硬规则）**：实现 POSIX 风格 glob 匹配（支持 `auth/**`、`**/security/**`、`*.md`、`.github/workflows/**`），结合高危路径、业务敏感关键词（如 `payment`/`refund`/`DROP TABLE`）以及行数/文件数阈值，判定基线风险 `LOW / MEDIUM / HIGH`。
  - **第二层（轻量语义与影响面分类器）**：当基线未锁定为 `HIGH` 时，使用 `fast` 层级模型评估潜在业务影响面；基线已是 `HIGH` 时默认跳过语义调用以节省 Token。
  - **单向升危铁律（`apply_escalation_only`）**：语义分类结果只允许将风险向高处升级（如 `MEDIUM → HIGH`），严禁将硬规则判定的 `HIGH` 降级为 `LOW`/`MEDIUM`（拦截并记录 `downgrade_blocked=True`）。

### 1.3 Agent 基类与只读 Reviewer Agent
- [app/agents/base.py](../../app/agents/base.py)：抽象 `BaseAgent` 与 `AgentResult`，封装结构化 Pydantic LLM 调用、Token 预算传递及携带 `pr_run_id` 的结构化日志。
- [app/agents/reviewer.py](../../app/agents/reviewer.py)：实现只读 `ReviewerAgent`：
  - 按最终风险等级路由审查深度与模型层级：`LOW → quick (fast)`、`MEDIUM → standard (balanced)`、`HIGH → deep (reasoning)`。
  - 强制校验输出为结构化 `ReviewReport` / `ReviewIssue`（含 `severity`、`file`、`line`、`category`、`message`、`suggestion`、`auto_fixable`）。
  - 实现 `render_review_markdown()`：输出包含 `observe-only` 提示、风险等级与判定依据、审查摘要、结构化问题表格及审计注脚（Run ID / Model / Tokens / 成本）的 Markdown 评论。

### 1.4 端到端只读闭环接入 Webhook
- [app/core/review_pipeline.py](../../app/core/review_pipeline.py)：实现 `ReadOnlyReviewPipeline`，串联 `PRRun(RECEIVED) → POLICY_EVAL → REVIEWING → 发表 Markdown 评论 → COMPLETED`，全链路落库 `AgentTrace` 与 `AuditLog`，并在异常时标记 `FAILED` 与记录错误审计。
- [app/main.py](../../app/main.py)：在 `POST /webhooks/github` 中通过 FastAPI `BackgroundTasks` 自动触发 `ReadOnlyReviewPipeline`（默认 `observe` 模式），同时顺带优化了 [app/core/llm_router.py](../../app/core/llm_router.py) 设置 `LITELLM_LOCAL_MODEL_COST_MAP=True`，防止私有化/离线环境下 LiteLLM 访问外网拉取价格表。

---

## 2. 验收项与验证结果

| 验收项 | 验证方式 | 结果 | 对应测试文件 |
| :--- | :--- | :---: | :--- |
| `.pr-policy.yaml` 解析、示例文件校验、缺失回退与非法格式拦截 | 单元测试 | ✅ 通过（1/1） | `tests/test_policy_engine.py` |
| POSIX Glob 规则匹配（`auth/**`、`**/security/**`、`*.md` 等） | 单元测试 | ✅ 通过（1/1） | `tests/test_policy_engine.py` |
| 确定性三级风险判定（低危路径、普通模块中危、高危路径/关键词/超行数） | 单元测试 | ✅ 通过（1/1） | `tests/test_policy_engine.py` |
| 单向升危护栏（允许 `MEDIUM→HIGH` 升危、强制拦截 `HIGH→LOW` / `MEDIUM→LOW` 降级） | 单元测试 + Mock LLM | ✅ 通过（2/2） | `tests/test_policy_engine.py` |
| `ReviewerAgent` 按 `LOW/MEDIUM/HIGH` 路由 `fast/balanced/reasoning` 并输出结构化报告与 Markdown | 参数化单元测试 | ✅ 通过（3/3） | `tests/test_reviewer_agent.py` |
| `Webhook → PolicyEngine → ReviewerAgent → Markdown 评论` 全链路闭环（含语义升危、缺失策略回退及异常 `FAILED` 审计） | `TestClient` + `MockTransport` 端到端测试 | ✅ 通过（3/3） | `tests/test_review_pipeline_e2e.py` |
| Phase 1 既有功能回归测试（DB、GitHubProvider、LLMRouter、Webhook 去重） | 回归测试 | ✅ 通过（10/10） | `tests/test_*.py` |
| 离线可测性与静态规范检查 | `.venv\Scripts\pytest.exe -v` & `ruff check app tests` | ✅ `21 passed in 0.78s`，0 Lint 错误 | 全量测试与源码 |

---

## 3. 下一阶段计划（Phase 3：沙箱执行器与 PR Steward Agent 自动修复闭环）

1. **Docker 沙箱执行器（`app/core/sandbox.py`）**
   - 基于 Docker SDK for Python（支持依赖注入与无 Docker 环境离线 Mock）实现 `SandboxRunner`。
   - 支持准备隔离工作目录/容器、网络禁用与 CPU/内存资源限制、执行指定命令（Lint/Typecheck/Test）、捕获 stdout/stderr、超时强杀与容器自动清理。
2. **防“测试作弊”安全护栏（`app/core/guardrails.py` 或集成于 Steward）**
   - 扫描 Steward 产生的 Git Diff：检测是否删除测试文件/测试用例、注释断言或新增 `pytest.mark.skip` / `xfail` / `unittest.skip`。
   - 一旦命中 `forbid_test_deletion`，立即中止修复、丢弃不合规改动并标记 `ESCALATE_TO_HUMAN`。
3. **PR Steward Agent（`app/agents/steward.py`）**
   - 严格权限隔离（仅沙箱读写与提交补丁，**严禁 Approve/Merge 权限**）。
   - 实现受控 ReAct 修复循环（读取报错 → `read_file` / `apply_patch` / `run_command` → 重新验证），受 `max_steward_retries`（默认 3 次）与 `max_tokens_per_pr` 双重熔断约束。
4. **验收交付**
   - 编写沙箱执行/超时清理、Steward ReAct 修复成功、超重试熔断、防删测试护栏拦截等全离线单测，提交推送并输出 **Phase 3 阶段报告**。
