# 版本固定的整合測試已失效（既有問題）

- 狀態：已修正（2026-12-06，`5e2fef1`），真實證據 p7／p8 全過。
- 原狀態紀錄：Known Issue（已知問題），2026-12-05 於 M2-04-C 真實回歸時發現；**非 M2-04-C 引入**。
- 嚴重度：P2（測試基礎設施缺口）。產品行為目前沒有已知錯誤，但下列路徑**沒有任何可通過的真實整合證據**。
- 發現方式：M2-04-C 修改 `apps/api/src/main.py` 的 `error_response`，因此重跑所有會經過 API app 的整合測試；下列兩組失敗，並在 M2-04-C 開工前的基準 `b6edea8` 以同一指令重現，錯誤逐行相同（只有隨機 UUID 不同）。

## 1. `tests/test_m2_04_a_minio_postgres.py`（4 項）在任何 schema 都無法通過

- 這組測試的 fixture 斷言 `alembic_version == "0022_document_publication"`（第 113 行），所以在 0023 上會於 setup 失敗。
- 在 0022 上則會遇到 `UndefinedColumn: column "profile_version" of relation "manifests"`：共用 helper（`test_m2_04_b_postgres_qdrant` 一系）自 M2-04-B 起寫入 0023 才有的欄位。
- 研判根因：M2-04-B 擴充共用 fixture 時，沒有同步這組綁定 0022 的測試。
- 影響：A 的「已發布文件上傳新版本（真實 MinIO PUT／讀回、遺失回應恢復、退役鍵延遲 PUT、提交結果不明對帳）」目前沒有可重跑的真實證據。
  - A 驗收時（`2d81681`）曾有 13 passed 的真實證據，但那是 B 之前的程式。
  - 同一上傳流程的部分路徑由 `test_document_registry_upload_no_delete.py`（隔離執行器，在 0012 上；日誌只顯示整組 30 passed、唯一失敗在文件狀態，此檔全過為推得）及 `test_document_api_postgres.py` 等覆蓋，但不等於這 4 項。

## 2. `scripts/testing/run_key_registry.py` 最後一組：`test_document_status_postgres.py:85` 失敗

- 執行器把資料庫固定在 `0012_upload_recovery`，但目前的文件狀態查詢需要更新的 schema，因此回 `503 DOCUMENT_STATUS_UNAVAILABLE`。
- 同組其餘 30 項通過；同一測試在 0023 上通過（M2-04-C 證據 p6）。
- 研判根因：執行器的 migration 固定點沒有隨後續版本更新。

## 重現

- 證據位置：WSL `~/m204c/` 下最新一輪證據目錄（見 TEST_EVIDENCE 最上方一節）。
  - 第 1 項：`p8-a-minio-current.*`（目前程式）與 `p8-a-minio-baseline.*`（`b6edea8`）。
  - 第 2 項：`p7-key-registry-current.*` 與 `p7-key-registry-baseline.*`。
- 指令：
  - 第 1 項：`RUN_POSTGRES_TESTS=1 RUN_M2_04_MINIO_TESTS=1 DATABASE_URL=<一次性 0022 PostgreSQL> MINIO_ENDPOINT=<一次性 MinIO> pytest tests/test_m2_04_a_minio_postgres.py`
  - 第 2 項：`python scripts/testing/run_key_registry.py`

## 後續處置

- 修正方向（待排入，需另行風險評估）：
  - 第 1 項：讓測試改在目前 head 執行並移除 0022 斷言，或為 0022 提供不含 0023 欄位的 helper。
  - 第 2 項：更新執行器的 migration 固定點，或把文件狀態測試移出 0012 階段。
- 修正前，不得以這兩組測試宣稱 A 上傳路徑或 0012 文件狀態有真實證據。

## 修正內容（2026-12-06，`5e2fef1`）

- 第 1 項：`tests/test_m2_04_a_minio_postgres.py` 不再斷言 `alembic_version == "0022_document_publication"`，改為斷言 Alembic script head，於目前 head 執行。
- 第 2 項：`scripts/testing/run_key_registry.py` 將 `test_document_status_postgres.py` 移出 0012 段，改在 `alembic upgrade head` 之後單獨執行。
- 未改動產品邏輯；上述為測試與執行器的修正。

## 驗證（綁定 `2029306` 快照，證據 WSL `~/m204c/evidence-run7/`）

- p7 `run_key_registry.py` 隔離執行器：各段全過，最後一段（head 上的文件狀態測試）1 passed。
- p8 A MinIO 測試（head＋MinIO）：4 passed，0 failed。
- 界線：證據限開發主機 WSL2；A 的上傳路徑與 0012 文件狀態在目標環境的實跑未做，不在本次宣稱範圍。詳見 [TEST_EVIDENCE 第 4 輪節](../TEST_EVIDENCE.md)。
