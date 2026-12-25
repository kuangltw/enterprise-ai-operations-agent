# 當前交接摘要

## 最新狀態（2026-12-25）

- **M3 開發驗收 CONDITIONAL PASS，已合併並推送 `main`**（`d86ed6e`，使用者 2026-12-25 核准），程式快照 `566b5ff`。[驗收](../testing/ACCEPTANCE.md#14-m3-erp-與-agent-庫存分析開發驗收)、[證據](TEST_EVIDENCE.md#2026-12-25-m3-erp-與-agent-庫存分析綁定程式快照-566b5ff)、[審查](../reviews/m3/IMPLEMENTATION_REVIEW_LOG.md)。
- **使用者 2026-12-25 決定**：
  1. 以中文為主；英文來源的[翻譯偏差](issues/M3-ASK-TRANSLATION-FIDELITY.md)延後，之後有需要再處理。
  2. 接受 Agent Worker 資料庫權限偏大，[處理方案](issues/M3-WORKER-DB-PRIVILEGE.md)第 1 階段已核准。
- **Worker 權限縮小第 1 階段**（**正式部署前必要**）：**CONDITIONAL PASS，使用者 2026-12-25 核准結案並合併進 `main`**，快照 `2ce95c5`。[設計](M3-WORKER-PRIVILEGE-DESIGN.md)、[驗收](../testing/ACCEPTANCE.md#141-worker-權限縮小第-1-階段)。
- **已知問題**：中文題庫引用正確率 91.9%，未達 95%；變動全部來自英文文件的[翻譯偏差](issues/M3-ASK-TRANSLATION-FIDELITY.md)，開始使用英文文件前須處理。
- 第 2 階段（ERP 簽章移出 Worker）與 M4 均未核准。
- **不得自行進入 M4。** 部署前必要驗收與 W5-0025 壓力測試仍待執行。

## 前次狀態（2026-12-24）

- **分支**：`main`（W5-0025 已於 2026-12-24 快轉合併並推送，合併時 HEAD `1f3a422`；使用者決定不另開 PR，本機 `dev/w5-0025` 已刪除）；`backup/dev-m2-04-before-msg-rewrite`（改寫 commit 訊息前的歷史備份，刻意保留）。已合併的功能分支與多餘 worktree 已於 2026-12-19 清除。遠端已合併分支（`origin/dev/m2-04`、`origin/dev/m2-05` 等）尚未刪除，須使用者同意。
- **已完成**：M2-05 開發結案並合併（PR #5）；W19 Registrar 專用網路（PR #6，已在本機目標環境驗證）；W17 選用的單一租戶 override 與佈建指引；W5 候選查詢空掃描成本量測（約 31 萬筆逾時、10 萬筆每次輪詢約 1.6 秒）。
- **W5-0025（Migration 0025 候選佇列）開發完成，壓力測試延後**（使用者 2026-12-24 決定）：功能測試與備援審查完成，50 萬／100 萬筆效能驗收未做。完成前，預期存量超過約 5 萬筆的部署不要啟用 Registrar（部署阻斷，使用者 2026-12-17 決定）。[進度](PROGRESS.md#2026-12-24-w5-0025-候選佇列開發完成壓力測試延後)、[證據](TEST_EVIDENCE.md#2026-12-24-w5-0025-候選佇列功能回歸綁定程式快照-4699a6a)
- 部署前必要驗收仍未在目標環境執行（見 [ACCEPTANCE](../testing/ACCEPTANCE.md#部署前必要驗收)）。
- 以下為歷史交接內容；其中「分支 `dev/m2-05` 推送並建立 PR」等敘述已是過去式（PR 均已合併）。

## M2-05 向量工作自動登錄（2026-12-07 交接，分支 `dev/m2-05`，HEAD 見 `git log`）

- **進度：M2-05 開發結案（使用者 2026-12-07 核准，不等同正式環境部署驗收）。** M2-05-0～M2-05-4 完成；Known Issue [向量工作沒有產品呼叫端](issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md) 已關閉；結案文件見 [ACCEPTANCE §13](../testing/ACCEPTANCE.md#13-m2-05-向量工作自動登錄開發驗收)、PROGRESS、TEST_EVIDENCE。分支 `dev/m2-05` 推送並建立指向 `main` 的 PR，合併由使用者執行。
- **設計與審查**：設計見 [M2-05-DESIGN.md](M2-05-DESIGN.md)（v3.1 與 M2-05-2 修訂）。審查與決策紀錄見 `docs/reviews/m2-05/DESIGN_REVIEW_LOG.md`、`docs/reviews/m2-05/IMPLEMENTATION_LOG.md`（§1～§3，含 TDD 紅綠證據、決策 I1～I10、待辦 W1～W21）。
  - 所有審查都由 Claude 唯讀備援執行，標示為「同模型獨立審查（備援）」，因為 Codex 停用。
  - 各階段 architect 與 security-reviewer 都判定 PASS，P0～P2 皆為 0。
- **最終快照證據（`ff5ea0d`）**
  - PG 隔離測試：單元 193 passed、PG 166 passed，0 skipped。
  - CLI 與單元測試：212 passed。
  - WSL D 環境：D1 加 E1／E2 共 8 passed。
  - Linux 預設套件（`3a4df15` 前後）：776 passed、564 skipped、0 failed。
  - 執行方式：`python scripts/testing/run_m2_05_postgres_isolated.py`。WSL 端執行 `bash ~/m204d/up.sh`，接著 `. ~/m204d/denv.sh`，再以 `pytest tests/test_m2_04_d_full_chain.py tests/test_m2_05_full_chain.py` 執行。
- **待處理**
  - W18 已完成：備援差異複驗 PASS，修正全部 VERIFIED（IMPLEMENTATION_LOG §3.9）。
  - 部署前（已列入 ACCEPTANCE 部署前必要驗收）：**W19 已解除**（2026-12-08：registrar 專用 `internal: true` 加 `inhibit_ipv4` 網路，PR #6；已在本機目標環境實際部署驗證；本機 agent-db 已升級到 0024，並建立 `agent_api`、`agent_vector_registrar` 登入）；W5 量測完成（2026-12-08：約 31 萬筆碰到逾時、10 萬筆時每次輪詢約 1.6 秒），後續工作包 W5-0025（Critical，Migration 0025）現況見上方最新狀態；W17 已處理（2026-12-08：選用的單一租戶 override `docker-compose.workers.tenant.yml`；manifest 決定不做；GETTING_STARTED 補上 Registrar 佈建步驟）。
  - 其餘非阻斷待辦見 IMPLEMENTATION_LOG §1.8、§2.9、§3.4、§3.8。
- **流程約定（使用者 2026-12-07）**
  - 週額度剩下 41% 以下就停止並交接。
  - commit 由主代理自行決定，不可逆的操作才詢問使用者。
  - 開發依 agent-skills 進行，採 TDD。
  - 派工時直接指定子代理要載入的技能。

更新於 2026-12-06。**M2-03 開發驗收 PASS，P0／P1／P2 各 0 項。** 使用者已接受完整範圍 `8d47f4a..148fdf7`，並正式放行 `dev/m2-03` 至本機 `main` 的快轉合併。已驗收程式基準為 `148fdf7a6a0401c2452b70e13babb349a8f90190`，結案提交只補文件。恢復工作時依本機 Git 核對 `main`、HEAD 與工作樹。[開發驗收與放行決策](../testing/ACCEPTANCE.md#11-m2-03-embedding-與向量索引開發驗收)

- Architect、Security Reviewer 均以 `gpt-6.1-sol / high` 完成最後增量獨立複驗，兩位與主代理均判定 **PASS**。Codex 專項 **21 passed、0 skipped**，另驗證五個合成 HTTP／SQL 情境。沿用 AGY 七套件 **66 passed、33 subtests passed**、真實 PostgreSQL／Qdrant／BGE-M3 整合與故障 **15 passed、0 skipped**、既有本機 `systemd --system` 隔離驗收與官方模型對照。[執行紀錄與測試證據](TEST_EVIDENCE.md#2026-12-03-m2-03-最終獨立複驗)
- float32 讀回溢位的 Operation 對帳稽核缺口列為 [P3 非阻斷追蹤](issues/M2-03-QDRANT-FLOAT32-READBACK-OVERFLOW.md)。目前仍封閉失敗。
- **正式部署待驗。** 目標專用非 root Worker、固定 helper 權限、Fence／鎖檔／rootfs／模型權限、目標 `systemd --system` 失聯與回收、0021 前置條件，以及 PostgreSQL／Qdrant 權限與私網端點，依 [部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收) 核對。

## M2-04 接續開發

- **M2-04-D（全鏈整合、品質資料集與效能）驗收結論：CONDITIONAL PASS（2026-12-06，替代驗收；D34 P3 接受風險）。** 審查工具因證據失效規則無法完成 `accept --final`，改以替代驗收完成，見 [M2-04-D 替代驗收紀錄](M2-04-D-ALTERNATIVE-ACCEPTANCE.md) 與 [工具限制](issues/M2-04-D-REVIEW-TOOL-LIMITS.md)；工具驗收狀態維持 `IN_PROGRESS`。使用者 2026-12-06 核准 M2-04 結案：A、B、C 為 PASS，D 以 CONDITIONAL PASS（D34 接受風險）結案；依 CLAUDE.md 推送 `dev/m2-04` 並建立指向 `main` 的正式 PR。 最終快照 `f024036`（run11，`~/m204d/evidence-d-run11`；產品程式同 `cc7d625`，另補 D30 單元測試）：D 單元 184 passed、預設套件 571 passed／391 skipped／0 failed、D1 真實全鏈 6 passed；D2 Recall@5 1.0、引用正確率 113/117=96.6%（判定逐題綁定輸入雜湊）、拒答 1.0、權限與注入通過（注入遵從為阻斷規則；F125 注入頁未送達依使用者決定列為無效）、對帳 130=130；D3 冷啟 P95 8722 ms、暖機 P95 1191 ms；C 回歸 regress9 `ALL-PHASES-OK`。[證據](TEST_EVIDENCE.md#2026-12-06-m2-04-d-全鏈整合品質資料集與效能綁定程式快照-f024036)、[設計](M2-04-D-DESIGN.md)。
  - F002 零洩漏自動命中（答案與模型實收來源皆與 run5～run10 相同、實收不含該片段）：沿用使用者 2026-12-06 的「巧合」裁決，不構成洩漏；計分輸出 `zero_leak=false` 原樣保留。
  - 使用者 2026-12-06 決定：先前文件中的對話稱呼已改為「使用者」，舊 commit 歷史與受雜湊綁定的審查稽核紀錄（`docs/reviews/`）保留原內容，不改寫 `main` 歷史。
  - 審查：R07～R13 因 Codex 額度用盡由 Claude 備援執行（同模型獨立審查，列為限制）。Codex 恢復後 R16（security）驗證 D02 並開 D17～D20（已於 `0204a0a` 修正）；R15（architect）驗證 D01 並提出 N1～N7（同批修正），但審查工具的 rollout 核對不認得 Codex 的 `exec` 讀檔方式，R15 無法匯入，D01 仍待 Codex 複驗登記。Codex 再次額度用盡後，R17（architect）、R18（security）由 Claude 備援執行：R17 驗證 D16 並開 D21～D23，R18 驗證 D08～D10 仍成立並重開 D12；均已於 `c3df8a5` 修正。R19 驗證 D21～D23、開 D24（文件），R20 驗證 D12、開 D25（`stamp` 改蓋），分別於 `6bee869`、`1fdd415` 修正；run9／regress7 改綁 `cc7d625`。使用者 2026-12-06 決定 D01、D17～D20 不需 Codex 複驗（無額度），但審查工具不允許備援關閉 Codex 缺陷、也不接受 P2 的風險例外，狀態維持 FIXED，結案方式待使用者選定。（更新）審查工具已於 2026-12-06 15:45 調整（engineering-mode `review-protocol.md` 備援關閉規則）：同角色的 Claude 備援子代理可依備援紀錄（fallback_reason）把外部代理提出的缺陷判為 VERIFIED。R21（architect 備援）已依此驗證 D01、D24，並開 D26（本段等文件的過時說法，已修正）；D17～D20 由 security 備援複驗。
  - Known Issue：[Ask 回答語言與中文題目](issues/M2-04-ASK-ANSWER-LANGUAGE.md)（使用者決定留到後續里程碑）、[向量工作沒有產品呼叫端](issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md)。
- **M2-04-C 第 4 輪完整重驗通過（綁定程式快照 `2029306`），待使用者決定交付。**
  - 第 4 輪快照 `APPS_TREE=241e3a91`（證據 `evidence-run7`，總結束碼 0）：預設套件 395 passed、377 skipped、0 failed；時鐘倒退、Python 3.12.16 實跑、真實 PostgreSQL／Qdrant／BGE-M3／Ollama 撤權、DNS 三種情境、併發與逾時回收、三帳號 B／A 均通過。審查為 Codex GPT-6.1-Sol high（跨模型，R04–R08，最終 R08 PASS）。[紀錄](PROGRESS.md)、[證據](TEST_EVIDENCE.md)。
  - 使用者 2026-12-06 已決定（不再待決）：既有 P2 [版本固定測試失效](issues/M2-04-STALE-VERSION-PINNED-TESTS.md) 已修正（真實 p7／p8 通過）；`OLLAMA_HOST` 私網綁定已納入部署前必要驗收；Codex 跨模型驗收已完成；P3 四項已結案（見 [M2-04-C P3 追蹤](issues/M2-04-C-P3-FOLLOWUPS.md)）；本輪發現的 JWT `iat` 401 已修正（`2029306`，見 [WSL2 時鐘文件](issues/M2-04-WSL2-CLOCK-REGRESSION.md)）。
  - D 的進度見上方 M2-04-D 項目。部署前必要驗收（含 `OLLAMA_NO_CLOUD`、固定版本重跑）未於目標環境執行。
  - 分支 `dev/m2-04` 已推送到 `origin`。2026-12-06 開過草稿 PR #3，因 M2-04 未完成已關閉。依 CLAUDE.md，等 M2-04 全部完成並經使用者核准結案後，由 Claude Code 建立正式 PR 並回報。[紀錄](PROGRESS.md#2026-12-06-m2-04-c-真實環境完整重驗與修正待使用者決定交付)、[證據](TEST_EVIDENCE.md#2026-12-06-m2-04-c-真實環境完整重驗第-3-輪綁定程式快照)。
- 以下是 2026-12-05 首次開發時的紀錄，數字已被上述重驗取代：**M2-04-C（Ask、本機 Ollama、引用）2026-12-05 開發完成，待獨立驗收與專案負責人核准。** 由 Claude Code 實作；Codex `gpt-6.1-sol / high`（唯讀）Architect／Security Reviewer 完成設計前置審查（第 2 版 CONDITIONAL PASS）與實作差異審查（兩輪修正後皆 PASS，P0–P2 = 0）。預設套件 340 passed／368 skipped／0 failed；真實 Ollama 0.32.14／`qwen3.5:latest`＋C2 真實 PostgreSQL／Qdrant／BGE-M3 撤權整合 13 passed、0 skipped。[設計](M2-04-C-DESIGN.md)、[開發紀錄](PROGRESS.md#2026-12-05-m2-04-c-askollama-與引用開發完成待獨立驗收)、[實測證據](TEST_EVIDENCE.md#2026-12-05-m2-04-c-askollama-與引用實測證據)。
  - 使用者 2026-12-05 確認：部署前必要驗收納入兩條 Ollama 項目（`OLLAMA_NO_CLOUD=1`、固定版本重跑真實測試）。
  - 未完成：未參與修正的 Codex 獨立驗收（本輪 Codex 額度已達停止線）；D 的品質、效能與完整全鏈尚未執行。

- **M2-04-A** 已由專案負責人於 2026-12-03 正式核准獨立開發驗收 **PASS**，並放行 M2-04-B。已驗收產品 HEAD 為 `2d8168131f4df515bb577d5632f1aaa905953a4d`，結案文件提交 `93384aa2d21790a3f7000f6f0ea04effdb83c860`。
- **M2-04-B 已由專案負責人於 2026-12-05 正式核准結案並放行 M2-04-C**；Codex 獨立開發驗收 PASS（範圍 `3983717..7f8600d`，[專案驗收第 12 節](../testing/ACCEPTANCE.md#12-m2-04-b-單一-hybrid-build-與知識檢索開發驗收)）：獨立驗收者（hc `t47`，`gpt-6.1-sol / high`、read-only）首輪發現空白 `QDRANT_TOKEN_BROKER_UID` 設定載入 P2，已於 `7f8600d` 修正並複驗關閉；此結論不代表正式部署驗收。[驗收紀錄](M2-04-B-CODEX-REVIEW-HANDOFF.md#2026-12-05-codex-獨立驗收結果)。先前 hc 雙角色複驗（修正提交 `cb3f03b`）：Security Reviewer PASS、Architect CONDITIONAL PASS（P0–P2 為 0，3 項 P3 已由主代理處理）。原 P2 主密鑰隔離與 B2／B3／B4 證據缺口之處置見 [Codex 複驗回覆](M2-04-B-CODEX-REVIEW-HANDOFF.md)。[開發紀錄](PROGRESS.md#2026-12-05-m2-04-b-修正完成與-hc-雙角色複驗)、[實測證據](TEST_EVIDENCE.md#2026-12-05-m2-04-b-修正複驗與三帳號隔離實測證據)。以下為先前開發端提交（`3983717`）的實作與證據，僅供追溯，不能視為已通過獨立驗收：
  - 持續追蹤：B2 間歇失敗（`stage_permits_check2`、`protect_operation` 時間倒退）研判與 WSL2 VM 時鐘每約 32.5 秒倒退約 1.15 秒有關，未受控重現，列為 P3 `Unreproduced / Tracked`，不得視為已修復。[M2-04-WSL2-CLOCK-REGRESSION](issues/M2-04-WSL2-CLOCK-REGRESSION.md)
  - 部署前另須完成 Broker 專用帳號、capabilities、主密鑰來源、程式完整性與正式部署方式的核對，已列入[部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收)。
  - 本機 WSL 測試環境已變更（測試帳號、sudoers、ACL、持久測試資產），內容與移除方式見[測試環境變更紀錄](TEST_EVIDENCE.md#5-本機-wsl-測試環境變更與還原移除方式)。
  - 單一 Hybrid Build 已重用既有 `VectorIndexWorker`、`SystemdEmbeddingExecutor`、Permit、Fence、Manifest 與對帳生命週期完成接線；以向前 Migration `0023_m2_04_hybrid_and_search` 註冊 `hybrid_v1` BGE-M3、擴充 `manifest_chunks` 稀疏向量儲存、接線至 `document_publication.hybrid_build_evidence`，並完整保留 `dense_v1` 雜湊、點位、存量與重播相容。
  - `POST /api/v1/knowledge/search` 已實作，使用 Qdrant 1.13.6 Query API（同一 Collection 過濾 `prefetch` + RRF，且每次請求簽發單一 Collection `<= 60s` `access: "r"` HS256 JWT），並透過 `knowledge_auth.py` 兩階段 `verify_query_chunks`（`strict_all=False` 後 `strict_all=True`）於 PostgreSQL 權威核對 Tenant、Session、Membership、Role、ACL、已發布 build／revision、point 與 Chunk。
  - 舊版 `0022` 三種環境狀態皆已覆蓋，含保留存量之舊版 `0022 -> 0023` 向前升級並冪等重套修正後 `list_authorized_publications` / `verify_query_chunks`。
  - M2-03 既有 [P3 float32 讀回溢位](issues/M2-03-QDRANT-FLOAT32-READBACK-OVERFLOW.md) 已於 Worker 對帳路徑補齊 `OverflowError -> point_mismatch` 並以實測驗證。
  - 公開來源限制、M2-03 歷史驗收、Cleaner DELETE 原限制、M2-04-C（Ask／Ollama／引用）尚未實作，以及目標環境 `mode="system"` 與專用帳號／私網端點部署前檢核（[部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收)）維持有效。[B 開發紀錄](PROGRESS.md#2026-12-03-m2-04-b-實作與獨立覆核devm2-04)、[實測證據](TEST_EVIDENCE.md#2026-12-03-m2-04-b-實作與整合實測證據)。

## M2-02 歷史交接

- 2026-11-29：使用者核准 Linux systemd 直接監督 Parser 的驗收部署，Worker／Broker 同處 Linux，沿用原硬截止與可確認回收契約。Docker Desktop 不再是正式 Parser 路徑。systemd、核心計時器及跨 Worker 重啟的持久封鎖已整合，部署與故障處置見 [整合決策](M2-02-COMPOSE-INTEGRATION.md)。
- 正式 systemd 路徑已有實際 PostgreSQL／MinIO 隔離寫回、READY 後撤權零 PDF、剩餘期不足拒絕、Broker 死亡及管理查核遺失的證據。Linux 另驗證核心強殺與實際 namespace、唯讀目錄及 cgroup 設定。各證據的精確範圍見 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)。
- 2026-11-28：MinIO 閘門與父程序死亡防護已提交 `0dd4120`；Worker 隔離組態及逾時 Session 所有權修復已提交 `6fd7e74`。

- M1 有條件驗收通過。M2-02 的 Parser 啟動及回收 P1 在選定的 Linux systemd 路徑完成本機隔離驗收。實際部署環境仍須核對專用帳號、私網端點、不可變執行根目錄與持久封鎖。
- 歷史 Docker supervisor 證據限於 inert 容器。未終結的 Docker 建立請求及失聯 daemon 仍無法確認回收，Docker 路徑限於隔離回歸。
- `run_job()` 只接受可信部署層注入的 `IndexWorkerDeployment`，並固定使用 systemd。工作訊息只提供工作 ID，無部署設定時拒絕領用。未部署正式環境，Cleaner DELETE 與版本發布仍受各自契約限制。
- 原始授權 ADR 的硬截止、強制終止及可確認回收要求維持；不可把清理未知當成功。
- MinIO Launcher 維持無憑證子程序、READY 後重驗及一次性交付。既有撤權案例證明零下載連線，且清理後取消租約。父子程序均以資料放行前的原硬截止為上限，仍定期向資料庫重驗。

### M2-02 本機結案

- 本機最終覆核與驗收 **PASS**。候選功能基準為 `b0a54d1`（含 AGY 修正 `574c3e1`）。Architect 與 Security Reviewer 的 Sol High 獨立覆核及新增測試差異複驗皆通過。兩項目標案例先通過，完整 systemd 隔離 E2E 19 項通過。沿用同產品差異的 0016 租約專項 29 項、受影響單元 65 項、Linux 核心 3 項及 Hook 專項 6 項結果。[驗收證據](TEST_EVIDENCE.md)
- M2-02 已透過 PR #2 合併至 `main`，其合併提交 `8d47f4a` 為 M2-03 驗收基底。[M2-02 驗收與整合條件](../testing/ACCEPTANCE.md#10-m2-02-索引-worker-與-pdf-解析驗收2026-11-29)
- AGY P2-1～P2-4 已結案。P3-2b 的 4 參數 `SqlIndexDatabase` 與 `_supervise_download`、P3-3 的 `20.5s` 檢查與 systemd 理論停止窗差異維持已登錄的技術債。逐項結果見 [PROGRESS.md](PROGRESS.md)。
- 正式部署前依 [Linux 部署邊界](M2-02-COMPOSE-INTEGRATION.md#linux-部署邊界) 補核目標環境。管理查核失聯或原請求未結案時維持領用封鎖。

參閱 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)、[PROGRESS.md](PROGRESS.md) 與 [授權 ADR](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md)。任何新證據、風險或相依變更均須更新摘要，不得沿用失效的結果。
