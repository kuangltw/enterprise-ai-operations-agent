# 當前交接摘要

更新：2026-12-01。M2-02 已透過 PR #2 合併；啟動 M2-03 時已核對遠端 `main`、本機 `main` 與 `dev/m2-03` 基準均為 `8d47f4afd3f7724ead08834c6ad5e4a069a65c5b`，工作樹乾淨。恢復時仍須重新核對 HEAD、工作樹及 [PROGRESS.md](PROGRESS.md)。

M2-03 純資料基礎 `dd25687`、0017 靜態 metadata `316d141`、0018 受控接受 `108d39a`、0019 單租戶 Worker 領用 `5eef1c8` 與 0020 向量處理基礎 `d5b630f` 已提交。本次已完成真實離線 `BAAI/bge-m3` ONNX（revision `5617a9f61b028005a4858fdac845db406aefb181`、8 檔 SHA-256 驗證）、`systemd` 隔離執行器（`index_systemd_embedding.py`、`vector_embedding_sandbox.py`、`embedding_runner.Dockerfile`、`vector-embedding-systemd`）與 `VectorIndexWorker` 原子放行／`reconcile_build` 對帳整合。實測結果：`51 passed, 33 subtests passed`（含 `systemd --user` + `libindex_parser_guard.so` + 真實 BGE-M3 + 64 chunks TSYNC seccomp + >512 tokens/NUL 拒斥 + 核心 `SIGKILL` + 部署腳本 cgroup2fs 檢查）與真實 PostgreSQL (`0020`) + Qdrant `v1.13.6` (`JWT_RBAC=true`) + 真實 BGE-M3 E2E **5 passed**。AGY `pro` 唯讀 `architect` 與 `security-reviewer` 最終簽核皆為 **CONDITIONAL PASS**。剩餘正式環境放行限制：(a) WSL 無 passwordless `sudo`，尚未實機執行 `mode="system"` + `RootDirectory` + `MemoryDenyWriteExecute=yes`；(b) 離線環境未安裝 `FlagEmbedding` / PyTorch 數值對照；(c) 本輪由 AGY `pro` 覆驗，未取得 Codex `gpt-6.1-sol / high` 覆核紀錄。文件發布契約維持未自動切換 `current_version`，未提前開始 M2-04。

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
