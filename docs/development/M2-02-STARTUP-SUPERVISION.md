# M2-02 啟動監督與資料釋出閘門提案

> **狀態：設計提案，尚未實作、尚未驗收、不得放行。** 本文件整理啟動前置設計與驗收條件，不授權啟動 Worker、MinIO 下載或 PDF Parser，也不代表目前的 Broker 已具備持久監督能力。

2026-11-29 正式路徑選擇由 Linux systemd 直接管理實際 Parser。下方的 Docker 與通用 Supervisor 提案保留作為歷史資料。現行方案及適用證據見 [整合決策](M2-02-COMPOSE-INTEGRATION.md)。

## 範圍與目前 P1

目前 `run_with_stage_watchdog` 先執行 `handle = launcher(hard_deadline)`，之後才進入 `try` 與監督迴圈（[document_index_broker.py](../../apps/api/src/document_index_broker.py#L593)）。目前 MinIO launcher 建立 handle 時就呼叫 `Process.start()`（[document_index_launchers.py](../../apps/api/src/document_index_launchers.py#L139)）；其子程序可能立即對儲存服務發出 GET。Parser handle 在建構時同步呼叫 Docker CLI 的 `Popen`，並啟動 stdin 執行緒寫入 PDF（[document_index_launchers.py](../../apps/api/src/document_index_launchers.py#L421)）。

因此截止時間檢查與 watchdog 接手之間存在 P1 啟動窗口：啟動呼叫可能阻塞、逾時或只完成一部分；Broker 尚未取得可監督 handle 時，子程序、Docker daemon 的建立請求或輸入執行緒已可能開始工作。逾時某個執行緒、停止等待 CLI，或事後呼叫 handle 清理，都不能證明啟動已停止、沒有資料釋出或資源已清除。這是待解的設計風險，不是已證明發生過資料外洩。

## 建議的分階段啟動契約

所有狀態轉移應由預先存在且獨立於 Broker 任務生命週期的可信 supervisor 原子裁定。以下是目標契約，現有程式尚未實作此協定：

1. **建立意圖（intent）**：在可能建立程序或容器之前，由 supervisor 記錄唯一 intent ID、工作與租戶綁定、資源類型、期限及不可重試條件。此紀錄需能在 Broker 中斷後供 supervisor 恢復；Broker 內的 owner 檔或記憶體物件不等於持久化監督紀錄。
2. **Prepare**：建立已登錄、具唯一身分的 handle；此步驟不得啟動子程序、連接 MinIO、送出 GET、建立會執行 Parser 的容器，或傳送任何 PDF 位元組。Supervisor 必須先能接管 intent 與尚未完成的建立請求。
3. **Start inert（惰性啟動）**：啟動只能建立「尚未獲准資料存取」的資源。MinIO 子程序在閘門開啟前不得持有可用來下載的端點／憑證，也不得發出 HTTP 請求。Parser 可預備隔離容器與通道，但 stdin 必須保持空白；不得將 PDF 放入 pipe、命令列、環境變數或其他可供 Parser 讀取的位置。
4. **身分綁定與 READY**：READY 必須由可信通道回報，綁定 intent、challenge、工作授權版本及實際程序／容器身分。單一 stdout 字串或 PID 不足以證明資源身分與隔離設定。Supervisor 核對建立結果與預期映像、設定、daemon／工作階段後，才允許 Broker 要求重新驗證。
5. **重新驗證與 Activation（啟用）**：Broker 以同一工作、租戶、lease token、generation、binding、permit 與授權 epoch 查核資料庫授權，並確認尚未撤權、取消或逾期。Supervisor 以一次性、不可重播的 IPC 訊息開啟該 intent 唯一的資料閘門。MinIO GET 與 Parser PDF stdin 寫入均只能在線性化的啟用點之後發生。
6. **終止狀態**：取消、逾期、撤權、拒絕、回覆遺失或狀態不明皆關閉閘門。`unknown` 是吸收狀態：保留 intent 與資源識別供對帳，禁止重新啟動、重新啟用或自動重試。只有 supervisor 以證據完成對帳並明確結案，才可建立新的獨立意圖。

Supervisor 必須在可能阻塞的 process/container start 呼叫之前存在，並保存進行中的請求及遲到回覆。Broker 或本地 Docker CLI 結束，不代表 daemon 的請求已取消。晚到的 PID／container ID 必須回到原 intent，由 supervisor 綁定與清理；不能因原呼叫已逾時就丟棄識別資料或另開一次啟動。

## IPC、時鐘、撤權與失敗語意

- IPC 須認證雙方身分，將每個訊息綁定不可猜測的 intent ID、資源身分、challenge／nonce、單調遞增版本及授權範圍；防止跨工作混用、重播、偽造 READY 或延遲啟用。逾時、通道中斷、格式錯誤、重複訊息與 ACK 遺失一律關閉閘門並進入可查核狀態。
- Windows Broker、Linux 子程序與 Docker daemon 的 monotonic clock 不可直接比較。期限須由具權威性的單一時鐘域判斷，或由 supervisor 管理並以經驗證的期限／剩餘時間協定傳遞；不得因晚到訊息重新起算完整 TTL。跨時鐘域偏差與 IPC 延遲需納入安全餘裕並測試。
- 撤權與資料釋出無法假定為同時發生。設計須明確定義 activation 的線性化點、撤權如何使尚未啟用的閘門失效，以及啟用後已送出的位元組無法追回。不得宣稱週期性 revalidate 能撤回已送出的資料。
- 保留 `unknown` 並阻止結果回寫或重試；具權威性的對帳只能記錄清理結果並結案，不得重新啟用原 intent。不可把「沒有收到錯誤」、「本地 handle 已關閉」或「CLI 已退出」當成安全成功。

## 必須分開證明的兩類結果

**資料未釋出**與**資源已清理**是不同主張，需各自記錄範圍、時間、來源與證據，不能互相推導：

| 主張 | 所需證據例 | 不足以單獨證明的事項 |
|---|---|---|
| 未釋出資料 | MinIO 合成 HTTP server 的請求計數為 0；Parser 受控 stdin sink／測試替身觀察到 PDF 寫入位元組數為 0；supervisor 證明對應 intent 的 activation gate 始終關閉 | 子程序已退出、Broker 沒有結果、清理成功 |
| 資源已清理 | Supervisor 證明原啟動請求已終結且不會再晚到建立資源，再以原 intent 與完整資源識別查核程序／容器不存在，並確認相關 observer、pipe、暫存資源均已關閉；任一證據未知或 daemon 無法查核時保留 `cleanup_unknown` | GET 為 0、PDF 寫入為 0、直接子程序已 reap、Docker CLI 已退出、單次列舉為空 |

現有 [cleanup_experiment_ledger.py](../../scripts/testing/pdf_sandbox/cleanup_experiment_ledger.py) 明確是記憶體模型，沒有跨程序 CAS、持久化或外部監督保證；[cleanup_stage_protocol.py](../../scripts/testing/pdf_sandbox/cleanup_stage_protocol.py) 是測試替身協調模型，未證明整組程序清理。Parser 目錄中的 owner 識別檔至多提供診斷線索，不是獨立 supervisor 的持久 intent，也不能證明資源仍受監督或已清除。

## 測試與驗收條件

所有測試只用合成資料、隔離測試替身與本機受控服務，不使用企業文件、真實憑證或正式儲存空間。

### MinIO 合成零 GET

使用可計數請求的合成 HTTP server／MinIO fixture，逐一驗證：Prepare、inert start，以及啟用前的逾期、撤權、challenge 不符、READY 偽造／延遲、IPC EOF 或 supervisor 中斷，請求數必須為 **0 GET**。合法且一次性的 activation 最多發出一次 GET；啟用訊息已送出後若 ACK 遺失，結果可能不明，須確認不再重送並依計數記錄實際結果，不預先假設為零。測試還須覆蓋 start 阻塞越過期限、建立結果遲到及 Broker 中斷，確認 supervisor 保留原 intent 並接管晚到資源。

### Parser 合成零 PDF

使用測試 stdin sink 和程式生成的合成 PDF，證明 Prepare、inert container、READY 前及啟用前授權失效、逾期或 IPC 不確定情境的 PDF 寫入位元組數為 **0**。只有同一 intent 身分與授權重新驗證成功並收到一次性 activation 後，才可觀察到預期合成 bytes；啟用訊息已送出後的部分寫入或 ACK 遺失應記為結果不明並禁止重送，不能假設零 bytes。另驗證重播及取消／啟用競態。這些新測試與目前 PDF sandbox 的解析／syscall 合成實驗用途不同，不能以既有 parser 安全測試代替。

### 啟動、撤權與清理故障

- 注入啟動呼叫阻塞、部分建立、回覆延遲／遺失、Broker 被終止、supervisor 中斷及晚到 PID／container ID。啟用前須證明閘門未開、原 intent 保留且不建立第二次啟動；啟用後 supervisor 中斷時不得假定資料未釋出，須驗證子程序通道 EOF／自主期限或另一存續監督者如何在明確上限內停止，並以獨立證據核對精確資源身分。
- 對取消／啟用、撤權／重新驗證、期限／晚到回覆競態，以兩種事件順序測試；唯一線性化結果不得產生第二次啟用。
- 注入 Docker daemon 不可用、inspect／列舉失敗、kill／remove 非零或逾時、pipe 未關閉，確認資料未釋出證據與清理證據分開保存，清理未能證明時維持 `cleanup_unknown`，不接受 Parser 結果、不自動重試。
- 控制訊息、持久 intent、日誌及例外不得包含 PDF、解析內容、token 或憑證；驗證 log 欄位僅包含必要的遮罩識別資料。合法啟用後 MinIO 若須接收下載憑證，必須另設已驗證身分、權限與一次性行為的秘密資料通道；不得把控制通道不含秘密誤解為無須設計憑證交付與清除。

## 分段交付與放行門檻

1. 先完成協定、狀態轉移、時鐘域、IPC 身分與失敗語意設計審查；定義 intent 的持久保存、重啟復原及原子啟用實作位置。
2. 實作並獨立驗證預先存在的 supervisor、持久 intent、晚到資源對帳及 `unknown` 阻擋；不得以目前純 ledger／owner 檔替代。
3. 分別接入 inert MinIO 與 inert Parser，先各自通過零 GET／零 PDF 測試及身分、撤權、逾時故障測試，再由 Broker 整合。
4. 依完整差異重評風險，完成適用的獨立安全／架構審查、實際隔離環境測試、清理故障測試與端到端驗收；記錄審查範圍、執行環境及可重現命令。

在上述證據完成以前，P1 保持開啟：不得將目前流程描述為兩階段安全啟動，不得啟用 Worker 的 MinIO 下載或 PDF Parser 工作，不得把模擬測試、owner 檔、handle 回收或單次子程序退出當成部署放行依據。若 supervisor 身分、持久 intent、時鐘域、資料閘門或任一證據來源無法確認，狀態應標記為未驗證／`unknown` 並維持不放行。
