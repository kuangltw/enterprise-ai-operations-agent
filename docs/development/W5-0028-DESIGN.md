# W5-0028 候選查詢改為沿佇列逐筆驗權（設計 v2）

- 狀態：**已實作（Migration 0028），驗收 CONDITIONAL PASS（2026-12-26）**；[證據](TEST_EVIDENCE.md#2026-12-26-w5-0028-候選查詢沿佇列逐筆驗權綁定程式快照-26b395d)、[實作審查](../reviews/w5-0028/IMPLEMENTATION_REVIEW_LOG.md)。設計審查 CONDITIONAL PASS（architect、security 各 1 輪，同模型獨立審查，備援），v2 已納入全部發現，[紀錄](../reviews/w5-0028/DESIGN_REVIEW_LOG.md)。使用者 2026-12-26 核准採用[問題文件](issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)的選項 A（設計提案 P10）。
- 範圍：新增 Migration 0028，只改寫 `vector_index.list_initial_candidates` 的函式本體。不改資料表、索引、觸發器、授權、Registrar 程式與輪詢頻率。

## 1. 問題與驗收

Migration 0025 的查詢是「佇列 JOIN 九張授權相關資料表後 `ORDER BY 佇列時間 LIMIT`」的單一語句。規劃器沒有沿佇列索引依序取列，而是先算出所有符合的列再排序，成本為 O(佇列)；計畫還會隨統計資訊改變。實測待登錄 100 萬筆時取第一頁 20.3 秒（讀取約 2,804 萬頁），超過 Registrar 的 5 秒逾時；2 萬筆時讀取 46 萬頁。

驗收（沿用 2026-12-26 量測方法，全部以最終快照執行）：

1. 待登錄 100 萬筆回填後，取第一頁的每個樣本都低於 5 秒，讀取頁數不超過 1 萬頁；佇列統計更新前後都要成立。
2. 取第一頁的讀取頁數不隨佇列大小成長（小量回歸測試：兩種佇列大小比較）。
3. completed 10 萬／50 萬／100 萬筆的空掃描與少量待登錄成本維持不隨存量成長。
4. 既有候選查詢功能測試（授權矩陣、分頁、租戶限定、閉包檢查、回填、與 0024 參考查詢等價）全部通過。行為斷言不修改；只允許修改三處與版本、函式形狀有關的斷言：`test_m2_05_candidates_postgres.py` 與 `test_m2_05_queue_postgres.py` 的 head 版本號、前者的 `RETURN QUERY` 出現 4 次（改為游標版的事實）。

驗收 1、2 的量測方式（審查 architect F3）：

- 同一連線連續呼叫至少 10 次（Registrar 是長連線，第 6 次起可能改用通用計畫）。
- 涵蓋全庫第一頁、帶游標的下一頁、限定租戶的第一頁。
- 除共享緩衝頁數外，暫存檔讀寫必須為 0（游標若退化成排序整個佇列，排序可能不計入共享頁數）。

失效列量測（審查 architect F2、security F1；量測並記錄，不是通過門檻）：

- 佇列前端連續 1 萬／5 萬／10 萬筆授權已失效的列，量取第一頁的耗時與讀取頁數，換算 5 秒內可走過的失效列數。
- 結果寫入問題文件與部署限制。**量測完成並寫成部署限制之前，不得宣稱資料量上限已解除。**

## 2. 風險分流

- 強制條件命中：高風險 Migration、授權查詢（SECURITY DEFINER）、租戶隔離。加分：修改 Migration（+2）。
- 所需審查：architect（Migration、成本模型、交易語意）與 security-reviewer（授權等價、閉包、資訊外洩）各自獨立審查設計，再審查實作差異。Codex 無可用終端時依全域規則由 Claude 唯讀備援執行，標示「同模型獨立審查（備援）」。

## 3. 選項

| 選項 | 做法 | 評估 |
|---|---|---|
| A1（採用） | plpgsql 以游標沿佇列索引依序取列，每列以主鍵等式執行一次授權檢查，通過即回傳，回傳滿 `p_limit` 即停 | 每列的授權檢查都是唯一鍵查找，計畫不依賴統計資訊；成本 = 走過的佇列列數 × 每列固定成本 |
| A2 | 單一語句，佇列子查詢加 `LATERAL (… LIMIT 1)` | 仍由規劃器決定外層是否先排序整個佇列；無法逐列控制 |
| A3 | 以每批 N 列的 CTE 分批 JOIN | 每列成本較低，但批內的 JOIN 計畫仍依賴統計資訊 |
| B | 0025 語句加 `join_collapse_limit = 1` 等規劃參數 | 只是引導規劃器，不保證；參數會留在呼叫端交易 |

## 4. 設計

### 4.1 函式本體

簽章、回傳欄位、擁有者、`SECURITY DEFINER`、`search_path`、授權（只給 `agent_runtime`）全部不變。以下各段**逐字沿用 0025**：參數檢查、呼叫者閉包檢查、共享 advisory lock `1201201`、`hybrid_v1` 模型檢查、函式開頭兩個 `SET LOCAL` 逾時。

只替換最後的四個 `RETURN QUERY`：

```sql
-- 宣告。名稱不得與任何資料表別名相同：沿用的閉包檢查使用別名 r、c、n、a、pr，
-- 而 #variable_conflict use_column 會把撞名的引用靜默解析成資料表欄位。
v_cur refcursor;  v_q record;  v_n integer := 0;

-- 依 2x2（是否限定租戶 × 是否有游標）開啟四個靜態游標之一；皆無 OR、無動態 SQL。
OPEN v_cur FOR
  SELECT q.tenant_id, q.source_parse_job_id, q.parse_created_at
  FROM vector_index.initial_candidate_queue q
  [WHERE q.tenant_id = p_tenant_id]
  [AND (q.parse_created_at, q.source_parse_job_id) > (p_after_created_at, p_after_job_id)]
  ORDER BY q.parse_created_at, q.source_parse_job_id;

LOOP
  FETCH v_cur INTO v_q;
  EXIT WHEN NOT FOUND;
  IF EXISTS (<0025 的授權查詢，改以這一列的鍵值限定>) THEN
    tenant_id := v_q.tenant_id; source_parse_job_id := v_q.source_parse_job_id; parse_created_at := v_q.parse_created_at;
    RETURN NEXT;
    v_n := v_n + 1;
    EXIT WHEN v_n >= p_limit;
  END IF;
END LOOP;
CLOSE v_cur;
```

實作條件（審查 security 條件清單，實作審查逐項核對）：

1. 逐列檢查是**單一** `EXISTS` 語句，JOIN 與條件與 0025 第 306～327 行逐字相同，只把佇列換成 `v_q` 的三欄等式；四個分支共用同一段。JOIN 的書寫順序以 `dij` 起頭並維持不變（關聯數超過 `join_collapse_limit`，會部分依書寫順序連接）。
2. 鍵值只以 `v_q.欄位` 引用；保留 `#variable_conflict use_column`。
3. 必須用 `OPEN`／`FETCH`，不得改成 `FOR … IN SELECT`：plpgsql 只對 `OPEN` 的游標以快速取得前段資料來規劃。
4. 游標不指定名稱；迴圈內不得 `RETURN`、函式內不得有 `EXCEPTION` 區塊；`CLOSE` 無條件執行。函式返回後呼叫者的交易不得留下開啟的游標（游標走訪的是未經驗權的佇列列）。
5. 游標查詢是四個靜態語句，無 `EXECUTE`、無 OR；租戶分支必須有 `q.tenant_id = p_tenant_id`。
6. `pg_catalog` 以外的物件一律寫 Schema 限定名。
7. 不新增帶列值的 `RAISE`；錯誤碼與訊息與 0025 相同。
8. 參數檢查、閉包檢查、advisory lock、模型檢查逐字沿用，順序不變（閉包檢查仍在取鎖之前）。

每列的授權檢查是 0025 語句去掉佇列後的同一組 JOIN 與條件，起點改為（`v_q` 即上方游標取出的列）：

```sql
FROM public.document_index_jobs dij
JOIN index_auth_grant.accepted ag ON …（同 0025）
…（users、tenants、memberships、documents、document_user_acl、document_versions 同 0025）
WHERE (dij.tenant_id, dij.id, dij.created_at) = (v_q.tenant_id, v_q.source_parse_job_id, v_q.parse_created_at)
  AND dij.status = 'completed' AND dij.completion_hash IS NOT NULL
  AND EXISTS (document_storage_keys …同 0025) AND EXISTS (upload_recovery.attempts …同 0025)
  AND NOT EXISTS (vector_index.grants …同 0025)
```

### 4.2 語意等價

- **回傳集合與順序**（資料靜止時）：0025 回傳「佇列中通過授權條件的列，依 `(parse_created_at, source_parse_job_id)` 排序的前 `p_limit` 筆」。新版依同一順序走訪佇列、以同一組條件逐列判斷、取前 `p_limit` 筆，結果相同。0025 回傳的是 `dij` 的三個欄位，與佇列三個欄位由 JOIN 等式保證相等，新版回傳佇列列的值。
- **不設掃描上限**：若加上「最多走訪 N 列」的上限，回傳筆數會少於 `p_limit` 而 Registrar 以「不足一頁」判定掃描結束（`run_once`），上限之後的合法工作會被永久擋住。因此不設上限，保持與 0025 相同的契約；總耗時仍受呼叫端 5 秒 `statement_timeout` 限制（整個函式呼叫是呼叫端的一個語句）。
- **快照**：函式為 VOLATILE、交易為 READ COMMITTED，游標使用開啟時的快照，每列的授權檢查使用較新的快照。並行之下與 0025 不是逐筆相同：可能少回傳（檢查時已登錄或撤權），也可能多回傳（游標開啟後才變成合格）。回傳的每一列在檢查當下一定通過整組條件；游標開啟後才入列的工作，兩版都要下一輪才看得到。函式結果原本就只是提示，權威檢查仍在 `accept_initial`（既有不變條件）。
- **逾時時不回傳部分結果**：`RETURN NEXT` 的結果在函式結束時才整批交回，逾時則整個呼叫以 57014 失敗。
- **不變條件維持**：唯讀、不取列鎖、只取共享 advisory lock；只回傳三個識別欄位；`NOT EXISTS grants` 不以 model hash 限定；無動態 SQL。

### 4.3 成本模型

- 成本 = 走訪的佇列列數 ×（一次索引取列 ＋ 一次以唯一鍵驅動的授權檢查）。合法工作居多時，走訪列數約等於 `p_limit`。
- 游標以 plpgsql 的 `OPEN … FOR` 開啟，規劃器以取得前段資料（`cursor_tuple_fraction`，預設前 10%）為目標，佇列排序與既有索引 `idx_initial_candidate_queue_created`／`idx_initial_candidate_queue_tenant_created` 完全相符。最壞情況（規劃器選擇排序整個佇列）成本為對單一窄表排序一次，不再乘上九張表的 JOIN。是否如預期由驗收 1 的「統計更新前後」兩次量測確認。
- **未解決（既有提案 P1 的範圍）**：授權已失效、永遠不會登錄的列若連續堆在佇列前端，每次呼叫都要走過它們，Registrar 的游標也跨不過去；超過 5 秒可走過的量時，每次掃描都逾時，而且全庫掃描下一個租戶的失效列會擋住所有租戶。
  - 這類列怎麼來：成員被改角色、移除或停用，文件被刪除等，會讓該成員「已上傳、尚未登錄」的工作一次全部失效而留在佇列。大量存量、從未啟用 Registrar 的部署最容易累積。
  - 0025 有同樣的限制（其設計的成本模型已載明），但逐列檢查的每列成本可能高於 0025 走到好計畫時的成本。
  - 本工作包不新增清除機制：依 §1 量出門檻，寫成部署限制並附查核 SQL。成本的正確說法是「與走訪列數成正比，不依賴統計資訊」，不是「有固定上限」。

### 4.4 Migration 0028

沿用 0018–0027 的排空維護視窗單交易模式，`.py` 禁止 offline 與降版。

1. Preflight：逾時設定、全域 advisory lock `1201201`、隔離等級／replication role／superuser／無 prepared xact／無其他 client backend、`current_user` 與 `agent_vector_owner` 無 `pg_default_acl`、0025 的佇列表與函式存在（防止跳版）。**不使用 `LOCK TABLE … NOWAIT`**：只替換函式，不需要表鎖，也避免 0025 與 autovacuum 的鎖衝突。
2. `CREATE OR REPLACE FUNCTION`（簽章不變，保留 oid、擁有者與既有授權），之後明確重設擁有者、`REVOKE … FROM PUBLIC, agent_vector_worker`、`GRANT EXECUTE … TO agent_runtime`。
3. Postflight：0025 的全部檢查（函式唯一、擁有者、`prosecdef`、`proconfig`、授權白名單、27 筆受保護物件、`agent_runtime` 零權限閉包、無 `pg_default_acl`），加上函式本體含新版標記、`NOT proisstrict`、`provolatile = 'v'`（`CREATE OR REPLACE` 會把沒寫出的屬性重設為預設值）。

Preflight 另以「函式本體已含 0028 標記即中止」防止重套。**不在 Migration 內執行 `ANALYZE`**（v1 原有）：它會對佇列取鎖到交易結束而與 autovacuum 互斥，重現本設計想避開的鎖衝突；驗收 1 已要求有無統計都成立，autovacuum 之後也會自行分析。

### 4.5 不做

- 不新增掃描上限（含可續掃位置的回傳契約）、清除失效列、佇列索引、函式層級的規劃參數、依租戶分開的排程或監控指標；這些若量測顯示必要，另列提案。
- 不改 Registrar、輪詢頻率與 0025 既有物件。

## 5. 測試（TDD，先紅後綠）

1. **紅**：新增小量回歸測試（一般回歸內執行）。兩種佇列大小（例如 500 與 2,500 筆待登錄），以 Registrar 登入執行 `EXPLAIN (ANALYZE, BUFFERS) SELECT … FROM vector_index.list_initial_candidates(…)`，第一頁的讀取頁數不得隨佇列大小成長。在 0025 上應失敗。
2. **紅**：Migration 0028 的結構測試：函式唯一、擁有者、授權、`proconfig`、版本為 0028。
3. **綠**：實作 0028 後上述測試通過，既有 M2-05／W5-0025 測試不改斷言全部通過。
4. 量測測試的 `_explain` 改為對函式呼叫本身量測（原本擷取 0025 的語句文字），並依 §1 的量測方式擴充；新增失效列量測。
5. 游標不殘留：以 Registrar 登入在同一交易呼叫後 `pg_cursors` 為 0 筆（取滿與取不滿兩種情況）。
6. 受保護清單一致性測試（`test_m2_05_registrar_unit.py`）加上 0028 的兩份清單。
7. 完整驗收：一般回歸、`alembic upgrade head` 後的全部測試（CI 設定）、M3 升級檢查、回填 100 萬筆與空掃描 10 萬／50 萬／100 萬筆量測。

## 6. 文件同步清單

- `docs/database/SCHEMA.md`（函式說明與最新版本）、`docs/development/GETTING_STARTED.md`（版本號、啟用前確認事項與失效列查核 SQL）。
- 問題文件 `issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md` 的狀態與量測結果；README、ACCEPTANCE 的資料量上限敘述（依量測結果改寫，不逕行刪除）。
- `W5-0025-DESIGN.md` 提案 P10：註明已由 0028 實作，其中「限制單次掃描列數」未採用（理由見 §4.2）。
- TEST_EVIDENCE、PROGRESS、CURRENT_STATE。

## 7. 設計審查結論（v1 → v2）

| 問題 | 結論 |
|---|---|
| 等價論證 | 資料靜止時回傳集合與順序相同；並行之下可能多或少回傳，回傳的列在檢查當下一定合格（§4.2 已改寫） |
| 較新快照是否弱化授權 | 沒有；前提是逐列檢查維持單一語句 |
| 不設掃描上限 | 正確；設上限會讓上限後方的合法工作被擋住。失效列堆積的門檻要量測並寫成部署限制 |
| 不取表鎖、`CREATE OR REPLACE` | 安全；Postflight 補 `proisstrict`、`provolatile` 與防重套 |
| SECURITY DEFINER 下的新風險 | 兩項要守住：變數不得與資料表別名同名、游標必須關閉 |
