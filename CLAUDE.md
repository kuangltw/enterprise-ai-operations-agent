# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 共用規範（與 Codex／AGY 同一份）

以下匯入專案共用的代理規範，Claude Code 與 Codex、AGY 皆讀取同一支 `AGENTS.md`；規則只在該檔維護，本檔不重複。

@AGENTS.md

### Claude Code 的適用方式

- `AGENTS.md` 的語言、安全、交易、風險評分、Bug 調查界線、註解品質與完成回報規則，Claude Code 一體適用。
- **分工（使用者於 2026-12-05 決定）：Claude Code 負責主導、實作、測試、探索與文件；Codex 只負責高階審查。** `architect`／`security-reviewer` 一律透過 Herdr Core（`hc`）交由 Codex `gpt-6.1-sol / high` 在唯讀環境執行，不得以 Claude 子代理代替並宣稱已完成高階審查。
- **額度不足時的備援：** 依全域規則 `~/.ai-rules/COMMON.md`「委派代理額度不足時的備援」，Codex 額度不足時直接改派 Claude 唯讀備援子代理（`architect`／`security-auditor`／`reviewer`），不需詢問、不等重置；結論標「同模型獨立審查（備援）」；備援審查通過即算 PASS，Codex 提出的缺陷也可由備援複驗關閉，不等 Codex 恢復（使用者 2026-12-06 決定）。（更新）審查工具已於 2026-12-06 15:45 調整（engineering-mode `review-protocol.md` 備援關閉規則）：同角色的 Claude 備援子代理可依備援紀錄（fallback_reason）把外部代理提出的缺陷判為 VERIFIED。此前工具只允許原發現代理把缺陷改為 VERIFIED。M2-04-D 的 Codex 缺陷 D02 已由 Codex 複驗（R16）；D01 的 Codex 複驗（R15）因審查工具的 rollout 核對不認得 Codex 以 `exec` 讀技能檔而無法匯入，仍待登記。
- Claude Code 角色定義在 `.claude/agents/`，與 `AGENTS.md` 分流表的對照如下：

| 角色 | Claude 模型 | 對應 AGENTS.md 層級 | 權限 |
| :--- | :--- | :--- | :--- |
| 主代理 | Opus 5.5（目前對話） | 主代理 | 規劃、風險評分、整合、Gitleaks、Commit |
| `implementer` | Sonnet 5.5 / medium | 中階（terra） | 只寫入指派的檔案，不得 Commit |
| `tester` | Sonnet 5.5 / medium | 中階（terra） | 只寫入測試檔，不得 Commit |
| `explorer` | Haiku 5.5 / low | 輕量（luna） | 唯讀（工具層級限制） |
| `docs` | Haiku 5.5 / low | 輕量（luna） | 只修改文件 |
| `architect`、`security-reviewer` | —（由 Codex 經 `hc` 執行） | 高階（sol high） | 唯讀 |

- 同時最多兩個子代理；同一檔案同時只有一位寫入者。簡單的工作由主代理直接處理，不另派子代理。
- **里程碑完成時的 PR（使用者 2026-12-06 決定）**：
  - 未完成的里程碑不開 PR，草稿也不開。
  - 觸發條件：M2-04 的 A～D 全部驗收 PASS，且使用者核准結案。
  - 由 Claude Code 主動推送功能分支，建立指向 `main` 的正式 PR，並向使用者報告。
  - PR 描述包含：範圍、驗收結論與證據位置、審查（含備援標示）、Known Issue 與部署前待辦。
  - 合併仍由使用者親自執行。
  - 推送時 Hook（`~/.claude/hooks/guard-git-deploy.js`）會跳出授權確認，使用者核准後才執行；使用者拒絕或無法跳出確認（例如子代理）時，回報使用者自行以 `! git push -u origin <分支>` 執行，推送完成後由 Claude Code 建立 PR。強制推送一律被 Hook 禁止。
- 開始或恢復工作時依序讀取：`docs/development/CURRENT_STATE.md`（當前交接摘要）→ `docs/development/PROGRESS.md` → 任務相關的 `M2-04-*.md` 計畫／契約文件。

## 常用指令

### Python API（`apps/api`，Python 3.12）

```powershell
pip install -r apps/api/requirements-dev.txt
cd apps/api
python -m compileall -q src migrations      # CI 語法檢查
alembic upgrade head                         # 需 DATABASE_URL
pytest -p no:cacheprovider -q                # 預設只跑不需外部服務的測試
pytest tests/test_role_policy.py::<test_name> -q   # 單一測試
```

整合測試以環境變數明確啟用，未設定時會 skip（不代表通過）：

- `RUN_POSTGRES_TESTS=1` + `DATABASE_URL=postgresql+psycopg://...`；`RUN_REDIS_TESTS=1` + `REDIS_URL`；`RUN_MINIO_TESTS=1`。
- 隔離專項另有 `RUN_INDEX_*`、`RUN_VECTOR_*`、`RUN_KEY_REGISTRY_*`、`RUN_REGISTRY_UPLOAD_ISOLATED_TESTS` 等旗標，通常由 `scripts/testing/run_*_isolated.py` 啟動拋棄式容器後設定。回報時須註明 skipped 數量。

### Demo ERP（`apps/demo-erp`，.NET 10）

```powershell
dotnet build apps/demo-erp/EnterpriseDemoErp.csproj -c Release
dotnet-ef migrations has-pending-model-changes --project apps/demo-erp/EnterpriseDemoErp.csproj
```

### 前端（`apps/web`，Node 22）

```powershell
cd apps/web
npm ci
npm run build        # tsc --noEmit + vite build
npm run dev          # http://127.0.0.1:5173
```

Playwright E2E 不直接跑 `npm run test:e2e`；用隔離腳本（tmpfs 容器、結束即關閉）：`python scripts/testing/run_m1_e2e.py`。

### 整體環境與專項腳本

- 本機啟動（含首次建立 `agent_api` 登入角色）見 `docs/development/GETTING_STARTED.md`；`docker compose up --build -d`。
- Key Registry 專項：`python scripts/testing/run_key_registry.py --pull`；向量 E2E：`scripts/testing/run_vector_e2e_isolated.py`；索引 E2E：`scripts/testing/run_index_e2e_isolated.py`。
- 提交前機密掃描（Hook 本機須先啟用 `git config --local core.hooksPath .githooks`，且需安裝 Gitleaks）：`python scripts/security/check_staged_secrets.py`。

## 架構重點

- **兩個獨立後端、兩個資料庫。** `apps/api`（FastAPI，Agent／RAG）使用 Agent PostgreSQL（Alembic）；`apps/demo-erp`（ASP.NET Core）使用獨立 ERP PostgreSQL（EF Core）。兩者僅經 HTTP API 整合，AI 端不得直連 ERP 資料庫。前端經同源 Nginx `/api/` 代理呼叫 FastAPI，JWT 只存於頁面記憶體。
- **API 模組為平面結構。** `apps/api/src/main.py` 掛載 `auth`、`tenants`、`documents`、`knowledge_search`、`knowledge_ask`、`agent_runs` 等 Router；租戶情境與角色在 `tenant_context.py`、`role_policy.py`，檢索授權在 `knowledge_auth.py`。`bootstrap_identity`、`create_tenant`、`disable_user`、`register_warehouse` 是僅供資料庫操作員以 `docker compose run --rm --no-deps agent-migrate python -m src.<name>` 執行的 CLI，刻意不提供 API。
- **文件／RAG 管線（M2）。** 上傳 → MinIO（Storage Key Registry、Upload Attempt、冪等）→ 索引工作登錄 → `document_index_worker` 領用，經 Broker／Launcher 以 systemd 隔離的 PDF Parser 解析與 Chunking → `vector_index_worker` 以隔離的 BGE-M3 Embedding Runner 寫入 Qdrant（Manifest、對帳、重建）→ 發布 → `POST /api/v1/knowledge/search`（Qdrant RRF Hybrid，每次請求簽發短效唯讀 JWT，再於 PostgreSQL 權威核對 Tenant／Session／Membership／ACL／已發布 build）。PostgreSQL 為權威來源，Qdrant 為可重建索引。
- **營運助理（M3）。** `POST /agent/runs` 寫入 0026 佇列 → `agent_worker` 領取 → `agent_flow`（LangGraph：驗權、分類、以 `erp_tools` 查 ERP 或 `answer_question` 問知識、`replenishment` 計算、摘要）。模型只決定問題類型與商品代碼，數字由程式計算；摘要只接受 `agent_language` 的固定句型。測試：`scripts/testing/run_m3_isolated.py`、`run_m3_e2e.py`。
- **Migration 慣例。** 自 0012 起每個 Alembic revision 為 `.py` + 同名 `.sql`：`.py` 讀取 `.sql` 直接執行、拒絕 offline mode，`downgrade()` 以例外禁止降版。只做向前 Migration，不修改已套用的版本。
- **Worker 隔離契約。** `run_job()` 只接受可信部署層注入的 `IndexWorkerDeployment` 並固定走 systemd；Docker supervisor 路徑僅限隔離回歸。硬截止、可確認回收、撤權後零下載、`waiting_fence` 不等於刪除授權、Cleaner DELETE 禁止啟用等限制詳見 `docs/architecture/ADR-M2-0*` 與 `docs/development/M2-02-*.md`，修改相關程式前必讀。

## 文件與證據

- 規格：`docs/architecture/SYSTEM.md`、`docs/database/SCHEMA.md`、`docs/api/CONTRACT.md`、`docs/agent/WORKFLOW.md`、`docs/security/SECURITY.md`、`docs/adr/`。
- 驗收與證據：`docs/testing/ACCEPTANCE.md`、`docs/development/TEST_EVIDENCE.md`；已知問題在 `docs/development/issues/`。
