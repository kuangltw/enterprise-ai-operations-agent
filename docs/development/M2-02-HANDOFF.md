# M2-02 未完成工作交接

歷史交接紀錄，最後更新於 2026-11-27。2026-11-29 Linux systemd 本機隔離驗收及結案後，請以 [當前交接摘要](CURRENT_STATE.md) 與 [驗收紀錄](../testing/ACCEPTANCE.md#10-m2-02-索引-worker-與-pdf-解析驗收2026-11-29) 為準。

**目前交接點（2026-11-27，HEAD 以 Git 紀錄為準）：** 2026-11-24 `gpt-6.1-sol / high` 雙角色對 `1a2175f...b3ba00d` 的審查為 **REQUEST CHANGES**，取代下方 2026-11-23 以 `agy` `pro` 替代審查勾選的放行判斷；下方清單中「正式 Parser 隔離」「端到端與回歸」的勾選只代表當時測試範圍，不代表上述缺口已解除（差異與原因見[審查比較紀錄](M2-02-REVIEW-COMPARISON-20261124.md)）。

- **已完成並提交（2026-11-27）**：Parser 清理未知拒絕、Watchdog 單一期限與單次回收、overflow 入口優先回收、續期後以 `StageResult` 傳遞更新期限（`38d7b0b`）；純資料啟動 ledger／checkpoint（`6b5789c`）、啟動監督設計（`a640202`）、合成 MinIO gate（`fa3e693`）；`0016_index_cancel_lease`（切片一草稿與隔離實測 `e6b9c6c` → 切片二 Broker `cancel_lease` 接線 `50dd5ba` → 切片三正式化 `0016` Migration 與 Postgres 整合測試 `f24bd89` → 切片四 `0016 head` 真實容器 E2E 3 passed 與全回歸）。上述 `0016` 四個切片皆已完成 `agy-architect` 與 `agy-security-reviewer`（`Model: pro` 唯讀替代審查）限定複驗 **PASS**（待 `gpt-6.1-sol / high` 最終覆核）。
- **仍未完成（皆命中強制升級，須可核對的 Sol High Architect／Security Reviewer 前置設計與複驗）**：真實啟動窗口 P1 監督；daemon 查詢／移除失敗、啟動中逾期、晚到 create 的故障注入測試。
- **刻意未提交**：`scripts/gemini_worker.py`、兩個 pytest 會自動收集的原始測試檔與本機 ZIP 快照（`0016_index_cancel_lease.*.draft` 保留於 `drafts/` 供元件測試參考，已由正式 `apps/api/migrations/versions/0016_index_cancel_lease.*` 取代）。
- Worker、Cleaner `DELETE`、正式套用 `0016` 持續封鎖；未 Push。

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
- Worker 的舊原型入口 `document_index_worker.run_job` 持續 fail closed；受控執行入口由 `document_index_broker.execute_supervised_index_job` 搭配 `document_index_launchers` 提供。`index_auth_epoch`、`index_auth_grant` 與 `index_auth_consume` 已正式化為 `0013`–`0015` Alembic Migration（`0013_index_worker.*` 歷史草稿仍廢棄保留於 `docs/development/drafts/m2-02/` 不得套用）。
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
- **歷史資料庫草稿與證據**：`docs/development/drafts/m2-02/` 下的 `0013_index_worker.py.draft`、`0013_index_worker.sql.draft`、`0013_lease_baseline.sql.snapshot` 為歷史廢棄／參考快照，不得直接套用；`index_auth_epoch.sql.draft`、`index_auth_grant.sql.draft`、`index_auth_consume.sql.draft` 則已正式化為 `apps/api/migrations/versions/0013`–`0015`。
- **不納入 Git 的產生備份**：前述 ZIP 原樣保留在本機。ZIP 內雜湊清單的 Gitleaks 命中已逐一核對為檔案 SHA-256，未建立掃描豁免；來源與 ZIP 成員未發現真實機密。

## 恢復後先檢查

1. 檢查五小時官方額度、Git HEAD／Status、可用 Docker／WSL 與 [PROGRESS.md](PROGRESS.md)。依使用者當前指示，五小時剩餘 ≤15% 時停止新工作。
2. 讀取 [授權 ADR](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md)、0012、0013／epoch／grant 草稿及現有測試；沿用已有設計，不建立第二套 Worker。
3. 初評命中租戶／ACL、交易與鎖、並行及復原，Migration／約束 +2、跨模組 +2，共 4 分。先核對 Sol High Architect 與 Security Reviewer 的實際模型及推理強度；高風險重大修正須獨立重驗。

## 必須完成的確認清單

- [x] **grant 偽造防護（建立端隔離原型限定）**：owner／角色閉包、ADMIN-only、NOLOGIN 活躍 backend、完整 grant 偽造、epoch 漂移及 INSERT 失敗整筆交易回滾負測為 44＋1 passed，Sol High Security Reviewer 限定範圍獨立複驗完成。另已正式化為 `0013_index_auth_epoch` 與 `0014_index_auth_grant` 並重跑通過（26 passed 與 44＋1 passed）。
- [x] **grant 消費與授權**：完成 `0015_index_auth_consume`（原 `index_auth_consume.sql.draft`）與 Python 可信執行層 [document_index_broker.py](../../apps/api/src/document_index_broker.py)（`SqlBrokerDatabase`／`SqlWriterDatabase`、單租戶綁定、階段許可、Watchdog 單調時鐘去偏與背景有界 `_renew_bounded`、無原文 `reconcile_completion`）。隔離 PostgreSQL 驗證 38＋1 passed、單元測試通過，並通過 `agy` `pro` 強制唯讀雙角色複驗。
- [x] **Parser 清理測試安全**：兩項 P2 已修正，四窗口模擬編排／純資料嚴格 marker parser／私有目錄儲存探針皆已結案（`storage_capability_probe.py --execute` 實測通過），正式容器隔離路徑則改由具可驗證容器識別的 [DockerParserHandle](../../apps/api/src/document_index_launchers.py) 接手雙層強制清理。
- [x] **正式 Parser 隔離**：實作 [MinioFetchHandle](../../apps/api/src/document_index_launchers.py)（`spawn` + `RawArray` 原地 `0x00` 清零、單租戶 `lease.storage_key` 不重試 `GetObject`）與 [DockerParserHandle](../../apps/api/src/document_index_launchers.py)（移除 `DOCKER_HOST`、本機 daemon 驗證、不可變 `sha256:` 映像、`--pull=never --network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges:true --pids-limit=32 --memory=256m --memory-swap=256m --cpus=1 --log-driver=none -u 65534:65534 --init -i`、雙層 `cidfile`/`--name` 強殺與 Fail-Closed 殘留檢查）。單元測試 33 tests (31 passed, 2 skipped)。
- [x] **敏感文字**：已於隔離 `postgres:16-alpine` 容器明確設定 `log_parameter_max_length=0`、`log_parameter_max_length_on_error=0`、`log_error_verbosity=terse`、`log_min_error_statement=error`、`log_statement=none`，驗證成功寫入、撤權 `42501`、`22023`、`55P03` 與對帳全路徑下，PostgreSQL 容器 stderr/stdout logs 與 Python logger／traceback 均不含合成標記原文、hex 與憑證。
- [x] **端到端與回歸**：已於本機 Docker 隔離環境以 `python3 -B scripts/testing/run_index_e2e_isolated.py`（`alembic upgrade head` 至 `0015_index_auth_consume` + 降版拒絕）跑通 3 passed（Upload → 單租戶唯讀 MinIO `GetObject` + `NoDelete` → `--network=none` 容器 → `document_chunks` 寫回；負向損毀／空白／101 頁與跨租戶拒斥；`cidfile` 證實在途 DB 撤權與硬截止強殺零孤兒容器），並於 `0015 head` 跑通 M1 + M2-01 回歸 63 passed, 1 deselected 與 `run_key_registry.py` 42 passed。
- [ ] **放行與提交（待最終差異雙審與正式環境補核）**：本輪已完成 `agy-architect` 與 `agy-security-reviewer`（`Model: pro` 強制唯讀）替代審查及文件同步；仍維持 `document_index_worker.run_job()` 停用、不實作 Cleaner `DELETE`（留待獨立審查），且正式合併或部署前若具備 `gpt-6.1-sol / high` 存取環境仍應依 `AGENTS.md` 補做最終覆核。

最近測試及其限制以 [PROGRESS.md](PROGRESS.md) 的 2026-11-23 最新紀錄為準。早期恢復環境曾無法確認官方額度與獨立審查模型，因此完成兩項小任務後停止；後續已可取得官方額度並核對兩個審查角色的 `gpt-6.1-sol`／`high` 執行紀錄。這些工具恢復不代表正式功能通過驗收；仍依最新測試、審查範圍與停止條件接續。
