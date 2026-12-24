# W5-0025 設計審查紀錄

- **工作包**：W5-0025（以 Migration 0025 讓 `list_initial_candidates` 只看待處理工作）
- **工作分支**：`dev/w5-0025`
- **日期**：2026-12-19
- **審查標的**：[docs/development/W5-0025-DESIGN.md](../../development/W5-0025-DESIGN.md)
- **目前狀態**：v1～v3 三輪審查皆 CONDITIONAL PASS；v4 依使用者指示收斂範圍（見 §5），第 4 輪 architect、security 皆 **PASS**，設計放行；實作與差異審查完成（§7、§9），效能驗收延後

## 1. 審查總覽

| 輪次 | 標的 | 角色 | 實際代理／模型 | 權限 | 證據類型 | 結論 | P0 / P1 / P2 / P3 |
|---|---|---|---|---|---|---|---|
| 第 1 輪 | v1 `7190cda` | architect | Claude 子代理 `architect`（Claude Sonnet 5.5），同模型獨立審查（備援） | 唯讀（工具限制：Read、Grep、Glob、Bash、Skill） | STATIC | **CONDITIONAL PASS** | 0 / 1 / 4 / 1 |
| 第 1 輪 | v1 `7190cda` | security-reviewer | Claude 子代理 `security-auditor`（Claude Sonnet 5.5），同模型獨立審查（備援） | 唯讀（同上） | STATIC | **CONDITIONAL PASS** | 0 / 0 / 2 / 5 |
| 第 2 輪（DELTA） | v1 `7190cda` → v2 `5faa3a9` | architect | Claude 子代理 `architect`（Claude Opus 5.5），同模型獨立審查（備援） | 唯讀 | STATIC | **CONDITIONAL PASS**；A-F1～A-F6 全部 VERIFIED | 0 / 0 / 2 / 1 |
| 第 2 輪（DELTA） | v1 `7190cda` → v2 `5faa3a9` | security-reviewer | Claude 子代理 `security-auditor`（Claude Opus 5.5），同模型獨立審查（備援） | 唯讀（專案檔；重現腳本只寫入暫存區） | STATIC＋RUN（N1 以 PostgreSQL 16.15 拋棄式容器重現） | **CONDITIONAL PASS**；S-F1～S-F7 全部 VERIFIED | 0 / 0 / 1 / 2 |

- 第 2 輪 security 審查員為重現競態自行啟動 Docker Desktop；重現容器以 `--rm` 執行，已自動移除。

- 備援原因：Codex 停用（依全域規則「委派代理額度不足時的備援」）。實作者（主代理）未參與審查。
- 第一次派工被 Claude Code 自動模式拒絕：派工內容要求載入使用者拒絕規則中的技能 `agent-skills:using-agent-skills`。移除該要求後重派，審查範圍與內容不變。

## 2. 發現與處置

| 編號 | 嚴重度 | 摘要 | v2 處置（設計章節） |
|---|---|---|---|
| A-F1 | P1 | 永久不合格列不會出列，「O(待處理)」不成立，驗收未涵蓋 | 成本模型改為 O(待處理＋永久不合格)；驗收加不合格列情境；清除另立 W5-0026（§1、§6、§7） |
| A-F2 | P2 | 出列只限 `kind='initial'`，與 0024 `NOT EXISTS` 不分 kind 不一致 | 任何 grant 都出列；等價性測試加 rebuild-first（§4.2、§6） |
| A-F3 | P2 | 只有 UPDATE 入列觸發器，缺 `ENABLE ALWAYS` | 加 INSERT 觸發器、`WHEN` 條件、`ENABLE ALWAYS`、稽核查詢（§4.2、§4.3） |
| A-F4 | P2 | 新表未納入零權限受保護清單與數量斷言 | 清單 26 → 27，超級使用者建表後改擁有者（§4.1、§4.4） |
| A-F5 | P2 | 佇列膨脹、0024 索引不再使用 | 積極 autovacuum；刪除兩個 0024 局部索引；流失測試（§4.1、§4.5、§6） |
| A-F6 | P3 | 驗收資料集不足以證明目標 | 加不合格、流失、回填、觸發器延遲、等價性資料集（§6） |
| S-F1 | P2 | 觸發器未規定 `ENABLE ALWAYS`，漏入列沒有修復路徑 | `ENABLE ALWAYS`＋Postflight 驗證；擁有者專用修復程序；replica 情境測試（§4.2、§4.3、§6） |
| S-F2 | P2 | 新表與函式未納入閉包與 ACL 白名單 | 清單 27、`REVOKE ALL FROM PUBLIC`、`aclexplode` 白名單、變異測試（§4.1、§4.4、§6） |
| S-F3 | P3 | 出列條件與等價性；游標應以 `document_index_jobs.created_at` 為準 | 不限 kind 出列、保留防禦性 `NOT EXISTS`、回傳與游標取原表（§4.2、§4.4） |
| S-F4 | P3 | 只靠 `UPDATE OF status` 脆弱 | 加 INSERT 觸發器（§4.2） |
| S-F5 | P3 | 永久不合格列造成 noisy neighbor；函式內不得寫入 | 函式維持唯讀；另立 W5-0026（§4.4、§7） |
| S-F6 | P3 | Q2 `set_option` 檢查的窄寫法與測試矩陣 | 納入 0025，只加在 `list_initial_candidates`（§4.4、§6） |
| S-F7 | P3 | DROP 重建函式後 ACL 重置；0024 索引去留須決定 | 重新 OWNER／REVOKE／GRANT 與白名單；索引刪除（§4.4、§4.5） |

### 第 2 輪新發現

| 編號 | 嚴重度 | 摘要 | v3 處置（設計章節） |
|---|---|---|---|
| A-N1／S-N1 | P2 | 修復程序沒有自行序列化，與 `accept_internal` 並行會重新插入已登錄的列且永遠清不掉；未指定 SECURITY 模式與 ACL；稽核只查單向。security 實測重現（無鎖殘留 1、排他鎖殘留 0） | `pg_try_advisory_xact_lock(1201201)` 取不到即中止；SECURITY INVOKER；`REVOKE PUBLIC`＋`aclexplode`；雙向對帳與雙向稽核；並行與變異測試（§4.3、§6） |
| A-N2 | P2 | 排序與游標若用 `dij.created_at`，佇列索引失效，成本回到 O(佇列) | JOIN 含 `created_at` 等式；`ORDER BY` 與游標一律用佇列欄位；四分支 `EXPLAIN` 驗收（§4.4、§6） |
| A-N3 | P3 | 既有 0024 測試的 head 與索引斷言在 0025 後失敗 | 更新斷言並新增 0024 播種 → 0025 回填的升級測試（§4.6、§6） |
| S-N2 | P3 | `set_option` 條件自稱與 0015 同型，實際只限 `agent_runtime` | 更正用語、寫明縮窄理由與多 grantor 修正方式（§4.4） |
| S-N3 | P3 | Preflight 無法斷言 27 筆；函式本體清單與 Postflight 清單需同步 | Preflight 26、Postflight 27、兩份清單都更新並加變異測試（§4.4） |
| 疑慮 | — | 入列 `WHEN` 沒有雜湊條件（security Q1）；`pg_restore` 與 ALWAYS 觸發器撞主鍵（security Q2）；佇列 FK 與刪除路徑（architect 待確認 1）；W5-0026 啟動門檻（architect 建議） | Q1：`ck_index_job_lease` 已保證，寫明理由；Q2：還原時排除佇列資料後執行修復，加 dump／restore 測試；FK：查無刪除路徑，加 FK；門檻：§7 寫明（§4.1、§4.3、§7） |

## 3. 主代理決策

| 編號 | 決策 | 理由 |
|---|---|---|
| W25-D1 | 永久不合格列在 0025 不清除，另立 W5-0026 | 兩位審查員皆接受「誠實記錄成本＋驗收量測」；清除會新增寫入權限的函式，需獨立前置審查，並先確認停用後重新啟用時 epoch 必定遞增（architect 待確認事項 1） |
| W25-D2 | `set_option` 檢查併入 0025 | 函式本來就要重建，邊際成本低；兩位審查員皆建議；只加在 `list_initial_candidates` 以免誤擋 `agent_api` |
| W25-D3 | 刪除 0024 兩個 completed 局部索引 | 新函式不再使用，只增加熱表寫入成本；architect 第 2 輪 grep 確認沒有其他正式查詢依賴 |
| W25-D4 | 修復程序取不到排他鎖就中止，不等待 | 等待會在服務運作中排隊阻擋所有完成與登錄路徑；中止讓操作員改在維護視窗執行 |
| W25-D5 | 佇列表加 FK 指向 `document_index_jobs` | 查無刪除路徑，FK 讓「不會有孤兒列」由資料庫強制 |

## 4. 第 3 輪（DELTA v2 `5faa3a9` → v3 `d9325c3`）

- architect（Claude 子代理，Opus 5.5，同模型獨立審查（備援），STATIC）：**CONDITIONAL PASS**，A-N1～A-N3 VERIFIED；新開 P2（佇列 FK 寫成 `(id, tenant_id)` 無對應唯一約束，建表會失敗）、P3（Migration 回填與修復程序應為同一份 SQL）、P3（備份還原段落前提有誤）。
- security（Claude 子代理，Opus 5.5，同模型獨立審查（備援），STATIC＋RUN：PostgreSQL 16.15 拋棄式容器簡化模型）：**CONDITIONAL PASS**，S-N1～S-N3 VERIFIED；新開 P2（備份還原前提錯誤：`--disable-triggers` 會停用 ALWAYS 觸發器，`pg_restore` 沒有 `--exclude-table-data`）、P3（FK 無對應唯一約束，實測建表失敗）、P3（修復程序未固定 `search_path`）。三項都屬於 v4 已移出的機制（提案 P4、P5、P7），不影響 v4 範圍；日後採用這些提案時必須納入。
- **既有風險（security 實測，非 W5-0025 造成）**：以 `pg_restore --data-only --disable-triggers` 還原後，pg_restore 結尾的 `ENABLE TRIGGER ALL` 會把 0017／0018 既有的 ALWAYS 保護觸發器重設為 ORIGIN，之後 replica 模式下可刪除 grants。列為設計 §7 提案 P8。

## 5. 範圍收斂（使用者 2026-12-19 決定）

- 使用者指示：不要過度設計、不偏離原計畫；審查中冒出的新設計應為提案，不得直接加進既有工作包。
- 主代理檢討：v2、v3 把修復程序、雙向對帳、備份還原、`set_option` 補強、autovacuum、多項額外測試直接寫進設計，並漏掉原計畫的「固定成本輪詢頻率評估」。
- v4 處置：
  - 保留原計畫項目，以及審查證實不做就會出錯的修正：`ENABLE ALWAYS`、出列不限 kind、排序與游標用佇列欄位、受保護清單 27 筆、刪除 0024 兩個局部索引。
  - 補回原計畫的固定成本與輪詢頻率評估（設計 §4.5，只量測與建議）。
  - 其餘列為設計 §7 提案 P1～P7，由使用者決定。第 2、3 輪針對修復程序與 FK 的發現（A-N1／S-N1、第 3 輪 P2、兩項 P3）隨該機制移出而不再適用，相關提案（P4、P5、P7）若日後採用須重新審查。

## 6. 第 4 輪（FULL v4 `d3e7e20`）

- architect（Claude 子代理，Opus 5.5，同模型獨立審查（備援），STATIC）：**PASS**，P0～P2 為 0，§7 提案沒有一項必須移回。
- P3 處置（設計已更正）：`ENABLE ALWAYS` 改寫為「沿用 0017 慣例」而非正確性必要；刪除 0024 兩個索引改列為清理；§4.4 保留清單明列 `status = 'completed' AND completion_hash IS NOT NULL`；bench 的 `_explain` 要改讀 0025。
- 分類更正：§5 把「`ENABLE ALWAYS`」與「刪除 0024 兩個局部索引」列為「不做就會出錯」，依本輪審查更正為「沿用慣例」與「清理」，兩者仍保留在範圍內。
- security（Claude 子代理，Opus 5.5，同模型獨立審查（備援），STATIC＋RUN：PostgreSQL 16.15 拋棄式容器簡化模型，審查標的 `7be6d59`）：**PASS**，P0～P3 皆 0，§7 提案（含 P8）沒有一項必須移回。實測 Registrar 對佇列 SELECT／INSERT／DELETE 皆被拒、經 SECURITY DEFINER 完成路徑仍入列、暫存表無法劫持完全限定的表名、`tgenabled='A'`。
- security 疑慮處置：保留清單明列 completed 與雜湊條件（已更正）；§4.2 寫明觸發函式放在 `vector_index` 並完全限定表名（已補）。
- **設計放行**：architect 與 security 第 4 輪皆 PASS，進入實作；實作後依設計 §2 做差異審查。

## 7. 實作差異審查（FULL `a7adc47..81b45ac`）

| 角色 | 實際代理／模型 | 證據 | 結論 | P0 / P1 / P2 / P3 |
|---|---|---|---|---|
| architect | Claude 子代理 `architect`（Opus 5.5），同模型獨立審查（備援） | STATIC（依主代理要求不啟動容器，避免干擾效能量測） | **CONDITIONAL PASS** | 0 / 0 / 1 / 3 |
| security-reviewer | Claude 子代理 `security-auditor`（Opus 5.5），同模型獨立審查（備援） | STATIC（同上） | **PASS** | 0 / 0 / 0 / 0 |

- architect 發現與處置（修正於本表之後的提交）：
  - I-D1（P2）缺少 0025 防重套與降版禁止測試 → 新增 `test_reapplying_0025_is_rejected_by_anti_reapply_guard`、`test_0025_downgrade_is_forbidden`。
  - I-D2（P3）防重套排在「0024 已套用」檢查之後，重套會被誤報 → 順序對調並註明理由。
  - I-D3（P3）等價性測試的全庫分支可能比對兩個空清單 → 每個分支加「必須包含本測試合格工作」的斷言。
  - I-D4（P3）註解仍寫「局部索引」 → 改為「佇列索引的有序掃描」。
  - 附記：漏入列稽核限定有授權快照的工作 → 設計 §5 補說明。
- security 疑慮（不計缺陷）：Postflight 觸發器檢查未比對 Schema／`tgtype`／WHEN；未實測「誤授權後 Postflight 失敗」；`accept_initial`（0021）的閉包清單不含佇列。依使用者指示不在本工作包補強，最後一項列為設計 §7 提案 P9。
- 為了把最終證據綁定修正後的快照，主代理停止了進行中的效能量測（快照 `81b45ac`），並清除該次留下的拋棄式容器、映像與網路；量測改在最終快照重跑。

## 8. 待確認事項（實作時處理）

1. 既有測試是否斷言 `vector_index` 觸發器或函式總數（architect F4）。
2. PostgreSQL 實際版本對 `pg_auth_members` 多 grantor 列的行為（security 未執行項目）。
3. autovacuum 實際數值，依流失測試決定。

## 9. 實作修正複驗（DELTA `81b45ac..4699a6a`，2026-12-24）

- architect（Claude 子代理 `architect`，Opus 5.6，同模型獨立審查（備援），唯讀，STATIC 為主）：**CONDITIONAL PASS**，P0 / P1 / P2 / P3 = 0 / 0 / 0 / 2。I-D1～I-D4 全部 **VERIFIED**；Preflight 順序調整未引入問題；差異仍在已核准設計範圍內。
- 條件與處置：
  1. 需要最終快照的隔離整合測試結果 → 已補齊，見 [TEST_EVIDENCE](../../development/TEST_EVIDENCE.md)「2026-12-24 W5-0025」。
  2. 50 萬／100 萬筆壓力測試須列為未完成的驗收項目與部署限制 → 已寫入 ACCEPTANCE、PROGRESS、CURRENT_STATE 與 README。
- 新發現（都在量測腳本 `test_m2_05_scan_bench_postgres.py`，不影響產品行為，壓力測試開跑前修正）：

| 編號 | 嚴重度 | 摘要 | 狀態 |
|---|---|---|---|
| N1 | P3 | 各量級耗時四捨五入後相同時，`statistics.correlation` 拋例外，驗收斷言不會執行 | OPEN，延後 |
| N2 | P3 | 只檢查計畫中有佇列表（走 Seq Scan 也通過），且以含固定成本的總耗時設門檻；測試名稱仍為 `grows_linearly` | OPEN，延後 |

- 疑慮（不計缺陷）：`test_0025_downgrade_is_forbidden` 直接替換 `alembic.op.execute` 且未還原，與 0024 既有寫法相同，日後可改用 `monkeypatch`。
- 資安角色未重審本段差異：SQL 只調整檢查順序與註解，沒有改動授權、鎖序或查詢語意。
