# M1 開發環境啟動與驗證

> M1-01 已於 2026-11-12 在 Windows Docker Desktop 執行基礎環境驗證。實際指令與結果見 [驗證紀錄](M1-01-VERIFICATION.md)；完整 M1 與後續里程碑尚未驗收。

## 環境需求

- Docker Engine 與 Docker Compose Plugin（組合服務工具）
- 可用的 Docker Build 網路（首次下載映像檔與套件）
- 本機測試可使用 WSL2（Windows Linux 子系統）

## 啟動

```bash
git clone https://github.com/kuangltw/enterprise-ai-operations-agent.git
cd enterprise-ai-operations-agent
cp .env.example .env
# 編輯 .env，替換所有 change- 開頭的密碼；.env 已由 Git 忽略
docker compose run --rm agent-migrate
# 進入此專案的本機資料庫，使用 .env 所填的管理員與資料庫名稱。
docker compose exec agent-db psql -U agent_app -d agent_ops
# 在 psql 中執行下列三行，再把登入密碼填入 AGENT_RUNTIME_DATABASE_URL。
# CREATE ROLE agent_api LOGIN IN ROLE agent_runtime;
# \password agent_api
# \q
docker compose up --build -d
docker compose ps
```

預設服務：
- React 前端：`http://127.0.0.1:5173`（目前僅展示功能規劃）
- FastAPI：`http://127.0.0.1:8000/docs`（Swagger API 文件）
- FastAPI Liveness（存活檢查）：`http://127.0.0.1:8000/health/live`
- FastAPI Readiness（就緒檢查）：`http://127.0.0.1:8000/health/ready`
- ASP.NET Core Liveness：`http://127.0.0.1:8080/health/live`
- ASP.NET Core Readiness：`http://127.0.0.1:8080/health/ready`

PostgreSQL（兩個實例）、Redis、Qdrant、MinIO 預設只在 Compose 內部網路提供服務。資料庫使用獨立 Volume（資料卷）。

API 以獨立的 `AGENT_RUNTIME_DATABASE_URL` 登入。首次布建使用上述步驟，若名稱與預設不同，調整指令及連線字串對應的名稱，密碼中的 URI 特殊字元須編碼。已有 0011 資料的環境須先依 [換鍵 ADR](../architecture/ADR-M2-01-KEY-ROTATION.md) 完成清退與換憑證，再啟用上傳。

## 啟用向量工作登錄器（M2-05 Registrar）

Registrar 會掃描「解析完成、還沒有向量工作」的文件版本並自動登錄，定義在獨立的 `docker-compose.workers.yml`（`workers` profile）。它只接專用的 `registrar-db` 網路（`internal: true` 加 `inhibit_ipv4`），只連得到 agent-db。設計見 [M2-05-DESIGN](M2-05-DESIGN.md)。

1. 先完成上方「啟動」中的 `agent-migrate`，資料庫版本需在 `0024_vector_initial_candidates` 以上。
2. 以資料庫管理員帳號（`.env` 的 `AGENT_DB_USER`）建立專屬受限登入。屬性必須照設計文件，**不得使用 `CREATE ROLE … IN ROLE agent_runtime`**：它固定建立 `SET TRUE` 的成員關係，Registrar 因此可以 `SET ROLE agent_runtime`，違反設計。**Registrar 的啟動檢查不會擋下這種錯誤設定**（0024 只檢查連線當下是否已執行 `SET ROLE`），所以務必照下列 SQL 建立，並以下方的查核 SQL 確認。

   ```sql
   CREATE ROLE agent_vector_registrar LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
   \password agent_vector_registrar
   GRANT agent_runtime TO agent_vector_registrar WITH INHERIT TRUE, SET FALSE, ADMIN FALSE;
   ```

   查核成員選項，結果必須是 `t|f|f`（inherit、set、admin）：

   ```sql
   SELECT inherit_option, set_option, admin_option FROM pg_auth_members
   WHERE roleid = 'agent_runtime'::regrole AND member = 'agent_vector_registrar'::regrole;
   ```

3. 以同一個管理員帳號取得 `hybrid_v1` 的模型規格雜湊（公開識別值，不是機密）。`vector_index.model_registry` 只授權給 `agent_vector_owner`，一般登入讀不到：

   ```sql
   SELECT model_spec_hash FROM vector_index.model_registry
   WHERE profile_version = 'hybrid_v1' AND state = 'active';
   ```

4. 在 `.env` 設定 `VECTOR_REGISTRAR_DATABASE_URL`（以 `agent_vector_registrar` 登入，不得共用 API 或 migrate 的連線字串）與 `VECTOR_REGISTRAR_MODEL_SPEC_HASH`。其他 `VECTOR_REGISTRAR_*` 可以留空，使用預設值。
5. 啟動並確認：

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.workers.yml --profile workers up -d --build
   docker compose -f docker-compose.yml -f docker-compose.workers.yml --profile workers ps vector-registrar
   ```

   Registrar 遇到設定錯誤或權限不符時，會以非零碼退出，而且刻意不自動重啟（Fail-Closed）。如果狀態是 `exited`，查看 `logs vector-registrar` 的 `stage=` 與 `sqlstate=`。
6. **選用：限定單一租戶。** 預設處理全部有效租戶。只有需要限定時，才加上 `-f docker-compose.workers.tenant.yml`，並設定 `VECTOR_REGISTRAR_TENANT_ID`。加了這個檔案卻沒設定時，Compose 會直接失敗。
7. 部署到新的主機或 Engine 版本時，以 `RUN_M2_05_COMPOSE_TESTS=1`、`RUN_M2_05_COMPOSE_RUNTIME_TESTS=1` 重跑 `apps/api/tests/test_m2_05_cli_compose.py`，確認網路隔離仍然成立（W19）。

## 驗證 Migration

```bash
docker compose logs agent-migrate
docker compose logs demo-erp
docker compose exec agent-db psql -U "${AGENT_DB_USER}" -d "${AGENT_DB_NAME}" -c '\dt'
docker compose exec erp-db psql -U "${ERP_DB_USER}" -d "${ERP_DB_NAME}" -c '\dt'
```

注意：`docker compose exec` 指令中的變數需由目前 Shell 提供；執行前可先 `set -a; source .env; set +a` 匯出，或改用具體的本機測試帳號與資料庫名稱。

預期 Agent DB 含 `tenants`、`users`、`memberships`、`alembic_version`；ERP DB 含 `erp_products`、`erp_warehouses`、`erp_inventory`、`__EFMigrationsHistory`。

## M1-01 已執行驗證

2026-11-12 已從本專案尚無 Compose Volume 的狀態執行 `docker compose config --quiet`、`docker compose build` 與 `docker compose up -d`。Alembic 套用 `0001_identity`，EF Core 套用 `202611120001_InitialErp`；重跑 Migration 後版本維持不變。FastAPI 與 Demo ERP 的 `/health/live`、`/health/ready` 均回應 HTTP 200。Python 測試為 3 passed；C# Release Build 為 0 警告、0 錯誤；React 由 Docker Build 完成 TypeScript 與 Vite 建置。EF Core `has-pending-model-changes` 回報沒有未記錄的模型變動。詳見 [可查證的指令與結果](M1-01-VERIFICATION.md)。

## 關閉及清除

```bash
docker compose down
# 以下指令會永久刪除本機 Volume 及資料，請確認後使用
docker compose down -v
```

## 已知限制與 M1 待辦

- 目前提供健康檢查、登入、目前使用者、登出及本人可存取的租戶讀取端點；租戶 admin 可建立新 User 與非 admin Membership，並變更或撤銷這些成員的角色與資格。使用前須在本機 `.env` 設定至少 32 bytes 的隨機 `JWT_SIGNING_KEY`。未設定或仍為 `change-` 範例值時，登入會回傳 503。首次建立管理員與租戶可在空白資料庫執行 `docker compose run --rm --no-deps agent-migrate python -m src.bootstrap_identity`，依終端機提示輸入 Email、租戶名稱與密碼；密碼不應放在指令參數。資料庫已有 User 或 Tenant 時此指令會拒絕重做。公開註冊、完整 RBAC（角色式存取控制）及新 Tenant 寫入 API 仍未實作。
- 全域 User 停權僅供有 Agent 資料庫操作權限者執行：`docker compose run --rm --no-deps agent-migrate python -m src.disable_user`。依提示輸入 Email 並確認；指令會在同筆交易停權 User 及撤銷其所有 Session。租戶 admin API 僅能撤銷其租戶 Membership，無法停用全域帳號。執行前應依組織的操作程序核對身分與影響範圍。
- 新租戶僅供有 Agent 資料庫操作權限者建立：`docker compose run --rm --no-deps agent-migrate python -m src.create_tenant`。依提示輸入租戶名稱、**既有且啟用**的管理員 User Email，再輸入 `CREATE` 確認。租戶與首位 admin Membership 在同筆交易建立；不接受停權帳號。租戶 admin 無權透過 API 自行建立新租戶。
- 登錄倉庫代碼僅供資料庫操作員執行：`docker compose run --rm --no-deps agent-migrate python -m src.register_warehouse`。操作員須先在 ERP 核對倉庫代碼及實際租戶歸屬，再輸入啟用租戶 ID、代碼及 `REGISTER` 確認。資料庫會拒絕同一代碼登錄至其他租戶；此指令本身無法跨資料庫驗證 ERP 資料，禁止把未核實的代碼當成已授權倉庫。
- C# ERP 只有商品、倉庫與庫存初始資料模型，尚未實作銷售、採購、實際業務工具 API。
- EF Core 的啟動自動 Migration 只用於本機 Demo；正式環境改以專用部署 Job 執行。
- React 前端已提供登入、登出、租戶選擇及受保護工作區入口；API 透過同源 Nginx `/api/` 代理呼叫。JWT 只保留在頁面記憶體，重新整理需重新登入。四項業務功能卡片仍標示規劃中，尚無實際業務操作頁面。
- 跨服務 Contract Test（契約測試）、完整身分驗證驗收、租戶隔離與安全測試仍未執行；GitHub Actions CI 尚未在遠端執行驗證。
