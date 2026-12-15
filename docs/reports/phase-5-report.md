# Phase 5 阶段报告：可视化治理控制台（React + Vite + Tailwind）

- **前序基线提交**：`0be2001` → `465e4cb`（初版）→ 验收修复闭环
- **Git 仓库**：`https://github.com/skelpeep/Star-PR.git` (`main`)
- **阶段状态**：✅ 已完成全部 5 个阶段交付及 Phase 5 P1/P2 复审修复（75 项离线测试、17 项冷启动导入、Ruff 静态检查、前端生产构建与浏览器巡检全绿）

---

## 1. 本阶段做了什么

### 1.1 FastAPI 控制台管理与审计 API（`app/api/dashboard.py`）
- 新增 [app/api/dashboard.py](../../app/api/dashboard.py) 并挂载至 [app/main.py](../../app/main.py)（同时在 [app/config.py](../../app/config.py) 配置 `CORSMiddleware` 与 `cors_origins`）：
  - `GET /api/v1/dashboard/summary`：聚合 PR 运行总数、`LOW/MEDIUM/HIGH` 风险分布、审批决策分布、`observe`/`enforce` 模式分布、自动审批率、人工升级率、Token/美元总成本与单 PR 均值，以及按仓库维度的治理明细。
  - `GET /api/v1/runs`：支持按 `risk_level`、`status`、`decision`、`mode`、`repo` 筛选与分页的 PR 列表查询。
  - `GET /api/v1/runs/{pr_run_id}/timeline`：返回单次 PR 的完整轨迹，包括所有 `AgentTrace`（模型层、耗时、Token、结构化输出）、完整 `AuditLog`、策略判定理由、远端 CI 状态、**防作弊护栏拦截记录与废弃 Diff 快照**、以及 **高风险人类深度复核清单**。
  - `GET /api/v1/policy/example` & `POST /api/v1/policy/validate`：加载示例 `.pr-policy.yaml` 并在线校验自定义策略，明确提示服务端不可覆盖的安全底线（`.pr-policy.yaml` 强制高危、`enforce_forbid_test_deletion`）及风险告警。
  - `GET /api/v1/evals/latest` & `POST /api/v1/evals/run`：读取最新离线评测报告，并支持基于自定义策略 YAML 实时运行 Shadow Backtest（明确标注 `offline_mock` 规则自洽模式）。

### 1.2 React + Vite + Tailwind CSS 可视化控制台（`web/`）
- 初始化独立前端工程（React 19 + TypeScript + Vite 6 + Tailwind CSS v4 + `lucide-react`），配置 `/api` 与 `/health` 代理至 FastAPI（默认端口 `3000`）：
  - [web/src/api/client.ts](../../web/src/api/client.ts)：强类型 REST 客户端。
  - [web/src/components/Badges.tsx](../../web/src/components/Badges.tsx) & [web/src/components/DiffViewer.tsx](../../web/src/components/DiffViewer.tsx)：风险/决策/模式/状态/模型分层徽章与高亮 Unified Diff 查看器。
  - **视图 1 — Governance Dashboard（[DashboardView.tsx](../../web/src/views/DashboardView.tsx)）**：4 张核心 KPI 卡片、三级风险分布条形图、审批结果分布、仓库治理状态表与近期 PR 列表（点击直达轨迹回放）。
  - **视图 2 — PR Trajectory Replay（[ReplayView.tsx](../../web/src/views/ReplayView.tsx)）**：可检索/按风险筛选的 PR 列表、6 节点状态机步进条、Policy 判定依据、**防测试作弊护栏告警 + 废弃 Diff 视图**、可交互勾选的 **人类深度复核清单（`@CodeOwner`）**、Agent 执行轨迹卡片与不可变审计日志流。
  - **视图 3 — Policy & Offline Evals（[PolicyEvalsView.tsx](../../web/src/views/PolicyEvalsView.tsx)）**：交互式 `.pr-policy.yaml` 编辑器、服务端安全底线提示、在线策略校验器，以及一键触发 Shadow Backtest 的指标卡片与 8 条样本对比表。

---

## 2. 验收项与验证结果

| 验收项 | 验证方式 | 结果 | 对应测试 / 证据 |
| :--- | :--- | :---: | :--- |
| Dashboard 汇总、筛选列表、单 PR 轨迹/护栏 Diff/复核清单、策略校验与在线回测 API | FastAPI `TestClient` 单元测试 | ✅ 通过（5/5） | `tests/test_dashboard_api.py` |
| Fail-Closed Bearer 认证与只读/操作员 RBAC（未认证 401、只读 Token 执行评测 403、未配 Token 默认拒绝） | 认证与权限单元测试 | ✅ 通过（2/2） | `tests/test_dashboard_api.py` |
| Dashboard 汇总 SQL 下推聚合、时间窗口（`?days=7`）与 `repo_limit` 边界控制 | SQL 聚合单元测试 | ✅ 通过（1/1） | `tests/test_dashboard_api.py` |
| 17 个核心后端模块独立子进程冷启动导入（新增 `app.api.auth`、`app.api.dashboard`） | 子进程冷启动回归 | ✅ 17/17 通过，无循环导入 | `tests/test_imports.py` |
| 全量后端测试与 Ruff 静态检查（含 Phase 1–4 全部回归） | `pytest -v` & `ruff check app evals tests` | ✅ `75 passed, 1 skipped`，0 Lint 错误 | 全量测试套件 |
| 前端 TypeScript 严格校验与 Vite 生产构建 | `cd web && npm run build` | ✅ 0 TS 错误，`dist/` 构建成功（2.25s） | `web/dist/` |

### 2.1 验收复审修复记录（P1 / P2 全量闭环）
1. **修复 P1（Dashboard API 访问控制与 RBAC）**：
   - 新增 [app/api/auth.py](../../app/api/auth.py)，默认开启 **Fail-Closed 认证**（`MERGEGATE_DASHBOARD_AUTH_ENABLED=true`），支持常量时间比对 `Authorization: Bearer <token>` / `X-MergeGate-Token`。
   - 区分操作员令牌（`MERGEGATE_DASHBOARD_API_TOKEN`，拥有 `read` + `eval` 权限）与只读查看令牌（`MERGEGATE_DASHBOARD_READONLY_TOKEN`，仅 `read` 权限，访问 `POST /api/v1/evals/run` 返回 `403 Forbidden`）；未携带或无效令牌统一返回 `401 Unauthorized`；仅保留 `/health` 作为公共探针。
   - 前端 [web/src/api/client.ts](../../web/src/api/client.ts) 与 [web/src/App.tsx](../../web/src/App.tsx) 新增 Bearer Token 输入与 `sessionStorage` 鉴权支持（**严禁通过 `VITE_*` 环境变量将服务端令牌打入前端静态包**，仅接受用户运行时手动输入）。
2. **修复 P2（策略页面来源标注与实际一致）**：
   - `GET /api/v1/policy/example` 显式返回 `source: "example_template"` 与 `source_label`；前端 [PolicyEvalsView.tsx](../../web/src/views/PolicyEvalsView.tsx) 标题与副标题调整为 **Policy Sandbox (Example Template)**，清晰说明当前为本地示例模板沙盒校验与回测，避免与真实仓库 `base_sha` 策略混淆。
3. **修复 P2（摘要接口全表扫描优化）**：
   - 将 [app/api/dashboard.py](../../app/api/dashboard.py) 的 `GET /api/v1/dashboard/summary` 全部改写为数据库侧 SQL 聚合查询（`COUNT` / `SUM` / `CASE` / `GROUP BY` / `MAX`），并增加 `days` 时间范围参数与 `repo_limit` 上限；前端 Dashboard 顶部同步提供 `All / 30d / 7d` 时间窗口切换。
4. **整体验收 P1 闭环（完整仓库工作区 + 跨进程原子幂等）**：
   - **完整仓库归档物化**：在 [app/providers/github.py](../../app/providers/github.py) 实现 `download_repo_archive()`（`GET /repos/{repo}/tarball/{head_sha}`），在 [app/core/workspace_factory.py](../../app/core/workspace_factory.py) 实现 `safe_extract_tarball()`（安全解包完整仓库，剥离 `.git/`、拦截路径穿越/软链/归档炸弹，获取失败时 Fail-Closed 拒绝在残缺工作区上验证），新增依赖未变更模块与未变更测试文件的完整验证回归测试。
   - **跨进程数据库原子幂等抢占**：在 [app/db/models.py](../../app/db/models.py) 与 [app/db/migrations.py](../../app/db/migrations.py) 新增 `external_actions` 表（`action_key` 唯一约束 + `0003_create_external_actions` 迁移），在 [app/core/state_machine.py](../../app/core/state_machine.py) 改用数据库 `UNIQUE INSERT` / 条件 `UPDATE` 实现跨 Worker 原子抢占、等待收敛与崩溃租约回收，并补充独立双 Worker 共享文件 SQLite 的并发竞态测试（`approve_calls == 1`、`label_calls == 1`）。
   - **最新复测结果**：`87 passed, 1 skipped`（0 警告）、`ruff check app evals tests` 0 错误、`cd web && npm run build` 通过。
5. **P2 最终加固闭环（流式归档防炸弹 + 崩溃窗口远端对账）**：
   - **流式下载与逐成员解压**：[app/providers/github.py](../../app/providers/github.py) 的 `download_repo_archive()` 改为 `httpx.stream` + `Content-Length` 与流式累计压缩字节上限（默认 20 MiB）；[app/core/workspace_factory.py](../../app/core/workspace_factory.py) 改用 `tarfile.open(..., mode="r|*")` 逐成员流式迭代（彻底移除 `getmembers()` 一次性载入），达到成员数、文件数或解压字节上限时立即中止。
   - **崩溃窗口远端幂等对账**：[app/providers/github.py](../../app/providers/github.py) 新增 `find_comment_by_marker()` / `find_review_by_marker()`；[app/core/state_machine.py](../../app/core/state_machine.py) 遇到 Worker 崩溃遗留的过期 `IN_PROGRESS` 租约时，先切至 `RECONCILING` 并核对远端幂等标记——已存在则直接对账为 `SUCCEEDED` 避免重复，无法确认则置为 `NEEDS_MANUAL_RECONCILIATION` 并安全转人工（`ESCALATE_TO_HUMAN`），绝不盲目重试。
   - **零警告清理**：将 [app/api/dashboard.py](../../app/api/dashboard.py) 的 `HTTP_422_UNPROCESSABLE_ENTITY` 替换为 `HTTP_422_UNPROCESSABLE_CONTENT`，全量单测 0 警告。
| 浏览器全链路可视化巡检（连接真实 FastAPI + 演示 SQLite 数据） | 浏览器实测 `http://127.0.0.1:3000/` | ✅ 3 大视图正常渲染、护栏 Diff/清单勾选/策略校验/Shadow Backtest 均 200 通过，0 Console 错误 | 本地联调巡检 |

---

## 3. 全项目交付总览（Phase 1 → Phase 5）与后续可选演进方向

当前规格书 [概览.md](../../概览.md) 中规划的 **Phase 1 至 Phase 5** 已全部落地闭环。后续如投入真实生产使用，推荐按需推进以下生产化增强：

1. **真实仓库宿主侧 Patch 落地与 Push 闭环**：在宿主侧安全应用 Steward 导出的经护栏放行与沙箱验证的 Unified Diff，并使用独立的非 Approve 凭据推送修复 Commit。
2. **GitLab Provider 补齐（`app/providers/gitlab.py`）**：基于现有 `GitProvider` 抽象补齐私有化 GitLab MR Webhook、Diff、CI Pipeline 与审批接口。
3. **真实历史 PR 盲测数据集与 Live LLM 评测**：接入脱敏后的真实业务 PR 集，结合真实模型评估 Reviewer 误报率、高危召回率与 Steward 真实修复率。
4. **生产部署包（Docker Compose / Alembic / RBAC）**：提供一键启动 `FastAPI + PostgreSQL + Web Nginx` 的 `docker-compose.yml`、真实 Docker 沙箱冒烟 CI，以及控制台只读/管理鉴权。
