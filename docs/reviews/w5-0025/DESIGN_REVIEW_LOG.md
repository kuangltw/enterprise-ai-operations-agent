# W5-0025 設計審查紀錄

- **工作包**：W5-0025（以 Migration 0025 讓 `list_initial_candidates` 只看待處理工作）
- **工作分支**：`dev/w5-0025`
- **日期**：2026-12-19
- **審查標的**：[docs/development/W5-0025-DESIGN.md](../../development/W5-0025-DESIGN.md)
- **目前狀態**：v1 前置審查兩位皆 CONDITIONAL PASS；v2 已納入全部發現，**待 v2 差異覆審**；尚未實作

## 1. 審查總覽

| 輪次 | 標的 | 角色 | 實際代理／模型 | 權限 | 證據類型 | 結論 | P0 / P1 / P2 / P3 |
|---|---|---|---|---|---|---|---|
| 第 1 輪 | v1 `7190cda` | architect | Claude 子代理 `architect`（Claude Sonnet 5.5），同模型獨立審查（備援） | 唯讀（工具限制：Read、Grep、Glob、Bash、Skill） | STATIC | **CONDITIONAL PASS** | 0 / 1 / 4 / 1 |
| 第 1 輪 | v1 `7190cda` | security-reviewer | Claude 子代理 `security-auditor`（Claude Sonnet 5.5），同模型獨立審查（備援） | 唯讀（同上） | STATIC | **CONDITIONAL PASS** | 0 / 0 / 2 / 5 |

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

## 3. 主代理決策

| 編號 | 決策 | 理由 |
|---|---|---|
| W25-D1 | 永久不合格列在 0025 不清除，另立 W5-0026 | 兩位審查員皆接受「誠實記錄成本＋驗收量測」；清除會新增寫入權限的函式，需獨立前置審查，並先確認停用後重新啟用時 epoch 必定遞增（architect 待確認事項 1） |
| W25-D2 | `set_option` 檢查併入 0025 | 函式本來就要重建，邊際成本低；兩位審查員皆建議；只加在 `list_initial_candidates` 以免誤擋 `agent_api` |
| W25-D3 | 刪除 0024 兩個 completed 局部索引 | 新函式不再使用，只增加熱表寫入成本 |

## 4. 待確認事項（實作時處理）

1. 既有測試是否斷言 `vector_index` 觸發器或函式總數（architect F4）。
2. PostgreSQL 實際版本對 `pg_auth_members` 多 grantor 列的行為（security 未執行項目）。
3. autovacuum 實際數值，依流失測試決定。
