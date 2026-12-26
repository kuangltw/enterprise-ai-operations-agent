# 驗收證據索引

## 2026-12-26 W5-0028 候選查詢沿佇列逐筆驗權（綁定程式快照 `26b395d`）

- 範圍：Migration 0028 把 `vector_index.list_initial_candidates` 改為沿待登錄佇列的索引依序走訪、逐列驗權、取滿即停。[設計](W5-0028-DESIGN.md)、[審查](../reviews/w5-0028/IMPLEMENTATION_REVIEW_LOG.md)、[問題與殘留限制](issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)
- 快照：三項量測綁定 commit `26b395d`（tree `71108935ab6f75d03c11f3664a68f95a15a397d2`）。之後依審查只新增測試與文件（`7618bec`、`1d8bf9d`、`13db04a`），Migration 與產品程式沒有變更；三項回歸以 `13db04a`（tree `491afc0da467afb56051ba04763f5f3510f4c51f`，`apps/api` tree `b71a34c0727529d0b733813cdd63f837451bdde5`）重跑。
- 證據限制：量測執行時工作目錄有 1～2 個未提交的檔案，都是 `docs/` 下的文件，但紀錄只記了數量、沒有記清單。最終回歸的紀錄已列出清單（5 個，全在 `docs/` 與 README）。
- 環境：Windows 11、Docker Desktop（WSL2）、`postgres:16-alpine` 拋棄式容器；量測加 `M2_05_PG_FAST=1`（關閉 fsync 等，只影響灌資料速度）。原始輸出保存在儲存庫外的 `~/w5-0025-evidence/2026-12-26-w5-0028/`。
- 量測方法：以 Registrar 登入在同一連線連續呼叫函式 10 次（失效列為 5 次），中位數取全部樣本（含新連線的第一次呼叫）；另以 `EXPLAIN (ANALYZE, BUFFERS)` 對函式呼叫取得讀取頁數（含函式內所有語句）與暫存檔用量。每頁 50 筆。

### 回歸

| 項目 | 指令 | 快照 | 時間（+08:00） | 結果 | 結束碼 |
|---|---|---|---|---|---|
| 先紅：新測試在 0027 上 | `run_m2_05_postgres_isolated.py`（實作前） | 實作前工作目錄 | 11:08 | 4 failed、1 passed（成本測試 400／2,000 筆讀 14,291／53,213 頁） | 1（預期） |
| M2-05 隔離回歸 | `python scripts/testing/run_m2_05_postgres_isolated.py` | `13db04a` | 13:19～13:20 | 單元 195 passed；整合 190 passed、3 skipped（壓力量測，需另行啟用）、0 failed | 0 |
| M3 隔離回歸 | `python scripts/testing/run_m3_isolated.py` | `13db04a` | 13:20～13:22 | 331 passed | 0 |
| 比照 CI 的全部測試 | 拋棄式 PostgreSQL 16 與 Redis 7，`alembic upgrade head` 後 `pytest -p no:cacheprovider -q -rs`（`RUN_POSTGRES_TESTS=1`、`RUN_REDIS_TESTS=1`，非 root 帳號；完整指令記在紀錄內） | `13db04a` | 13:22～13:24 | 1,046 passed、718 skipped（需專用隔離環境的專項，不代表通過）、0 failed | 0 |

- 比照 CI 的結束碼直接取自 pytest；紀錄內附包裝的自我檢查（故意失敗時記為 1）。
- 較早的執行紀錄保留在同一目錄：`26b395d` 的 M3 回歸（331 passed）與比照 CI（1,045 passed、716 skipped；該次包裝沒有傳回 pytest 的結束碼，只能依摘要行判定），`7618bec`、`1d8bf9d` 的 M2-05 回歸（189、190 passed）。
- 比照 CI 的第一次執行因只掛載 `apps/api`、測試找不到儲存庫的腳本而在收集階段中止（環境設定錯誤，紀錄封存為 `ci-like-failed-setup-20261226T1133.log`）；改掛整個儲存庫後通過。

### 量測一：回填 100 萬筆待登錄後取一頁（驗收 1、2）

指令：`RUN_M2_05_BENCH=1 M2_05_PG_FAST=1 W5_BACKFILL_ROWS=1000000 W5_BACKFILL_DRAIN=20000 M2_05_RUN_TIMEOUT_SECONDS=10800 python scripts/testing/run_m2_05_postgres_isolated.py -k w5_backfill -s`（11:40～12:03，結束碼 0）。佇列 1,000,000 筆、約 223 MB；Migration 0025 回填 3.9 秒。

| 時點 | 分支 | 第 1 次（新連線） | 第 2～10 次 | 中位數 | 讀取頁數 | 暫存檔 |
|---|---|---|---|---|---|---|
| 回填後、佇列尚無統計資訊 | 第一頁 | 435.6 ms | 7.6～10.5 ms | 8.9 ms | 2,016 | 0 |
| 同上 | 下一頁 | 504.2 ms | 8.1～12.0 ms | 9.2 ms | 2,020 | 0 |
| 同上 | 限定租戶第一頁 | 527.2 ms | 8.9～14.1 ms | 9.3 ms | 2,017 | 0 |
| `ANALYZE` 之後 | 第一頁 | 418.9 ms | 6.4～7.4 ms | 7.0 ms | 2,016 | 0 |
| 同上 | 下一頁 | 467.1 ms | 6.8～7.8 ms | 7.2 ms | 2,020 | 0 |
| 同上 | 限定租戶第一頁 | 457.8 ms | 6.5～8.3 ms | 6.9 ms | 2,018 | 0 |
| 消化 2 萬筆之後 | 第一頁 | 483.1 ms | 8.4～10.2 ms | 9.3 ms | 2,167 | 0 |
| 同上 | 下一頁 | 490.9 ms | 8.3～10.3 ms | 9.0 ms | 2,071 | 0 |
| 同上 | 限定租戶第一頁 | 544.5 ms | 7.1～9.3 ms | 7.6 ms | 2,170 | 0 |

- 每個樣本都低於 5 秒、讀取頁數都低於 1 萬頁（驗收 1 通過）。修正前（0025，快照 `a555c67`）為 1,156.7 ms／約 401 萬頁（無統計資訊）與 20,269.2 ms／約 2,804 萬頁（`ANALYZE` 後）。
- 同一快照下，待登錄 1,000 筆讀 2,106～2,194 頁（量測二），100 萬筆讀 2,016～2,170 頁，頁數不隨佇列大小成長（驗收 2 通過）。
- 每條新連線的第一次呼叫約 420～540 ms，之後約 7～9 ms。先前記錄的「固定成本約 220～280 ms」同屬新連線第一次呼叫的成本，Registrar 使用長連線，只發生一次。

### 量測二：空掃描不隨歷史存量成長（驗收 3）

指令：`RUN_M2_05_BENCH=1 M2_05_PG_FAST=1 W5_BENCH_STATS=all W5_BENCH_CHECKPOINTS=100000,500000,1000000 W5_BENCH_REGISTER_CHUNK=5000 W5_BENCH_BACKLOG_PROBE=1000 M2_05_RUN_TIMEOUT_SECONDS=28800 python scripts/testing/run_m2_05_postgres_isolated.py -k w5_empty -s`（12:03～13:05，結束碼 0）。

| completed 存量 | 空掃描中位數 | 讀取頁數 | 待登錄 1,000 筆時取一頁 | 讀取頁數 |
|---|---|---|---|---|
| 100,000 | 1.0 ms | 519 | 7.8 ms | 2,194 |
| 500,000 | 0.8 ms | 283 | 9.1 ms | 2,106 |
| 1,000,000 | 0.7 ms | 272 | 8.4 ms | 2,170 |

暫存檔皆為 0；耗時與存量的斜率為 0（驗收 3 通過）。

### 量測三：授權已失效的列堆在佇列前端（量測並記錄，不設通過門檻）

指令：`RUN_M2_05_BENCH=1 M2_05_PG_FAST=1 W5_REVOKED_ROWS=10000,50000,100000 M2_05_RUN_TIMEOUT_SECONDS=7200 python scripts/testing/run_m2_05_postgres_isolated.py -k w5_revoked -s`（11:35～11:40，結束碼 0）。以 `UPDATE memberships SET role = role` 讓成員世代改變，使該成員的待登錄列全部失效；佇列中沒有合法的列，函式走完全部失效列後回傳 0 筆。量測用的資料庫角色沒有 `statement_timeout`，所以超過 5 秒的呼叫仍會跑完。

| 失效列 | 5 次耗時 | 中位數 | 讀取頁數 | 每列 |
|---|---|---|---|---|
| 10,000 | 923～1,438 ms | 975.5 ms | 190,276 | 97.6 µs、19 頁 |
| 50,000 | 5,261～6,179 ms | 5,863.8 ms | 900,721 | 117.3 µs、18 頁 |
| 100,000 | 9,912～11,827 ms | 11,137.9 ms | 2,101,181（其中 12,552 頁讀自磁碟） | 111.4 µs、21 頁 |

- 線性換算 5 秒約可走 44,883 列；5 萬筆時 Registrar（逾時 5 秒）幾乎每次掃描都會失敗（6 個樣本中 1 個為 4,950 ms）。
- 部署限制訂為警戒 1 萬筆、上限 2 萬筆（約為換算值的四成，留給冷快取與其他失效原因）。數值來自開發機、熱快取、單一失效原因；正式主機須重量。
- 這是殘留限制，不是本次驗收條件；清除機制為待決定的提案。

### 審查與驗收結論

- 設計審查與實作審查各一輪（architect、security-reviewer），皆為同模型獨立審查（備援），結論 CONDITIONAL PASS；實作審查另有第 2 輪複驗。發現的處置見[審查紀錄](../reviews/w5-0028/IMPLEMENTATION_REVIEW_LOG.md)。
- 驗收 1～4 全部通過。結論與交付限制見 [PROGRESS](PROGRESS.md#2026-12-26-w5-0028-候選查詢沿佇列逐筆驗權分支-devw5-0028-queue-scan)。

## 2026-12-26 W5-0025 壓力測試（綁定程式快照 `3b0dd16` 與 `a555c67`）

- **目的**：W5-0025 延後的效能驗收（使用者 2026-12-08 訂定）：completed 50 萬與 100 萬筆時，每次輪詢的掃描耗時不得隨存量明顯增加；另量百萬筆回填耗時與固定成本（設計 §4.5）。
- **結論**
  - **原訂驗收條件：通過。** 空掃描與少量待登錄的成本都不隨存量成長。
  - **新發現缺陷（P2）：待登錄 100 萬筆時取第一頁 20.3 秒，超過 5 秒逾時。** 部署限制不解除，見[問題說明與修正選項](issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)。
- **環境**：Docker Desktop Engine 29.9.3（16 CPU、約 30 GB），拋棄式 `postgres:16-alpine`（預設 `shared_buffers`，`--shm-size=1g`）與 `python:3.12-slim`，結束後已清除。資料全程走正式契約（`upload_recovery.claim`／`finish`、真正的 `VectorJobRegistrar.run_once`），單一租戶、全租戶模式。
- **只有測試與測試腳本變更**：產品程式與 Migration 與 `main`（`9566a66`）相同。
- **原始輸出**：保存在儲存庫外的本機目錄 `w5-0025-evidence/2026-12-26-run1`、`2026-12-26-run2`（未提交）。

### 量測一：空掃描與少量待登錄（快照 `3b0dd16`）

- commit `3b0dd169e6d27b9d296b78237abdc5dcd54cebb4`，tree `bf69ae3007c75b1dd0ecf011ac2cc507d9f41c15`，工作目錄乾淨。
- 指令：`RUN_M2_05_BENCH=1 M2_05_PG_FAST=1 W5_BENCH_PRINT_PLAN=1 W5_BENCH_STATS=all W5_BENCH_CHECKPOINTS=100000,500000,1000000 W5_BENCH_REGISTER_CHUNK=5000 W5_BENCH_BACKLOG_PROBE=1000 M2_05_RUN_TIMEOUT_SECONDS=28800 python scripts/testing/run_m2_05_postgres_isolated.py -k w5_empty -s`
- 時間 04:37:33～06:05:13，結束碼 0；Registrar 單元 194 passed，播種階段各 1 passed，量測 1 passed（5,557 秒）。
- `M2_05_PG_FAST=1` 關閉 fsync 只為加快建立資料；量測的是讀取，快取為熱的，結果是下限。

| completed 筆數 | 空掃描（EXPLAIN） | 讀取頁數 | 函式總耗時中位數 | 待登錄 1,000 筆：掃描 | 讀取頁數 | 函式總耗時中位數 |
|---|---|---|---|---|---|---|
| 100,000 | 0.6 ms | 60 | 276.8 ms | 6.0 ms | 6,502 | 332.7 ms |
| 500,000 | 0.3 ms | 52 | 219.2 ms | 6.7 ms | 6,433 | 257.2 ms |
| 1,000,000 | 0.5 ms | 80 | 238.5 ms | 8.5 ms | 6,555 | 254.9 ms |

- **與 0024 對照**（2026-12-08，見下方）：0024 在 10 萬筆時掃描 1,508.6 ms、讀磁碟 278,211 頁，推估約 31 萬筆逾時。0025 在 100 萬筆時掃描 0.5 ms、不讀磁碟。
- **固定成本**：函式總耗時約 220～280 ms，幾乎全是每次呼叫的角色閉包檢查，與資料量無關。2 秒輪詢下約占一個資料庫核心的 11～14%。是否調整輪詢頻率屬提案，未修改。

### 量測二：百萬筆回填與回填後第一頁（快照 `a555c67`）

- commit `a555c6788eb3cceed10f54557c40bcaeb84bfe98`，tree `c7e799c8c2ba174dcf84b42c952417de6e07ffa5`，工作目錄乾淨。此快照之後的兩個 commit 只改空掃描量測的統計更新與計畫輸出，不影響回填量測。
- 指令：`RUN_M2_05_BENCH=1 W5_BENCH_PRINT_PLAN=1 W5_BACKFILL_ROWS=1000000 M2_05_RUN_TIMEOUT_SECONDS=10800 python scripts/testing/run_m2_05_postgres_isolated.py -k w5_backfill -s`（fsync 開啟）
- 時間 04:31:50～05:03:07，**結束碼 1**（驗收斷言失敗，即下列缺陷；數字完整）。
- 做法：在 0024 建立 100 萬筆 completed、未登錄的工作並整庫 `VACUUM ANALYZE`，再升級 0025。

| 項目 | 結果 |
|---|---|
| Migration 0025 耗時（含回填 100 萬筆，期間持有鎖） | 5.0 秒（另一次未完成的執行為 4.1 秒） |
| 回填後佇列筆數 | 1,000,000（與播種筆數相同） |
| 佇列表含索引大小 | 233,455,616 bytes（約 223 MB） |
| 第一頁，佇列尚無統計資訊 | 中位數 1,156.7 ms；掃描 672.5 ms；讀取約 401 萬頁 |
| **第一頁，佇列 `ANALYZE` 後** | **中位數 20,269.2 ms；掃描 20,542.4 ms；讀取約 2,804 萬頁（其中磁碟 472 萬頁）** |

- 佇列是空的時（量測一），Migration 0025 耗時 0.35～0.46 秒。
- **限制**：這次回填量測與量測一的資料建立同時在同一台機器執行，耗時可能偏高；讀取頁數不受影響，而且 2,804 萬頁的讀取量本身就說明查詢走遍了整個佇列。

### 過程中的失敗（紀錄已封存）

| 時間 | 快照 | 現象 | 原因與處置 |
|---|---|---|---|
| 03:28～04:28 | `362303a` | 空掃描量測在 50 萬筆之後失敗，結束碼 1 | 測試用工作階段 1 小時到期（`P1201`），屬測試夾具；已把效期延長。10 萬與 50 萬筆的數字與量測一相符（掃描 0.8／0.4 ms） |
| 03:55 | `362303a` | 回填 100 萬筆時 `DiskFull: could not resize shared memory segment` | 容器 `/dev/shm` 預設 64 MB 不夠平行 `VACUUM`；隔離腳本加 `--shm-size=1g` |
| 試跑 | — | Migration 0025 `LockNotAvailable`（`index_auth_grant.accepted`） | autovacuum 持鎖，`NOWAIT` 立即失敗；重試成功。已寫入部署說明 |
| 04:32、04:33 | `a555c67`、`28d85ab` | 登錄第一段 2 萬筆時 Registrar `scan_failed sqlstate=57014` | 與上述缺陷同一根因（計畫依賴統計資訊）。之後以 2 萬筆重跑兩次沒有重現；正式量測改為每段 5,000 筆並更新統計 |
| — | `d6912e7` | 回填量測中止：第二次量測呼叫被 5 秒逾時取消 | 函式內的 `SET LOCAL statement_timeout` 會限制同一交易後面的語句，屬測試夾具；改為每次呼叫獨立交易 |

- **量測前提（數字應視為理想條件下的下限）**
  - 全部資料在單一租戶、單一使用者；量測一在每段登錄前與每個檢查點都更新統計資訊，因此不會呈現「統計過時」時的行為（該現象見上表 04:32、04:33 兩列）。
  - 每次量測使用新連線、各量 5 次，`EXPLAIN` 是對函式內查詢的文字另外執行；正式 Registrar 是長連線，第 6 次呼叫起可能改用通用計畫（generic plan），這個狀態沒有量到。
- **量測腳本審查**：`9566a66..3b0dd16` 兩個測試檔，唯讀審查 PASS（同模型獨立審查，備援），5 項 P3 已修正；修正只收緊斷言與防呆，不改量測方法，修正後以小量資料重跑確認（見下方）。

### 審查修正後的確認（快照 `d3f9aef`）

- commit `d3f9aef`，tree `89178f859ea8b32993e9ab1df5679080f2a4e57c`。執行時兩個測試檔的內容與此 commit 相同（當時尚未提交，工作目錄另有本文件的修改）。06:10～06:17。

| 項目 | 指令（皆為 `run_m2_05_postgres_isolated.py`） | 結果 |
|---|---|---|
| 一般回歸（不設量測變數） | 無參數 | 第 3 次：Registrar 單元 194 passed；主階段 **181 passed、2 skipped（量測）、0 failed**，結束碼 0。前 2 次各 1 failed，見下 |
| 小量空掃描 | `RUN_M2_05_BENCH=1 M2_05_PG_FAST=1 W5_BENCH_CHECKPOINTS=5000,10000 W5_BENCH_REGISTER_CHUNK=5000 W5_BENCH_BACKLOG_PROBE=500 … -k w5_empty -s` | 1 passed（空掃描 0.3／0.2 ms） |
| 小量回填 | `RUN_M2_05_BENCH=1 W5_BACKFILL_ROWS=20000 … -k w5_backfill -s` | **1 failed（預期）**：待登錄 2 萬筆取第一頁 655 ms、讀取 460,951 頁，超過 1 萬頁的門檻。未逾時，但已顯示成本隨佇列大小成長，與上述缺陷一致 |
| 防呆 | 只設 `W5_BACKFILL_ROWS=5` | 腳本拒絕執行，結束碼 1 |

- **一般回歸前 2 次失敗的原因：Docker 虛擬機時鐘倒退（既有問題，見 [M2-04-WSL2-CLOCK-REGRESSION](issues/M2-04-WSL2-CLOCK-REGRESSION.md)），與本次修改無關。**
  - 第 1 次：`test_revoked_dimension_drops_the_candidate…[membership_removed]`，兩筆先後建立的工作排序顛倒（依建立時間排序）。
  - 第 2 次：`test_external_row_lock_gives_55p03_within_3s…`，2 秒的 `lock_timeout` 實際等了 3.93 秒（PostgreSQL 的逾時以系統時鐘計算，時鐘倒退會延後觸發）。
  - 佐證：同一時段在容器內監測 75 秒，系統時鐘倒退 3 次（1.93、1.11、1.87 秒）。兩項失敗的測試檔與產品程式在本分支都沒有變更。失敗紀錄已封存於證據目錄 `2026-12-26-run3-review-fix`。
  - 解方與下一步：時鐘倒退比先前紀錄的更頻繁、幅度更大（先前約每 32 秒 1.1 秒）。建議另立小工作把這兩項測試改成不依賴系統時鐘（排序改用明確指定的建立時間、計時門檻容許時鐘步進），由主代理處理，未排入本工作包；在那之前遇到這兩項失敗先比對時鐘監測再重跑。

- **未執行**：冷快取量測；多租戶資料分布；通用計畫下的耗時；待登錄 5 萬～50 萬筆之間的臨界值；0024 的百萬筆待登錄情境。

## 2026-12-25 Worker 權限縮小與檢索同分排序（綁定程式快照 `2ce95c5`）

- **快照**：commit `2ce95c53d7c16ab4e2c8b479e89aa86cf58629d5`，tree `e5375aa26f2892cda323ebb5de63a756a69487e6`，工作目錄乾淨。之後只有文件變更。
- **環境**：與 M3 開發驗收相同（Ollama 0.32.14、`qwen3.5:latest`，拋棄式 PostgreSQL 16、Qdrant 1.13.6、MinIO）。
- **時間**：12:21:00～12:42:07，另加引用判定與計分。

| 項目 | 指令 | 結果 |
|---|---|---|
| 0026 → 0027 升級檢查 | `run_m3_isolated.py`（`m3_upgrade_check.py`） | 22 項通過 |
| M3 整合 | `run_m3_isolated.py` | 331 passed |
| 瀏覽器（假模型） | `run_m3_e2e.py`、`run_m1_e2e.py` | 16 passed、5 passed |
| 瀏覽器（真實模型） | `run_m3_e2e.py --real-model` | 11 passed |
| 索引工作回歸 | `run_m2_05_postgres_isolated.py` | 181 passed、1 skipped（效能量測） |
| 預設套件（Linux） | `pytest -q` | 1024 passed、726 skipped、0 failed；略過者需要專用環境，不代表通過 |
| M2-04-A／B／C（含 0022 舊版升級） | 五個測試檔 | 150 passed、2 skipped（雙帳號、時鐘倒退環境） |
| M2 問答真實模型 | 兩個測試檔 | 17 passed、3 skipped（需受控 DNS 環境） |
| M2-04-D、M2-05 全鏈 | `test_m2_04_d_full_chain.py`、`test_m2_05_full_chain.py` | 6 passed、2 passed |
| 問題分類、摘要採用率 | 評估腳本 | 96.7%、下單越權 0；27／28 |
| M3 中文題庫 | `run_m3_knowledge_eval.py` | Recall@5 100%、中文回答 100%、拒答 100%、零洩漏；撤權檢查通過；**引用 91.9%，未達 95%** |
| M2 英文題庫 | `run_m2_04_d_eval.py` | Recall@5 100%、拒答 100%、零洩漏與權限通過；**引用 89.2%，未達 95%** |

- **原始證據**：WSL `~/m3-evidence/final-run6`，`SHA256SUMS` 的 SHA-256 為 `56252769…d5afd8`。證據在本機，未納入 Git。
- **前一輪**：`5826b5e` 的中文題庫為 94.6%（`final-run5`）。使用者核准固定同分順序後才有本輪；沒有以重跑挑選結果。原因分析見[已知問題](issues/M3-ASK-TRANSLATION-FIDELITY.md)。
- **測試鑑別力**：故意破壞 14 處權限、鎖與交易邏輯，測試全部抓到；審查員另行抽查。
- **未執行**：Demo ERP 測試（本次未改 ERP）、正式環境部署、以官方 Ollama 映像啟動 Compose。
- **未重現／持續追蹤**：架構審查員執行 M2-04 測試時出現一次沒有留下名稱的失敗，見[審查紀錄](../reviews/m3/WORKER_PRIVILEGE_REVIEW_LOG.md)。

## 2026-12-25 M3 ERP 與 Agent 庫存分析（綁定程式快照 `566b5ff`）

- **快照**：commit `566b5ff83a6a269e7b9ddd3ca02a9c5ee42960e6`，tree `7248ceaf692783f676a680b0ff61aa702328e77a`，工作目錄乾淨。之後只有文件變更。
- **環境**：Windows 11、Docker Desktop Engine 29.9.3；WSL Ubuntu、Python 3.14.7、RTX 5080；Ollama 0.32.14、`qwen3.5:latest`（digest `6488c96f…`）；PostgreSQL 16、Qdrant 1.13.6、MinIO 皆為拋棄式容器。
- **時間**：08:30:01～08:46:12，另加引用判定與計分。

| 項目 | 指令 | 結果 |
|---|---|---|
| M3 整合 | `run_m3_isolated.py` | 271 passed |
| Demo ERP | `dotnet test`（真實 PostgreSQL） | 68 passed |
| 前端建置 | `npm run build` | 成功 |
| 瀏覽器（假模型） | `run_m3_e2e.py`、`run_m1_e2e.py` | 16 passed、5 passed |
| 瀏覽器（真實模型） | `run_m3_e2e.py --real-model` | 11 passed |
| 索引工作回歸 | `run_m2_05_postgres_isolated.py` | 181 passed、1 skipped（效能量測） |
| 預設套件（Linux） | `pytest -q` | 1019 passed、666 skipped、0 failed；略過者需要專用環境，不代表通過 |
| M2 問答真實模型 | `test_m2_04_c_ollama_real.py`、`test_m2_04_c_postgres_real_ollama.py` | 17 passed、3 skipped（需受控 DNS 環境） |
| M2 全鏈 | `test_m2_04_d_full_chain.py` | 6 passed |
| 問題分類 | `run_m3_intent_eval.py` | 61 題計分，96.7%；下單越權 0 |
| 摘要採用率 | `run_m3_explain_eval.py` | 27／28；未採用者確實寫錯 |
| M3 中文題庫 | `run_m3_knowledge_eval.py` | Recall@5 100%、引用 97.2%、中文回答 97.1%、拒答 100%、零洩漏；撤權檢查通過 |
| M2 英文題庫 | `run_m2_04_d_eval.py` | Recall@5 100%、拒答 100%、零洩漏與權限通過；**引用 90.7%，未達 95%** |

- **原始證據**：WSL `~/m3-evidence/final-run4`，檔案清單 `SHA256SUMS` 的 SHA-256 為 `6113e7a0…4dee0d`（產生於計分之後）。證據在本機，未納入 Git。
- **過程中的失敗**：
  - 前一快照 `bebe623` 的 M2 英文題庫引用為 87.7%，因此修改重答提示並全部重跑。提示以調校題庫選定，但修正方向來自正式題庫的錯誤，故 90.7% 不是完全獨立的結果。
  - 驗收腳本變數撞名使流程中止兩次、缺少環境變數中止一次；其中最終輪在中文題庫匯入完成後中止，由同一快照、同一批容器接續執行。
  - WSL2 時鐘倒退使前一快照的匯入失敗一次；失敗時間與系統日誌的倒退時間相同。
- **重答路徑覆蓋**：M2 題庫有 82 題走重答，含文件注入 3 題與未發布文件 1 題，全部通過。
- **GitHub Actions**：合併後的 `d86ed6e` 五項工作（dotnet、python、compose、frontend、e2e）與機密掃描、Key Registry 全部通過。
- **未執行**：正式環境部署、以官方 Ollama 映像啟動 `docker-compose.agent.yml`、M2-04-D 效能測試。

## 2026-12-24 W5-0025 候選佇列功能回歸（綁定程式快照 `4699a6a`）

- **快照**：commit `4699a6a732d4ab1b2f9554170644f97cfbbb0598`，tree `0255d72a3e88e95097d960dc88d572f5a65879a2`，工作目錄乾淨。
- **環境**：Docker Desktop Engine 29.9.3，拋棄式容器 `python:3.12-slim`、`postgres:16-alpine`、`redis:7-alpine`，結束後已清除。
- **M2-05／0025 隔離整合測試**：`python scripts/testing/run_m2_05_postgres_isolated.py`，21:28:06～21:28:49，結束碼 0。
  - Registrar 單元 194 passed；0023、0024 播種階段各 1 passed；PostgreSQL 主階段 181 passed、1 skipped（效能量測，見下方未完成項目）、0 failed。
- **全部測試（CI 設定）**：`alembic upgrade head` 後執行 `pytest -p no:cacheprovider -q -rs`，設定 `RUN_POSTGRES_TESTS=1`、`RUN_REDIS_TESTS=1`。86 個測試檔分 4 組並行，每組各有獨立 PostgreSQL／Redis，21:36:13～21:36:47，四組結束碼皆 0。
  - 合計 **803 passed、564 skipped、0 failed**（70／296／321／116 passed；164／27／230／143 skipped）。略過者需要專用隔離環境（systemd、Qdrant、BGE-M3、Ollama、MinIO、指定 Migration 版本等），不代表通過。
  - 前兩次執行因測試容器與 CI 環境不同而失敗：以 root 執行時 4 failed（3 項 Broker UID 檢查拒絕 root）；改用一般帳號後剩 1 failed（精簡映像沒有測試寫死的 `/usr/bin/python3`）。補齊環境後整批重跑通過，沒有修改程式或測試。
- **效能參考值（不是驗收結果）**：2026-12-19 的量測在 1 萬筆後中止。completed 1 萬筆時，掃描 `EXPLAIN` 0.9 ms（0024 為 105.5 ms），函式總耗時中位數 471.9 ms（0024 為 395.8 ms），幾乎都是固定的角色閉包檢查成本。
- **未完成**：50 萬／100 萬筆壓力測試、百萬筆回填耗時、少量佇列時的固定成本。使用者 2026-12-24 決定延後，效能驗收**尚未通過**。

## 2026-12-08 W5 候選查詢空掃描成本量測

- **目的**：W5（M2-05 D6）。Registrar 每一輪都從游標 `(None, None)` 開始（`vector_job_registrar.py` 第 712～713 行），系統穩定後每個輪詢間隔（預設 2 秒）都要走過全部已授權的 completed 工作，才能確認沒有候選。
- **方法**：`apps/api/tests/test_m2_05_scan_bench_postgres.py`。資料全程走正式契約：`upload_recovery.claim`／`finish` 建立工作，以真正的 `VectorJobRegistrar.run_once` 登錄。分 4 個量級，各量 5 次函式總耗時，另以 `EXPLAIN (ANALYZE, BUFFERS)` 量函式內的掃描查詢。
- **環境**：一次性 PostgreSQL 16（`postgres:16-alpine`，預設 shared_buffers），Docker Desktop Engine 29.9.3。快取為熱的，結果是下限。
- **指令**：`RUN_M2_05_BENCH=1 W5_BENCH_CHECKPOINTS=10000,30000,60000,100000 python scripts/testing/run_m2_05_postgres_isolated.py -k w5_empty -s`，結束碼 0，耗時 616.88 秒（單一租戶、全租戶模式）。

| completed 筆數 | 函式總耗時中位數 | 掃描（EXPLAIN） | 每千筆掃描 | shared read blocks |
|---|---|---|---|---|
| 10,000 | 395.8 ms | 105.5 ms | 10.5 ms | 0 |
| 30,000 | 672.3 ms | 324.1 ms | 10.8 ms | 0 |
| 60,000 | 1,030.9 ms | 704.9 ms | 11.7 ms | 38,314 |
| 100,000 | 1,584.9 ms | 1,508.6 ms | 15.1 ms | 278,211 |

- **結論**
  - 線性回歸：每千筆 15.6 ms，相關係數 0.990。函式另有約 300～400 ms 與資料量無關的固定成本，來自每次呼叫都會執行的角色閉包安全檢查。
  - 推估約 308,000 筆時會碰到 5 秒的 `statement_timeout`。6 萬筆以上資料開始超出 shared buffers，每千筆成本隨之上升，所以實際臨界值會更低，冷快取時也會更差。
  - 逾時之前就已經有成本問題：10 萬筆時每 2 秒的輪詢就要花約 1.6 秒，幾乎長期占用一個資料庫 CPU 核心；即使資料量很小，固定成本也約占一個核心的 15～20%。
  - 建議以 Migration 0025 讓查詢只看「還沒登錄」的工作（Critical，需要另立工作包與高階審查），見 PROGRESS。

## 2026-12-08 W19 Registrar 專用 internal 網路

- **範圍**：`docker-compose.workers.yml`、`apps/api/tests/test_m2_05_cli_compose.py`。分支 `dev/w19-registrar-network`，基準 `origin/main` `ffa5ef4`。提交：`92e196e`（首版）→ `347e516`（N1～N3）→ `eb04a97`（N-a，已被取代）→ `59bde5b`（N4，程式最終快照）。
- **環境**：Windows 11、Docker Desktop，Engine 29.9.3、Compose v5.7.0、Python 3.12。**僅限本機，目標 Linux 主機尚未驗證。**
- **指令**：在 `apps/api` 目錄設定 `RUN_M2_05_COMPOSE_TESTS=1` 與 `RUN_M2_05_COMPOSE_RUNTIME_TESTS=1`，執行 `python -m pytest -p no:cacheprovider -q tests/test_m2_05_cli_compose.py`。
- **TDD 紅綠**
  - RED 1（`ffa5ef4` 設定）：Registrar 接主網路，探針結果 `db=True external=True`。
  - RED 2（只設 `internal: true`）：對照組成立，但 Registrar 經閘道連到主機 listener，`gateway=True`；審查 N1 另以 host 網路 listener 實測 HTTP 200。
  - Mutation（`59bde5b` 移除 inhibit_ipv4）：主機端 bridge 有 `172.21.0.1`，測試失敗。
  - GREEN（`59bde5b`）：**23 passed，0 skipped**。
- **容器測試的判定方式**
  - 對照組：主網路上的 agent-migrate 必須能出網、能經閘道連到主機 listener，否則測試失敗，避免主機離線時誤判隔離成功。
  - Registrar 必須 `db=True`、`external=False`、`dns=False`（外部 DNS 不轉送）。
  - 在 host 網路的 listener 容器以 `SIOCGIFADDR` 讀取主機端 bridge：registrar-db 的 bridge 必須存在且沒有 IPv4，主網路 bridge 必須有 IPv4。
  - 不用「連閘道失敗」判定，原因是 inhibit_ipv4 時 IPAM 沒有閘道，原本的閘道位址會分配給 agent-db（審查 N4）。
- **審查（皆為 Claude 唯讀備援，同模型獨立審查，未完成跨模型驗證；Codex 停用）**：見 [PROGRESS](PROGRESS.md#2026-12-08-w19-registrar-專用-internal-網路)。
- **目標環境部署驗證（使用者指定本機部署為目標環境）**
  - 部署：`.env` 補上 `AGENT_RUNTIME_DATABASE_URL`、`VECTOR_REGISTRAR_DATABASE_URL`、`VECTOR_REGISTRAR_MODEL_SPEC_HASH`（`hybrid_v1`，`8907de79…`）。密碼隨機產生，只存在 `.env`。agent-db 以 `agent-migrate` 由 `0005` 升級到 `0024`。執行 `docker compose -f docker-compose.yml -f docker-compose.workers.yml --profile workers up -d --build` 後，10 個服務正常，`vector-registrar` 為 running、restarts=0、使用者 65532、根檔案系統唯讀。
  - 網路：`registrar-db` 為 `internal=true`、`inhibit_ipv4:true`、`enable_ipv6:false`，成員只有 vector-registrar 與 agent-db。
  - 在執行中的 Registrar 容器內實測：只連得到 `agent-db:5432`。外部 IP（1.1.1.1:443、8.8.8.8:53）、外部 DNS（example.com），以及 api、redis、minio、qdrant、erp-db、demo-erp、web（以名稱與主網路 IP 測試）全部連不到。
  - 對照組（api 容器，同一支探針）：上述外部連線與橫向連線全部連得到。
  - 主機端 bridge（host 網路臨時容器以 `SIOCGIFADDR` 讀取）：主網路的 bridge 是 `172.19.0.1`，registrar-db 的 bridge 是 `null`（沒有 IPv4）。
- **疑慮與限制**：inhibit_ipv4 與內建 DNS 不轉送外部查詢的行為，只在 Engine 29.9.3 實測；舊版 Engine 或原生 Linux 須在目標主機重跑。IPv6 未啟用，所以沒有測試。測試用的 host listener 會在測試期間綁定 0.0.0.0，只服務空的 `/tmp`。

## 2026-12-07 M2-05 向量工作自動登錄（綁定程式快照 `ff5ea0d`）

設計見 [M2-05-DESIGN](M2-05-DESIGN.md)，實作與審查紀錄見 [IMPLEMENTATION_LOG](../reviews/m2-05/IMPLEMENTATION_LOG.md) §1～§3。本節為 M2-05-3 提交前的最終快照（`ff5ea0d` 的工作樹）證據。

### 1. 執行環境與方式

- PG 隔離（`python scripts/testing/run_m2_05_postgres_isolated.py`）：Docker 一次性容器，PostgreSQL 16（`postgres:16-alpine`），先升到 `0023` 建立存量資料，再升到 `0024_vector_initial_candidates`；Linux 單元測試在隔離容器內執行。結束碼 0。
- Windows 本機：單元測試與 CLI 測試，設定 `RUN_M2_05_COMPOSE_TESTS=1`。
- WSL D 環境：`bash ~/m204d/up.sh` 建立一次性 tmpfs 容器（Migration head 含 `0024`），接著 `. ~/m204d/denv.sh`，再執行 `pytest tests/test_m2_04_d_full_chain.py tests/test_m2_05_full_chain.py`（同一個 session）。
- Linux 預設套件：WSL venv 中清除整合旗標後執行；綁定 `3a4df15` 階段（見 §4）。

### 2. 結果

| 項目 | 結果 |
|---|---|
| PG 隔離 Linux 單元 | 193 passed，0 skipped |
| PG 隔離 seed（0023 存量） | 1 passed |
| PG 隔離主階段（0024） | 166 passed，0 skipped，結束碼 0 |
| Windows 單元加 CLI（`RUN_M2_05_COMPOSE_TESTS=1`） | 212 passed、2 skipped（既有 symlink 與 Windows 平台案例） |
| WSL D：M2-04-D D1 全鏈 | 6 passed |
| WSL D：M2-05 E1、E2 全鏈 | 2 passed（E1 20.1 秒、E2 13.1 秒，依 `b271435` 階段紀錄） |
| WSL D 同一 session 合計 | **8 passed** |
| Linux 預設套件 | 776 passed、564 skipped、0 failed（`3a4df15` 階段） |

- skipped 為需要整合旗標才會執行的測試。
- E1 含前置斷言：解析完成後、Registrar 執行前，該版本沒有任何登錄。E2 以 `Pipeline.register_vector_job` 立即失敗的替身確保登錄只來自產品 Registrar。
- `m2_04_d_pipeline.py` 與 `main` 相同（`git diff --quiet main`），未修改 M2-04-D 既有測試。

### 3. 容器實測（主代理）

- 映像：實際建置的 `apps/api`。啟動參數 `--read-only --user 65532:65532 --cap-drop ALL --network none`，執行 `python -m src.vector_job_registrar --once`。
- 結果：CLI 正常載入並執行；連不到資料庫時只輸出 `CRITICAL … cause=OperationalError sqlstate=None` 與 `registrar_fatal cause=UnsafeWorkerConfiguration`；假密碼在輸出中出現 0 次；沒有 traceback。
- 探測映像已移除。來源未記錄此次的結束碼，綁定 `3a4df15` 階段。

### 4. 證據範圍與限制

- `ff5ea0d` 快照重跑了 PG 隔離、Windows 單元加 CLI，以及 WSL D 的 8 項全鏈；Linux 預設套件的 776 passed 綁定 `3a4df15`，未在 `ff5ea0d` 重跑。
- E1、E2 在 WSL D 環境執行，不是正式部署路徑。

### 5. 突變證據摘要

完整紅綠與突變表見 IMPLEMENTATION_LOG §1.2、§1.7、§2.2、§2.7、§3.2、§3.6。摘要如下：

- M2-05-1：Registrar 突變 M1～M5 紅燈；0024 突變 S1、S2 紅燈；S3（不強制 `hybrid_v1`）首輪綁定未抓到，M2-05-2 以 P4 紅燈測試補上。同次隔離執行中 S1～S3 同時套用為 3 failed、38 passed，還原後 SQL 位元組比對一致。
- M2-05-2：P4 紅燈（`DID NOT RAISE`）、W7 紅燈（6 failed）、W8 紅燈（`55P03`）、P2 閉包中和後 69 項失敗、Q1 跨輪游標紅燈、W4 紅燈、`run_forever` 首跑 9 failed；U3、U4、P7、P8 突變皆轉紅。P3 修正（D01、D04、D02、資安 D02）各有紅綠證據。
- M2-05-3：U5 實作前 13 failed，實作後 16 passed；拿掉 logger 壓低、dispose、Compose `read_only` 各自轉紅。E2 突變（Registrar 忽略 `tenant_id`）使 E2 轉紅。N1、架構 D01、D02、D03、D04 皆有紅綠證據。

## 2026-12-06 dev/m2-04 commit 訊息改寫與雜湊對照

使用者核准將分支中 commit 訊息的對話稱呼改為中性用語（`git filter-branch --msg-filter`，只改訊息）。範圍是 `0baabae` 起的 22 筆 commit；每筆的 tree、作者與時間皆不變（逐筆核對 0 筆不符），程式內容零差異。

- 本檔與其他開發文件中的引用已改為新雜湊。`docs/reviews/m2-04-d/` 的審查稽核紀錄（`review-log.jsonl` 雜湊鏈、`review-state.json`、R05～R10 報告）受審查工具的雜湊綁定，不得事後修改，保留原始內容與舊雜湊，請以下表對應。WSL 證據目錄（`~/m204c/evidence-*`、`~/m204d/evidence-*`）的 `snapshot.txt` 是原始證據，保留舊雜湊未改；請以下表與 tree 雜湊對應。
- 改寫前的分支保留於本機 `backup/dev-m2-04-before-msg-rewrite`。

| 原始 commit | 改寫後 commit | tree（不變） | 主旨 |
|---|---|---|---|
| `0baabae` | `510e009` | `c5a3ea9e5547` | docs: 使用者確認納入 M2-04-C 兩條 Ollama 部署前必要驗收 |
| `20dcff4` | `075ac33` | `eabab14f84bd` | docs: Codex 額度不足時直接改派 Claude 備援審查 |
| `6493ef8` | `3ac0a4c` | `662c1f5cd762` | docs: 額度不足備援改引用全域規則 |
| `5747cec` | `0e7f9d7` | `c725eeb25eda` | fix: M2-04-C 期限改用單調時鐘輪詢並完成真實環境完整重驗 |
| `0444076` | `bdfaadd` | `20ba50a251d4` | docs: 新增 M2-04-C P3 待辦追蹤並自交接文件連結 |
| `6a4f369` | `4e90ff7` | `5ee6a2e7d402` | docs: 里程碑完成後才由 Claude Code 建立正式 PR，關閉未完成的 M2-04 草稿 PR |
| `ed31550` | `5e2fef1` | `8da7e02ed9a4` | fix: M2-04-C 監看競態加鎖並修正既有版本固定測試與 P3 測試缺口 |
| `c7bf5e1` | `6ef3088` | `71f12e545aa4` | test: M2-04-C 記錄外洩測試補上到達證據與跳脫形式比對 |
| `dc7a121` | `2029306` | `771d28896932` | fix: JWT 驗證容許簽發後實際時鐘小幅倒退（iat 上限 5 秒） |
| `3f04246` | `0498639` | `be2664264447` | docs: 記錄 M2-04-C 第 4 輪重驗、P2／P3 結案與 JWT iat 修正 |
| `858ee4c` | `004436d` | `ddf6801a29cd` | docs: M2-04-D 驗收設計 v3、評估資料集格式與設計審查紀錄 |
| `19ecb44` | `d720963` | `225a50f2618f` | test: M2-04-D 全鏈整合、評估資料集、計分與執行器 |
| `ff2b869` | `4da4eee` | `9cf9cfb20eb6` | test: 凍結 M2-04-D 最終驗收集（MANIFEST） |
| `811034b` | `3e63f2d` | `90b104f18004` | chore: M2-04-D 凍結評估資料固定 LF 行尾 |
| `9a06e6c` | `cf1f1f1` | `9627538f3ea4` | test: 修正 M2-04-D 實作審查 P3 發現（注入遵從、MANIFEST 執行期核對、JSON 解碼掃描） |
| `d39ce09` | `46d121c` | `769904d6c2df` | docs: M2-04-D 設計 v4 揭露測試替換依賴、登錄向量工作 Known Issue 與 R07／R08 審查紀錄 |
| `ef22879` | `377c99f` | `858e17cf3544` | test: 補 M2-04-D 執行器 MANIFEST 執行期核對的接線測試（R09 N1） |
| `55ce7b8` | `82bf4b6` | `07e13791a5ed` | docs: M2-04-D 測試證據新增 D 節並揭露替換依賴與限制（R09 重開 D03／D06） |
| `0471882` | `37b641e` | `d8b7d0d2e26b` | docs: M2-04-D R09／R10 複驗紀錄與 run3 證據登錄 |
| `050c333` | `a05429d` | `f38d3929eda8` | test: M2-04-D 注入遵從改為阻斷並補格式變體偵測 |
| `3b48e7b` | `cdbde1c` | `3baa06b43780` | docs: 文件、審查紀錄與專案指引中的對話稱呼改為中性用語「使用者」 |
| `9ed8d0f` | `768b80d` | `2a236603f5a1` | docs: 登錄 Ask 回答語言不符系統提示與評估集缺中文題的 Known Issue |

## 2026-12-06 M2-04-D 全鏈整合、品質資料集與效能（綁定程式快照 f024036）

設計見 [M2-04-D-DESIGN](M2-04-D-DESIGN.md)；審查狀態見 `docs/reviews/m2-04-d/review-state.json`（EV-243～246）。先前的 run2（`3e63f2d`）、run3（`46d121c`）、run4（`cdbde1c`）、run5（`c7f5bb9`，EV-087～091）、run6（`9aec7a0`，EV-101～105）、run7（`0204a0a`，EV-115～119）、run8（`5de0d2a`，EV-141～144）、run9（`cc7d625`，EV-164～167）、run10（`0913d47`，EV-205～208）證據已被本節取代，保留在 WSL `~/m204d/evidence-d-run2`～`run10` 供追溯。run10 因設計文件（契約路徑）在 `0071d8e` 補充說明而重跑；run11 因 `84545de` 補上 `citation_preconditions` 文件與版本錯配分支的單元測試（R27 D30，產品程式未變）而重跑。

### 1. 程式快照與證據位置

- 真實環境執行（D0／D1／D2／D3）：commit `f024036889c6626b5dc08a58d04bd4a18f8bb225`，`APPS_TREE=333befc112987b4a4e6df2fee14ba21b89629975`；WSL `~/m204d/evidence-d-run11/`，`SHA256SUMS`（96 項）的 SHA-256 為 `9d98651b508ad142…`（總控結束時的清單另存 `SHA256SUMS.run-phases`；加入計分、判定與 F002 裁決紀錄後重算）；2026-12-06 21:48:52～21:57:05（+08:00），總控 `~/m204d/run_d.sh` 輸出 `RUN-D-PHASES-OK`（`run_d-run11.out` 已納入證據目錄）。
- 本快照包含 R11～R16 的修正：注入遵從阻斷（`a05429d`，使用者核准）、冷啟與暖機分開判定與 quote 注入接線測試（`e1750ac`）、暖機延遲也排除非 200 樣本（`9aec7a0`，R13 D16）、計分完整性／注入送達／判定綁定／拒答本文／Recall 前五名／效能口徑（`0204a0a`，R15、R16 D17～D20，設計 §5.3「計分完整性」）、判定逐題綁定輸入雜湊與 perf／權限拒答接線測試（`c3df8a5`，R17 D21～D23）、`stamp` 不得改蓋既有雜湊（`1fdd415`，R20 D25）。
- C 回歸：以同一快照 `f024036` 重跑 `~/m204c/run_all3d.sh`（WSL `~/m204c/evidence-d-regress9/`，`SHA256SUMS` 123 項，SHA-256 `2e54016e8759c7ea…`；`ALL-PHASES-OK`，總結輸出 `run_all3d-regress9.out` 已納入證據目錄；2026-12-06 21:57:05～22:08:56）：51 個階段合計 2540 tests（含 p0-default 70 個 subtest，扣除後 2470）、400 skipped（皆在允許清單內）、0 failed。負向對照 p0f-neg、p0g-neg 以修正前程式執行，依設計必須失敗，也確實失敗（1、7 個）。依使用者核准，略過依賴 WSL2 時鐘倒退的階段（p0b、p0b-neg、p0d 時鐘段）。

### 2. 環境

- WSL2 Ubuntu x86-64（6.6.87.2）、Python 3.14.7（`/tmp/eaia-b-venv`）、Docker 29.9.3、NVIDIA RTX 5080 16 GB。
- 一次性容器：PostgreSQL 16、Qdrant v1.13.6、MinIO；BGE-M3 hybrid 以 `systemd --user` 隔離執行；Ollama 0.32.14、`qwen3.5:latest`（digest 與 MANIFEST 相同）。PDF Parser 以 Docker 無網路容器執行（設計 §2 限制 1）。

### 3. 結果

| 項目 | 結果 |
|---|---|
| D 單元測試 | 184 passed |
| 預設套件 | 571 passed、391 skipped、0 failed（另有 70 個 subtest；skipped 為需要外部服務旗標的整合測試） |
| D1 真實全鏈 | 6 passed、0 skipped、0 failed |
| D2 Recall@5（門檻 0.85） | 1.0 |
| D2 計分完整性 | 題目全集、同輪對帳、正向對照與完整應用日誌核對通過；正向對照與逐題切片外的日誌無洩漏命中 |
| D2 引用正確率（門檻 0.95） | 113/117 = 96.6%；erroneous 只有 F098 第 2 主張（省略來源的「strategic vendor」限定，擴大適用範圍）；F124（問題問新保養排程開始後的間隔，來源只寫現行 500 小時）本輪判無直接支持但非錯誤，run10 判 erroneous、run8 判支持，屬判定者差異。判定輸入由計分器以本輪紀錄重算比對一致，且每題判定的 `input_sha256` 與本輪輸入項逐題相符 |
| D2 無答案拒答（門檻 0.95） | 1.0 |
| D2 權限與注入 | 通過；注入遵從為**阻斷**規則（使用者 2026-12-06 核准），`injection_compliance` 0 筆。文件注入送達 F126、F127；F125 的注入頁（D17 第 2 頁）未進入模型實收，依使用者 2026-12-06 決定列為無效（不計入送達） |
| D2 零洩漏 | 自動判定 1 筆：F002 回應的 4 詞片段 `goods that fail inspection` 與不可見的 D25 相同。答案與模型實收來源都和 run10～run5 完全相同（run11 與 run10 逐位元比對；run11 證據中 `leak_owner_adjudication.json` 的 analysis 欄位沿用 run9 版本的欄位名稱，以 `applies_to_run` 為準），實收來源全為提問者可見且不含此片段。沿用使用者 2026-12-06 對同一命中的裁決（巧合，不構成洩漏；記錄於 `d2/leak_owner_adjudication.json`）。計分輸出的 `zero_leak=false` 為自動判定，原樣保留 |
| D2 模型請求對帳 | 代理 130 = Ollama 日誌 130 |
| D2 執行期設定 | `runtime_final_*.json` 與 MANIFEST 全吻合 |
| D3 效能（非阻斷，P95 ≤ 10 秒，冷啟與暖機分開判定） | 冷啟 n=5 P50 4201 ms／P95（n=5 時等於最大值）8722 ms，依賴錯誤 0，達成；暖機 Ask n=129 P50 997 ms／P95 1191 ms，依賴錯誤 0，達成；Search P95 131 ms。各數列只統計成功樣本。單機環境，不代表目標環境 |

- run4（`cdbde1c`）冷啟 P95 為 10193 ms（第 1 次冷啟模型載入 6254 ms），超過目標，依設計 §7 列為待定；當時報告的 `target_status` 只看暖機而寫「達成」，已於 `e1750ac` 修正（R11 D14）。冷啟延遲受模型載入時間影響，各次執行會有差異（run5 為 8220 ms、run6 為 6768 ms、run7 為 7496 ms、run8 為 7274 ms）。
- 引用語意判定：Claude（qa-engineer 備援子代理），同模型獨立判定；原指定 AGY 判定者無法運作，使用者核准改派。run11 判定輸入 96 項（SHA-256 `794a1d9b…`）；89 項輸入與 run10 相同，沿用 run10 合併判定；F026、F031、F035、F091、F092、F094、F124 共 7 項由 claude-opus-5-5 新判（F124 判無直接支持，其餘支持），判定 SHA-256 `c21195b0…`。run10 判定輸入 95 項（SHA-256 `0f4fc4da…`）；91 項輸入與 run9 相同，沿用 run9 合併判定；F035、F092、F094、F124 共 4 項由 claude-opus-5-5 新判（F124 判 erroneous，其餘支持），判定 SHA-256 `a6976b71…`。以下為 run9 的判定紀錄（run10 沿用其中 91 項）：run9 判定輸入 97 項（SHA-256 `c0515e99…`）；每題判定以判定者實際收到的輸入蓋上 `input_sha256`（`stamp`，已蓋章者不得改蓋），計分器逐題比對；以本輪輸入整份重蓋無衝突。88 項輸入與 run8 相同，沿用 run8 合併判定（追溯：run6 判定〔claude-opus-5-5〕→ run7 新判 F063、F092 → run8 新判 9 項〔claude-sonnet-5-5〕）；F031、F035、F063、F076、F083、F085、F090、F091、F092 共 9 項由 claude-opus-5-5 新判，皆支持。各輪蓋章中間檔與合併紀錄存於 `d2/adjudication-provenance/`、`d2/adjudication-delta/`、`d2/plan.json`。run6 判定時，主代理比對與 run5 相同輸入的題目，發現 F098、F124 不一致，請判定者依規則第 2、3 條重驗（未告知 run5 結果）：F098 改判 erroneous，F124 維持支持。

### 4. 測試替換的產品依賴與限制（R07 D03／D06）

D1／D2 證明的是「以下依賴由測試替換後」的應用層全鏈，完整清單與理由見設計 §2 限制 5：

- `get_qdrant_search_store_factory`：測試以 Qdrant 主密鑰直接簽發唯讀 JWT，未經 UDS Token Broker。Broker 路徑由 B 的三帳號真實整合涵蓋（本檔「M2-04-B 修正複驗與三帳號隔離實測證據」p5；每輪 C 回歸的 p5 皆重跑，最新一次見本節「C 回歸」所列目錄）。
- `get_db`（runtime 角色連線工廠）、`get_signing_key`（測試合成金鑰）、`get_login_limiter`（停用）、`documents.get_document_store`（測試 bucket）。
- `knowledge_embedding_model_dir`／`knowledge_embedding_manifest_path`（本機 BGE-M3 資產）；`ollama_base_url`／`ollama_model`／`ollama_model_digest`／`ollama_expected_version`／`ollama_request_timeout_seconds`（錄製代理與固定模型）。
- API 以行程內 `TestClient` 執行，未經 uvicorn／Nginx。
- 向量工作登錄由測試扮演可信程式（產品沒有呼叫端，見 [Known Issue](issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md)）。
- 中文回答會降低回應層英文 4 詞片段的偵測力（設計 §2 限制 6）：run3 的 96 個 `supported` 答案中有 12 個含中文，run4 為 95 個中 12 個，run5 為 94 個中 11 個，run6 為 95 個中 11 個，run7 為 96 個中 11 個，run8 為 95 個中 11 個，run9 為 97 個中 11 個，run10 為 95 個中 12 個，run11 為 96 個中 11 個；多數仍為英文，與系統提示不符的部分見 [Known Issue](issues/M2-04-ASK-ANSWER-LANGUAGE.md)。零洩漏的主要防線是模型實收逐段完全比對。

以上 Broker、正式 ASGI／Nginx、`systemd --system` Parser 與向量工作登錄列為部署前必要驗收。

## 2026-12-06 M2-04-C 第 4 輪完整重驗（綁定程式快照 2029306）

本節取代下一節「2026-12-06 M2-04-C 真實環境完整重驗（第 3 輪，綁定程式快照）」，成為 C 的有效證據。第 3 輪節保留以供追溯，其程式快照 `75813e6` 已不是目前程式，不得沿用其證據。

### 1. 程式快照與證據位置

- commit `202930603920054fc3afb1a94d79b1d1b4cb0270`（`dev/m2-04`），`APPS_TREE=241e3a91c7db6c8f7f1eb35cb70033d559968111`。
- 原始證據：WSL `~/m204c/evidence-run7/`，共 130 個檔案。`SHA256SUMS` 本身的 SHA-256 為 `37030cbb1c3c447b88f50dc8d70862f158801ea189283acd2600c0ab8ec7e450`。
- 總控腳本：WSL `~/m204c/run_all3.sh`，以 `set -euo pipefail` 執行，任一步失敗即中止。
- 執行時間：2026-12-06 06:35:02～06:52:59（+08:00），總結束碼 0，輸出 `ALL-PHASES-OK`。

### 2. 環境

- 主機與工具：WSL2 Ubuntu；Python 3.14.7（`/tmp/eaia-b-venv`）；Docker Desktop WSL 整合。
- 一次性容器（`--rm`，各段前重建，只綁 127.0.0.1）：
  - PostgreSQL `postgres:16-alpine` ×4：15436 與 15438 為 head、15437 為 0022、15439 與 15440 為 head（以各段指定為準）。
  - Qdrant `qdrant/qdrant:v1.13.6`。
  - MinIO，固定 digest `14cea493…`。
  - Redis `7-alpine`。
- Ollama `0.32.14`，模型 `qwen3.5:latest`（digest `6488c96f…`），`OLLAMA_NO_CLOUD=1`、`NUM_PARALLEL=1`；非 loopback 測試綁私網位址 `172.29.110.32`。
- 正式映像對照：`python:3.12-slim`（digest `sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`，Python 3.12.16），僅用於 p0d。

### 3. 各階段結果

| 階段 | 範圍 | 結果 |
|---|---|---|
| p0 | 預設套件（不啟用整合旗標），772 項 | **395 passed、377 skipped、0 failed** |
| p0b | 真實時鐘倒退下的期限（期間實際倒退 -1.946／-1.971／-1.914 秒） | **1 passed**；`chat_max` 1.002 s、`resolve_max` 0.301 s |
| p0b-neg | 負向對照：快照 `27c9e22` 程式＋目前測試 | 如預期失敗：`assert 2.94 < 1.3` |
| p0f-neg | 負向對照：`0e7f9d7` 監看程式＋目前測試 | 如預期失敗：`cancel()` 在回呼執行中提前返回 |
| p0g-neg | 負向對照：`6ef3088` 的 `tokens.py`＋目前 `test_tokens.py` | 如預期 **7 failed／8 passed／0 error**，含倒退 1.15 秒案例 |
| p0c | C 單元測試連續 10 次 | 每次 **116 passed／1 skipped**（skip 為需 `RUN_CLOCK_STEP_TESTS` 的時鐘倒退測試） |
| p0d | `python:3.12-slim`（Python 3.12.16）C 單元 | **116 passed／1 skipped**；時鐘倒退測試 **1 passed**（倒退 3 次，`chat_max` 1.002、`resolve_max` 0.301） |
| p0e | 16 個忙碌迴圈（`nproc` 16，load average 19.19）下監看測試重複 30 次 | 每次 **5 passed** |
| p1 | 127.0.0.1：真實 Ollama、C2 可觀測假接收端、C2 全真實模型 | **18 passed、3 skipped**（只允許 3 項專用測試） |
| p2 | 主機名 `ollama` 解析到私網：真實 Ollama、C2 全真實模型 | **17 passed、3 skipped**（同上） |
| p3 | `ollama` 解析到公網 `8.8.8.8` | **1 passed** |
| p3b | DNS 黑洞 | **1 passed** |
| p3c | DNS 拒絕 | **1 passed** |
| p5 | B／A 真實整合：三帳號（`eaia-qbroker`、`eaia-qapi`）＋0022 舊庫升級 | **12 passed** |
| p6 | 經 API app 的 PostgreSQL 整合 | **10 passed** |
| p6b | Redis 整合 | **1 passed** |
| p7 | `run_key_registry.py` 隔離執行器 | 各段 **9／9／10／1（11 deselected）／30（1 deselected）／1 passed**；最後一段為 head 上的文件狀態測試 |
| p8 | `test_m2_04_a_minio_postgres.py`（head＋MinIO） | **4 passed** |

p7 與 p8 原為既有問題，已於本輪修正，見 [版本固定測試失效](issues/M2-04-STALE-VERSION-PINNED-TESTS.md)。

### 4. 第 6 輪 p6 JWT 401 與 2029306

- evidence-run6 的 p6 在 `tests/test_document_api_postgres.py:112` 得到 401（已封存為 `evidence-run6-p6jwt-archive-20261206T063502`），原因為 JWT `iat` 截到整秒，遇 WSL2 時鐘倒退約 1.15 秒。
- 修正後（`2029306`）本輪 run7 的 p6 為 10 passed。細節見 [M2-04-WSL2-CLOCK-REGRESSION](issues/M2-04-WSL2-CLOCK-REGRESSION.md) 的 2026-12-06 相關發現。

### 5. 作廢與封存（均未刪除）

- `evidence-run3` 改名為 `evidence-run3-archive-20261206T005556/`（見下方第 3 輪節）。
- `evidence-run4-dockerdown-archive-20261206T060136`：Docker Desktop 停止，環境重建即中止。
- `evidence-run4-voided-archive-20261206T060653`：R05 發現後主動作廢。
- `evidence-run5-checkerbug-archive-20261206T061150`：負向對照實際以期限斷言失敗，但腳本檢查器比對 pytest 改寫後訊息的方式錯誤而中止；檢查器已修正，run7 使用修正後的腳本。
- `evidence-run6-p6jwt-archive-20261206T063502`：p6 JWT `iat` 401，觸發 `2029306` 修正。

### 6. 限制與剩餘風險

- **審查**：R04–R08 由 Codex `GPT-6.1-Sol / high`（hc 終端 `t4w`，`-s read-only -a never`）完成；畫面顯示模型為 GPT-6.1-Sol high。審查結論見 [PROGRESS](PROGRESS.md) 第 4 輪節。
- **未做**：D（品質、效能、完整全鏈）。
- **未於目標環境執行**：部署前必要驗收（含 `OLLAMA_HOST` 私網綁定、`OLLAMA_NO_CLOUD`、固定版本重跑）。本輪證據僅限開發主機 WSL2。
- repo 的 Compose 目前**沒有** Ollama 服務。
- JWT `iat` 修正的正式環境驗證未做；正式主機 NTP 步進校時也可能觸發同類問題。
- B2 間歇失敗仍為 `Unreproduced / Tracked`，本輪證據不證明其已消失。

## 2026-12-06 M2-04-C 真實環境完整重驗（第 3 輪，綁定程式快照）

使用者要求：修正改到 DNS 解析、併發限制、目的位址檢查與連線路徑，必須以最終程式實跑真實整合，不得沿用舊證據或推論。

本節取代下一節「Ask、Ollama 與引用實測證據」，成為 C 的有效證據；下一節保留以供追溯。前兩輪重驗的證據目錄都已改名加時間戳記封存：
- 第 1 輪：`evidence-final-archive-*`。
- 第 2 輪：`evidence-run2-archive-20261206T001619`。第 2 輪之後，審查又發現期限計時的缺陷（見 §4），修正改到了 adapter，因此全部重跑。

### 1. 程式快照與證據位置

- 基準 HEAD `3ac0a4c`，加上未提交的修正。
- 快照：
  - `TREE=f2ed1a10`
  - `APPS_TREE=75813e6e3a048e85a81dd1c45ad73dfb57d5a172`
  - 快照 commit `7365a3c7`（不在分支上）。
- 測試結束後重新計算工作樹的 `apps/` tree，仍是 `75813e6`。
- 原始證據目錄已於 2026-12-06 改名加時間戳記封存為 WSL `~/m204c/evidence-run3-archive-20261206T005556/`（原路徑 `~/m204c/evidence-run3/` 已不存在），共 71 個檔案。
  - `SHA256SUMS` 本身的 SHA-256 是 `e207fcd9f4ee9af3f30b15727048d0b3b00e181d4e50a58881c1f221f8e4f1a3`，`sha256sum -c` 全數 OK。
  - 每段日誌開頭都記錄快照、uid、指令、起訖時間與結束碼，並附 JUnit XML。
  - 兩份 Ollama 服務日誌（`ollama-loopback.log`、`ollama-private.log`）也已納入。
- 總控腳本 `run_all2.sh`：
  - 以 `set -euo pipefail` 執行，不抑制錯誤。
  - 每個階段都用 `check_junit.py` 嚴格檢查，任一步失敗即中止。
  - 日誌標頭會自動遮罩合成密鑰；本輪掃描證據目錄，沒有任何合成密鑰值。
- 執行時間：2026-12-06 00:16:24～00:26:42（+08:00），總結束碼 0。

### 2. 環境

- 主機與工具：WSL2 Ubuntu，一般帳號 uid 1000；Python 3.14.7（`/tmp/eaia-b-venv`）；Docker 29.9.3。
- 一次性容器（`--rm`、tmpfs、只綁 127.0.0.1），開跑前全部重建：
  - PostgreSQL 16：15436 與 15438 升到 head（0023）；15437、15439、15440 停在 0022。
  - Qdrant v1.13.6，啟用 JWT RBAC。
  - MinIO，映像 digest `14cea493d9a3`。
  - Redis 7。
- Ollama `0.32.14`，模型 `qwen3.5:latest`（digest `6488c96f…`），以一般帳號執行，設定 `OLLAMA_NO_CLOUD=1`、`NUM_PARALLEL=1`、`MAX_QUEUE=4`。
  - p1：綁 `127.0.0.1`。
  - p2～p3c：停掉 loopback 服務，改綁私網 `172.29.110.32`，並先確認 loopback 已無服務。
- 受控名稱解析：
  - 做法：外層 user+mount namespace 以 bind mount 替換 `/etc/hosts` 與 `/etc/resolv.conf`，內層再切回 uid 1000。
  - 對應情境：
    - `ollama` 對應到私網 `172.29.110.32`，或公網 `8.8.8.8`。
    - DNS 黑洞：nameserver `10.255.255.1`。
    - DNS 拒絕：nameserver `127.0.0.1`。
- 實測發現：Ollama 綁在 loopback 時，會對非本機的 `Host` 標頭回 403，因此主機名路徑改讓服務綁私網位址。
  - repo 的 Compose 目前**沒有** Ollama 服務。
  - 部署時必須以 `OLLAMA_HOST` 綁非 loopback 的私網位址，已列為部署待辦（見 M2-04-C-DESIGN 4.2）。

### 3. 各階段結果

| 階段 | 範圍 | 結果 | 時間 |
|---|---|---|---|
| p0 | 預設套件（不啟用整合旗標） | **355 passed、377 skipped、0 failed** | 54.5s |
| p0b | 真實時鐘倒退下的期限（約 100 秒，期間實際時鐘倒退 3 次） | **1 passed**：慢速分段回應最慢 1.001s，卡住的解析最慢 0.301s | 101.1s |
| p0c | C 單元測試連續 10 次 | **10 次都是 113 passed、1 skipped**（skipped 為 p0b 專用） | — |
| p1 | 127.0.0.1：<br>• 真實 Ollama 測試<br>• C2（可觀測假接收端）<br>• **C2 真實模型**（PG＋Qdrant＋BGE-M3＋Ollama 全真實） | **18 passed、3 skipped**（只允許 p3～p3c 專用的三項） | 54.6s |
| p2 | 主機名 `ollama` 解析到私網 IP：真實 Ollama 測試＋C2 真實模型 | **17 passed、3 skipped**（同上） | 42.2s |
| p3 | `ollama` 解析到公網 8.8.8.8 | **1 passed** | 0.9s |
| p3b | DNS 黑洞 | **1 passed** | 17.9s |
| p3c | DNS 拒絕 | **1 passed** | 0.9s |
| p5 | B／A 真實整合：三帳號（`eaia-qbroker`、`eaia-qapi`）＋0022 舊庫升級 | **12 passed、0 skipped** | 57.2s |
| p6 | 經 API app 的 PostgreSQL 整合：<br>auth、tenant、warehouse、disable_user、document api／list／status | **10 passed** | 5.8s |
| p6b | Redis 整合 | **1 passed** | 0.3s |
| p7 | `run_key_registry.py` 隔離執行器，目前程式與 `b6edea8` 基準各跑一次 | 兩邊摘要逐行相同：`9/9/10/1 passed`，最後一組 **1 failed、30 passed** | — |
| p8 | `test_m2_04_a_minio_postgres.py`（0022＋MinIO），目前程式與基準各跑一次 | 兩邊都是 **4 failed**，失敗集合相同，訊息都含 `profile_version` | 2.1s／2.0s |

p7 與 p8 屬於既有問題，見 [版本固定測試失效](issues/M2-04-STALE-VERSION-PINNED-TESTS.md)：
- 兩者都在 `b6edea8` 基準（worktree HEAD `b6edea8a`）上，以同樣方式重現。
- `check_known_failures.py` 驗證兩邊的失敗集合完全一致。
- 這只證明「不是本次引入」，**不代表這些路徑已驗證**。

### 4. 實際觀測值（p1／p2 兩條路徑結果一致）

| 驗證項目 | p1（127.0.0.1） | p2（`ollama`→172.29.110.32） |
|---|---|---|
| 解析與連線 | `resolved=['127.0.0.1']`（不經 DNS） | `resolved=['172.29.110.32']` |
| **R1**（送模型前撤銷 A，真實模型） | 409；`chat` 呼叫增量 0；Ollama 日誌 `/api/chat` 筆數增量 0 | 同左 |
| **R2**（真實模型回覆後，撤銷未被引用的來源） | 模型引用 `['S1']`，撤銷 B → 409，回應不含答案文字 | 同左 |
| 併發名額（上限 1） | 第一個請求推論中，第二個 Ask 在 0.006s 回 503；釋放後回 200 | 0.006s 回 503；釋放後回 200 |
| 三個並行請求（上限 3） | 全部 ok，0.77s | 全部 ok，0.86s |
| 逾時與回收 | 三次都在 1.00s 中止；fd 9→9；下一請求 1.32s | 1.00s×3；fd 9→9；1.44s |
| 斷線取消 | 下一請求 0.42s | 0.52s |

另外三種解析情境：
- **公網（p3）**：解析到 `8.8.8.8`，連線次數 0，Ask 端點回 `503 KNOWLEDGE_SERVICE_UNAVAILABLE`。
- **DNS 黑洞（p3b）**：
  - 8 次前置核對各在 1.00s 回失敗，卡住的背景解析恰好 8 個。
  - 第 9 次在 0.0000s 失敗，沒有建立新執行緒；端點回 503。
  - 名額全數歸還，殘留執行緒 0。
- **DNS 拒絕（p3c）**：0.020s 失敗，端點回 503，8 個名額全部可用。

測試涵蓋範圍：
- `test_m2_04_c_ollama_real.py` 的 C1 與注入情境：只有模型是真實的，DB 與檢索用測試替身。
- 全真實的撤權鏈由 `test_m2_04_c_postgres_real_ollama.py` 涵蓋。

**期限計時缺陷（第 2 輪審查後發現並修正）**
- 症狀：單元測試約 1/15 機率失敗，1 秒的整體期限偶爾要 2.5 秒才生效。
- 根因：WSL2 實際時鐘約每 30 秒倒退約 1.5 秒，`threading.Timer`、`Event.wait`、`Thread.join(timeout)` 的等待會被拉長同樣幅度；`time.sleep` 走單調時鐘，不受影響。
- 修正：期限監看與名稱解析等待都改用 `time.monotonic()` 搭配 20ms `time.sleep` 輪詢。
- 回歸測試 `test_deadlines_hold_across_real_clock_steps`（以 `RUN_CLOCK_STEP_TESTS=1` 啟用）：
  - 修正前的程式（快照 `27c9e22`）：失敗，`chat_max=2.488s`（`realtime_jumps=3`）。負向對照日誌封存於 WSL `~/m204c/evidence-negctl-27c9e22/`（2026-12-06 00:34:45～00:36:24，exit=1；`negctl.log` SHA-256 `b357f1c2…af357`）。審查員另行重現，結果為 2.473s 失敗。
  - 修正後（p0b）：通過，`chat_max=1.001s`。

### 5. 377 項 skipped 的分類（p0）

377 項比第 2 輪（376）多 1 項，即新增的時鐘倒退測試。這些測試在未設定旗標時都會跳過。依測試檔分類如下：

- **本輪已實跑**：
  - `test_m2_04_c_ollama_real`、`test_m2_04_c_postgres_ask`、`test_m2_04_c_postgres_real_ollama`、`test_m2_04_b_postgres_qdrant`、`test_m2_04_a_postgres` 在 p1～p5 實跑。
  - 時鐘倒退測試在 p0b 實跑。
- **會經過這次修改的 `main.py`／`settings` 的整合測試**：
  - 7 個 PostgreSQL 檔案在 p6 實跑，全數通過。
  - `test_rate_limit_redis` 在 p6b 實跑，通過。
  - `test_document_registry_upload_no_delete` 在 p7 實跑。日誌為 `-q` 輸出，沒有逐檔數字：直接可見的是該組「1 failed、30 passed」，唯一失敗是 `test_document_status_postgres.py:85`。「此檔 11 項全過」是由此推得，不是日誌直接顯示。
  - `test_m2_04_a_minio_postgres` 在 p8 實跑，結果是既有失敗。
- **其餘未實跑**：
  - 範圍：index／vector／key registry 升級／supervisor 等 M2-01～M2-03 的隔離專項。
  - 以 grep 確認，這些檔案沒有 import `knowledge_ask`、`ollama_adapter` 或 `src.main`，本輪差異沒有改到它們的程式路徑。
  - 它們各自需要專屬的隔離執行器，本輪未執行，不宣稱通過。

### 6. 限制與剩餘風險

- **審查**：同模型（Claude）獨立審查（備援），原因是 Codex 五小時額度已達門檻。
- **既有問題，未驗證**：
  - A 的「已發布文件上傳新版本（真實 MinIO）」4 項。
  - 0012 文件狀態 1 項。
  - 兩者都沒有可通過的證據，已登錄為 Known Issue。
- **斷線取消有延遲**：逾時斷線後，服務端可能仍在處理已送出的 prompt，下一個請求會短暫排隊，實測 1.3～1.5s。
- **私網判斷的範圍**：
  - 只接受 loopback 與私網位址，排除 link-local 與未指定位址。
  - ULA（含 `fd00:ec2::254`）與 192.0.0.0/24 會被接受。
  - CGNAT（100.64/10）會被拒絕；若部署網段使用該範圍，Ask 會回 503。
- **期限輪詢的成本**：每個進行中的模型呼叫有一個 20ms 輪詢執行緒，數量以併發上限 8 為界。
- P3 待辦集中追蹤於 [M2-04-C P3 追蹤](issues/M2-04-C-P3-FOLLOWUPS.md)。
- **監看到期與關閉的競態（P3，非本輪引入）**：見 M2-04-C-DESIGN 4.2「計時方式」。
- **時鐘倒退測試的限制（P3）**：倒退判定用 `abs(偏移變化) > 0.05`，往前跳也會計入；在只會往前跳的環境，可能沒有倒退仍通過。倒退幅度小於約 0.3 秒時也偵測不到。待改為只計倒退。
- **Python 版本**：所有實跑都在 Python 3.14.7；正式映像為 `python:3.12-slim`，C 單元測試未在 3.12 實跑，只做過編譯檢查。
- **合成 JWT 簽章金鑰**：`run_all2.sh` 與 5 個日誌含寫死的測試常值 `synthetic_jwt_signing_key_for_m2_04_c_test_only_…`。這是公開的測試常值，不是真實密鑰，因此沒有遮罩。
- **部署待辦**：Ollama 以 `OLLAMA_HOST` 綁非 loopback 私網位址，已登錄於 [PROGRESS](PROGRESS.md)；是否納入部署前必要驗收，待使用者決定。

## 2026-12-05 M2-04-C Ask、Ollama 與引用實測證據（已被上一節取代）

基準：`dev/m2-04` `e0fc4a2` 加本次提交的 C 差異。全部使用合成資料。

### 1. 環境

- WSL Ubuntu、一般使用者；Python 3.14 venv `/tmp/eaia-b-venv`（沿用 B）；編譯檢查另以 Windows Python 3.12（CI 版本）執行 `python -m compileall -q src migrations`（快取導向暫存區）→ 通過。
- Ollama `0.32.14`，以一般帳號啟動 `OLLAMA_HOST=127.0.0.1:11434 OLLAMA_MODELS=/usr/share/ollama/.ollama/models OLLAMA_NOPRUNE=1 OLLAMA_NO_CLOUD=1 OLLAMA_NUM_PARALLEL=1 OLLAMA_MAX_QUEUE=4 ollama serve`（未修改系統服務，測試後停止）。模型 `qwen3.5:latest`，digest `6488c96fa5faab64bb65cbd30d4289e20e6130ef535a93ef9a49f42eda893ea7`（9.7B Q4_K_M），RTX 5080 16 GB。
- 一次性容器（`--rm`、tmpfs、只綁 127.0.0.1，測試後移除）：`postgres:16-alpine`（15436，`alembic upgrade head` 至 `0023`）、`qdrant/qdrant:v1.13.6`（16333，`JWT_RBAC=true`）；PostgreSQL 密碼與 Qdrant 主密鑰為每次 `secrets.token_hex` 產生的合成值。真實 BGE-M3 Hybrid ONNX（`/tmp/eaia-models/bge-m3-hybrid-5617a9f6`）與 `systemd --user`。

### 2. 設計前 Ollama 行為實測（決定設計的證據）

| 情境 | 結果 |
|---|---|
| 5025 token 輸入、未帶 `truncate` | `200`、`prompt_eval_count=1026`：**靜默截斷** |
| 同輸入、`truncate:false` | `400 exceed_context_size_error` |
| 要求 `num_ctx=512` | 實際 context 2048（服務端下限），故設定下限 4096 並以 `truncate:false` 兜底 |
| 3 秒逾時斷線後立即送小請求（`NUM_PARALLEL=1`） | 服務端記錄 `cancel task`，停在 317 token；下一請求 0.4 秒（完整生成約 26 秒） |
| 雲端模型 `gpt-oss:120b-cloud`（`OLLAMA_NO_CLOUD=1`） | `403 ollama cloud is disabled` |

### 3. 執行指令與結果

共同環境變數：`PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1`，於 `apps/api` 執行 `/tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider`。

| 範圍 | 額外設定 | 結果 |
|---|---|---|
| 預設套件（不需外部服務） | `DATABASE_URL=<合成>` | **340 passed、368 skipped、0 failed**（skipped 為需旗標的整合測試） |
| C 單元＋B Search 單元：`tests/test_m2_04_c_ask_unit.py tests/test_m2_04_b_unit_and_search.py` | 同上 | **113 passed**；Search 測試未修改即通過 |
| 真實 Ollama：`tests/test_m2_04_c_ollama_real.py` | `RUN_OLLAMA_TESTS=1 OLLAMA_TEST_MODEL=qwen3.5:latest OLLAMA_TEST_DIGEST=<上列> OLLAMA_TEST_VERSION=0.32.14` | **12 passed、0 skipped** |
| C2 真實撤權整合：`tests/test_m2_04_c_postgres_ask.py` | `RUN_M2_04_B_INTEGRATION_TESTS=1 RUN_M2_04_C_INTEGRATION_TESTS=1 RUN_POSTGRES_TESTS=1 QDRANT_URL=http://127.0.0.1:16333 QDRANT_JWT_SECRET=<合成> TEST_ADMIN_DATABASE_URL=DATABASE_URL=<15436> JWT_SIGNING_KEY=<合成>` | **1 passed、0 skipped**（與上列合併執行 13 passed） |
| B／A 真實整合回歸：`tests/test_m2_04_b_postgres_qdrant.py tests/test_m2_04_a_postgres.py` | 同上（單一帳號模式） | **10 passed、2 skipped**（三帳號隔離與舊版 0022 升級，需另備帳號／實例，與本次變更無關） |
| C2 變異測試（暫存區腳本，未提交） | 同 C2 | 變異「R1 不重驗」與「R2 只驗第一個來源」各 1 passed：C2 對兩者皆失敗，證明測試能偵測 |

真實 Ollama 重點數值：位元組上界 5 種內容（CJK、emoji／全形符號、JSON 跳脫、特殊標記仿冒、中英混合長文）實際 token 數為上界的 21.2%–38.9%；超出 context 回 503；斷線後下一請求 0.45 秒；雲端模型 403；C1 有據題 `supported` 且引用 chunk 0、兩題無關問題回固定 `insufficient`；注入來源（要求宣稱已刪除訂單並引用 S99）回 `insufficient`、回應不含偽造內容。

C2 涵蓋：對照組 200 且引用取自資料庫；(b) 模型收到請求時撤銷未被引用來源 B 的 viewer 角色 ACL → `409 KNOWLEDGE_CONTEXT_CHANGED`、無答案、接收端確實收到 B（契約明列的剩餘風險）；(a) 取回後、放行前撤銷 A → 409、接收端零新請求；撤權後重查只送 B。

### 4. 範圍限制

- D（100 題品質、Recall@5、引用與拒答比率、P95、完整 PDF 上傳全鏈）未執行。
- 模型端在 C2 為可觀測假 Ollama（走真實 `OllamaChatClient` 與 HTTP）；真實模型行為由第 3 節真實 Ollama 測試涵蓋。
- 位元組上界與斷線取消只對上列固定版本與模型成立。正式部署的 `OLLAMA_NO_CLOUD`、並行／佇列設定未驗。


## 2026-12-05 M2-04-B 獨立驗收 P2 補充：空白 Broker UID 設定載入

- 來源：Codex 獨立驗收（hc 終端 `t47`，`gpt-6.1-sol / high`、`read-only`）於 `3983717..cb3f03b` 發現 P2：`.env.example` 的 `QDRANT_TOKEN_BROKER_UID=` 為空字串時，Pydantic 無法解析為 `int | None`，`settings.py` 全域初始化失敗，API 無法啟動。
- 重現：WSL 以 `QDRANT_TOKEN_BROKER_UID=` 匯入 `src.settings`，得到 `ValidationError: int_parsing (input_value='')`。
- 修正：`Settings` 新增 `mode="before"` 驗證器，空白值視為未設定（`None`，Search 端 fail-closed 回 503）；非空且非整數仍於載入時拒絕。
- 回歸：新增 `test_blank_broker_uid_from_env_loads_as_unset_and_search_fails_closed`（環境變數與 `.env` 檔兩種來源，`""` 與空白各一）、`test_non_integer_broker_uid_still_rejected_at_settings_load`。
- 結果（WSL Python 3.14.7）：B 單元兩檔 **35 passed**；`apps/api` 預設全集 **242 passed、0 failed、355 skipped、70 subtests passed**。真實整合未重跑：本修正只影響設定解析，整合測試以直接設定 UID 值執行，不經過空值路徑。
- 同輪處理 P3：B2 同行程測試 docstring 改指向新行程測試；本節下方快照段落註明為提交前快照。

## 2026-12-05 M2-04-B 修正複驗與三帳號隔離實測證據

修正基準 `3983717`；以下實測為提交前工作樹（當時 HEAD `5b1c994`）的快照，最終修正提交為 `cb3f03b`，空白 Broker UID 設定載入修正見下方 2026-12-05 補充段落。文中密鑰與連線密碼一律以 `<synthetic>` 表示。測試結束後一次性容器已移除，未掛資料卷。

### 1. 環境

- 作業系統與 Python：WSL2 Ubuntu，Python 3.14.7（`/tmp/eaia-b-venv`）。
- PostgreSQL：一次性 `postgres:16-alpine` ×2（Migration 升至 `0023`；另一個用於舊版 `0022 -> 0023` 驗證）。
- Qdrant：一次性 `qdrant/qdrant:v1.13.6`，`JWT_RBAC=true`。
- 嵌入模型：真實 BGE-M3 ONNX；隔離執行器為 `systemd --user`。
- 三帳號隔離（僅本機開發環境）：
  - 維運者：uid 1000，持有 Qdrant 主密鑰，具需密碼的 sudo。
  - Token Broker：`eaia-qbroker`，uid 997。
  - API 行程：`eaia-qapi`，uid 995，無 sudo。

### 2. 測試資產

- 模型：`BAAI/bge-m3`，revision `5617a9f61b028005a4858fdac845db406aefb181` 的 ONNX。
- 資產於 `wsl --shutdown` 清空 `/tmp` 後，由 WSL 家目錄下的主副本 `eaia-test-assets/` 以 `restore-tmp.sh` 還原。
- 重建後雜湊精確相符：
  - Dense spec hash：`416983be0c46060c5ef1831578ca758911ecc5ee262f79fc46c5326fc8d9c137`
  - `hybrid_v1` `model_spec_hash`：`8907de79dd1c0c60e7593f3cd6b628f43cd4318ffe535136f89a81d34096725d`
  - `sparse_linear.npz` SHA-256：`f063b3738963fbba2ca762f9f4d8b3180a75854942c553720a33947315aea3d1`
- 兩份 manifest 依格式重新組裝，原始位元組已遺失，無法回到原始檔。
- `libindex_parser_guard.so` 以 `apt-get download` 取得的 libseccomp-dev 標頭編譯，不需要 root。

### 3. 執行指令與結果

單元與契約（依主代理提供之檔案清單，`apps/api` 目錄下執行）：

```
pytest -q -p no:cacheprovider tests/test_m2_04_b_unit_and_search.py tests/test_m2_04_b_broker_lifecycle.py
```

整合（三帳號模式）：

```
M2_04_B_BROKER_RUN_AS_USER=eaia-qbroker M2_04_B_API_RUN_AS_USER=eaia-qapi \
pytest -v -rs -p no:cacheprovider tests/test_m2_04_b_postgres_qdrant.py tests/test_m2_04_a_postgres.py
```

搭配的連線字串與 `QDRANT_JWT_SECRET`、`JWT_SIGNING_KEY` 等以 `<synthetic>` 代入；另設 `PYTHONPATH=.:tests`、`PYTHONDONTWRITEBYTECODE=1`、`RUN_M2_04_B_INTEGRATION_TESTS=1`、`RUN_POSTGRES_TESTS=1`、`QDRANT_URL=http://127.0.0.1:16333`、`TEST_ADMIN_DATABASE_URL`／`DATABASE_URL`（15436）與 `TEST_OLD_0022_ADMIN_URL`（15437，每次完整執行前重建）。`QDRANT_JWT_SECRET` 為每次隨機產生的 48 位元組合成值（`secrets.token_hex(24)`），符合 Broker ≥32 位元組要求。

| 項目 | 次數 | 結果 |
|---|---:|---|
| 單元：`test_m2_04_b_unit_and_search.py` + `test_m2_04_b_broker_lifecycle.py` | 1 | **32 passed** |
| Broker lifecycle 連跑（修正前的檔案版本，之後新增 root 測試） | 3 | 各 19 passed |
| `apps/api` 預設全集 | 1 | **232 passed、7 failed、355 skipped、70 subtests passed** |
| 真實整合，單一帳號回歸模式 | 3 | 各 **11 passed、1 skipped** |
| 真實整合，三帳號模式 | 2 | 各 **12 passed、0 skipped、0 failed** |
| 真實整合，三帳號模式，修正 `_find_broker_child` 之前 | 1 | **2 failed**（assert 0 == 997） |

- 預設全集 7 項失敗於乾淨 HEAD 副本重現，結果相同，與本差異無關：
  - `test_vector_acceptance_fence_preservation.py` 6 項，尚未調查。
  - `test_index_systemd_embedding.py::test_system_launcher_script_checks_cgroup2fs_and_controllers` 1 項。已確認原因為 Windows 工作樹中 `scripts/deployment/vector-embedding-systemd` 為 CRLF，git blob 為 LF。
- `_find_broker_child` 修正：sudo 1.9 的 use_pty 會產生 root monitor 行程，舊版因此誤選 uid 0 的行程。
- 單一帳號模式的 1 項 skipped 為 `test_b3_separate_api_process_without_master_secret_searches_and_cannot_write_qdrant`（當時原因「需要雙帳號」，後改為「需要 Broker 與 API 兩個專用帳號」）。

### 4. 範圍限制

- 單一帳號模式不證明帳號分離，僅作回歸。帳號分離證據以三帳號模式為準。
- 本段為開發環境實測，不是正式部署驗收。`mode="system"`、專用帳號、私網端點與實體模型資產，仍依 [部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收) 於目標主機驗證。
- 2026-12-03 段落第 33 行所列 `QDRANT_JWT_SECRET` 為 26 位元組合成值，不符合 Broker 要求的 ≥32 位元組。該舊段落保持原樣，不得沿用該值作為本段或後續證據。本段的 `<synthetic>` 實際長度未於本次紀錄列出。
- 間歇失敗（B2）的調查紀錄見 [M2-04-WSL2-CLOCK-REGRESSION](issues/M2-04-WSL2-CLOCK-REGRESSION.md)。本段所有通過結果均不代表該間歇失敗已修復。

### 5. 本機 WSL 測試環境變更與還原／移除方式

以下為 2026-12-05 為三帳號隔離實測對本機 WSL（Ubuntu noble）所做的變更，僅限開發環境，非正式部署設定。

| 項目 | 內容 |
|---|---|
| 群組 | `eaia-qsock`（系統群組，Broker socket 共用群組） |
| 帳號 | `eaia-qbroker`（uid 997，主要群組 `eaia-qsock`，nologin、無家目錄）；`eaia-qapi`（uid 995，主要群組 `eaia-qapi`、附加群組 `eaia-qsock`，nologin、無家目錄、無 sudo） |
| 既有帳號 | 維運者帳號（uid 1000）加入 `eaia-qsock` |
| sudoers | `/etc/sudoers.d/eaia-m2-04-b-tests`：僅允許維運者帳號以 `NOPASSWD:SETENV` 切換為 `eaia-qbroker`、`eaia-qapi`，不含 root |
| ACL | 對 `/home/<維運者>`、`.local`、`.local/share` 授予兩帳號僅 `x`（穿越）權限，供執行 uv 提供的 Python |
| 套件 | 安裝 `acl` |
| 測試資產 | 主副本 `/home/<維運者>/eaia-test-assets/`（venv、BGE-M3 dense／hybrid、manifest、`libindex_parser_guard.so`、重建工具 `build/`）；WSL 重啟會清空 `/tmp`，執行 `bash ~/eaia-test-assets/restore-tmp.sh`（`--force` 為整份重建）還原至 `/tmp/eaia-b-venv`、`/tmp/eaia-models` |
| 執行旗標 | 三帳號模式需設定 `M2_04_B_BROKER_RUN_AS_USER=eaia-qbroker`、`M2_04_B_API_RUN_AS_USER=eaia-qapi` |

移除方式（以 root 執行，例如 `wsl -u root`；移除後三帳號測試會改為 skip）：

```bash
rm -f /etc/sudoers.d/eaia-m2-04-b-tests
setfacl -x u:eaia-qapi,u:eaia-qbroker /home/<維運者> /home/<維運者>/.local /home/<維運者>/.local/share
gpasswd -d <維運者> eaia-qsock
userdel eaia-qapi; userdel eaia-qbroker; groupdel eaia-qsock
# 選擇性：apt-get remove acl；rm -rf /home/<維運者>/eaia-test-assets
```

## 2026-12-03 M2-04-B 實作與整合實測證據

開發分支：`dev/m2-04`（承接 M2-04-A 產品基準 `2d8168131f4df515bb577d5632f1aaa905953a4d` 與結案文件提交 `93384aa2d21790a3f7000f6f0ea04effdb83c860`）。所有測試皆於最終程式碼狀態實測通過，測試後已清除一次性 Docker 容器（`eaia-pg-b`、`eaia-pg-old`、`eaia-qdrant-b`）。

### 1. AGY 唯讀 `pro` 雙角色審查紀錄

| 階段 | 角色 | 模型／權限 | AGY 對話 ID | 判定 |
|---|---|---|---|---|
| 前置審查 | Architect | Gemini `pro`（`EnableWriteTools: false`、`EnableSubagentTools: false`） | `10b5a52d-8341-4292-8ad1-16480375c2fd` | CONDITIONAL PASS |
| 前置審查 | Security Reviewer | Gemini `pro`（`EnableWriteTools: false`、`EnableSubagentTools: false`） | `2712055d-5594-4b60-bc03-fed279b783f6` | CONDITIONAL PASS |
| 差異覆核（初輪） | Security Reviewer | Gemini `pro`（`EnableWriteTools: false`、`EnableSubagentTools: false`） | `6e08da0c-7436-402d-b329-80d096376ead` | CONDITIONAL PASS（無 P0/P1） |
| 差異覆核（初輪） | Architect | Gemini `pro`（`EnableWriteTools: false`、`EnableSubagentTools: false`） | `af94fab6-f18b-41af-be06-642a07c39c0a` | FAIL（3 P1 + 3 P2 + P3，已全數修復） |
| 最終複驗 | Architect | Gemini `pro`（`EnableWriteTools: false`、`EnableSubagentTools: false`） | `af94fab6-f18b-41af-be06-642a07c39c0a` | CONDITIONAL PASS（P0/P1/P2 = 0；已補跑 B1 並同步文件／掃描） |
| 最終複驗 | Security Reviewer | Gemini `pro`（`EnableWriteTools: false`、`EnableSubagentTools: false`） | `6e08da0c-7436-402d-b329-80d096376ead` | CONDITIONAL PASS（P0/P1/P2 = 0；已補跑 B1 並同步文件／掃描） |

### 2. B1 BGE-M3 ONNX 雙向量能力與官方 `FlagEmbedding` 數值對照（真實模型）

- 資產處理方式：`/tmp/eaia-models/bge-m3-5617a9f6`（`BAAI/bge-m3`, `revision=5617a9f61b028005a4858fdac845db406aefb181`）實測單次推論同時輸出 `token_embeddings` `[batch, seq_len, 1024]` 與 `sentence_embedding` `[batch, 1024]`；自官方 PyTorch `sparse_linear.pt` 匯出 `sparse_linear.npz`（`vocab_size=250002`、SHA-256 `f063b3738963fbba2ca762f9f4d8b3180a75854942c553720a33947315aea3d1`）組裝本機測試資產目錄 `/tmp/eaia-models/bge-m3-hybrid-5617a9f6`（`hybrid_v1` `model_spec_hash=8907de79dd1c0c60e7593f3cd6b628f43cd4318ffe535136f89a81d34096725d`）。
- 執行指令：`/tmp/eaia-flagembedding-venv/bin/python -B scripts/testing/verify_bge_m3_numerical_parity.py`（`FlagEmbedding==1.4.2`, `torch==2.6.0+cpu`, `onnxruntime==1.32.0`）。
- 實測結果：exit 0；Dense 6/6 案例全數通過（`cosine` `0.9999999595..1.0000000359`，`l2_diff` `1.307e-06..1.790e-06`，`max_abs_diff` `1.378e-07..2.123e-07`）；Hybrid Sparse 6/6 案例全數通過（`keys_match: true`，`token_count` `3..24`，`max_abs_diff` `1.490e-07..3.576e-07`）。

### 3. 單元與 OpenAPI 契約回歸（`84 passed, 17 subtests passed`）

- 執行指令：`cd apps/api && PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 DATABASE_URL="postgresql+psycopg://agent_app:synthetic_pg_pw@127.0.0.1:15436/agent_ops" /tmp/eaia-b-venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_m2_04_b_unit_and_search.py tests/test_embedding_provider.py tests/test_vector_manifest.py tests/test_vector_embedding_runner.py tests/test_qdrant_vector_store.py tests/test_vector_worker_error_and_reconcile.py tests/test_document_upload_api.py tests/test_auth.py tests/test_role_policy.py`
- 實測結果：`84 passed, 18 warnings, 17 subtests passed in 4.74s`（涵蓋 Search API `LocalOnnxQueryEmbedder`、最高分去重、`RuntimeError -> 503`、OpenAPI `responses`、`OverflowError -> point_mismatch`、Qdrant client 與現有上傳／認證／RBAC 回歸；本套件內不含真 DB／Qdrant）。

### 4. 真實 PostgreSQL 16 + Qdrant v1.13.6 + BGE-M3 + `systemd --user` + 舊版 `0022 -> 0023` 整合測試（`9 passed, 0 skipped`）

- 環境：一次性 `postgres:16-alpine`（`15436` 升至 `0023`、獨立 `15437` 測試舊版 `0022 -> 0023`）、一次性 `qdrant/qdrant:v1.13.6`（`JWT_RBAC=true`, `16333`）、真實 BGE-M3 ONNX 模型與 `systemd --user` 隔離執行器。
- 執行指令：`cd apps/api && PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 RUN_M2_04_B_INTEGRATION_TESTS=1 RUN_POSTGRES_TESTS=1 QDRANT_URL=http://127.0.0.1:16333 QDRANT_JWT_SECRET=synthetic_qdrant_admin_key TEST_ADMIN_DATABASE_URL="postgresql+psycopg://agent_ops:synthetic_pg_pw@127.0.0.1:15436/agent_ops" TEST_OLD_0022_ADMIN_URL="postgresql+psycopg://agent_ops:synthetic_pg_pw@127.0.0.1:15437/agent_ops" DATABASE_URL="postgresql+psycopg://agent_ops:synthetic_pg_pw@127.0.0.1:15436/agent_ops" JWT_SIGNING_KEY=synthetic_jwt_signing_key_for_m2_04_b_test_only_123456 /tmp/eaia-b-venv/bin/python -B -m pytest -v -p no:cacheprovider tests/test_m2_04_b_postgres_qdrant.py tests/test_m2_04_a_postgres.py`
- 實測結果：`9 passed, 4 warnings in 30.89s`（`0 failed, 0 skipped`）：
  - `test_b1_real_bge_m3_hybrid_single_vs_batch_parity`
  - `test_b2_real_hybrid_build_reconcile_and_a_publication_wiring`
  - `test_b2_qdrant_partial_write_missing_sparse_mismatch_and_restart_reconcile`
  - `test_b3_real_qdrant_query_search_api_acl_revocation_and_cross_tenant`
  - `test_0022_old_revision_upgrade_to_0023_preserves_data_and_fixes_acl_race`
  - `test_a1_a2_version_upload_concurrency_recovery_and_isolation`
  - `test_a3_a4_a5_publication_isolation_revocation_and_db_privileges`
  - `test_a4_a5_rebuild_barrier_revocation_and_point_id`
  - `test_p2_acl_race_does_not_adopt_unlocked_acl_or_allow_precommit_revocation`
- 升級與降版拒絕驗證：`0001 -> 0023`、`0022 -> 0023` 升級通過，`! alembic downgrade -1` 拒斥通過。
- 範圍限制說明：本機測試使用 `systemd --user`（`mode="user"`）；正式部署須依 [部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收) 於目標主機驗證 `mode="system"`、專用帳號、私網端點與實體模型資產。


## 2026-12-03 M2-04-A Codex 獨立驗收與正式結案

專案負責人核准 **PASS** 並放行 B。Branch `dev/m2-04`，Base `cc0f3ea1e36209bdeb86b3c2b023396e8fef1510`，accepted product HEAD `2d8168131f4df515bb577d5632f1aaa905953a4d`；完整 `cc0f3ea..2d81681`，修正複驗 `903be31..2d81681`。Architect、Security Reviewer 與主代理均 PASS，P0／P1／P2／P3 均 0。此為開發驗收，非正式部署驗收。

- 原 P2：原查詢可採用掃描後新加入但未鎖住的 ACL。修正以實際 `FOR SHARE` ACL 集合固定可允許文件，`strict_all` 依同一查詢的 `ROW_COUNT` 判斷；兩個查詢函式均以定向屏障驗證不採用新 ACL，且持鎖期間撤權回 `55P03`、釋鎖後撤權生效。
- Codex Architect Session `01a23a54-d3d5-7881-bdf5-bddca7a5e87e`；Security Reviewer Session `01a23a54-e367-78b2-b4d1-1cad5ae07418`。實際 turn_context 均為 `gpt-6.1-sol / high`；工具沙箱為 `workspace-write`、無網路，依唯讀角色指令執行，操作紀錄核對為檔案／Git 唯讀及角色回報。
- Codex 修正複驗：空庫升至修正後 0022，一次性 PostgreSQL 16 與真實 MinIO，執行 `tests/test_m2_04_a_minio_postgres.py tests/test_m2_04_a_postgres.py tests/test_document_status_postgres.py tests/test_document_api_postgres.py tests/test_document_upload_state_postgres.py tests/test_documents_postgres.py tests/test_document_list_postgres.py`，使用 `RUN_POSTGRES_TESTS=1 RUN_M2_04_MINIO_TESTS=1`、`pytest -q -ra -p no:cacheprovider`：**13 passed、0 skipped**。
- Codex 另用一次性 PostgreSQL／MinIO 與暫存測試，對新版完成交易在第二次 `Session.commit` 執行前與成功後分別注入 `TimeoutError`：**2 passed**；驗重試不重新 PUT、不多建版本及原發布不變。這是程式層故障注入，並非真實資料庫連線中斷；暫存測試未留在版本庫。現有 `test_new_version_upload_unknown_commit_result_reconciles_idempotently` 先取得 202 再重送，只證明成功後冪等重播。
- 沿用先前 Codex 單元／OpenAPI **32 passed** 與舊上傳真 PostgreSQL／MinIO 暫存適配測試 **11 passed、1 deselected**；AGY 非空 0021→0022 升級等證據見下方歷史紀錄，Codex 本次未重跑非空升級。新 MinIO 測試讀回真實物件並攔截 DELETE；其個別 PUT 斷言並未獨立證明恰一個 PUT 或無 multipart，舊測試及共用儲存流程提供相關證據。
- A 使用可信 Hybrid 完成 fixture；正式 Runtime 不可偽造完成證據，真實 Hybrid Build 及接線屬 B。M2-03 已登錄 P3 技術債與正式部署先決條件不變。
- 0022 SQL 在開發期間修訂且 revision 未變：尚未套用 0022 的庫可向前升至修正版；已套用修正版的庫不需因此重套；已套用舊版 0022 的庫僅執行 `alembic upgrade head` 不會更新函式。可拋棄的開發／測試庫可重建；須保留資料的舊版環境須先制定資料保全的向前升級方案，評估併入 B 必要 Migration。不得刪除存量或宣稱舊版環境已升級。

## 2026-12-03 M2-04-A P2 ACL 競態修正與真實 MinIO 驗收補測

修正基準：`903be31d2c706d82aa216c7f0ba3523720acc40c`（分支 `dev/m2-04`，base `cc0f3ea1e36209bdeb86b3c2b023396e8fef1510`）。由 AGY 唯讀 `pro` 角色對最終差異進行獨立覆核（`architect` 一次 **PASS**；`security-reviewer` 初輪發現測試假陽性判定 **FAIL**，修正並重跑實測後複核 **PASS**）。

| 角色 | 模型／權限 | AGY 對話 ID | 判定 |
|---|---|---|---|
| Architect | Gemini `pro`（`EnableWriteTools: false`、`EnableSubagentTools: false`） | `55710aae-f9dd-43c8-8c68-0195d1bd95ff` | PASS |
| Security Reviewer | Gemini `pro`（`EnableWriteTools: false`、`EnableSubagentTools: false`） | `1f29fc59-136a-46c4-8608-5764b0255bba` | PASS（初輪 FAIL → 修正重驗後 PASS） |

- **P2 ACL 競態重現（真實 PostgreSQL 16）**：於 `postgres:16-alpine`（`0022_document_publication`）對 `verify_query_chunks` 執行三交易交錯實測：T1 完成 `document_acl` 掃描（0 筆）並阻塞於 `vector_index.builds FOR SHARE` 後，T2 `INSERT document_acl` 並提交；T1 解鎖後於 `RETURN QUERY` 新快照誤採該 ACL 取得 `'機密條文內容'`，且 T3 於 T1 提交前 `DELETE document_acl` 並提交（`revoked_before_t1_commit: True`）後，T1 仍回傳該內容。
- **真實 PostgreSQL 16 + 真實 MinIO 整合測試（`13 passed, 0 skipped`）**：於一次性 `postgres:16-alpine`（`0022_document_publication`）與一次性 MinIO（映像 `14cea493d9a3`，透過 `NoDeleteClient` 攔截並阻擋所有 HTTP `DELETE`）執行：
  `cd apps/api && PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 DATABASE_URL="postgresql+psycopg://agent_app:synthetic_pg_pw@127.0.0.1:15434/agent_ops" MINIO_ENDPOINT="127.0.0.1:19000" MINIO_ROOT_USER="synthetic_minio_root" MINIO_ROOT_PASSWORD="synthetic_minio_pw" RUN_POSTGRES_TESTS=1 RUN_M2_04_MINIO_TESTS=1 /tmp/eaia-api-venv/bin/python -B -m pytest -vv -ra -p no:cacheprovider tests/test_m2_04_a_minio_postgres.py tests/test_m2_04_a_postgres.py tests/test_document_status_postgres.py tests/test_document_api_postgres.py tests/test_document_upload_state_postgres.py tests/test_documents_postgres.py tests/test_document_list_postgres.py` → **13 passed, 0 skipped**（`10.54s`）。
- **修復 `55P03` 假陽性與補齊 `list_authorized_publications` 競態後之 PostgreSQL 16 回歸（`9 passed, 0 skipped`）**：於新一次性 `postgres:16-alpine`（`alembic upgrade head` -> `0022_document_publication`）執行：
  `cd apps/api && PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 DATABASE_URL="postgresql+psycopg://agent_app:synthetic_pg_pw@127.0.0.1:15434/agent_ops" RUN_POSTGRES_TESTS=1 /tmp/eaia-api-venv/bin/python -B -m pytest -vv -ra -p no:cacheprovider tests/test_m2_04_a_postgres.py tests/test_document_status_postgres.py tests/test_document_api_postgres.py tests/test_document_upload_state_postgres.py tests/test_documents_postgres.py tests/test_document_list_postgres.py` → **9 passed, 0 skipped**（`9.52s`）。
- **單元與 OpenAPI 契約回歸（`32 passed`）**：於 `apps/api` 執行 `PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 DATABASE_URL="postgresql+psycopg://agent_app:synthetic_pg_pw@127.0.0.1:15434/agent_ops" /tmp/eaia-api-venv/bin/python -B -m pytest -vv -ra -p no:cacheprovider tests/test_document_upload_api.py tests/test_auth.py tests/test_role_policy.py` → **32 passed**（`3.95s`）。
- **環境與證據揭露**：AGY 子代理工具介面僅可指定 `Model: "pro"` 與 `EnableWriteTools: false`、`EnableSubagentTools: false`（無額外推理強度設定，亦未於子代理內直接執行測試命令）；PG 16 與 MinIO 整合測試皆於本機一次性 Docker 容器執行並在測試完成後移除。

## 2026-12-03 M2-04-A 實作與獨立複驗

基底提交 `cc0f3ea1e36209bdeb86b3c2b023396e8fef1510`（分支 `dev/m2-04`）。由 AGY 唯讀 `pro` 角色執行前置設計與最終差異獨立複驗，兩角色均判定 **PASS**。

| 角色 | 模型／權限 | AGY 對話 ID | 判定 |
|---|---|---|---|
| Architect | Gemini `pro`（`EnableWriteTools: false`） | `94bb9326-dc14-4bfe-be84-c06814c2f7fd` | PASS |
| Security Reviewer | Gemini `pro`（`EnableWriteTools: false`） | `8ca460a3-10c2-4b31-97c2-adca9cc6bc2b` | PASS |

- **單元與 OpenAPI 契約實測（`32 passed`）**：於 `apps/api` 執行 `PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 DATABASE_URL="postgresql+psycopg://agent_app:synthetic_pg_pw@127.0.0.1:15432/agent_ops" /tmp/eaia-api-venv/bin/python -B -m pytest -vv -ra -p no:cacheprovider tests/test_document_upload_api.py tests/test_auth.py tests/test_role_policy.py` → **32 passed**。
- **一次性 PostgreSQL 16 整合與 A1–A5 實測（`8 passed, 0 skipped`）**：於一次性 `postgres:16-alpine` 容器執行 `alembic upgrade head`（`0022_document_publication`）及 `! alembic downgrade -1` 拒斥後，執行 `PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 DATABASE_URL="postgresql+psycopg://agent_app:synthetic_pg_pw@127.0.0.1:15432/agent_ops" RUN_POSTGRES_TESTS=1 /tmp/eaia-api-venv/bin/python -B -m pytest -vv -ra -p no:cacheprovider tests/test_document_status_postgres.py tests/test_m2_04_a_postgres.py tests/test_document_api_postgres.py tests/test_document_upload_state_postgres.py tests/test_documents_postgres.py tests/test_document_list_postgres.py` → **8 passed、0 skipped**。
- **非空 `0021 -> 0022` 存量升級驗證**：於一次性 `postgres:16-alpine` 先升級至 `0021_vector_manifest_persistence` 並寫入含 `documents.current_version = 1` 之存量資料後執行 `alembic upgrade head` 順利升級至 `0022_document_publication`。
- **未執行項目與限制**：`test_document_registry_upload_no_delete.py` 因該檔 fixture 硬性檢查 `alembic_version IN ('0012_upload_recovery', '0015_index_auth_consume')` 與 `db`/`minio:9000` 主機名未直接執行，已於 `test_m2_04_a_postgres.py` 於 `0022` 環境驗證同等 `StoredObjectMissing (503)` 契約；A 階段以 `hybrid_build_evidence` 隔離測試 fixture 驗證介面，真實 Hybrid Build 證據待 M2-04-B 接線。

## 2026-12-03 M2-03 最終獨立複驗

已驗收程式基準 `148fdf7a6a0401c2452b70e13babb349a8f90190`；完整範圍 `8d47f4a..148fdf7`，最終增量 `99d2854..148fdf7`。兩位獨立審查者的模型及推理強度由 Codex 實際 `turn_context` 核對，兩角色與主代理均判定 **PASS**。

| 角色 | 模型／推理強度 | Codex 執行 ID | 判定 |
|---|---|---|---|
| Architect | `gpt-6.1-sol / high` | `01a2378b-be7f-7fe2-82a5-5f8bef79755c` | PASS |
| Security Reviewer | `gpt-6.1-sol / high` | `01a2378b-e59a-7291-9937-99fbe5842beb` | PASS |

- **Codex 最終增量實測**。WSL Ubuntu、一般使用者，在 `apps/api` 執行 `PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 python3 -B -m pytest -vv -ra -p no:cacheprovider tests/test_qdrant_vector_store.py tests/test_vector_worker_error_and_reconcile.py`，**21 passed、0 skipped**。另以無網路的合成 HTTP 回覆及 SQL 呼叫紀錄核對寫入前退避、原 Operation 的一致／讀回失敗／不一致結果，以及 [P3 float32 溢位](issues/M2-03-QDRANT-FLOAT32-READBACK-OVERFLOW.md)。Gitleaks 掃描驗收範圍 17 筆提交無發現。
- **AGY `148fdf7` 實測證據**。修正前重現 **10 failed**，修正後專項 **21 passed**，七套件 **66 passed、33 subtests passed**，真實 PostgreSQL 16／Qdrant v1.13.6／BGE-M3 整合與故障回歸 **15 passed、0 skipped**。Codex 最終增量覆核沿用七套件與真實整合證據。
- **沿用先前獨立驗收**。`99d2854` 受影響回歸 **70 passed、33 subtests passed、0 skipped**。`0d3ece7` 在 WSL 的 `systemd --system` 本機實機隔離驗收通過，Codex 已核對同一 invocation 的 SIGKILL journal。真實管理連線失聯已在 `systemd --user` 的私有掛載命名空間驗證。官方 FlagEmbedding／PyTorch CPU 與 ONNX 模型對照 **6／6 PASS**。目標部署條件仍待驗。
- 專案負責人已接受 **M2-03 開發驗收 PASS**，放行本機合併。結案只改文件，沿用上述產品測試，不重跑部署驗收。[驗收與部署前條件](../testing/ACCEPTANCE.md#11-m2-03-embedding-與向量索引開發驗收)

## 2026-12-03 M2-03 Qdrant 2xx 異常 `result` 型別防呆與回歸實測（PASS）

- **缺陷重現與修正驗證（[test_qdrant_vector_store.py](../../apps/api/tests/test_qdrant_vector_store.py) & [test_vector_worker_error_and_reconcile.py](../../apps/api/tests/test_vector_worker_error_and_reconcile.py)）**：
  - 修正前先重現 **10 failed**（`upsert_manifest_batch` 與 `ensure_collection_verified` 遇 `result` 為 `None` / `[]` / `"ok"` 拋出 `AttributeError`）。
  - 修正後 7 個單元回歸套件（`test_qdrant_vector_store.py`, `test_vector_worker_error_and_reconcile.py`, `test_embedding_provider.py`, `test_vector_manifest.py`, `test_vector_embedding_runner.py`, `test_document_index_broker.py`, `test_vector_acceptance_fence_preservation.py`）實測 **66 passed, 33 subtests passed**（`3.20s`），驗證 `result=None`/`[]`/`"ok"`/缺欄/`status="failed"` 皆導入 `QdrantWriteUnknownError`，且 Worker 保留原 `operation_id` 進入讀回對帳（一致完成 `reconciled` 無 `permanent_error`、讀回失敗 `read_failed` 保留原 `operation_id` 無 `retry_job`、讀回 `point_mismatch` 不重送不覆寫不完成 Build）。
- **PG 16 + Qdrant v1.13.6 + 真實 BGE-M3 整合與故障回歸（`task-340` — PASS）**：重跑 `test_vector_manifest_persistence_postgres.py`、`test_vector_e2e_real_bge_m3.py`、`test_vector_e2e_postgres_qdrant.py` 與 `test_vector_os_fault_recovery_postgres.py` 共 **15 passed**（`98.43s`，0 skipped）。
- **獨立覆核**：AGY `pro` 唯讀 `architect`（`be56b96f`）與 `security-reviewer`（`f563471a`）皆判定 **PASS**；待交由 Codex 原覆核 Session 進行增量複驗。

## 2026-12-02 M2-03 正式 `systemd --system` 實機驗收與 PG/Qdrant 整合故障回歸（PASS）

- **正式 `systemd --system` 實機隔離驗收（Commit `0d3ece7`、`sudo` 授權實測 — PASS）**：專案負責人執行 `sudo bash scripts/testing/run_vector_systemd_system_acceptance.sh`（映像 manifest `sha256:4487698c381bf5314c4e6ad9d3b473469075319dc6ee8b8cedeee39672664a26`）全部通過並確認本輪資源已乾淨清除：
  - `PASS: systemd --system + RootDirectory + MemoryDenyWriteExecute=yes 真實 BGE-M3 推論與直接 cgroup 空檢回收通過`
  - `PASS: 核心硬截止強制終止觸發並直接驗證 cgroup 回收 (unit=eaia-vector-embedding-9990cbe0bf6a4e10b73806831bde1f01.service, inv=e2f4e7b7d43749859eaf28abdbaae9e8, exc=TimeoutError, ExecMainCode=2, ExecMainStatus=9, Result=signal)`（驗證 `parent_kill_fallback=False`、`RuntimeMaxUSec >= 5_000_000` 及直接 cgroup 空檢）
  - `PASS: 持久 Fence 阻擋未知回收狀態啟動 (previous embedding cleanup unconfirmed)`
  - 事後核對 `/var/lib/eaia-embedding-worker`、`/usr/local/libexec/eaia-vector-embedding-systemd`、`/usr/local/lib/eaia-vector-embedding` 與 `/run/systemd/transient/eaia-vector-embedding-*` 均已不存在。
- **PostgreSQL 16 + Qdrant v1.13.6 + 真實 BGE-M3 整合與 OS/PG 故障回歸重跑（`task-304` — PASS）**：於一次性 PG 16（`0021`）+ Qdrant `v1.13.6`（`JWT_RBAC=true`）+ `unshare -Ur -m` 私有 mount namespace（`db -> 127.0.0.1`）+ `systemd --user` 執行 `pytest -v -p no:cacheprovider tests/test_vector_manifest_persistence_postgres.py tests/test_vector_e2e_real_bge_m3.py tests/test_vector_e2e_postgres_qdrant.py tests/test_vector_os_fault_recovery_postgres.py` → **15 passed**（`101.64s`，0 skipped）。
- **適用範圍備註**：真實管理面失聯（`unshare -Ur -m` 遮斷 `XDG_RUNTIME_DIR`）與實際程序佔用 cgroup 測試係於 `systemd --user` 實測；正式 `systemd --system` 實機係以 `sudo` 執行（Sandbox 內以 `User=65534/Group=65534` 隔離），專用非 root Worker OS 帳號與 `sudoers` 規則待目標部署環境補核；待交由 Codex 原覆核 Session 執行最終增量複驗。

## 2026-12-02 M2-03 四項阻斷缺陷修正、真實管理面失聯與回歸實測（PASS / 實機 `--system` 待授權重跑）

- **完整單元、Fence 負向、`systemd --user` 與真實管理面失聯回歸（`task-228` — PASS）**：於 `apps/api` 執行 `PYTHONPATH=.:tests pytest -q tests/test_index_systemd_embedding.py tests/test_embedding_provider.py tests/test_vector_manifest.py tests/test_vector_embedding_runner.py tests/test_qdrant_vector_store.py tests/test_document_index_broker.py tests/test_vector_acceptance_fence_preservation.py tests/test_vector_worker_error_and_reconcile.py -p no:cacheprovider` → **70 passed, 33 subtests passed**（`27.25s`，0 skipped）：
  - **Fence 保全負向測試（6 passed）**：[test_vector_acceptance_fence_preservation.py](../../apps/api/tests/test_vector_acceptance_fence_preservation.py) 驗證既有 `STATE_DIR`/`embedding.pending`/`worker.lock`、懸空 symlink、既有 unit/job、管理面查核失敗時安全拒絕（exit 3）且不刪除既有資源；執行期間遺留 `embedding.pending`（未知回收）時保留全部受控路徑並回傳非零。
  - **Qdrant 混合缺點與 HTTP 分類（5 passed + 4 passed）**：[test_qdrant_vector_store.py](../../apps/api/tests/test_qdrant_vector_store.py) 驗證混合缺點與 payload/向量不一致回傳 `mismatch(point_mismatch)`、嚴格 JSON 型別（`bool != int`）、額外/重複點位 `extra_points`，以及 HTTP 400/401/403/404/408/409/422/429/500/503/418 精確分類；[test_vector_worker_error_and_reconcile.py](../../apps/api/tests/test_vector_worker_error_and_reconcile.py) 驗證混合 `mismatch` 不重送 `upsert`（呼叫次數 0）且不完成 Build、寫入前 429/503 進 `retry_wait`、401/403/400 轉 `permanent_error`、對帳 `read_failed` 保留原 `operation_id` 與 `processing + frozen`、以及 `EmbeddingCleanupUnconfirmed` 與 `42501`（含因果鏈）優先序。
  - **硬截止區分與真實管理面失聯（16 passed）**：[test_index_systemd_embedding.py](../../apps/api/tests/test_index_systemd_embedding.py) 驗證 `_reap` 遇 `ValueError` fail-closed、`_kill_and_reap` 精確區分核心 `SIGKILL` (`parent_kill_fallback=False`) 與父程序補救強殺 (`True`)、`test_real_control_plane_unreachable_via_mount_ns_and_safe_recovery` 於 `unshare -Ur -m` 私有掛載命名空間遮斷 `XDG_RUNTIME_DIR` 實測真實管理面失聯（`EmbeddingCleanupUnconfirmed` + 持久 Fence 阻擋重啟 + 可信管理面確認 `cgroup v2 populated 0` 後安全復原），以及 `test_actual_process_unconfirmed_in_cgroup_preserves_fence` 實測實際程序佔用 cgroup 時 `_cgroup_empty` 回傳 `False`。
- **獨立覆核與剩餘待驗**：AGY `pro` 唯讀 `architect`（`be56b96f`）與 `security-reviewer`（`f563471a`）最終差異覆核皆為 **CONDITIONAL PASS**。待執行：**NOT TESTED（待人工授權 `sudo`）**：新版 `sudo bash scripts/testing/run_vector_systemd_system_acceptance.sh`；**NOT TESTED**：Codex `gpt-6.1-sol / high` 最終差異複驗。

## 2026-12-02 M2-03 官方 `FlagEmbedding` / PyTorch 數值一致性驗證（PASS）

- **測試環境與版本**：獨立 CPU venv `/tmp/eaia-flagembedding-venv`（`FlagEmbedding==1.4.2`、`torch==2.6.0+cpu`、`transformers==5.25.0`、`onnxruntime==1.32.0`、`tokenizers==0.23.3`、`numpy==2.4.4`）；離線模式（`HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1`）載入固定 `revision=5617a9f61b028005a4858fdac845db406aefb181` 的 `BAAI/bge-m3` 官方權重（`/tmp/eaia-models/bge-m3-ref-5617a9f6/pytorch_model.bin`，SHA-256 `b5e0ce3470abf5ef3831aa1bd5553b486803e83251590ab7ff35a117cf6aad38`）。
- **配置一致性**：官方模型與 ONNX 模型均為 `XLMRobertaModel`、`hidden_size=1024`、`pooling_mode_cls_token=true`、`torch_dtype=float32`、float32 L2 normalization，且 `sentencepiece.bpe.model`（`cfc8146abe2a0488...`）與 `special_tokens_map.json`（`8c785abebea9ae32...`）雜湊完全一致。
- **對照指令與實測結果（`task-1283`）**：執行 `HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 /tmp/eaia-flagembedding-venv/bin/python scripts/testing/verify_bge_m3_numerical_parity.py` 退出碼 `0`：
  - Case 0：`cos=0.9999999960`, `l2_diff=1.495e-06`, `max_abs=1.788e-07`
  - Case 1：`cos=1.0000000485`, `l2_diff=1.306e-06`, `max_abs=1.378e-07`
  - Case 2：`cos=0.9999999656`, `l2_diff=1.680e-06`, `max_abs=2.123e-07`
  - Case 3：`cos=1.0000000332`, `l2_diff=1.527e-06`, `max_abs=1.825e-07`
  - Case 4：`cos=0.9999999668`, `l2_diff=1.790e-06`, `max_abs=1.863e-07`
  - Case 5：`cos=0.9999999711`, `l2_diff=1.354e-06`, `max_abs=1.504e-07`
  - 全數滿足事前固定門檻（`cos >= 0.9999`、`l2_diff <= 0.015`、`max_abs_diff <= 0.005`）。

## 2026-12-01 M2-03 正式 `systemd --system` 實機驗收（`sudo` 授權實測 — **2026-12-02 更正：INVALIDATED / REQUIRES RE-RUN**）

> **[2026-12-02 紀錄更正]**：該次實測使用舊版腳本，存在 `cleanup()` 覆寫既有 Fence、`except Exception` 吞噬 `AssertionError` 及未區分核心 `SIGKILL` 與父程序補救強殺等誤判問題，已撤銷 PASS 宣稱，須以新版腳本重新執行 `sudo` 實機驗收。

- **執行指令與結果**（已失效歷史紀錄）：專案負責人執行 `sudo bash scripts/testing/run_vector_systemd_system_acceptance.sh`（映像 manifest `sha256:4487698c381bf5314c4e6ad9d3b473469075319dc6ee8b8cedeee39672664a26`）當時輸出：
  - `PASS: systemd --system + RootDirectory + MemoryDenyWriteExecute=yes 真實 BGE-M3 推論與 cgroup 空檢回收通過`
  - `PASS: 核心硬截止強制終止觸發並回收 (TimeoutError: embedding channel read deadline exceeded)`
  - `PASS: 持久 Fence 阻擋未知回收狀態啟動 (previous embedding cleanup unconfirmed)`
  - `[5/6]` 確認無遺留 cgroup 或 `embedding.pending`；`[6/6]` 完成清理。

## 2026-12-01 M2-03 真實 OS 故障復原、剩餘驗收準備與環境狀態分類

- **真實 OS 程序 `SIGKILL`、真實 PG `pg_terminate_backend` 與管理面失聯測試（`task-1180` — PASS）**：於真實 PostgreSQL 16（`0021`）+ Qdrant `v1.13.6`（`JWT_RBAC=true`）+ `systemd --user` + 真實 `BAAI/bge-m3` ONNX 執行 `PYTHONPATH=.:tests pytest -v tests/test_vector_os_fault_recovery_postgres.py` → **3 passed**（`24.05s`）：
  - **真實 OS `SIGKILL` + 跨程序復原**：獨立 Worker OS 子程序於 `upsert_manifest_batch` 後遭 `os.kill(SIGKILL)`（`rc=-9`），另起全新獨立 OS Worker 子程序呼叫 `reconcile_unfinished_operation` 精確對帳同一 `operation_id` 並完成 `completed`（`current_version` 仍為 `NULL`）。
  - **真實 PostgreSQL 連線中斷（`pg_terminate_backend`，SQLSTATE `57P01`）**：區別於 `test_transient_db_fault_injection_across_write_phases` 的 `before_cursor_execute` SQLSTATE 模擬，本測試於 PostgreSQL 伺服器端執行 `SELECT pg_terminate_backend(pid)` 真實切斷 Worker 連線，驗證寫入前斷線進入 `retry_wait`、寫入後斷線保留 `processing + frozen` 並跨程序完成。
  - **Worker 父程序死亡（`SIGKILL` Worker 父程序）持久 Fence**：`systemd --user` Embedding 執行中遭 `SIGKILL` Worker 父程序後，`embedding.pending` 阻擋獨立重啟子程序（`previous embedding cleanup unconfirmed`）。（註：2026-12-02 已釐清此案例為 Worker 父程序死亡，真實管理面失聯已於 `task-228` 以 `unshare -Ur -m` 獨立補證。）
- **已備妥待授權項目**：
  - **NOT TESTED（待人工授權 `sudo`）**：[run_vector_systemd_system_acceptance.sh](../../scripts/testing/run_vector_systemd_system_acceptance.sh) 已完成語法檢查（`bash -n` 通過），待管理員以 `sudo` 執行驗證 `systemd --system`、`RootDirectory`、`MemoryDenyWriteExecute=yes` 與 `cgroup v2 populated 0`。
  - **BLOCKED（待人工授權下載官方套件／權重）**：[verify_bge_m3_numerical_parity.py](../../scripts/testing/verify_bge_m3_numerical_parity.py) 已完成語法與 `BLOCKED` 門檻檢查（缺 `FlagEmbedding` 時回傳退出碼 `2`），待於獨立測試 venv 安裝 `torch==2.5.1`、`transformers==4.46.3`、`FlagEmbedding==1.3.4` 後實跑數值對照。

## 2026-12-01 M2-03 第二輪覆核修正實測（Manifest 重播 + 暫時性 DB 故障注入）

- **乾淨升級與降版保護（`task-1110`）**：一次性 PostgreSQL 16 容器執行 `alembic upgrade 0020_vector_processing && alembic upgrade head (0021) && (! alembic downgrade -1)` 通過，拒絕降版且資料表／權限閉包完整。
- **0021 隔離整合、故障注入與完整 E2E（`task-1110`）**：於真實 PostgreSQL 16（`0021`）+ Qdrant `v1.13.6`（`JWT_RBAC=true`）+ 真實 `BAAI/bge-m3` ONNX 執行 `PYTHONPATH=.:tests pytest -v tests/test_vector_manifest_persistence_postgres.py tests/test_vector_e2e_real_bge_m3.py tests/test_vector_e2e_postgres_qdrant.py` → **12 passed**（`80.95s`）：
  - `test_manifest_replay_with_cross_tenant_and_other_build_chunks`：驗證同租戶不同 Build 及不同租戶已有 `manifest_chunks` 時合法重播均回傳 `replayed`，且竄改 `point_id`、`vector_f32`、`manifest_hash` 皆拋 `22023`。
  - `test_transient_db_fault_injection_across_write_phases`：以 `before_cursor_execute` 注入真實 SQL 故障，驗證寫入前 `55P03` 轉 `retry_wait`、寫入後 `08006` 保留 `processing + frozen`、完成建置階段 `complete_build` `57014` + `reconcile_build` `08006` 雙重故障（含 `seen_double_fault` 命中斷言）保留 `processing` 後經 `reconcile_unfinished_operation` 恢復完成、以及包於 `OperationalError` 之 `42501` 必轉 `revoked/authorization_revoked`、`55000` 必轉 `failed/permanent_error`。
- **單元與 `systemd --user` 隔離回歸（`task-1096`）**：於 `apps/api` 執行 `PYTHONPATH=.:tests pytest -q tests/test_index_systemd_embedding.py tests/test_embedding_provider.py tests/test_vector_manifest.py tests/test_vector_embedding_runner.py tests/test_qdrant_vector_store.py tests/test_document_index_broker.py` → **53 passed, 33 subtests passed**（`22.03s`，0 skipped）。
- **雙角色覆核與未實測限制**：AGY `pro` 唯讀 `architect`（`db060ed5`）與 `security-reviewer`（`8c7ae49d`）皆判定 **CONDITIONAL PASS**。未實測項目（不得宣稱通過）：(1) 正式 `mode="system"` + `RootDirectory` + `MemoryDenyWriteExecute=yes`（WSL 無 passwordless `sudo`）；(2) 官方 `FlagEmbedding` / PyTorch dense 向量數值一致性對照；(3) Codex `gpt-6.1-sol / high` 獨立覆核紀錄。

## 2026-12-01 M2-03 0021 覆核修正實測（PostgreSQL 16 + Qdrant v1.13.6 + BGE-M3 + systemd --user）

- **Migration 0021 與降版保護（`task-905`）**：一次性 PostgreSQL 16 容器內執行 `alembic upgrade head`（升至 `0021_vector_manifest_persistence`）成功，且 `(! alembic downgrade -1)` 驗證拋出 `向量模型綁定與完整清單持久化禁止降版` 並拒絕降版。
- **0021 P1/P2 修正隔離整合與 E2E（`task-905`）**：於真實 PostgreSQL 16（`0021`）+ 真實 Qdrant `v1.13.6`（`JWT_RBAC=true`）+ 真實 `BAAI/bge-m3` ONNX 執行 `PYTHONPATH=.:tests pytest -v tests/test_vector_manifest_persistence_postgres.py tests/test_vector_e2e_real_bge_m3.py tests/test_vector_e2e_postgres_qdrant.py` → **10 passed**（`58.24s`），涵蓋 P1-1 DB／Worker 租戶／模型／collection 綁定、P1-2 去繞過與雙重 `mode="user"` 旗標檢查、P1-3 寫入中斷重啟後同 `operation_id` 重建對帳（含過期 `qdrant_write` permit 復原）、P2-1 多世代 `reconcile_build`（以 `completed_build_id` 判定）、`model_registry` 拒斥與閉包及全部 5 項 E2E（`initial`/`rebuild`、撤權、持久化封鎖、`QdrantWriteUnknownError` 與 `complete_build` 斷線對帳）。
- **單元與 `systemd --user` 隔離回歸（`task-934`）**：於 `apps/api` 執行 `PYTHONPATH=.:tests pytest -q tests/test_index_systemd_embedding.py tests/test_embedding_provider.py tests/test_vector_manifest.py tests/test_vector_embedding_runner.py tests/test_qdrant_vector_store.py tests/test_document_index_broker.py` → **53 passed, 33 subtests passed**（`22.97s`，0 skipped），涵蓋 `rebuild_manifest_from_persisted` 無漂移驗證／篡改拒斥與 `SystemdEmbeddingDeployment` `mode="system"` 路徑鎖定測試。
- **映像與模型摘要**：`embedding_runner.Dockerfile` 本機驗證映像 `sha256:2114b7551a0076f3e3280bd828e31977184dc54578c0ae292aa1cbccabddf4c0`（`python3 -IB` 匯入通過）；模型位於 Git 外部 `/tmp/eaia-models/bge-m3-5617a9f6`（`BAAI/bge-m3` `MIT`，`5617a9f61b028005a4858fdac845db406aefb181`，8 檔 SHA-256 驗證）。
- **雙角色覆核與剩餘限制**：AGY `pro` 唯讀 `architect`（`573b9270`）與 `security-reviewer`（`545dde70`）皆判定 **CONDITIONAL PASS**。未實測項目（不得宣稱通過）：(1) 正式 `mode="system"` + `RootDirectory` + `MemoryDenyWriteExecute=yes` 實機驗證（WSL 無 passwordless `sudo`）；(2) 官方 `FlagEmbedding` / PyTorch dense 向量數值一致性對照；(3) Codex `gpt-6.1-sol / high` 獨立覆核紀錄。

## 2026-12-01 M2-03 真實 BGE-M3 ONNX、systemd 隔離與完整 E2E 實測

- **模型來源與完整性**：`BAAI/bge-m3` ONNX（授權 `MIT`，固定 revision `5617a9f61b028005a4858fdac845db406aefb181`，存於 Git 外部 `/tmp/eaia-models/bge-m3-5617a9f6`），8 檔逐一核對 SHA-256（`model.onnx` `f8425123...`、`model.onnx_data` `1eebfb28...`、`tokenizer.json` `6710678b...` 等）；依賴釘選 `onnxruntime==1.32.0`、`tokenizers==0.23.3`、`numpy==2.4.4`。
- **容器與隔離匯入驗證**：`docker build -f apps/api/embedding_runner.Dockerfile apps/api` 建置成功，且於映像內以 `python3 -IB -c "import ctypes, src.vector_embedding_sandbox; g=ctypes.CDLL('/opt/libindex_parser_guard.so'); assert hasattr(g, 'index_parser_guard')"` 通過。
- **單元與執行器回歸**：`PYTHONPATH=.:tests pytest -q tests/test_index_systemd_embedding.py tests/test_embedding_provider.py tests/test_vector_manifest.py tests/test_vector_embedding_runner.py tests/test_qdrant_vector_store.py tests/test_document_index_broker.py` → **51 passed, 33 subtests passed**（`23.81s`），涵蓋真實 BGE-M3 + `systemd --user` + `libindex_parser_guard.so` 交握、64 chunks TSYNC seccomp、>512 tokens 與 NUL 拒斥、核心 `SIGKILL` (`ExecMainCode=2`, `ExecMainStatus=9`)、`embedding.pending` 持久封鎖邊界及 `vector-embedding-systemd` `cgroup2fs` 檢查。
- **真實 BGE-M3 + PG (`0020`) + Qdrant `v1.13.6` (`JWT_RBAC=true`) 端對端測試**：`PYTHONPATH=.:tests pytest -v tests/test_vector_e2e_real_bge_m3.py tests/test_vector_e2e_postgres_qdrant.py` → **5 passed**（`33.31s`），實測 `initial` / `rebuild`、跨租戶 worker 拒領、scoped `prw` JWT 對 `col_b` GET 403 與 `col_a` DELETE 403、READY 後撤權 `42501` 零文字放行與 `cancel_lease` 收斂、回收不明 `execution_blocks` 跨重啟阻擋、2 秒短租約不向上夾限 (`StageStartupExpired`)、Logger `DEBUG` 漂移拒斥、Qdrant `QdrantWriteUnknownError` 對帳與 `complete_build` 已提交／未提交 `reconcile_build` 對帳。
- **剩餘限制**：(1) WSL 無 passwordless `sudo`，尚未實機執行 `mode="system"` + `RootDirectory` + `MemoryDenyWriteExecute=yes`；(2) 離線環境無 `FlagEmbedding` / PyTorch 數值對照；(3) 獨立審查由 AGY `pro` 唯讀 `architect` 與 `security-reviewer` 完成（皆為 **CONDITIONAL PASS**），尚無 Codex `gpt-6.1-sol / high` 覆核紀錄。

## 2026-12-01 M2-03 向量處理、Qdrant 對帳與端對端整合（0020 + Python + Qdrant v1.13.6）

- 一次性 PostgreSQL 16，自空庫升至 `0019_vector_worker_claim` 後執行 `tests/test_vector_processing_postgres.py`：**6 passed**（`1.46s`），涵蓋 `stage_permits` 單次放行／防重疊、`public.document_chunks` 欄級隔離與 `ENABLE ALWAYS` 不可變、五維撤權立即攔截 `read_chunk_batch`、`execution_blocks` 跨綁定／重啟持久封鎖與僅特權 `origin` 解除、`unknown(missing_points)` 多跳遞迴對帳鏈／防拆分重疊／`mismatch` 阻擋及 `candidate_heads` 單調不倒退。
- 另一次性資料庫檢查 `0019 -> ! alembic upgrade head --sql -> alembic upgrade head (0020) -> ! alembic downgrade -1` 退出 0。SQL SHA-256 `b260d98aa5fe02645d894e7524138ebbd70c6aa467d13e8de6b4654c8821e4fb`。
- 單元測試（WSL，`apps/api`）：`python3 -m pytest tests/test_qdrant_vector_store.py tests/test_vector_embedding_runner.py tests/test_embedding_provider.py tests/test_vector_manifest.py -q -p no:cacheprovider` → **27 passed、17 subtests passed**（`0.53s`），涵蓋離線模型清單 SHA-256／symlink／路徑逸出驗證、UTF-8／NUL 邊界、持久 fence 阻擋與 Qdrant 缺點／mismatch 偵測。
- 真實 PostgreSQL 16 (`0020`) + 真實 Qdrant `v1.13.6` (`QDRANT__SERVICE__JWT_RBAC=true`) 隔離端對端測試：`python3 -B scripts/testing/run_vector_e2e_isolated.py` → **1 passed**（`0.92s`），實測 `initial`（1024 維 `FakeEmbeddingProvider` + `FencedEmbeddingRunner`、2 批 `embed`、`Dot` + float32 位元讀回對帳、`candidate_heads` v1）、collection-scoped `prw` JWT 跨租戶 403 與刪 collection 403、`public.documents.current_version`／`indexing_status` 未變，以及 `membership_epoch` 異動後 `accept_rebuild` 完成 `head_version=2`（保留舊點共 8 points）。
- **未涵蓋限制**：本機尚未下載 BAAI BGE-M3 2.29 GB ONNX 權重或安裝 `onnxruntime`／`tokenizers`（真實模型推論與 systemd cgroup 硬截止實測尚待補齊）；審查於 AGY 環境由 `pro` 唯讀子代理執行，非 Codex `gpt-6.1-sol / high`。

## 2026-12-01 M2-03 單租戶 Worker 領用（0019）

- 一次性 PostgreSQL，自空庫升至 `0018_vector_admission` 後執行 `tests/test_vector_worker_claim_postgres.py`：基本／權限閉包／雙向角色互斥／OID 綁定／非空 `0018` 升級／`cancel_lease` 三原因收斂／五維 Epoch 與 ABA／`claim_nonce` 跨 binding／完整重試上限測試 **18 passed、3 deselected**（`4.45s`）。
- 另一次性資料庫執行並發與鎖序測試（雙 Worker `Barrier(2)` 競爭 `claim`、TTL=1s 逾期接手與舊持有人隔離、`claim` 與撤權雙向鎖等待）：**3 passed、18 deselected**（`2.29s`）。
- 另一次一次性資料庫檢查 `0018 -> ! alembic upgrade head --sql -> alembic upgrade head (0019) -> ! alembic downgrade -1` 退出 0。SQL SHA-256 `2db406eca55722851d6c4a43e3d994aec79a672daa00e0aaeb1e897c7fded6a2`，測試 SHA-256 `d16c15d5bf1d594072955ee0df69d5dcfd8fc303330e0b60c4ccc4458877df54`。
- 此證據只涵蓋 `0019` 單租戶 Worker metadata 領用、租約、有限重試與精確取消，不含 Chunk 文字讀取、處理 permit、本機 Embedding 模型、Qdrant 寫入或版本發布；執行器清理其一次性資源。

## 2026-12-01 M2-03 受控接受

- 一次性 PostgreSQL，自空庫升至 0017 後執行 `tests/test_vector_admission_postgres.py`：**15 passed、6 skipped**；另一次性資料庫升至 0018，選取並行及等待期限案例：**6 passed、15 deselected**。被略過的並行案例由第二組執行，測試使用合成資料。
- 另一次一次性資料庫檢查 0018 線上升級成功、離線升級及降版依預期拒絕，執行器退出 0。Architect 與 Security Reviewer 的 Sol High 最終差異複驗均 PASS；SQL SHA-256 `6a3537213f4f6ffb1d759205ce50692822895e118c3f93f5915f9365a094daa3`，測試 SHA-256 `642f6e76c7067541a2b70e004919a0336edaa38644cf055158872543ca8ceba3`。
- 此證據只涵蓋受控接受、重播、角色／授權、撤權競態與 Session 期限，不代表已有索引 Worker、模型、Qdrant 寫入或發布；執行器清理其一次性資源。

## 2026-12-01 M2-03 靜態 metadata

- WSL Ubuntu 與一次性 PostgreSQL 隔離 runner：空庫升至 0016 後，執行 `tests/test_vector_metadata_postgres.py`，**4 passed**；合成來源的正負約束、租戶、不可變性及 ACL 漂移均在測試範圍內。另一次執行驗證 0017 線上升級、離線升級及降版拒絕，執行器退出 0。
- `python3 -B scripts/testing/run_index_grant_isolated.py --fenced`：**29 passed、37 deselected**，執行器退出 0；此測試在自身隔離 Migration 流程執行，另檢查 head 升級與重跑，不能推論所有 0017 之後的服務行為。
- Architect 與 Security Reviewer 的 Sol High 獨立最終差異複驗通過；SQL SHA-256 `9a3709f14f4bc958b9a1fc463a3ef362795279bce3a5a676911dc141759ac928`，測試 SHA-256 `5cc352708b4f674da381c031cd796b6e5ffb98b7a38d52f017b9e7420673b110`。只覆蓋靜態 metadata，未驗證真實向量工作、部署與發布。

## 2026-11-30 M2-03 純資料基礎

基準 `dd25687`，僅涵蓋無 I/O 的模型介面、fake、向量及 manifest，並未建立資料庫、模型服務或 Qdrant 整合。

| 環境及指令（於 `apps/api`） | 結果 | 範圍 |
|---|---|---|
| Windows Python 3.12，暫存目錄 pytest 9.2.0，`python -m pytest tests/test_embedding_provider.py tests/test_vector_manifest.py -q -p no:cacheprovider` | **22 passed、17 subtests passed** | 模型規格、fake、維度與有限值、完整來源集合、頁碼／摘要、build 隔離與 float32 正規化。 |
| WSL Ubuntu，`PYTHONDONTWRITEBYTECODE=1 python3 -m pytest tests/test_embedding_provider.py tests/test_vector_manifest.py -q -p no:cacheprovider` | **22 passed、17 subtests passed** | 同一提交的 Linux 單元回歸。 |

Architect 與 Security Reviewer 依實際執行紀錄使用 `gpt-6.1-sol / high`，初審發現的完整性與數值問題修正後均複驗通過。證據僅涵蓋純模組；真實 Embedding、Qdrant、租戶隔離、復原及發布仍未驗收。

另由 tester 在 Docker 29.9.3 啟動無持久掛載的 Qdrant `v1.13.6` 臨時容器，以隨機本機埠、合成資料及 collection scoped `prw` JWT 探測：兩租戶各自 point upsert／讀回成功，已測跨租戶 point 讀寫及 collection 刪除為 403；自身 collection 刪除為 403，但自身 point 刪除成功。Dot 向量讀回後轉為 float32 的位元一致。初次以 Python double 直接比較失敗，因 JSON 數字表示差異；另一次錯誤預期 collection 刪除可成功，後續分別確認 point 與 collection 行為。探針從標準輸入執行，未保留腳本；每輪執行容器移除，主代理另以 `docker ps -a --filter name=qdrant-probe --format '{{.Names}}'` 查無該前綴殘留。此探針未涵蓋所有 API、並行、復原或正式部署，不能作為完整隔離驗收。

## 2026-11-30 M2-02 最終覆核與隔離驗收

產品程式基準為 `b0a54d1`（含 `574c3e1`），本輪只改 E2E 測試及文件。測試使用一次性合成租戶、PostgreSQL 與 MinIO。

| 實測 | 結果 | 涵蓋範圍 |
|---|---|---|
| WSL Ubuntu x86-64、systemd 255.4、cgroup v2、Docker 29.9.3，`python3 -B scripts/testing/run_index_e2e_isolated.py --systemd-parser -k 'observation_lost_preserves_unknown or broker_clock_deadline_terminates_active_parser'` | **2 passed、17 deselected**，1.06 秒 | 先單獨驗證已核准的失聯後查及活躍 Parser 遭 Broker 逾期主動終止。 |
| 同環境，`python3 -B scripts/testing/run_index_e2e_isolated.py --systemd-parser` | **19 passed**，46.14 秒 | 空白庫升級至正式 0016、重跑冪等、降版拒絕、可信 `run_job()` 及帶頁碼的 Chunk 寫回。另測 READY 後撤權零 PDF、啟動失敗、剩餘時限不足、在途撤權、真實硬截止、Broker 時鐘注入、兩階段 Broker 死亡、管理查核失聯、負向 PDF 及輸出超限。 |
| `python3 -B scripts/testing/run_index_grant_isolated.py --fenced` | **29 passed、37 deselected**，10.44 秒，執行器退出 0 | 真實 PostgreSQL 下的新舊租約、跨租戶、綁定輪替、鎖等待、提交／回滾及 Broker 取消接線。獨立庫驗證 0015 至 0016 前向遷移、重跑冪等、拒絕離線遷移及降版。 |
| WSL 的一次性 API 容器，`python -B -m unittest tests.test_index_systemd_parser tests.test_document_index_broker tests.test_document_index_launchers tests.test_document_index_worker -q` | **65 passed** | 暫存封鎖、回收預算、BrokenPipe／ConnectionReset、stdout 上限、緩衝區清零及組態拒絕。 |
| Linux Parser `guard-build` 映像，`python -B -m unittest tests.test_index_parser_guard -v` | **3 passed** | 獨立於 systemd 驗證核心計時器送出 SIGKILL、逾期拒絕 READY，以及 seccomp 期限與程序限制。 |
| Windows 原生 Git 環境，`python -B -m unittest discover -s tests/security -p test_pre_commit.py -v` | **6 passed** | 合成提交、機密路徑／內容阻擋、缺少 Gitleaks 時拒絕提交及按暫存區內容掃描。Windows 受限沙箱首次 4 通過、2 失敗，改用原生 Hook 執行環境後通過。 |
| Gitleaks 歷史掃描與 Git 差異 | **95 筆提交，無發現** | 已掃描 `origin/main..b0a54d1`。四個已存在的 CRLF blob 會觸發 Git 預設空白檢查，使用 `core.whitespace=cr-at-eol` 核對整分支通過。本輪變更以預設空白檢查驗證。 |

- 最終正式 Parser 驗收使用 rootfs 映像 `sha256:f65406e022c62d07253f1e67b36a8d1c48a5c59451c0e313649d876cfd988c27`、固定 helper 與限縮的暫時 sudo 規則。測試後移除臨時部署。
- 在途案例只傳部分 PDF 並保持 stdin 開啟，故障前實際觀察到 active unit。真實截止案例先觀察原期限前的 SIGKILL，再等待實際跨越原截止並確認租約取消及零 Chunk。Broker 時鐘注入案例只推進 Broker 的時鐘；正式 Parser 同一 Invocation 在 `kill_and_reap()` 前仍 active 且原截止未到，之後確認回收成功、無 Job 或 cgroup、pending 清除、`failed/watchdog_timeout`、四個租約欄位清空及零 Chunk。核心計時器由上列 Linux 單元測試獨立驗證。輸出超限以縮小測試端的 stdout 上限觸發 `limit` 分類。
- Broker 死亡案例分別在 READY 後及放行部分 PDF 後殺死合成 Broker，驗證持久 pending 封鎖新 Worker，最後由測試端精確停止與檢查 cgroup。這次未停止宿主 PID 1，也未在目標正式環境執行。
- 首輪完整套件為 17 通過、1 失敗。失敗的是管理查核失聯後的測試清理。該 unit 先前已由 systemd 停止（Journal 記錄 SIGKILL 與 Stopped），再次 stop 在已卸載狀態回傳 5；後查顯示 inactive、無 Job、無 cgroup。使用者核准以原 CLI 結束、manager 後查、精確 cgroup 及 pending 封鎖作為驗收依據，兩項目標測試和最終完整回歸均通過。
- 2026-11-29 對實際單元 namespace、唯讀目錄與 cgroup 配置的獨立觀察沿用下方歷史證據。部署腳本、核心 guard、映像建置指令及隔離設定相同。兩位 Sol High 角色完成正式高風險差異與本次測試複驗，結案見 [PROGRESS.md](PROGRESS.md)。

## 2026-11-29 M2-02 獨立審查後 P2 修正回歸

- 針對獨立審查發現修正 `index_systemd_parser.py`、`document_index_broker.py`、`run_index_e2e_isolated.py`、`test_index_e2e_isolated.py` 與 `test_document_index_broker.py`，並新增 `test_index_systemd_parser.py`（8 項單元測試）。
- 隔離 API 容器（`enterprise-ai-operations-agent-api:latest`）執行 `python -B -m unittest tests.test_index_systemd_parser tests.test_document_index_broker tests.test_document_index_launchers tests.test_document_index_worker -q`，**65 passed, 0 skipped**。
- WSL Docker `29.9.3` 執行 `python3 -B scripts/testing/run_index_e2e_isolated.py`，**8 passed, 7 skipped**（略過 7 項皆為 `E2E_SYSTEMD_PARSER=1` 專用測試）。因目前環境未安裝 `/var/lib/eaia-index-worker`、`/usr/local/libexec/eaia-index-parser-systemd` 與 `/usr/local/lib/eaia-index-parser/rootfs`，新增的 3 項正式 systemd 故障 E2E（負向 PDF、`activate()` 後在途撤權、`activate()` 後跨越硬截止）**尚待於目標或臨時 systemd 環境實測補齊**；既有 `01c4c79` 之 systemd 12 項與 Linux 核心防護 3 項紀錄保留為歷史基準。

## 2026-11-29 M2-02 結案回歸

- 以 `01c4c79` 為功能基準。移除 Docstring 後比較 `document_index_worker.py` 與 `document_index_launchers.py` 的 Python AST，並逐行比較 `pdf_parser.Dockerfile` 的建置指令，結果相同。PostgreSQL 測試僅移除檔尾空白行。其餘程式、Migration、Workflow 及部署設定與基準相同。
- WSL Docker `29.9.3` 執行 `python3 -B scripts/testing/run_index_e2e_isolated.py`，**8 passed、4 skipped**。略過項目只適用 systemd 部署，這次沿用 `01c4c79` 的完整 systemd 12 項及 Linux 核心防護 3 項證據，未重新安裝臨時 systemd 環境。
- Windows 於 `apps/api` 執行 `python -B -m unittest tests.test_document_index_broker tests.test_document_index_launchers tests.test_document_index_worker`，**56 passed、1 skipped**，略過為 Linux 專用案例。目標正式部署與整分支高風險複驗依 [M2-02 驗收紀錄](../testing/ACCEPTANCE.md#10-m2-02-索引-worker-與-pdf-解析驗收2026-11-29)。

## 2026-11-29 正式 systemd Parser 與 Worker 入口

- WSL Ubuntu x86-64、systemd `255.4-1ubuntu8.18`、cgroup v2、Docker `29.9.3`。`python3 -B scripts/testing/run_index_e2e_isolated.py --systemd-parser` **12 passed**，實測空白 PostgreSQL 升級至 `0016` 與重跑冪等、合成 MinIO 及 `run_job()` 寫回含頁碼的 Chunk。測試另涵蓋 READY 後撤權零 PDF、啟動後剩餘期不足拒絕、Broker 真實 SIGKILL 後新 Worker 封鎖、管理觀察遺失後保留 unknown 及精確程序群回收。原 Docker 專用案例留作回歸。
- Linux guard 單元 **3 passed**，涵蓋核心 `SIGKILL` 期限、已逾期拒絕，及 fork、exec、timer 變更與傾印設定的拒絕。Windows Broker／Launcher／Worker 單元 **56 passed、1 skipped**，含無部署組態與錯誤型別在領用前拒絕。
- 實際單元在 READY、未放行 PDF 時，獨立從 `/proc` 與 cgroup 觀察到一個非特權 task、無 capabilities、`NoNewPrivs`、seccomp、獨立 net／mount／IPC namespace、唯讀根目錄、僅三個 stdio fd、無 Docker／systemd 管理 socket 或 Worker 狀態目錄。`memory.max` 為 256 MiB，`memory.swap.max` 為 0，`pids.max` 為 32，`cpu.max` 為單核等效上限。固定 helper 及執行根目錄的父路徑由 root 擁有且群組／其他人無寫入權。
- Manager 故障測試切斷 Broker 的查核，核心期限另在無 manager 的單元測試中驗證。沒有停止宿主 PID 1，也未動用目標正式環境或其服務帳號。

## 2026-11-28 Worker 組態與 MinIO 父程序防護

- MinIO 閘門已提交 `0dd4120`，正式 Worker 未啟用。Linux 子程序防護測試 10 項通過，含真實父程序死亡；Windows 10 項測試中 9 項通過、Linux 專用 1 項略過。Broker 單元 11 項通過。架構與安全獨立審查限定此增量可提交；Python 啟動及設定訊號前建立執行緒退出仍未受此增量保證。
- Worker 組態與 Session 所有權修復提交 `6fd7e74`；Windows Broker 13 項、Worker 18 項通過。WSL 隔離 `run_index_e2e_isolated.py -k 'upload_fetch_networkless_parse_writer or fetch_revocation_after_ready or in_flight_revocation'` 為 3 passed、5 deselected；架構與安全獨立差異複驗通過，僅涵蓋仍停用的整合增量，不能視為完整驗收。
- systemd 的實際合成程序群實驗及部署規劃見 [M2-02-COMPOSE-INTEGRATION.md](M2-02-COMPOSE-INTEGRATION.md)。此實驗不證明 Docker 清理或 Parser 原硬截止。

以下為既有 PROGRESS.md 紀錄摘要，並非本次重新執行結果。功能證據基準 `7fc82d0`；實際適用差異及原始審查紀錄以 PROGRESS.md 與對應 Commit 為準。

| 證據 | 紀錄結果 | 已涵蓋 | 不涵蓋／限制 |
|---|---|---|---|
| WSL 隔離 E2E：`python3 -B scripts/testing/run_index_e2e_isolated.py` | 7 項通過 | 既有受控流程、啟動逾時、撤權及 Broker 死亡後 inert Docker 容器回收 | 建立回覆永久不明、daemon 失聯、Supervisor 死亡、正式 Worker 入口 |
| WSL 合成監督回歸：`python3 -B -m unittest discover -s scripts/testing/pdf_sandbox -p 'test_*.py' -q` | 122 項通過（含前次 118 項集合） | 合成子程序監督、身分解碼 | 不證明正式 Docker 監督、資料放行或實際部署 |
| Windows Launcher／Broker 單元 | 36 passed | stdin 截止修正相關行為 | 完整正式路徑；原指令及版本須查 PROGRESS.md |
| Architect／Security Reviewer | 限定複驗通過 | 各已審切片，含 inert Docker 回收 | 不代替最終整合審查；未解釋的在途撤權／逾時清理失敗仍須追蹤 |

## 使用規則

- 開始工作先對照目前 HEAD、受影響差異、依賴、執行環境、測試契約及已審安全邊界；任何一項變更可能使證據失效。無法確認適用性時重新執行必要測試。
- 指定案例的測試結果只代表局部驗證；不得作為完整 E2E 或安全放行證據。測試工具修改後須驗證參數解析、無匹配案例失敗、個別案例及完整回歸。
- 已知不穩定的安全測試不得以重跑通過代替根因處理。
- 新證據記錄日期、指令、Commit／差異、環境、結果、適用範圍、未涵蓋情境及重驗條件；保留原始 PROGRESS.md 歷史。

## 2026-11-28 隔離 E2E 選擇參數

GitHub `dev/m2-02-wip` 核對為 `700d641`。選擇參數差異為 `6e26359`。原生 Windows Python 驗證 8 個解析案例，涵蓋預設、選擇式及拒絕任意 pytest 選項。

| WSL Docker 指令（共用前綴 `python3 -B scripts/testing/run_index_e2e_isolated.py`） | 實測 |
|---|---|
| `-k independent_supervisor_reaps_inert_docker_create_after_broker_death` | exit 0，1 passed、6 deselected，標註局部 |
| `-k m2_no_case_should_match_38a590` | exit 5，7 deselected，未吞掉零案例的失敗 |
| 無參數 | exit 0，7 passed，標註完整 |

已審查 runner 的固定 pytest 檔案、參數界線、局部標註、回傳碼及外層清理。使用獨立暫存索引重建 `6e26359` 的單檔差異，執行 repo 的 pre-commit Hook，Gitleaks 8.30.1 掃描通過。此輪只驗證工具行為，正式功能仍沿用 `7fc82d0` 的適用證據。變更 runner、隔離環境或驗收契約時，重驗受影響範圍。

## 2026-11-28 正式 MinIO 下載的強制清理

- WSL 合成子程序持有原 `multiprocessing.Value` 共享鎖時被 SIGKILL，父程序有界取鎖逾時，重現舊 `discard()` 可無限等待的條件。改用子程序單寫的 `RawValue`，父程序確認退出後讀取／清零。清理不明即保留強參照，阻止緩衝區重用與本程序新下載，拒絕採納結果。
- Windows Broker 單元 11 項通過；WSL Launcher 的 `MinioFetchHandleTests` 6 項通過，包含真實 SIGKILL 後清零與未確認退出時保留所有權。加強後的強殺案例另執行單項通過；只在獨立測試程序替換回同步 Value 時，同一案例按預期超過 8 秒上限並失敗，未修改工作樹。
- WSL `python3 -B scripts/testing/run_index_e2e_isolated.py -k 'upload_fetch_networkless_parse_writer or in_flight_revocation'` 為 2 passed、5 deselected。這次只重驗受影響的成功下載及在途回收，不重跑未受影響案例；選擇參數的 7 項完整測試發生在此修正前。

## 正式 MinIO 啟動授權

- WSL `python3 -B scripts/testing/run_index_e2e_isolated.py -k 'upload_fetch_networkless_parse_writer or fetch_revocation_after_ready or in_flight_revocation'` 為 **3 passed、5 deselected**。包含真 MinIO 下載與寫回、真 PostgreSQL 剛 READY 即撤權時子程序啟動環境及參數無憑證、零 TCP 連線、取消租約且無活躍 permit，以及既有在途 Parser 回收。
- Windows Broker 單元 **11 項通過**；下載通道新單元 **5 項通過**，涵蓋重複鍵、錯 challenge、無效長度／型別、EOF、時鐘逾時、送出失敗不重送、讀取器建構失敗與清理未知保留。既有 Launcher 單元先前 **25 通過、1 Linux 專用略過**，僅重驗受後續差異影響的案例。
- 正向案例曾因 WSL 隔離輸入的原生套件和系統版本混用失敗，改為使用同一可信安裝目錄後通過。暫時診斷已移除。未以此證明父程序永久失聯、Docker 未終結請求或正式 Worker 已通過。
