# 當前交接摘要

更新於 2026-12-03。**M2-03 開發驗收 PASS，P0／P1／P2 各 0 項。** 主人已接受完整範圍 `8d47f4a..148fdf7`，並正式放行 `dev/m2-03` 至本機 `main` 的快轉合併。已驗收程式基準為 `148fdf7a6a0401c2452b70e13babb349a8f90190`，結案提交只補文件。恢復工作時依本機 Git 核對 `main`、HEAD 與工作樹。[開發驗收與放行決策](../testing/ACCEPTANCE.md#11-m2-03-embedding-與向量索引開發驗收)

- Architect、Security Reviewer 均以 `gpt-6.1-sol / high` 完成最後增量獨立複驗，兩位與主代理均判定 **PASS**。Codex 專項 **21 passed、0 skipped**，另驗證五個合成 HTTP／SQL 情境。沿用 AGY 七套件 **66 passed、33 subtests passed**、真實 PostgreSQL／Qdrant／BGE-M3 整合與故障 **15 passed、0 skipped**、既有本機 `systemd --system` 隔離驗收與官方模型對照。[執行紀錄與測試證據](TEST_EVIDENCE.md#2026-12-03-m2-03-最終獨立複驗)
- float32 讀回溢位的 Operation 對帳稽核缺口列為 [P3 非阻斷追蹤](issues/M2-03-QDRANT-FLOAT32-READBACK-OVERFLOW.md)。目前仍封閉失敗。
- **正式部署待驗。** 目標專用非 root Worker、固定 helper 權限、Fence／鎖檔／rootfs／模型權限、目標 `systemd --system` 失聯與回收、0021 前置條件，以及 PostgreSQL／Qdrant 權限與私網端點，依 [部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收) 核對。

## M2-04 接續開發

M2-04-A（新版上傳與恢復、固定發布關聯、Owner 受控發布及受控查詢授權介面）已於分支 `dev/m2-04`（起點 `cc0f3ea1e36209bdeb86b3c2b023396e8fef1510`）完成初版實作，並依 Codex 獨立驗收（`903be31d2c706d82aa216c7f0ba3523720acc40c`，結論 `FAIL`：P2 ACL 競態 × 1 及新版文件真實 MinIO 驗收缺口）完成定向修正與補測；AGY 唯讀 `pro` `architect`（`55710aae-f9dd-43c8-8c68-0195d1bd95ff`）與 `security-reviewer`（`1f29fc59-136a-46c4-8608-5764b0255bba`）均已對最終差異核定 **PASS**，待交由 Codex 獨立覆驗後進入 M2-04-B（真實 Hybrid Build 與 Search）。

- 新增向前 Migration [0022_m2_04_publication_and_versions.py](../../apps/api/migrations/versions/0022_m2_04_publication_and_versions.py) / [.sql](../../apps/api/migrations/versions/0022_m2_04_publication_and_versions.sql)（revision `0022_document_publication`），建立窄權限 `agent_publication_owner`、`document_publication` Schema、`hybrid_build_evidence`、`current_publications`、`upload_recovery.claim_version` 與 `document_publication.*` 受控函式；並於 `list_authorized_publications` 與 `verify_query_chunks` 固定 `L7/L8 FOR SHARE` 鎖定之 `allowed_doc_ids` 及單一陳述 `GET DIAGNOSTICS ROW_COUNT` 嚴格檢查，消除 READ COMMITTED 快照競態；保留 `0006`–`0021` 歷史契約與存量相容。
- 單元／OpenAPI 契約實測 **32 passed**，真實 PostgreSQL 16 + 真實 MinIO（`NoDeleteClient` 阻擋 HTTP `DELETE`）整合實測 **13 passed、0 skipped**，以及修復 `55P03` 鎖阻塞驗證與補齊 `list_authorized_publications` 競態後的 PostgreSQL 16 回歸 **9 passed、0 skipped**；真實 Hybrid Build 證據接線與完整產品 Search/Ask 待 B–D 階段完成。[執行紀錄與測試證據](TEST_EVIDENCE.md#2026-12-03-m2-04-a-p2-acl-競態修正與真實-minio-驗收補測)
- 公開來源限制、M2-03 歷史驗收及 Cleaner DELETE 原限制維持有效；內部授權適用 [ADR 0007](../adr/0007-m2-04-internal-publication-and-hybrid.md)。

## M2-02 歷史交接

- 2026-11-29：主人核准 Linux systemd 直接監督 Parser 的驗收部署，Worker／Broker 同處 Linux，沿用原硬截止與可確認回收契約。Docker Desktop 不再是正式 Parser 路徑。systemd、核心計時器及跨 Worker 重啟的持久封鎖已整合，部署與故障處置見 [整合決策](M2-02-COMPOSE-INTEGRATION.md)。
- 正式 systemd 路徑已有實際 PostgreSQL／MinIO 隔離寫回、READY 後撤權零 PDF、剩餘期不足拒絕、Broker 死亡及管理查核遺失的證據。Linux 另驗證核心強殺與實際 namespace、唯讀目錄及 cgroup 設定。各證據的精確範圍見 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)。
- 2026-11-28：MinIO 閘門與父程序死亡防護已提交 `0dd4120`；Worker 隔離組態及逾時 Session 所有權修復已提交 `6fd7e74`。

- M1 有條件驗收通過。M2-02 的 Parser 啟動及回收 P1 在選定的 Linux systemd 路徑完成本機隔離驗收。實際部署環境仍須核對專用帳號、私網端點、不可變執行根目錄與持久封鎖。
- 歷史 Docker supervisor 證據限於 inert 容器。未終結的 Docker 建立請求及失聯 daemon 仍無法確認回收，Docker 路徑限於隔離回歸。
- `run_job()` 只接受可信部署層注入的 `IndexWorkerDeployment`，並固定使用 systemd。工作訊息只提供工作 ID，無部署設定時拒絕領用。未部署正式環境，Cleaner DELETE 與版本發布仍受各自契約限制。
- 原始授權 ADR 的硬截止、強制終止及可確認回收要求維持；不可把清理未知當成功。
- MinIO Launcher 維持無憑證子程序、READY 後重驗及一次性交付。既有撤權案例證明零下載連線，且清理後取消租約。父子程序均以資料放行前的原硬截止為上限，仍定期向資料庫重驗。

### M2-02 本機結案

- 本機最終覆核與驗收 **PASS**。候選功能基準為 `b0a54d1`（含 AGY 修正 `574c3e1`）。Architect 與 Security Reviewer 的 Sol High 獨立覆核及新增測試差異複驗皆通過。兩項目標案例先通過，完整 systemd 隔離 E2E 19 項通過。沿用同產品差異的 0016 租約專項 29 項、受影響單元 65 項、Linux 核心 3 項及 Hook 專項 6 項結果。[驗收證據](TEST_EVIDENCE.md)
- M2-02 已透過 PR #2 合併至 `main`，其合併提交 `8d47f4a` 為 M2-03 驗收基底。[M2-02 驗收與整合條件](../testing/ACCEPTANCE.md#10-m2-02-索引-worker-與-pdf-解析驗收2026-11-29)
- AGY P2-1～P2-4 已結案。P3-2b 的 4 參數 `SqlIndexDatabase` 與 `_supervise_download`、P3-3 的 `20.5s` 檢查與 systemd 理論停止窗差異維持已登錄的技術債。逐項結果見 [PROGRESS.md](PROGRESS.md)。
- 正式部署前依 [Linux 部署邊界](M2-02-COMPOSE-INTEGRATION.md#linux-部署邊界) 補核目標環境。管理查核失聯或原請求未結案時維持領用封鎖。

參閱 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)、[PROGRESS.md](PROGRESS.md) 與 [授權 ADR](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md)。任何新證據、風險或相依變更均須更新摘要，不得沿用失效的結果。
