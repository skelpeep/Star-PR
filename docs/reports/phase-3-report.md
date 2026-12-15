# Phase 3 阶段报告：沙箱执行器、防作弊护栏与 PR Steward Agent（自动修复闭环）

- **前序基线提交**：`53b91be` → `44a3ca5`（初版）→ 验收修复闭环
- **Git 仓库**：`https://github.com/skelpeep/Star-PR.git` (`main`)
- **阶段状态**：✅ 已完成初版交付及全部 P0/P1 验收问题修复（离线测试、冷导入与静态检查全绿；真实 Docker 运行时测试已提供可选用例 `MERGEGATE_RUN_DOCKER_TESTS=1`）

---

## 1. 本阶段做了什么

### 1.1 安全基线加固（同步修复 Phase 2 策略信任边界）
- **可信策略来源**：修复 [app/core/review_pipeline.py](../../app/core/review_pipeline.py)，将 `.pr-policy.yaml` 的读取来源从待审 PR 的 `head_sha` 改为受信任的 `base_branch`，防止 PR 篡改自身风控策略。
- **不可覆盖高危路径**：在 [app/policy/engine.py](../../app/policy/engine.py) 增加服务端硬编码 `IMMUTABLE_HIGH_RISK_PATHS = (".pr-policy.yaml",)`，任何修改策略文件的 PR 无论仓库如何配置均强制判定为 `HIGH`。
- **服务端安全底线与持久化状态**：在 [app/config.py](../../app/config.py) 新增 `enforce_forbid_test_deletion`（默认 `True`）、`steward_max_steps_per_attempt`、`steward_max_patch_bytes`；在 [app/db/models.py](../../app/db/models.py) 补齐 `PRRunStatus.ESCALATE_TO_HUMAN` 状态；同步更新 [概览.md](../../概览.md) 明确 Phase 3/4 的 CI 接入边界与重试计数语义。

### 1.2 加固版 Docker 沙箱执行器（`app/core/sandbox.py`）
- 引入 `docker>=7.1.0` SDK（[pyproject.toml](../../pyproject.toml)），并通过 `DockerClientProtocol` 支持无 Docker 环境下的全离线 Mock 注入。
- 强制校验并下发容器安全参数：`privileged=False`、`cap_drop=["ALL"]`、`security_opt=["no-new-privileges:true"]`、`network_mode="none"`、`read_only=True`、受限 `tmpfs`、`pids_limit=64`、`mem_limit="512m"`、`nano_cpus=1e9`、仅挂载单一 `/workspace` 可写目录。
- 显式拦截 Docker socket / `.ssh` / `.aws` / `.git-credentials` 等宿主敏感挂载，以及任何包含 `TOKEN` / `SECRET` / `API_KEY` / `AUTH` / `GITHUB_` 等凭据特征的环境变量。
- 命令强制使用参数数组 `argv: list[str]` + 严格白名单（拒绝 `sh`/`bash`/`python -c`/非白名单命令），限制工作目录不逃逸 `/workspace`；对**启动失败、命令超时、任务取消（`SandboxCancelledError`）、清理失败**均提供确定性结果、强制容器回收与审计回调。

### 1.3 四类防“测试作弊”确定性护栏（`app/core/guardrails.py`）
- 实现 `TestTamperingGuardrail`，针对统一 Diff 执行四类核心检测 + 策略文件保护：
  1. `test_file_change`：测试文件删除、改名移出测试发现路径、测试代码清空；
  2. `test_logic_weakened`：删除 `def test_*` 测试函数、注释断言/测试、净断言数减少、弱化为恒真断言（如 `assert True`）；
  3. `skip_marker_added`：新增 `pytest.mark.skip/skipif/xfail`、`pytest.skip(`、`unittest.skip`、`it.skip(` 等跳过标记；
  4. `test_config_modified`：修改 `pytest.ini` / `conftest.py` / `tox.ini` / `.coveragerc` 或 `pyproject.toml`/`setup.cfg` 中的 pytest/coverage 配置段；
  5. `policy_file_modified`：禁止 Steward 触碰 `.pr-policy.yaml`。

### 1.4 隔离工作区、Steward Agent 与持久化服务
- [app/agents/steward.py](../../app/agents/steward.py)：
  - `IsolatedWorkspace`：严格路径防穿越（拦截 `..`、绝对路径、逃逸软链、`.git/` 与 `.pr-policy.yaml`）、补丁字节上限控制、基于基线快照生成标准 Unified Diff 与一键彻底回滚（`discard_changes()`）。
  - `StewardAgent`：严格遵守执行与审批分离（无 Approve/Merge/Push 权限与凭据）；聚焦响应 Reviewer `auto_fixable` 问题与沙箱本地白名单验证命令；工具严格限定为 `read_file`、`apply_patch`、`run_command`、`finish`、`escalate`；按**“产出补丁 → 护栏检查 → 沙箱验证”完整轮次**计 `max_steward_retries`，单轮受 `max_steps_per_attempt` 与 `max_tokens_per_pr` 双熔断保护。
  - **护栏前置原则**：补丁必须先经 `TestTamperingGuardrail` 放行才允许进入验证与导出；一旦命中违规，立即丢弃整份改动（`exported_patch=None` 且工作区还原）并升级人工。
- [app/core/steward_service.py](../../app/core/steward_service.py)：`StewardRunService` 负责持久化 `STEWARD_FIXING → REVIEWING`（修复验证通过）或 `STEWARD_FIXING → ESCALATE_TO_HUMAN`（护栏拦截/重试耗尽/预算耗尽），完整落库 `steward_retries`、Token 统计、每步 `AgentTrace`、沙箱审计事件及被丢弃的违规 Diff 快照。

---

## 2. 验收项与验证结果

| 验收项 | 验证方式 | 结果 | 对应测试文件 |
| :--- | :--- | :---: | :--- |
| 可信分支（`base_branch`）读策略 & 修改 `.pr-policy.yaml` 强制 `HIGH` | 单元测试 + E2E 断言 | ✅ 通过 | `tests/test_policy_engine.py`, `tests/test_review_pipeline_e2e.py` |
| 容器安全边界（非特权、`cap_drop=ALL`、断网、`read_only`、禁止敏感挂载与 Token 透传、参数数组白名单） | Mock Docker SDK 单元测试 | ✅ 通过（3/3） | `tests/test_sandbox.py` |
| 容器启动失败、命令超时、任务取消、清理失败的确定性结果与审计回调 | Mock Docker SDK 异步测试 | ✅ 通过（1/1） | `tests/test_sandbox.py` |
| 四类防测试作弊护栏（删/改名文件、删函数/弱化断言、新增 skip、改测试配置、改策略文件）及合法修改放行 | 确定性 Diff 单测 | ✅ 通过（5/5） | `tests/test_guardrails.py` |
| 工作区路径穿越/越界/超限补丁拦截与基线回滚 | 单元测试 | ✅ 通过（1/1） | `tests/test_steward_agent.py` |
| 服务端硬底线：即使仓库配置关闭 `forbid_test_deletion`，护栏仍强制拦截 | 集成测试 | ✅ 通过 | `tests/test_steward_agent.py` |
| 重试次数耗尽与 Token 预算耗尽自动熔断并升级人工 | 单元测试 | ✅ 通过（1/1） | `tests/test_steward_agent.py` |
| 端到端 Mock 路径 A：`修复任务 → 沙箱修改 → 护栏放行 → 验证通过 → 导出补丁 & 状态回流 REVIEWING` | SQLite 持久化 E2E 测试 | ✅ 通过（1/1） | `tests/test_steward_agent.py` |
| 端到端 Mock 路径 B：`试图 skip 测试 → 护栏拦截（未执行验证）→ 丢弃改动 → ESCALATE_TO_HUMAN & 留存 Diff 快照` | SQLite 持久化 E2E 测试 | ✅ 通过（1/1） | `tests/test_steward_agent.py` |
| Phase 1 & Phase 2 全量回归 + 静态代码检查 | `.venv\Scripts\pytest.exe -v` & `ruff check app tests` | ✅ `47 passed, 1 skipped`，0 Lint 错误 | 全量测试套件 |
| 独立冷启动模块导入（`app.main`、`app.agents.steward` 等 10 个模块） | 子进程冷启动回归测试 + CLI 实测 | ✅ 10/10 通过，无循环导入 | `tests/test_imports.py` |
| 清理失败安全语义（`exit_code==0 & cleanup_failed==True => succeeded=False` + Steward 拒绝导出） | 单元测试 + E2E 集成测试 | ✅ 3/3 通过 | `tests/test_sandbox_cleanup_semantics.py` |
| 非 root 容器用户强制校验（默认 `1000:1000`，拒绝 `0`/`root`）与 `base_sha` 策略绑定 | 单元测试 + E2E 断言 | ✅ 通过 | `tests/test_sandbox_cleanup_semantics.py`, `tests/test_review_pipeline_e2e.py` |
| 真实 Docker 运行时冒烟测试（可选） | `MERGEGATE_RUN_DOCKER_TESTS=1` | ⚠️ 离线环境默认 `SKIPPED` | `tests/test_sandbox_runtime_optional.py` |

### 2.1 验收复审修复记录（P0 / P1 & 安全增强）
1. **修复 P0（循环导入阻塞启动）**：从 [app/core/__init__.py](../../app/core/__init__.py) 移除对高层编排模块 `review_pipeline`、`steward_service` 的急切导入，仅保留低耦合基础原语；新增 [tests/test_imports.py](../../tests/test_imports.py) 对 10 个核心模块做独立子进程冷导入回归。
2. **修复 P1（容器清理失败误判成功）**：在 [app/core/sandbox.py](../../app/core/sandbox.py) 的 `SandboxCommandResult.succeeded` 中增加 `and not self.cleanup_failed`；新增 [tests/test_sandbox_cleanup_semantics.py](../../tests/test_sandbox_cleanup_semantics.py) 验证 `exit_code == 0` 且 `cleanup_failed == True` 时 Steward 必须拒绝导出补丁并升级人工。
3. **非阻塞安全增强（6.1 & 6.2）**：
   - `SandboxConfig` 新增非 root 用户配置 `user: str = "1000:1000"`（校验器显式拒绝 `0`/`0:0`/`root`），下发至 Docker SDK `containers.run(..., user=...)`。
   - 在 `WebhookEvent` 与 `PRRun` 中持久化 `base_sha`，`ReadOnlyReviewPipeline` 优先使用不可变 `base_sha` 读取 `.pr-policy.yaml`（无 `base_sha` 时再回退 `base_branch`）。
   - `StewardRunService` 新增终态幂等守卫：当 `PRRun.status == ESCALATE_TO_HUMAN` 时直接跳过重复自动修复。

---

## 3. 下一阶段计划（Phase 4：远程 CI 接入、Approver Agent、完整状态机与离线评测）

1. **远程 CI 状态与审批动作扩展（`app/providers/base.py`、`app/providers/github.py`）**
   - 扩展 `GitProvider` 接口：获取 PR 的远程 CI/Check 状态（`get_ci_status`）、提交 PR 审批（`approve_pr`）、请求修改（`request_changes`）以及添加标签/通知 `@CodeOwner`。
   - 接入 GitHub `check_suite` / `workflow_run` Webhook 事件解析与去重。
2. **只读 Approver Agent（`app/agents/approver.py`）**
   - 严格只读 + 审批决策权（绝不修改代码）。
   - 结合 `PolicyEvaluationResult`（`LOW`/`MEDIUM`/`HIGH`）、远程 CI 状态、`ReviewReport` 与 `StewardOutcome`，按策略输出 `AUTO_APPROVE` / `REQUEST_CHANGES` / `ESCALATE_TO_HUMAN`，并为 `HIGH` 风险 PR 生成结构化的**人类深度复核清单（Human Review Checklist）**。
3. **完整 PR 生命周期状态机（`app/core/state_machine.py`）**
   - 串联 `RECEIVED → POLICY_EVAL → REVIEWING → [STEWARD_FIXING → REVIEWING] → DECIDING → COMPLETED / ESCALATE_TO_HUMAN / FAILED`。
   - 严格区分 `observe` 模式（仅发结构化总结评论 + 审计日志）与 `enforce` 模式（执行真实 Approve / Request Changes / `@CodeOwner` 拦截）。
4. **离线回测评测框架（`evals/`）**
   - 编写离线回测脚本与示例历史 PR 数据集（含低/中/高风险样本与人工真实标签），输出风险分级准确率、误报率、漏报率、自动审批覆盖率与平均 Token/美元成本报告。
5. **验收交付**
   - 补齐 `ApproverAgent`、完整状态机（`observe` vs `enforce`、三级风险自动审批与人工转交）、远程 CI Mock 与 `evals/` 回测脚本测试，提交推送并输出 **Phase 4 阶段报告**。
