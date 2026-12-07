# M2-05 實作紀錄（決策、測試證據、流程偏差與待辦）

- 工作分支：`dev/m2-05`；設計依據：[M2-05-DESIGN.md](../../development/M2-05-DESIGN.md) v3.1（第 3 輪 PASS，見 [DESIGN_REVIEW_LOG.md](DESIGN_REVIEW_LOG.md) §8）。
- 授權：使用者於 2026-12-07 授權主代理持續推進至完成，或週額度剩 ≤41% 時停止；本地 commit 由主代理自行決定。過程需留下審查紀錄、報告與決策，供事後檢討。

## 1. M2-05-1 Migration 與登錄核心

### 1.1 分工

| 角色 | 執行者 | 產出 |
|---|---|---|
| 主代理 | Claude Code（Opus 5.5） | 派工、整合測試 `test_m2_05_registrar_postgres.py`、突變紅燈驗證、紀錄 |
| implementer A | Claude 子代理（Sonnet 5.5） | `0024_vector_initial_candidates.{py,sql}`、`test_m2_05_candidates_postgres.py`、`scripts/testing/run_m2_05_postgres_isolated.py` |
| implementer B | Claude 子代理（Sonnet 5.5） | `src/vector_job_registrar.py`、`test_m2_05_registrar_unit.py` |

兩位實作者寫入的檔案互不重疊，且皆未 commit。

### 1.2 流程偏差：測試非先行（TDD）

- **事實**：M2-05-1 派工時沒有要求 TDD。兩位實作者都是程式與測試一起寫，主代理補的整合測試也是首跑即綠燈，因此**沒有紅燈證據**。
- **使用者指示（2026-12-07）**：依 `agent-skills`（`using-agent-skills`）流程使用技能並遵守 TDD；派工時要求子代理先讀 `using-agent-skills`。M2-05-2 起改為紅燈→綠燈→重構，回報須附紅燈的失敗輸出。
- **補救**：用突變補紅燈證據，也就是故意把關鍵行為改壞，確認測試會失敗，事後還原並以內容比對確認一致。

| 突變 | 對象 | 結果 |
|---|---|---|
| M1 request_key 命名空間改版 | Registrar | 紅燈（2 failed） |
| M2 不檢查 `pool.echo` | Registrar | 紅燈（1 failed） |
| M3 `TENANT_ID` 空字串視為未設 | Registrar | 紅燈（1 failed） |
| M4 `55P03` 不歸為鎖逾時 | Registrar | 紅燈（3 failed） |
| M5 `DBAPIError` 子類不歸單筆暫時性 | Registrar | 紅燈（3 failed） |
| S1 已有授權仍列為候選 | 0024 SQL | 紅燈（`assert [...] == []`） |
| S2 閉包檢查漏掉 retired View | 0024 SQL | 紅燈（`DID NOT RAISE`） |
| S3 不強制 `hybrid_v1` | 0024 SQL | **綠燈：測試沒抓到**。缺少 active `dense_v1` 案例，於 M2-05-2 以 P4 的紅燈測試補上 |

S1～S3 在同一次隔離執行中同時套用，共 3 failed、38 passed；結束後 SQL 檔的位元組比對與原檔一致。

### 1.3 測試結果（候選版本，SHA-256 固定於審查任務）

- `python scripts/testing/run_m2_05_postgres_isolated.py`（PostgreSQL 16 一次性容器，先升到 0023 建立存量資料，再升到 0024）：seed 階段 1 passed；主階段 **41 passed, 0 skipped**，結束碼 0。
- `pytest tests/test_m2_05_registrar_unit.py`（Windows 本機）：**123 passed, 2 skipped**。
  - skipped 原因：Windows 沒有建立 symlink 的權限，改以 monkeypatch 覆蓋這條分支；Windows 沒有 `O_NOFOLLOW`，POSIX 分支要在 Linux 補驗，見待辦 W1。
- 完整預設套件在 Windows 本機有既有失敗（`fcntl` 缺模組、未設 `DATABASE_URL`），排除 M2-05 測試檔後失敗數不變，與本次無關。完整基準要在 Linux 或 CI 取得，見待辦 W2。

### 1.4 實作決策與偏離（待審查判定）

| 編號 | 內容 | 理由 |
|---|---|---|
| I1 | `_assert_safe_engine` 允許 `echo`／`pool.echo` 為 `None` | SQLAlchemy 2.1.8 未設定時就是 `None`（等同關閉）；`True` 與 `"debug"` 仍會被拒；`build_registrar_engine` 也明確傳入 `False` |
| I2 | 0024 先檢查參數（22023），再檢查閉包（42501） | 與既有 `accept_internal` 的順序一致；沒有 EXECUTE 權限的呼叫者，仍會先被 PostgreSQL 的權限檢查擋下 |
| I3 | 函式內的 `SET LOCAL` 逾時會延續到呼叫者的交易結束 | 符合設計與既有模式；Registrar 的掃描使用獨立交易，因此不受影響 |
| I4 | 孤兒列以超級使用者直接 INSERT 模擬 | `accepted` 有 FK 與保護 trigger，無法用合法流程造出孤兒列 |
| I5 | 設計 v3 提到的 `storage_key_state` 在現行 schema 不存在 | 測試改用 `upload_operation` 當作白名單以外的欄位；檢查本身由 `pg_attribute` 動態取得欄位，不受欄名影響 |
| I6 | 單元測試只用 stub 驗證 `run_once` 控制流程，實際行為由主代理的 PG 整合測試驗證 | 經真實資料庫驗證 `verify_ready`、`run_once` 登錄 2 筆並收斂、未登錄模型與超級使用者登入都會被拒 |

### 1.5 待辦（不阻斷）

- **W1**：Manifest 的 POSIX 分支（`O_NOFOLLOW`）要在 Linux 實跑，M2-05-2 時在隔離容器內執行單元測試補驗。
- **W2**：完整預設套件在 Linux 的無失敗基準。M2-05-3 最終驗收時在隔離容器內執行。
- **W3**：隔離腳本失敗時，`CalledProcessError` 會把含拋棄式隨機密碼的 docker 指令印到輸出。嚴重度待資安審查判定。

### 1.6 實作後差異審查（Claude 唯讀備援，同模型獨立審查（備援），Opus 5.5）

- 候選版本：7 個未提交的新檔，以 SHA-256 固定。兩位審查者在開始與結束時都核對 7/7 OK，HEAD 為 `8b44efe`。
- 兩位審查者都回報：`agent-skills:using-agent-skills` 被權限規則擋下（Skill execution blocked by permission rules），只改載入 `code-review-and-quality`／`security-and-hardening`。這件事會回報給使用者，主代理不自行修改權限設定。

| 角色 | 首審結論 | P0/P1/P2/P3 |
|---|---|---|
| `architect` | FAIL（只差驗收證據，程式碼本身沒有 P0～P2） | 0 / 0 / 1（D1） / 6（D2～D7） |
| `security-auditor` | PASS | 0 / 0 / 0 / 2（S01、S02），另有疑慮 5 項 |

三項已知偏離（I1 `echo` 為 None、I3 `SET LOCAL` 延續到交易結束、I2 參數檢查先於閉包檢查）經 architect 判定全部可以接受。

### 1.7 缺陷處置（TDD）

| 編號 | 處置 | 紅燈與綠燈證據 |
|---|---|---|
| D1（P2）POSIX manifest 分支沒有在 Linux 實跑 | 隔離腳本改成先在 Linux 容器內跑單元測試 | Linux 單元測試 **128 passed，0 skipped**；seed 1 passed；PG 主階段 41 passed；結束碼 0 |
| D2（P3）洩漏斷言恆真 | 測試改用 `_SecretOrig`，讓秘密字串真的出現在例外內容中 | 突變（在日誌寫入 `str(exc)`）後測試失敗；還原後檔案比對一致 |
| S02（P3）INFO 等級會記錄 SQL 文字 | `_assert_safe_engine` 從 INFO 起就拒絕 | 先新增 3 個測試確認紅燈（3 failed），修正後轉綠（126 passed） |
| S01（P3）docker argv 含密碼 | 密碼改放在 docker CLI 的環境變數中，argv 只帶變數名 | 靜態確認 argv 不再出現 `pg_pass`；完整執行成功 |
| D4（P3）以位置取 `row[2]` | 改用 `row.outcome` 具名存取 | 屬重構；PG 整合測試 41 passed 保護 |
| D5（P3）TODO 工作包標錯 | `run_forever` 改標 M2-05-2，CLI 標 M2-05-3；並註明 CLI 須把 sqlalchemy logger 設為 WARNING | 純註解 |

### 1.7.1 architect 差異複驗：PASS（同模型獨立審查（備援））

- D1、D2、D4、D5 皆 VERIFIED；S01、S02 的修正沒有新增 P0～P2；D3、D6、D7 維持 P3 待辦。
- 複驗時的候選雜湊（SHA-256）：

| 檔案 | SHA-256 |
|---|---|
| `0024_vector_initial_candidates.py` | `3a16423d…f546eac` |
| `0024_vector_initial_candidates.sql` | `9b9dea8e…62be0203` |
| `vector_job_registrar.py` | `a89e4ddc…5d873fed` |
| `test_m2_05_candidates_postgres.py` | `f9547c55…adb9a2b9` |
| `test_m2_05_registrar_postgres.py` | `03c1098b…5f148884` |
| `test_m2_05_registrar_unit.py` | `f4de63c1…8459210d` |
| `run_m2_05_postgres_isolated.py` | `5aa623d1…8904254` |

- **證據對應最終版本**：審查者對日誌開頭兩個雜湊提出疑問，查證後是 docker `network create` 與 `run -d` 印出的網路 ID 和容器 ID。所有候選檔案最後修改於 12:55:24 之前，日誌寫完時間為 12:55:44；隔離執行是在最後一次修改之後才啟動，因此測試的是最終版本。
- 證據：原始日誌 `docs/reviews/m2-05/evidence/m2-05-1-isolated-run.log` 只保留在本機（`.gitignore` 排除 `*.log`，依專案規則不提交 Log），已確認不含密碼。關鍵輸出摘錄：
  ```text
  128 passed in 0.49s                       # Linux 單元測試，0 skipped
  1 passed, 38 deselected in 0.36s          # seed（0023 存量資料）
  Running upgrade 0023_m2_04_hybrid_and_search -> 0024_vector_initial_candidates
  41 passed, 1 deselected in 7.02s          # PG 主階段
  ```
  - 指令：`python scripts/testing/run_m2_05_postgres_isolated.py`
  - 環境：Docker Engine 29.9.3、`postgres:16-alpine`、`python:3.12-slim`
  - 結束碼 0；單元測試 128 passed，0 skipped；seed 1 passed；PG 主階段 41 passed
  - 提交後對應的 commit 見 PROGRESS 與 CURRENT_STATE 的紀錄

### 1.8 待辦（不阻斷，後續處理）

| 編號 | 內容 | 預定處理 |
|---|---|---|
| W1 | ~~POSIX manifest 分支在 Linux 補驗~~ | 已由 D1 關閉 |
| W2 | 完整預設套件在 Linux 的無失敗基準 | M2-05-3 最終驗收 |
| W3 | ~~隔離腳本 argv 含密碼~~ | 已由 S01 關閉；既有的 `run_vector_e2e_isolated.py` 等腳本有同樣寫法，另列 W10 |
| W4（D3） | 掃描交易加 `SET TRANSACTION READ ONLY` 作縱深防禦 | M2-05-2，先寫測試 |
| W5（D6） | 候選查詢在百萬級 completed 存量時為 O(N)，可能觸發 57014 而無限退避 | 部署前以預期資料量執行 `EXPLAIN (ANALYZE, BUFFERS)`；資料量需專案負責人提供 |
| W6（D7） | 函式內的 `SET LOCAL statement_timeout` 對當次呼叫不生效；實際上限來自連線層設定 | M2-05-2 補函式註解 |
| W7（資安疑慮 1） | 受保護物件用 `JOIN (VALUES …)` 比對，物件不存在時會被靜默略過 | Postflight 加「解析物件數 = 26」斷言；0023 `scope()` 有同樣問題，列為跨 Migration 強化項目 |
| W8（資安疑慮 2） | 共享 advisory lock 在閉包檢查之前就取得 | M2-05-2 改到閉包檢查之後（需新的 Migration 或在 0024 定版前調整，屆時評估） |
| W9（資安疑慮 3～5） | POSIX manifest 未加 `O_NONBLOCK`（遇到 FIFO 會卡住）；`pg_monitor`／`pg_signal_backend` 不在禁止清單；`sslmode` 未強制 | 設計層與部署審查（M2-05-3） |
| W10 | 既有隔離腳本的 argv 也含拋棄式密碼 | 獨立衛生改善，不屬 M2-05 範圍 |
| W11 | 角色閉包尚無完整矩陣測試；「不強制 `hybrid_v1`」的突變未被抓到 | M2-05-2 的 P2（完整）、P4，先寫紅燈測試 |

## 2. M2-05-2 冪等、狀態機、失敗與隔離

### 2.1 流程與分工

- 依使用者指示照 TDD（`agent-skills:test-driven-development`）：新行為先寫測試確認紅燈，再實作轉綠；對已實作行為新增的測試，以突變確認有鑑別力。
- 派工時要求子代理載入 `using-agent-skills`，但被全域設定 `deny: Skill(agent-skills:using-agent-skills)` 擋下。使用者於 2026-12-07 決定**維持 deny**，之後派工改為直接指定要載入的技能。
- 修改 0024 的決策：0024 尚未合併也未部署，在同一功能分支修改不違反「不修改已套用版本」的規則；合併到 `main` 之後即凍結。

| 角色 | 執行者 | 產出（commit） |
|---|---|---|
| implementer C | Claude 子代理（Sonnet 5.5） | 0024 強化與 `test_m2_05_matrix_postgres.py`（`9e7a954`） |
| implementer D | Claude 子代理（Sonnet 5.5） | Registrar 狀態機與測試（`c89f8c7`） |
| 主代理 | Claude Code（Opus 5.5） | 合併後完整驗證、設計 §4.3 修訂、紀錄 |

### 2.2 紅燈與綠燈證據摘要

| 項目 | 紅燈 | 綠燈 |
|---|---|---|
| P4 active `dense_v1` 拒絕（關閉 W11 缺口） | 移除 hybrid 條件後 `DID NOT RAISE` | 通過 |
| W7 Postflight 物件數 | 6 個測試失敗：改名後 Postflight 直接通過，沒有攔下 | 通過 |
| W8 鎖序 | 被拒呼叫者得到 `('55P03', 2.009)`，期望 42501 且 1 秒內 | 通過；原本的 `pg_locks` 斷言不可行（錯誤時 PostgreSQL 會立即釋放鎖），改為驗證可觀察行為 |
| P2 完整閉包（92 項） | 屬特徵化測試，首跑即綠；中和閉包 `EXISTS` 後 69 項失敗，其餘 23 項由其他獨立檢查擋下 | 通過 |
| Q1 跨輪游標 | 4 輪後第 502 筆仍未登錄 | 2 輪內登錄 |
| W4 唯讀掃描 | `['off'] == {'on'}` | 通過 |
| `run_forever` | 尚未實作，9 個測試失敗 | 通過 |
| U3／U4／P7／P8 | 已實作，以突變驗證：計數歸零、上限、永久 SQLSTATE、fatal 集合、翻頁條件、stop_event、游標重置、lock_timeout 30s、`uuid4` request_key 等皆會轉紅 | 通過 |

### 2.3 合併後完整驗證（主代理）

- 執行 `python scripts/testing/run_m2_05_postgres_isolated.py`，結束碼 0。
  - Linux 單元：**188 passed，0 skipped**
  - seed：1 passed
  - PG 主階段：**164 passed**，0 skipped
- 實作者 C 先前在執行時看到 2 個失敗，原因是當時 Registrar 檔案正由另一位實作者修改；合併後的最終版本已不再出現。

### 2.4 設計變更

- 設計 §4.3 新增「跨輪游標」（Q1）：本輪因達到批數上限而結束時，游標保留到下一輪；其他情況重置。
- 已知限制：排在最前面、持續 `55P03` 的候選會因「連續 3 筆提早退避」而重置游標，屬於既定的退避語意。

### 2.5 新增待辦

- **W12**：P8 的「≤3 秒」是牆鐘時間斷言，實測約 2 秒多；在很慢的 CI 上可能偶發失敗，若出現再放寬餘裕並記錄。
- **W13**：`vector_index.jobs` 有保護 trigger，P4「各種 job 狀態的既有 grant 不入列」只測了 pending；其他狀態需要經由正式 Worker 流程產生，留待 E 系列全鏈測試涵蓋。

### 2.6 實作後差異審查

- 審查基準：`e90ee6e..a5e1d48`。兩個角色都是 Claude 唯讀備援（Opus 5.5），標示為「同模型獨立審查（備援）」，未參與實作。

| 角色 | 結論 | P0～P2 | P3 |
|---|---|---|---|
| architect | **PASS** | 0 | 5（D01～D05） |
| security-reviewer | **PASS** | 0 | 3（D01～D03） |

- 兩位審查者都確認的事項：
  - Q1 跨輪游標：只在批數耗盡時保存游標，例外發生時預設重置。
  - `run_forever` 的退避與 dispose 符合設計。
  - W4 唯讀掃描、W7 計數斷言正確。
  - W8 取鎖前只讀系統目錄，與 §5.2 鎖序相容，沒有新的死鎖路徑；被拒呼叫者不排隊等鎖，也不會因此得到額外資訊。
  - P4、P6、P7、P8 的斷言有效。

### 2.7 P3 處置（主代理以 TDD 修正）

| 缺陷 | 處置 | 紅燈與綠燈 |
|---|---|---|
| 資安 D01：掃描交易沒有每交易 `statement_timeout` | `_scan` 在 `READ ONLY` 之後設定 `lock_timeout` 與 `statement_timeout`；設計 §2.2 改寫為「函式內設定不生效，由呼叫端保證」 | 新增單元測試，修正前失敗、修正後通過 |
| 架構 D04：`max_drain_batches` 沒有驗證 | 建構時要求整數且介於 1 到 1000，否則丟 `UnsafeWorkerConfiguration` | 0、-1、1001 三個案例修正前失敗、修正後通過 |
| 架構 D02、資安 D03：0024 三份受保護清單手寫、彼此沒有比對 | 新增靜態測試：解析 0024 中三段 VALUES，斷言各 26 筆且等於 `PROTECTED_TABLES` | 三份清單各竄改一列，測試都轉紅，原狀通過。第一版解析器因行尾錨點漏抓 `) AS pt` 同一行的最後一列，在完整重跑時被發現並修正；修正前那次突變的紅燈不算證據，已重做 |
| 資安 D02：遞移閉包沒有測試 | 新增 2 個案例：中間 NOLOGIN 角色帶 CREATEROLE，以及對 `agent_runtime` 帶 ADMIN OPTION，再授給 registrar，應得到 42501 | 把閉包條件改成只檢查 `session_user` 後，正好這 2 個轉紅（165 個通過），還原後通過 |
| 架構 D01：設計文字與實作不一致 | §2.2 改寫逾時說明；§4.2 訊號處理歸給 M2-05-3 CLI，並註明 `max_drain_batches` 範圍 | 文件 |
| 架構 D03：持續積壓時延遲沒有上限 | 接受，§4.3 寫明兩種只影響延遲的情況；強制重置列為待辦 W14 | 文件 |
| 架構 D05：W12 沒有涵蓋全部牆鐘斷言 | 擴大 W12（見下） | 文件 |

- 疑慮處置：
  - 架構 Q01、資安 Q1（W8 之後，閉包檢查與維護視窗之間的時間差）：接受。
    - 候選結果只是提示，`accept_initial` 會在鎖內重新驗證授權。
    - 0024 的 Preflight 要求沒有其他 client backend 連線。
    - 列為待辦 W15：若要消除，可在取鎖後再檢查一次閉包。
  - 資安 Q2（後續 Migration 若改名受保護表，函式會在執行時悄悄略過）：列為待辦 W16。後續 Migration 契約要求重建或重新驗證本函式，三份清單一致性測試是第一道防線。

### 2.8 修正後完整驗證

- `python scripts/testing/run_m2_05_postgres_isolated.py`，結束碼 0。
  - Linux 單元：**192 passed**，0 skipped
  - seed：1 passed
  - PG 主階段：**167 passed**，0 skipped
- 修正範圍只有 P3 的測試補強、逾時與參數驗證，沒有新增授權路徑，也沒有修改 SQL 語意（0024 未改）。依「備援即為主」規則，修正由主代理以上述紅綠證據關閉，不再送審；這些修正會納入 M2-05-3 最終差異的雙角色審查範圍。

### 2.9 待辦更新

- **W12（擴大）**：牆鐘時間斷言共有以下幾處，在很慢的 CI 上可能偶發失敗。若發生，改為與對照組比較的相對斷言。
  - `test_m2_05_registrar_postgres.py`：P8 外部鎖 `elapsed <= 3.0`
  - `test_m2_05_matrix_postgres.py`：P8 SQL 層 ≤3 秒、W8 對照組 `1.5 <= elapsed <= 4.0`、W8 被拒 `elapsed < 1.0`
- **W14**：持續積壓時，視需要加入「連續 N 輪保留游標後強制從頭掃」。
- **W15**：W8 閉包檢查與取鎖之間的時間差，視需要在取鎖後再檢查一次。
- **W16**：後續 Migration 改名或替換受保護物件時，必須重建或重新驗證 `list_initial_candidates`，並維持三份清單一致。

## 3. M2-05-3 部署接線與全鏈驗證

### 3.1 分工與產出

| 項目 | 執行者 | commit |
|---|---|---|
| E1／E2 全鏈測試（`test_m2_05_full_chain.py`） | 主代理 | `b271435` |
| CLI、`docker-compose.workers.yml`、`.env.example`、U5 測試 | implementer（Sonnet 5.5，TDD） | `3a4df15` |

### 3.2 TDD 與驗證證據

- **U5**
  - 紅燈：實作前 13 個測試失敗，原因是 `main` 不存在、`.env.example` 缺鍵。
  - 綠燈：開啟 `RUN_M2_05_COMPOSE_TESTS=1` 後 16 passed、0 skipped；加上 Registrar 單元測試共 206 passed。
  - 突變：分別拿掉 logger 壓低、dispose、Compose `read_only`，每一種都有對應測試轉紅。
- **容器實測（主代理）**：以 `--read-only --user 65532:65532 --cap-drop ALL --network none` 啟動實際建置的 `apps/api` 映像，執行 `python -m src.vector_job_registrar --once`。
  - CLI 正常載入並執行。
  - 連不到資料庫時只輸出 `CRITICAL … cause=OperationalError sqlstate=None` 與 `registrar_fatal cause=UnsafeWorkerConfiguration`。
  - URL 中的假密碼在輸出中出現 0 次，也沒有 traceback。
  - 探測映像已移除。
- **E1／E2**：在 WSL D 環境執行。環境由 `~/m204d/up.sh` 建立一次性容器，Migration 升級到 `0024_vector_initial_candidates`。
  - 結果：2 passed（E1 20.1 秒、E2 13.1 秒）。
  - 測試把 `Pipeline.register_vector_job` 替換為立即失敗，確保登錄只來自產品 Registrar。
  - E1 有前置斷言：解析完成後、Registrar 執行前，該版本沒有任何登錄。
  - E2 突變：讓 Registrar 忽略 `tenant_id`（第 616 行改為 `None`）後，E2 轉紅；已還原並確認與 commit 一致。
- **回歸（E2 要求）**
  - `m2_04_d_pipeline.py` 與 `main` 相同（`git diff --quiet main`）。
  - M2-04-D D1 全鏈測試 **6 passed**（同一個 D 環境，含 0024）。
- **W2 Linux 預設套件基準**：在 WSL venv 中清除整合旗標後執行。
  - 結果：**776 passed、564 skipped、0 failed**。
  - skipped 都是需要旗標才會執行的整合測試。
  - **W2 關閉。**

### 3.3 決策

- **I7**：`docker-compose.workers.yml` **不設 `restart`**。implementer 原本加了 `unless-stopped`，主代理移除。
  - 理由：致命錯誤（設定錯誤、權限撤銷、未登錄的模型）以非零碼退出就是 Fail-Closed，自動重啟只會讓它反覆嘗試。
  - 暫時性錯誤已由 `run_forever` 內部退避處理。
- **I8**：容器只支援 `MODEL_SPEC_HASH`，不注入 `MODEL_MANIFEST_PATH`，因為目前沒有掛載 manifest 的 volume 設計。程式本身仍支援 manifest。
- **I9**：`read_only`、`cap_drop`、`no-new-privileges` 是 implementer 主動加上的加固項目，主代理已實測容器能在這些限制下執行，予以採納。
- **I10**：測試的假密碼常數 `leakpass-…` 被 Gitleaks 規則 `generic-api-key` 攔下。依規則改為執行時組合字串，沒有使用 `--no-verify`。

### 3.4 待辦

- **W17**：部署時要限定單一租戶，需要由部署者以 override 覆寫 Compose 並注入 `VECTOR_REGISTRAR_TENANT_ID`；若要用 manifest，則需要另補 volume 設計。這兩項都列入部署前待辦。

### 3.5 最終差異審查（`a5e1d48..a0c69e8`）

兩個角色都是 Claude 唯讀備援（Opus 5.5），標示為「同模型獨立審查（備援）」，都沒有參與實作，審查開始時都核對過 HEAD。

| 角色 | 結論 | P0～P2 | P3 | 缺陷異動 |
|---|---|---|---|---|
| architect | **PASS** | 0 | 4（M2-05-3-D01～D04） | M2-05-2 架構 D01～D05 **VERIFIED** |
| security-reviewer | **PASS** | 0 | 1（N1） | 資安 D01～D03 修正經逐項核對成立（逾時順序、遞移閉包、解析器不會漏抓） |

### 3.6 P3 處置

| 缺陷 | 處置 | 紅燈與綠燈 |
|---|---|---|
| 資安 N1：函式庫以 `exc_info` 記錄的 ERROR 會帶出 traceback 與驅動錯誤原文 | 在 root handler 加去識別化 Filter：清除 `exc_info`／`exc_text`／`stack_info`；函式庫日誌只保留 logger 名稱、等級與例外類別名 | 修正前 stderr 含 Traceback 與標記字串，測試失敗；修正後通過 |
| 架構 D01：訊號處理常式在 `Event` 鎖內可能自鎖 | 改由輔助執行緒呼叫 `set`，並更正 docstring | 另一個執行緒持有 `_cond` 時，修正前處理常式 1 秒內沒有返回；修正後通過 |
| 架構 D02：`--once` 不處理 SIGTERM，暫時性失敗時仍回傳 0 | 在 `verify_ready` 之前安裝處理常式，並把 `stop_event` 傳給 `run_once`；提早退避時回傳 75（EX_TEMPFAIL） | 兩個測試修正前失敗、修正後通過 |
| 架構 D03：E2 全域輪次會受到殘留候選影響 | 斷言改為 `accepted >= 1` 且沒有提早退避，並在 docstring 說明原因 | 在同一個 session 中先跑 D1 再跑 E1／E2，共 8 passed；資料庫裡還有多輪執行的殘留 |
| 架構 D04：清單一致性測試依賴工作目錄，且被 PG 旗標擋住 | 移到單元測試檔，路徑改以 `__file__` 為基準 | 從 repo 根目錄或 `apps/api` 執行都通過；三份清單各改一列時都轉紅 |
| 架構 FYI：docstring 寫「由外部監管重啟」 | 改為「以非零碼退出，由部署者處理」 | 文件 |

修正提交：`8262230`（E2）、`ff5ea0d`（CLI、日誌、清單測試）。依「備援即為主」，這些修正由主代理以上表的紅燈與綠燈證據關閉。由於修正涉及訊號與並行處理，建議結案前請備援審查者對 `a0c69e8..ff5ea0d` 做一次差異複驗（待辦 W18）。

### 3.7 最終快照驗證（`ff5ea0d` 的工作樹，提交前執行）

- PG 隔離 `run_m2_05_postgres_isolated.py`：結束碼 0。
  - Linux 單元測試：193 passed
  - seed：1 passed
  - PG 主階段：166 passed，0 skipped
- Windows 單元測試加 CLI（`RUN_M2_05_COMPOSE_TESTS=1`）：212 passed，2 skipped。這 2 個是既有的 symlink 與 Windows 平台案例。
- WSL D 環境（含 0024），同一個 session：M2-04-D D1 6 項加 E1／E2，共 **8 passed**。

### 3.8 待辦與疑慮

- **W18**：請備援審查者複驗 `a0c69e8..ff5ea0d` 的 P3 修正。
- **W19**（資安 Q1）：主 Compose 的 `internal` 網路是一般 bridge，Registrar 可以對外連線。部署前改接一個 `internal: true`、只連 agent-db 的網路。
- **W20**（架構 Q01、資安 Q2）：E1／E2 建立的測試登入角色沒有 DROP，密碼寫在 DDL 中。這只用於每次重建的一次性 D 環境（`up.sh` 使用 tmpfs 與 `--rm`）；若日後改成持久環境，就要補上清理。
- **W21**：`Thread.start()` 內部仍會取 `_active_limbo_lock`，在建立執行緒的瞬間被訊號打斷時仍有極低機率卡住。若要完全不取鎖，需要改用 `signal.set_wakeup_fd` 或 self-pipe。

### 3.9 W18：P3 修正差異複驗（`a0c69e8..ff5ea0d`）

- 審查者：Claude 唯讀備援 reviewer（Opus 5.5），標示「同模型獨立審查（備援）」，沒有參與修正。
- HEAD 核對：`8868656`；`ff5ea0d` 為 HEAD 的祖先，兩者之間只有一個 docs commit。
- 結論：**PASS**，P0～P2 = 0。
- 判定：N1、D01、D02、D03、D04 全部 **VERIFIED**。
  - N1：以探測腳本實測，函式庫日誌只剩 logger 名稱、等級與類別名，本模組日誌原樣保留；重複設定日誌也不會重複掛 Filter。
  - D01：容器使用的 Python 3.12 中，`_active_limbo_lock` 是 RLock，連續收到 SIGTERM 也不會自鎖。
  - D04：未開任何旗標時實際執行並通過；import 不會把 matrix 檔的 skip 標記帶進來。
- 新開 P3：
  - **N2**：`vector_job_registrar.py:584` 的 docstring 有替換殘字。主代理已修正，與結案文件同一個 commit。
  - **N3**（待辦 **W22**）：去識別化 Filter 只掛在設定當下已存在的 root handler 上。之後新增的 handler、不往上傳播的 logger、`warnings`、`threading.excepthook` 都不會經過這個 Filter。目前程式碼中沒有這些路徑。
  - **N4**（待辦 **W23**）：訊號處理常式中的 `Thread.start()` 在資源耗盡時可能拋出 `RuntimeError`。這個例外會被 `main` 接住並回傳 1，屬於 Fail-Closed，可以接受。
