# M2-03 Embedding 與向量索引工作計畫

2026-12-03 開發驗收 **PASS**。起始基準 `8d47f4afd3f7724ead08834c6ad5e4a069a65c5b`，驗收基準 `148fdf7a6a0401c2452b70e13babb349a8f90190`。混合檢索、問答與 ERP Agent 屬後續里程碑。[驗收決策與部署前條件](../testing/ACCEPTANCE.md#11-m2-03-embedding-與向量索引開發驗收)

以下核對項目保存 M2-03 驗收時的契約。M2-04 內部授權文件發布政策依 [ADR 0007](../adr/0007-m2-04-internal-publication-and-hybrid.md)。

## 啟動時的風險初評

範圍包含 PostgreSQL 文字區塊、模型服務、Qdrant、索引工作與版本發布。強制升級條件：租戶隔離與授權、跨系統一致性、交易與鎖、並行、冪等、復原及重試。預期 Migration／資料約束 +2，跨三個以上模組 +2，總分至少 4；規格未明的部分需在設計中確認。主代理整合；Architect 與 Security Reviewer 分別進行 Sol High 前置設計與安全審查，實作後依完整差異重新評分並獨立覆核。尚待取得審查結果與執行證據，受影響實作不得先行。

## 開發驗收清單

- [x] 供應商無關的批次 Embedding 介面、模型識別與版本、維度及輸入限制均可設定並驗證。自動測試含 deterministic fake，本機真實模型路徑已有實測證據。
- [x] Qdrant Collection 與 payload 保留租戶、文件、版本、區塊、頁碼及模型追溯資訊。相同輸入的重試受對帳約束，模型或維度不相容時拒絕混用。
- [x] 從既有 PostgreSQL 區塊開始持久登錄索引狀態，失敗與結果不明依授權、租約及世代重試或對帳，索引可由權威資料重建。
- [x] 未授權外送受阻，模型服務與 Qdrant 的資料存取符合租戶與服務邊界。查詢授權以 PostgreSQL 為準。
- [x] 驗證向量 Build 完成只更新內部候選 head。`ready`、`current_version` 的發布仍依既有安全掃描、索引就緒及授權契約。Cleaner DELETE 維持禁止。
- [x] 單元、實際 PostgreSQL／Qdrant 整合及必要 E2E 已記錄環境和結果，涵蓋正常流程、重試、結果不明、撤權、隔離、競態、重建及發布邊界。[測試證據](TEST_EVIDENCE.md#2026-12-03-m2-03-最終獨立複驗)
- [x] 完整差異獨立覆核、機密掃描及開發驗收完成，放行本機合併。

## 歷史實作設計候選

以下保留啟動時的候選設計與前置審查歷史，最終行為以已驗收基準的程式碼及測試證據為準。解析工作的 `completed` 只表示 Chunk 已寫回；另建向量工作及 build，綁定既有不可變 grant、來源儲存世代、Chunk 完成雜湊與不可變模型規格。以專用單租戶角色及受限函式讀取指定工作批次，不授予既有 broker／writer 直接讀取 Chunk 表的權限。沿用來源授權鎖序及 epoch，領用、文字放行、寫入和完成階段均須驗證；新鎖排在既有來源鎖之後。

每次 build 以獨立世代派生 point ID，防止舊請求晚到覆寫新索引。Collection 綁定模型 revision、維度與距離，建立或重用時讀回檢查，錯配即拒絕。寫入前持久化完整 manifest 和足以對帳的結果；同一 ID 只有在精確結果可重用時才能重送。回覆遺失先讀回所有預期 ID，核對 payload 與實際向量；結果不明不得宣告完成。PostgreSQL 最終交易重驗授權、租約及 manifest，提交結果不明時以新主庫連線對帳。重建使用新 build；舊孤兒不自動刪除。

Sol High 前置審查補充：接手重新計算也須換世代，或只重送已持久化的不可變結果；必須定義持久狀態機、float32／距離正規化與對帳容差。實際 Chunk 主鍵為租戶、版本及 chunk index，不能假設已有 Chunk UUID。現有 Qdrant 為 `v1.13.6`，須依該版本驗證。`documents` 更新會換授權 epoch，發布後重建須有新受控授權，不得刷新舊 grant；此路徑尚待設計。新階段許可應綁定工作、世代、模型及批次，Qdrant 須有可強制的租戶邊界，不能單靠 payload。

模型及 Qdrant 端點由可信部署設定控制，預設拒絕外部服務與自動雲端 fallback。文字在途處理的期限及回收能力須在具體設計與實測中證明：HTTP 逾時不代表 Ollama 已停止處理。內部向量 build 完成與文件發布分離；既有掃描和發布契約未具證據時，保留 `current_version`，不將向量完成直接轉為文件 `ready`。

2026-11-30 前置審查：Architect 與 Security Reviewer 均為 CONDITIONAL PASS，純模型規格、向量及 manifest 的差異修正後複驗通過。後續對僅含 grant／job 靜態表、無服務權限或資料放行的 0017 範圍取得雙角色前置放行；真實資料授權、外部 I/O 與模型回收契約仍需具體化並覆核。已核對兩者執行紀錄 `turn_context` 均為 `gpt-6.1-sol / high`，分別為 `01a22d11-1138-74e2-8f69-72ca0e79b674` 與 `01a22d11-248c-7bd3-bf06-638c8717bad1`。此前以預設繼承模式啟動的角色實際為 Terra Medium，其建議未作為規範要求的 Sol High 證據。

## 模型初選

優先本機 Ollama 的 BGE-M3 dense embedding：模型卡列出多語、1024 維、8192 token、MIT 授權；Ollama 列出約 1.2 GB 模型檔及本機 API。支援中文不等於已證明繁體中文品質，需使用合成繁體中文資料實測；執行成本取決於硬體及吞吐。替代候選 multilingual-e5-large 同為多語、MIT，但需注意模型專用輸入前綴與長度限制。OpenAI Embedding 為託管付費服務，資料離開本機，沒有額外授權時不呼叫；其維度、限制與定價應以使用時官方文件為準。不可將任何模型品質或部署效能假設為已驗證。

| 候選 | 維度與輸入上限 | 部署、隱私與授權 | 繁體中文品質 |
|---|---|---|---|
| BGE-M3 | 1024 維、8192 token | MIT；可離線執行，Ollama 模型約 1.2 GB；成本為本機運算與維護 | 多語模型，尚無本專案繁體中文實測 |
| multilingual-e5-large | 1024 維、512 token | MIT；可離線執行，需處理 query／passage 前綴，模型卡約 0.6B 參數 | 支援中文訓練資料，尚無本專案繁體中文實測 |
| OpenAI text-embedding-3-small | 預設 1536 維且可縮減、8192 token | 託管服務，依輸入 token 計費；文件會送至服務供應商，適用服務條款而非模型權重開源授權 | 支援多語，尚無本專案繁體中文實測 |

初選 BGE-M3 的理由為多語、較長輸入與可本機執行；真實運行方式仍需滿足在途回收契約，不能因 Ollama 提供本機 API 就視為符合。三者品質比較尚無同資料集證據，不能推論排名。以上規格於 2026-11-30 查閱，費率和供應商條款需在使用前重查。

來源：[BGE-M3 模型卡](https://huggingface.co/BAAI/bge-m3)、[Ollama BGE-M3](https://ollama.com/library/bge-m3)、[multilingual-e5-large 模型卡](https://huggingface.co/intfloat/multilingual-e5-large)、[OpenAI 模型文件](https://developers.openai.com/api/docs/models/text-embedding-3-small)。實際模型版本應以不可變識別與執行環境驗證，不能只依 `latest` 標籤。
