# W5-0028 候選查詢改為沿佇列逐筆驗權（設計 v1）

- 狀態：設計審查中。使用者 2026-12-26 核准採用[問題文件](issues/W5-0025-LARGE-BACKLOG-TIMEOUT.md)的選項 A（設計提案 P10）。
- 範圍：新增 Migration 0028，只改寫 `vector_index.list_initial_candidates` 的函式本體。不改資料表、索引、觸發器、授權、Registrar 程式與輪詢頻率。

## 1. 問題與驗收

Migration 0025 的查詢是「佇列 JOIN 九張授權相關資料表後 `ORDER BY 佇列時間 LIMIT`」的單一語句。規劃器沒有沿佇列索引依序取列，而是先算出所有符合的列再排序，成本為 O(佇列)；計畫還會隨統計資訊改變。實測待登錄 100 萬筆時取第一頁 20.3 秒（讀取約 2,804 萬頁），超過 Registrar 的 5 秒逾時；2 萬筆時讀取 46 萬頁。

驗收（沿用 2026-12-26 量測方法，全部以最終快照執行）：

1. 待登錄 100 萬筆回填後，取第一頁的每個樣本都低於 5 秒，讀取頁數不超過 1 萬頁；佇列統計更新前後都要成立。
2. 取第一頁的讀取頁數不隨佇列大小成長（小量回歸測試：兩種佇列大小比較）。
3. completed 10 萬／50 萬／100 萬筆的空掃描與少量待登錄成本維持不隨存量成長。
4. 既有候選查詢功能測試（授權矩陣、分頁、租戶限定、閉包檢查、回填）全部通過，不修改其斷言。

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
-- 宣告
c refcursor;  r record;  n integer := 0;

-- 依 2x2（是否限定租戶 × 是否有游標）開啟四個靜態游標之一；皆無 OR、無動態 SQL。
OPEN c FOR
  SELECT q.tenant_id, q.source_parse_job_id, q.parse_created_at
  FROM vector_index.initial_candidate_queue q
  [WHERE q.tenant_id = p_tenant_id]
  [AND (q.parse_created_at, q.source_parse_job_id) > (p_after_created_at, p_after_job_id)]
  ORDER BY q.parse_created_at, q.source_parse_job_id;

LOOP
  FETCH c INTO r;
  EXIT WHEN NOT FOUND;
  IF EXISTS (<0025 的授權查詢，改以這一列的鍵值限定>) THEN
    tenant_id := r.tenant_id; source_parse_job_id := r.source_parse_job_id; parse_created_at := r.parse_created_at;
    RETURN NEXT;
    n := n + 1;
    EXIT WHEN n >= p_limit;
  END IF;
END LOOP;
CLOSE c;
```

每列的授權檢查是 0025 語句去掉佇列後的同一組 JOIN 與條件，起點改為：

```sql
FROM public.document_index_jobs dij
JOIN index_auth_grant.accepted ag ON …（同 0025）
…（users、tenants、memberships、documents、document_user_acl、document_versions 同 0025）
WHERE (dij.tenant_id, dij.id, dij.created_at) = (r.tenant_id, r.source_parse_job_id, r.parse_created_at)
  AND dij.status = 'completed' AND dij.completion_hash IS NOT NULL
  AND EXISTS (document_storage_keys …同 0025) AND EXISTS (upload_recovery.attempts …同 0025)
  AND NOT EXISTS (vector_index.grants …同 0025)
```

### 4.2 語意等價

- **回傳集合與順序**：0025 回傳「佇列中通過授權條件的列，依 `(parse_created_at, source_parse_job_id)` 排序的前 `p_limit` 筆」。新版依同一順序走訪佇列、以同一組條件逐列判斷、取前 `p_limit` 筆，結果相同。0025 回傳的是 `dij` 的三個欄位，與佇列三個欄位由 JOIN 等式保證相等，新版回傳佇列列的值。
- **不設掃描上限**：若加上「最多走訪 N 列」的上限，回傳筆數會少於 `p_limit` 而 Registrar 以「不足一頁」判定掃描結束（`run_once`），上限之後的合法工作會被永久擋住。因此不設上限，保持與 0025 相同的契約；總耗時仍受呼叫端 5 秒 `statement_timeout` 限制（整個函式呼叫是呼叫端的一個語句）。
- **快照**：函式為 VOLATILE、交易為 READ COMMITTED，游標使用開啟時的快照，每列的授權檢查使用較新的快照。差異只會讓「游標看到、但檢查時已被登錄或撤權」的列被略過，不會回傳未通過檢查的列。函式結果原本就只是提示，權威檢查仍在 `accept_initial`（既有不變條件）。
- **不變條件維持**：唯讀、不取列鎖、只取共享 advisory lock；只回傳三個識別欄位；`NOT EXISTS grants` 不以 model hash 限定；無動態 SQL。

### 4.3 成本模型

- 成本 = 走訪的佇列列數 ×（一次索引取列 ＋ 一次以唯一鍵驅動的授權檢查）。合法工作居多時，走訪列數約等於 `p_limit`。
- 游標以 plpgsql 的 `OPEN … FOR` 開啟，規劃器以快速取得前段資料為目標，佇列排序與既有索引 `idx_initial_candidate_queue_created`／`idx_initial_candidate_queue_tenant_created` 完全相符。最壞情況（規劃器選擇排序整個佇列）成本為對單一窄表排序一次，不再乘上九張表的 JOIN。是否如預期由驗收 1 的「統計更新前後」兩次量測確認。
- **未解決（既有提案 P1 的範圍）**：授權已失效、永遠不會登錄的列若大量堆在佇列前端，每次呼叫都要走過它們。0025 有同樣的限制（設計文件成本模型已載明）。本工作包量測每列成本並記錄，不新增清除機制。

### 4.4 Migration 0028

沿用 0018–0027 的排空維護視窗單交易模式，`.py` 禁止 offline 與降版。

1. Preflight：逾時設定、全域 advisory lock `1201201`、隔離等級／replication role／superuser／無 prepared xact／無其他 client backend、`current_user` 與 `agent_vector_owner` 無 `pg_default_acl`、0025 的佇列表與函式存在（防止跳版）。**不使用 `LOCK TABLE … NOWAIT`**：只替換函式，不需要表鎖，也避免 0025 與 autovacuum 的鎖衝突。
2. `CREATE OR REPLACE FUNCTION`（簽章不變，保留 oid、擁有者與既有授權），之後明確重設擁有者、`REVOKE … FROM PUBLIC, agent_vector_worker`、`GRANT EXECUTE … TO agent_runtime`。
3. `ANALYZE vector_index.initial_candidate_queue`：0025 回填後沒有統計資訊；升級時一併補上。
4. Postflight：函式唯一（無多載）、擁有者、`prosecdef`、`proconfig`、授權白名單與 0025 的檢查相同；函式本體含新版標記（防止未替換）；無 `pg_default_acl`；`agent_runtime` 零權限閉包檢查沿用 0025。

### 4.5 不做

- 不新增掃描上限、清除失效列、佇列索引或函式層級的規劃參數；這些若量測顯示必要，另列提案。
- 不改 Registrar、輪詢頻率與 0025 既有物件。

## 5. 測試（TDD，先紅後綠）

1. **紅**：新增小量回歸測試（一般回歸內執行）。兩種佇列大小（例如 500 與 2,500 筆待登錄），以 Registrar 登入執行 `EXPLAIN (ANALYZE, BUFFERS) SELECT … FROM vector_index.list_initial_candidates(…)`，第一頁的讀取頁數不得隨佇列大小成長。在 0025 上應失敗。
2. **紅**：Migration 0028 的結構測試：函式唯一、擁有者、授權、`proconfig`、版本為 0028。
3. **綠**：實作 0028 後上述測試通過，既有 M2-05／W5-0025 測試不改斷言全部通過。
4. 量測測試的 `_explain` 改為對函式呼叫本身量測（原本擷取 0025 的語句文字）。
5. 完整驗收：一般回歸、`alembic upgrade head` 後的全部測試（CI 設定）、M3 升級檢查、回填 100 萬筆與空掃描 10 萬／50 萬／100 萬筆量測。

## 6. 請審查者回答

1. §4.2 的等價論證是否成立？有沒有 0025 會回傳而新版不會（或相反）的情況，特別是分頁游標與並行登錄／撤權之下。
2. 逐列檢查使用較新快照，是否帶來任何授權或隔離上的弱化。
3. 不設掃描上限是否正確；失效列堆積時的行為是否比 0025 更差到需要在本工作包處理。
4. Migration 不取表鎖、使用 `CREATE OR REPLACE` 是否安全；Postflight 是否足夠。
5. plpgsql 游標與 `RETURN NEXT` 在 SECURITY DEFINER 下有無資訊外洩或權限面的新風險。
