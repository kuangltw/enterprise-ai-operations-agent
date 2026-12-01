# 當前交接摘要

更新：2026-12-01。M2-02 已透過 PR #2 合併；啟動 M2-03 時已核對遠端 `main`、本機 `main` 與 `dev/m2-03` 基準均為 `8d47f4afd3f7724ead08834c6ad5e4a069a65c5b`，工作樹乾淨。恢復時仍須重新核對 HEAD、工作樹及 [PROGRESS.md](PROGRESS.md)。

M2-03 純資料基礎 `dd25687`、0017 靜態 metadata `316d141`、0018 受控接受 `108d39a`、0019 單租戶 Worker 領用 `5eef1c8`、0020 向量處理基礎 `d5b630f`、BGE-M3／systemd／Qdrant 整合 `1bb7546` 與 `0021` 第一輪修正 `d812624` 已提交。本次針對 Codex 第二輪獨立覆核（基準 `d812624`）完成兩項核心修正與雙重故障補測：(1) 修正 [0021_vector_manifest_persistence.sql](../../apps/api/migrations/versions/0021_vector_manifest_persistence.sql) `record_manifest_with_chunks` `FULL OUTER JOIN` 跨租戶／跨 Build 誤判衝突，將過濾下推至子查詢；(2) 於 [vector_index_worker.py](../../apps/api/src/vector_index_worker.py) 建立白名單例外分類器（嚴禁 `42501`/`55000` 被 `OperationalError` 遮蔽）、保護 `EmbeddingCleanupUnconfirmed` 下 `block_execution` 不釋放租約，並精確拆分外部 Qdrant 寫入前後與 `reconcile_unfinished_operation` / `_complete_build_with_reconcile` 例外邊界，消除暫時性錯誤造成永久 `revoked`。Migration 適用條件：`0021` 限於維護視窗無進行中作業且 `vector_index.manifests` 為空之庫升級（目前無須保留之 0020 正式營運向量資料）。實測結果：`task-1110`（乾淨 `0020 -> 0021` + `! downgrade -1` + Qdrant `v1.13.6` + 真實 BGE-M3 + 多租戶／多 Build 重播與真實 SQL 故障注入）**12 passed**（`80.95s`）；`task-1096`（單元 + `systemd --user` 回歸）**53 passed, 33 subtests passed**（`22.03s`）。AGY `pro` 唯讀 `architect`（`db060ed5`）與 `security-reviewer`（`8c7ae49d`）最終覆核皆為 **CONDITIONAL PASS**，且 `architect` 條件 1 測試遮蔽修正已完成並重跑通過。剩餘正式環境放行限制（須人工授權或目標環境執行）：(a) WSL 無 passwordless `sudo`（`sudo -n true` 需密碼），尚未實機執行 `mode="system"` + `RootDirectory` + `MemoryDenyWriteExecute=yes`；(b) 離線環境無 `torch` / `FlagEmbedding`，尚未執行官方 dense 向量數值對照；(c) 本輪由 AGY `pro` 覆驗，未取得 Codex `gpt-6.1-sol / high` 覆核紀錄（待交由 Codex 複驗）。文件發布契約維持未自動切換 `current_version`，未提前開始 M2-04。

## 狀態及阻礙

- 2026-11-29：主人核准 Linux systemd 直接監督 Parser 的驗收部署，Worker／Broker 同處 Linux，沿用原硬截止與可確認回收契約。Docker Desktop 不再是正式 Parser 路徑。systemd、核心計時器及跨 Worker 重啟的持久封鎖已整合，部署與故障處置見 [整合決策](M2-02-COMPOSE-INTEGRATION.md)。
- 正式 systemd 路徑已有實際 PostgreSQL／MinIO 隔離寫回、READY 後撤權零 PDF、剩餘期不足拒絕、Broker 死亡及管理查核遺失的證據。Linux 另驗證核心強殺與實際 namespace、唯讀目錄及 cgroup 設定。各證據的精確範圍見 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)。
- 2026-11-28：MinIO 閘門與父程序死亡防護已提交 `0dd4120`；Worker 隔離組態及逾時 Session 所有權修復已提交 `6fd7e74`。

- M1 有條件驗收通過。M2-02 的 Parser 啟動及回收 P1 在選定的 Linux systemd 路徑完成本機隔離驗收。實際部署環境仍須核對專用帳號、私網端點、不可變執行根目錄與持久封鎖。
- 歷史 Docker supervisor 證據限於 inert 容器。未終結的 Docker 建立請求及失聯 daemon 仍無法確認回收，Docker 路徑限於隔離回歸。
- `run_job()` 只接受可信部署層注入的 `IndexWorkerDeployment`，並固定使用 systemd。工作訊息只提供工作 ID，無部署設定時拒絕領用。未部署正式環境，Cleaner DELETE 與版本發布仍受各自契約限制。
- 原始授權 ADR 的硬截止、強制終止及可確認回收要求維持；不可把清理未知當成功。
- MinIO Launcher 維持無憑證子程序、READY 後重驗及一次性交付。既有撤權案例證明零下載連線，且清理後取消租約。父子程序均以資料放行前的原硬截止為上限，仍定期向資料庫重驗。

## 本機結案與後續整合

- 本機最終覆核與驗收 **PASS**。候選功能基準為 `b0a54d1`（含 AGY 修正 `574c3e1`）。Architect 與 Security Reviewer 的 Sol High 獨立覆核及新增測試差異複驗皆通過。兩項目標案例先通過，完整 systemd 隔離 E2E 19 項通過。沿用同產品差異的 0016 租約專項 29 項、受影響單元 65 項、Linux 核心 3 項及 Hook 專項 6 項結果。[驗收證據](TEST_EVIDENCE.md)
- 本機驗收基底為 GitHub `main` 的 `1a2175f`。主人已授權推送候選、建立 PR，並在核對最新基底、PR 差異、M1 CI、Key Registry 和 Gitleaks 後合併。[驗收與整合條件](../testing/ACCEPTANCE.md#10-m2-02-索引-worker-與-pdf-解析驗收2026-11-29)
- AGY P2-1～P2-4 已結案。P3-2b 的 4 參數 `SqlIndexDatabase` 與 `_supervise_download`、P3-3 的 `20.5s` 檢查與 systemd 理論停止窗差異維持已登錄的技術債。逐項結果見 [PROGRESS.md](PROGRESS.md)。
- 正式部署前依 [Linux 部署邊界](M2-02-COMPOSE-INTEGRATION.md#linux-部署邊界) 補核目標環境。管理查核失聯或原請求未結案時維持領用封鎖。
- M2-03 從既有 `dev/m2-03` 接續；驗收清單及前置設計進度見 [M2-03 工作計畫](M2-03-PLAN.md)。Embedding、Qdrant 與版本發布尚未因本次啟動而完成。

參閱 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)、[PROGRESS.md](PROGRESS.md) 與 [授權 ADR](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md)。任何新證據、風險或相依變更均須更新摘要，不得沿用失效的結果。
