# M2-04 決策紀錄

決策日期：2026-12-03。依專案負責人本輪對 M2-04 的明確核准記錄，原始需求追溯基準為 `b77680aba96de6feba4959bbf8a0c8f5bb5d4023`。Accepted 只涵蓋已核准的產品政策或設計方向。精確 API 及工程預設見 [I/O 契約](M2-04-IO-CONTRACT.md)，驗證方法見 [驗收矩陣](M2-04-ACCEPTANCE.md)。角色的條件式覆核屬工程證據。

## 需求追溯

原始欄位使用當時版本行號。最早文件中的 Proposed 或 Initial Goals 表示設計來源，後續核准或驗收範圍由對應紀錄界定。

| 需求 | Git 來源 | 現況與現行依據 |
|---|---|---|
| 文件安全掃描及惡意上傳防護 | `23f7f1d:docs/security/SECURITY.md:35` 原列 object scanning。`da0d47b` 加入公開上傳前惡意檔掃描。`dada35d` 加入版本發布安全掃描及索引就緒證據。`316d141` M2-03 I/O 第 71 行及 `b77680a` 交接承接。 | 既有實作有格式、大小、雜湊及隔離解析。未實作惡意檔偵測。本輪修訂範圍見 [安全政策](../security/SECURITY.md)與 [ADR 0007](../adr/0007-m2-04-internal-publication-and-hybrid.md)。 |
| 就緒後原子發布 | `e1add00:docs/architecture/SYSTEM.md:77–78`、`8a66850:docs/testing/ACCEPTANCE.md:20` RAG-T03。`7087240` 的 0012 提供 `stored`／`ready` 守門。 | 已有版本指標和候選 build，尚未實作發布交易。[契約 A](M2-04-IO-CONTRACT.md#a發布文件版本與查詢授權) |
| Dense、Sparse 與融合 | `0a4073b:README.md:13`、`e1add00:docs/architecture/SYSTEM.md:77–82`、`437201a:docs/adr/0003-rag-index-separation.md:10`、`8a66850:docs/testing/ACCEPTANCE.md:115`。 | `148fdf7` 已驗收 dense 索引處理，尚無產品查詢或 Sparse。原 M2 里程碑明列混合檢索。[契約 B](M2-04-IO-CONTRACT.md#bhybrid-build-與-search) |
| 授權、引用與拒答 | `953ec89:docs/api/CONTRACT.md:39–60`、`23f7f1d:docs/security/SECURITY.md:8–10,22`、`8a66850:docs/testing/ACCEPTANCE.md:21–26`。 | `c7b8a86` 已有 `knowledge.ask` 角色政策，`071a65e` 延伸 Metadata ACL 查詢。Search／Ask 尚未實作。 |
| LLM Provider | `23f7f1d:docs/security/SECURITY.md:46` 說明外部傳輸與本機 Ollama。 | 本輪確認首版僅本機 Ollama；生成模型待量測。 |
| 品質與效能 | `8a66850:docs/testing/ACCEPTANCE.md:29,88–90` 設初始目標。 | 本輪確認品質門檻，P95 仍屬目標。[驗收矩陣](M2-04-ACCEPTANCE.md) |

## 核准決策與取捨

以下各列日期均為 **2026-12-03**。來源欄可追溯原始契約。未採用方案及維護代價列於各列，詳細開發估算以[開發計畫](M2-04-PLAN.md)為準。

| ID／狀態 | 問題與來源 | 候選、取捨及最終核准 | 影響、剩餘風險、重評條件與文件 |
|---|---|---|---|
| D01 Accepted | 安全基準要求處理惡意上傳，未指定引擎。`23f7f1d`、`da0d47b`。 | 立即部署 ClamAV 可增加偵測，但增加掃描部署、更新和處理失敗的成本。僅允許合成展示會延後內部使用。核准延後病毒掃描與第三方掃描，限制來源並延續既有隔離。 | 未掃描內容可能含惡意程式。由客戶要求、正式資安要求或公開來源需求觸發重評。掃描本身為 Deferred。 [SECURITY](../security/SECURITY.md) |
| D02 Accepted | `dada35d` 舊契約要求安全掃描與索引就緒證據。 | 維持舊門檻可保留偵測前置要求，但目前缺掃描能力。核准在企業內部授權範圍以格式、大小、SHA-256、隔離解析、授權及索引完整性發布。匿名公開及不受信任公開來源仍禁止。 | 內部文件仍可能有害，現有控制只降低部分風險。以單一發布判斷承接後續政策，不儲存假證據。擴大來源時重評。 [ADR 0007](../adr/0007-m2-04-internal-publication-and-hybrid.md) |
| D03 Accepted | 原 MVP／M2 要混合檢索，現有 dense v1。`0a4073b`、`8a66850`。 | Dense-only 開發便宜、無 Sparse 產品能力，允許中間切片。單一 Hybrid Build 重用工作生命週期，但需新格式與相容測試，核准採用。Sparse Sidecar 可獨立部署，但需雙套處理、跨集合融合及發布協調，Rejected。 | 重點成本是模型輸出、持久雙向量和重啟對帳。若 BGE-M3 輸出或 Qdrant 實測無法符合原契約，以證據重評。 [I/O B](M2-04-IO-CONTRACT.md#bhybrid-build-與-search) |
| D04 Accepted | M2-03 既有受控向量流程，`316d141`、`148fdf7`。 | 獨立 Sparse Worker、Permit、Manifest 與 Fence 會重複部署、權限、重試及恢復，均 Rejected。核准共用流程、保留新版 Manifest 對雙向量的完整性約束。 | 共用引入格式相容風險，須驗證 v1 歷史內容及新格式。只有共享流程有實證無法承接時才重評。 [I/O B](M2-04-IO-CONTRACT.md#bhybrid-build-與-search) |
| D05 Accepted | `e1add00` 要求原子切換，M2-03 候選 head 可變。 | 只讀候選會讓未發布重建影響查詢。完整 Receipt 與歷史工作流成本較高。核准每文件最小發布關聯，與 `current_version` 一起切換。 | 交易鎖、revision 及有限結果對帳仍需驗證。若未來產品要求歷史回執或工作流再重評。 [I/O A](M2-04-IO-CONTRACT.md#a發布文件版本與查詢授權) |
| D06 Accepted | `23f7f1d` 要求本機可測及清楚的資料邊界。 | 多模型可做品質比較，但增加測試與設定。外部 Provider 有資料傳輸成本及風險。核准單一本機 Ollama Adapter，單模型基準，未達品質或效能才評估替代。 | 本機資源與模型品質待驗。特定模型及數值預算由實測確認。 [I/O C](M2-04-IO-CONTRACT.md#caskollama-與引用) |
| D07 Accepted | 原系統要求獨立驗權，`23f7f1d` 禁用角色繞過 ACL。 | 自動發布會提前放行，manager／admin 代發布擴大權限。核准具有上傳資格、有效 ACL 與發布權限的現任 Owner 明確發布。 | Owner 無法操作時保留目前版本，未設升級代管。需產品明授才重評。 [I/O A](M2-04-IO-CONTRACT.md#a發布文件版本與查詢授權) |
| D08 Accepted | `953ec89` 規劃版本上傳，`8a66850` RAG-T03 驗證新版切換。 | 只用 fixture 成本低但使用者無法提供新版本。另起上傳管線會重複儲存與授權。核准新增基本版本 API，重用原受控流程及明確發布。 | 需要版本配置、失敗恢復、重播與撤權驗證。Owner／direct ACL 是相容既有 Worker 的首版技術契約。非 Owner 委派有新需求再另案。 [API](../api/CONTRACT.md) |
| D09 Accepted | `8a66850` 第 29、88–90 行。 | 只驗單題不可比較品質。提前凍結 P95 又缺模型與環境實測。核准 ≥100 題、Recall@5 ≥85%、引用與拒答各 ≥95%、零洩漏，跨文件完整命中獨立量測，P95 ≤10 秒暫作目標。 | 評估資料須凍結且公布分母，正式延遲門檻待實測。 [驗收矩陣](M2-04-ACCEPTANCE.md) |
| D10 Accepted | M2-04 協作授權及 [AGENTS](../../AGENTS.md) 審查門檻。 | 同一代理設計與實作較省交接，但較難獨立驗收。核准 Codex 定規格與獨立驗收，AGY 實作、Migration、開發覆核、測試、修正及本機功能提交。Codex 本輪可提交規格文件。 | 交接需保留實際模型、差異及測試證據，角色或驗收責任變更由使用者定案。 [AGY 交接](M2-04-AGY-HANDOFF.md) |
| D11 Accepted | 本輪範圍控制，承接必要的既有租戶、ACL、版本與撤權契約。 | 通用掃描／發布框架便於假設的擴充但增加狀態與維護。核准先做產品必需流程，保留單一政策擴充位置，移除空 Adapter、證據表、掃描 Worker、病毒碼與定期重掃規劃。 | 所選方案可能需要日後向前遷移，由具體客戶或資安需求啟動。 [開發計畫](M2-04-PLAN.md) |
| D12 Accepted | 本輪明訂功能範圍。 | 完整文件 UI、多層審核、管理員強制發布、外部模型／雲端 fallback、模型工具與多模型管理皆排除。舊版本及索引清理 Deferred。 | 人員以受控 API 操作，保存舊物件與索引到核准清理階段。若有具體產品或容量證據再重評。 [開發計畫](M2-04-PLAN.md) |

前期的 ClamAV、證據期限、合成資料限定例外及獨立 Sidecar 都曾是 Proposed 的候選。合成資料限定政策已由 D01／D02 的內部授權政策取代（Superseded）。病毒掃描實作為 Deferred，ClamAV 無選型結論。完整 Receipt 與獨立 Sparse 生命週期在本期 Rejected。新的發現、偏離原因、影響及替代方案須入紀錄後依決策流程處理。
