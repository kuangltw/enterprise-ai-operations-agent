# M2-02 未完成工作交接

更新：2026-11-23。此文件供新 Session 接續；**不是 M2-02 驗收或部署授權**。

**最新交接點（Python 可信 Broker / Writer / Watchdog 執行層完成）：** 接續 `96a2001`，新增 [document_index_broker.py](../../apps/api/src/document_index_broker.py) 與 [test_document_index_broker.py](../../apps/api/tests/test_document_index_broker.py)，並擴充 [test_index_auth_consume_postgres.py](../../apps/api/tests/test_index_auth_consume_postgres.py) 真實雙登入整合測試。實作雙資料庫角色分離（`SqlBrokerDatabase`／`SqlWriterDatabase`）、單調時鐘去偏與背景有界重驗 Watchdog、NUL 位元組拒斥、`from None` 例外清洗及無原文 `reconcile_completion` 對帳（獨立新連線）。本機單元測試 **22 tests（20 OK, 2 skipped）**、隔離 PostgreSQL `--consume` **38＋1 passed**，雙角色 `pro` 唯讀複驗皆 **PASS**，已通過 Gitleaks／Hook 提交至本機 `dev/m2-02-wip`（不 Push）。`document_index_worker.run_job()` 持續維持停用、`0013` 維持草稿；真實無網路 Parser 容器邊界、PostgreSQL 伺服器端 `terse` stderr 日誌與 MinIO 端到端待後續切片完成。

**先前交接點（`96a2001` `index_auth_consume` 隔離消費契約切片完成）：** 在非沙箱模式確認 Docker 29.9.3 後，依 `agy-architect` 與 `agy-security-reviewer`（`Model: pro`，強制唯讀）前置設計新增隔離消費原型 [index_auth_consume.sql.draft](docs/development/drafts/m2-02/index_auth_consume.sql.draft)、[test_index_auth_consume_postgres.py](../../apps/api/tests/test_index_auth_consume_postgres.py) 與 `run_index_grant_isolated.py --consume`。實測 `--consume`（**35＋1 passed**）、預設 grant（**44＋1 passed**）與 `--epoch`（**26 passed**）皆全數通過，雙角色 `pro` 唯讀複驗皆 **PASS**，已通過 Gitleaks／Hook 提交至本機 `dev/m2-02-wip`（不 Push）。本切片仍維持 `0013` 為草稿、`run_job` 停用、MinIO DELETE 禁止；因 Python Watchdog／真實 MinIO／Parser 整合尚未實作，下方確認清單「grant 消費與授權」暫不勾選。

**先前交接點（`363f279` 儲存能力探針實測通過）：** 接續 `dc0b084`，經使用者授權於非沙箱真實 WSL Ubuntu 環境執行一次 `python3 -B scripts/testing/pdf_sandbox/storage_capability_probe.py --execute`，exit code `0` 輸出 `{'probe_outcome': 'passed', 'probe_reason': None, 'cleanup_outcome': 'complete', 'cleanup_reason': None, 'artifact': None}`（無 `/tmp` 殘留）。[私有目錄探針](M2-02-STORAGE-PROBE.md)任務已結案（仍僅屬合成能力實驗，不構成 durable intent、CAS 或正式 Parser 隔離證據）。下一步請在具備 Docker 環境或選定下一個純資料／無須 Docker 的小任務後，依下方確認清單推進；正式合併或正式 Migration 前仍可依規範補做 `gpt-6.1-sol / high` 覆核。

**先前停止點（11c61aa）：** 官方五小時剩 13%、每週剩 28%。已提交 `dc5f6e3` checkpoint 與 `4c4588b` 唯讀儲存查核；後續[私有目錄探針](M2-02-STORAGE-PROBE.md)僅完成本機未追蹤草稿及模擬測試，尚未完整差異雙審或真實執行。全 cleanup 92 tests OK 不代表 probe 安全放行。只保存文件、不提交高風險草稿、不 Push；恢復後先查額度與草稿 hash，再獨立複驗。

本次審查環境已接續，兩個獨立角色的執行紀錄均核對為 `gpt-6.1-sol`／`high`。grant 建立端及獨立 epoch 隔離驗證完成；Parser 兩項 P2 已修正並通過限定複驗。後續新增四窗口模擬編排、純資料 marker parser 及固定容器觀察契約，全 cleanup 測試 65 項通過，各切片獨立複驗通過。真實四窗口仍禁止啟動。詳見 [審查報告](M2-02-REVIEW-20261123.md)及[四窗口模擬契約](M2-02-STAGE-PROTOCOL.md)；下方先前「模型／額度無法確認」為上一輪交接時狀態。

**最新狀態：額度恢復後已接續。** `ffdcb59` 保存上一輪停止點；後續完成 `c7080b5` 固定容器觀察契約與[純記憶體 ledger](M2-02-LEDGER-CONTRACT.md)，全 cleanup **77 tests OK**，兩角色獨立複驗通過。沒有持久化、原生 inspect、Docker adapter、監督 ACK 或啟動授權。下一步為現有 Docker 隔離能力的唯讀查核，再決定有界真實探針的設計；不修改 daemon 或放寬政策，不 Push。本項提交以 Git 紀錄為準。

**Image-only 後續限制：** `e5a6093` 已保存 ledger；後續 canary 映像 build 成功、配置唯讀診斷相符，但因 RepoDigests 有 1 筆而未通過已審清理條件，整體為 UNCONFIRMED。映像與 ignored 證據目錄保留，沒有清理／重建或啟動實驗容器。先讀[實驗紀錄](M2-02-CANARY-IMAGE.md)，獨立釐清 RepoDigest 與歸屬後重審清理，不得直接刪除或移除檢查。

**最新停止：官方五小時剩 15%、每週剩 42%，停止新工作。** 只保存目前成果，未使用重設額度；停止保存提交以 Git 紀錄為準。未 Push，真實入口持續封閉。

**恢復後最新結果：Canary 測試映像已受控清理。** 額度恢復後完成精確版本來源查證與兩角色重新審查；RepoDigest 僅接受自有 repository@同 manifest 的精確集合。重新排除 17 個容器及掛載引用後，只執行一次非 force／no-prune 完整 ID 清理；後查映像、tag、RepoDigest 不存在、來源映像保留。原始 unknown 與兩次前置拒絕證據仍在，詳見[後續紀錄](M2-02-CANARY-IMAGE.md)。真實容器、userns、持久化／外部監督及 Parser 仍未放行。

**最新純資料切片：** [有界 checkpoint](M2-02-CHECKPOINT-CONTRACT.md) 已提交 `dc5f6e3`，修正例外 context 保留底層輸入的 P2 後，全 cleanup **88 tests OK**，兩角色獨立複驗通過。只有編解碼與保守重啟分類，沒有 store 或可恢復操作；所有操作授權 False。後續[唯讀儲存查核](M2-02-STORAGE-PREFLIGHT.md)確認 repo 為 DrvFS、原生 ext4 候選存在；兩角色文件複驗通過，但未驗 ACL／鎖／寫入／fsync。下一步為經審查的私有目錄功能探針，不假定已有耐久性。

## 現況與保護範圍

- 文件恢復點：`ce0e68a145ad8ec373d2ed49844727780e6d7a61`。新的交接文件提交識別以 Git 紀錄為準。
- Worker 的 `run_job` 持續 fail closed；`0013`、epoch、grant 均在 `docs/development/drafts/m2-02/`，不得作為正式 Migration 套用。
- 不操作正式資料庫／Bucket、不發送 MinIO 物件 DELETE、不啟用 Cleaner；`waiting_fence` 不表示刪除授權。不自動 Push 或使用破壞性 Git 指令。
- 目前分支為 `dev/m2-02-wip`；WIP 只供本機保存，禁止 Push、Merge、部署或啟用。此分支上的程式均是未完成草稿，不因提交而通過安全審查或驗收。程式草稿恢復點為 `326b27683894a48a1a28479555df9121e586af11`；本交接文件的後續提交以 Git 紀錄為準。
- 本機快照：`docs/development/drafts/m2-02-uncommitted-20261122.zip`，包含 29 個當時未提交檔案及每檔 SHA-256 清單；快照本身的 SHA-256 為 `1b20de7b847148635daed995bb4b61415bb78e1869495c91a5c6c01b5c554ab5`。它保存在本機工作區，**不在 Git 提交內**；異機接手需另行安全保存或轉移。建立前對其來源執行 Gitleaks，未發現機密。解開前先核對雜湊，不得覆蓋現有變更。

## WIP 檔案分類與隔離副本

本輪 27 個未追蹤來源檔的內容已列入 WIP 保存範圍；下列兩個會被 pytest 自動收集，原檔在現有工作區保留未追蹤，Git 保存不會自動收集的逐字 `.py.wip` 副本：

| 原路徑 | Git 隔離副本（均位於 `docs/development/drafts/m2-02/wip-quarantine/` 下） | SHA-256 |
|---|---|---|
| `apps/api/tests/pdf_parser_container_test.py` | `apps/api/tests/pdf_parser_container_test.py.wip` | `dd6e0af3c9067c3f020186bfac6b8e6279d5a7fc16a826b574bd414025281f84` |
| `scripts/testing/pdf_sandbox/test_cleanup_identity.py` | `scripts/testing/pdf_sandbox/test_cleanup_identity.py.wip` | `9edcec0282661a1c196976e9d373495900b08e7b11af259fb00b80465d4277cd` |

只有在隔離測試環境明確需要時，才將副本複製到原路徑；先確認目標不存在或內容雜湊相同，禁止覆蓋其他人的變更。原 `pdf_parser_container_test.py` 會由一般 API pytest 收集並啟動 Docker，原 `test_cleanup_identity.py` 會由根目錄 pytest 收集且包含未完成案例；直接還原會重新帶入這些限制。

- **可保存的純切分與測試工具**：`apps/api/src/pdf_parser.py`、`apps/api/tests/test_pdf_parser.py`、`scripts/testing/run_index_grant_isolated.py`；測試與風險仍以各自範圍為準。
- **可保存但必須保持停用、未驗收**：`apps/api/src/document_index_worker.py`、`apps/api/src/pdf_parser_sandbox.py`、`apps/api/pdf_parser.Dockerfile`；`apps/api/tests/document_index_worker_minio_probe.py`、`document_index_worker_minio_runner.py`、`test_document_index_worker.py`、`test_document_index_worker_postgres.py`、`test_index_auth_epoch_postgres.py`、`test_index_auth_grant_postgres.py`；`scripts/testing/index_worker_log_safety.py` 及 `scripts/testing/pdf_sandbox/` 的 `README.md`、`bootstrap.py`、`launcher.py`、`experiment.py`、`security_experiment.py`、`cleanup_experiment.py` 和歷史 `.snapshot`。這些是原型或專用工具，不是正式執行授權。
- **資料庫草稿與歷史證據**：`docs/development/drafts/m2-02/` 下的 `0013_index_worker.py.draft`、`0013_index_worker.sql.draft`、`index_auth_epoch.sql.draft`、`index_auth_grant.sql.draft` 和 `0013_lease_baseline.sql.snapshot` 均不在正式 Alembic 目錄；不得直接套用。
- **不納入 Git 的產生備份**：前述 ZIP 原樣保留在本機。ZIP 內雜湊清單的 Gitleaks 命中已逐一核對為檔案 SHA-256，未建立掃描豁免；來源與 ZIP 成員未發現真實機密。

## 恢復後先檢查

1. 檢查五小時官方額度、Git HEAD／Status、可用 Docker／WSL 與 [PROGRESS.md](PROGRESS.md)。依主人當前指示，五小時剩餘 ≤15% 時停止新工作。
2. 讀取 [授權 ADR](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md)、0012、0013／epoch／grant 草稿及現有測試；沿用已有設計，不建立第二套 Worker。
3. 初評命中租戶／ACL、交易與鎖、並行及復原，Migration／約束 +2、跨模組 +2，共 4 分。先核對 Sol High Architect 與 Security Reviewer 的實際模型及推理強度；高風險重大修正須獨立重驗。

## 必須完成的確認清單

- [x] **grant 偽造防護（建立端隔離原型限定）**：owner／角色閉包、ADMIN-only、NOLOGIN 活躍 backend、完整 grant 偽造、epoch 漂移及 INSERT 失敗整筆交易回滾負測為 44＋1 passed，Sol High Security Reviewer 限定範圍獨立複驗完成。另以新增固定入口 `python3 -B scripts/testing/run_index_grant_isolated.py --epoch` 重跑獨立 epoch 全集，26 passed；預設 grant 再跑仍為 44＋1 passed。此不涵蓋 grant 消費、MinIO 或正式 Migration 放行。
- [ ] **grant 消費與授權**：可信 Broker 按 ADR 核對原發起者、不可重用授權世代、單租戶綁定、有效儲存鍵與租約；既有工作 fail closed，同鍵重播不刷新授權。補所有撤權／重授、授權取消與兩種提交順序測試。
- [ ] **Parser 清理測試安全**：兩項 P2 已修正，新增四窗口模擬編排與純資料嚴格 marker parser，主代理 WSL 合計 56 tests OK，各切片已完成限定獨立複驗。parser 只驗格式，尚未接入真實 fd／編排；`run_stage` 維持拒絕，獨立容器／cgroup 邊界、外部監督與真實四窗口仍待完成，故未勾選。不得對來源不明的 PID 發信號。
- [ ] **正式 Parser 隔離**：完成可信啟動器、固定且不含憑證的執行環境、網路／跨工作隔離、CPU／記憶體／程序／輸出／時間上限及強制終止後整組清理；不能把實驗結果視為部署證據。
- [ ] **敏感文字**：驗證 PostgreSQL、Worker、Parser、代理及 APM 在成功、拒絕、逾時與結果不明時均不記錄文件內容；先前提交後例外是模擬，不是真實斷線或故障切換。
- [ ] **端到端與回歸**：以合成 PDF 及隔離 PostgreSQL／MinIO 完成 Upload → Worker → Parser → Chunk；覆蓋多頁、損毀、空白、上限、撤權、世代、競態與復原，並跑上傳／同鍵重試／ACL／登入回歸。不得以合成 `verified=true` 當成 MinIO 驗證。
- [ ] **放行與提交**：依完整差異重評風險並取得可核對模型與強度的 Sol High 獨立審查；同步 Schema、API、架構、驗收與進度。正式化 Migration 前完成全部安全條件。提交前核對 Staged Diff、Gitleaks 與 Git Hook，使用正體中文 Commit，不 Push。

最近測試及其限制以 [PROGRESS.md](PROGRESS.md) 的 2026-11-23 最新紀錄為準。早期恢復環境曾無法確認官方額度與獨立審查模型，因此完成兩項小任務後停止；後續已可取得官方額度並核對兩個審查角色的 `gpt-6.1-sol`／`high` 執行紀錄。這些工具恢復不代表正式功能通過驗收；仍依最新測試、審查範圍與停止條件接續。
