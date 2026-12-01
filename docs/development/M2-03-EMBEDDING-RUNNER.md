# M2-03 本機 Embedding 程序候選設計

狀態：Architect 與 Security Reviewer 前置審查允許合成資料依賴實驗；實驗及正式實作均尚未完成，不代表正式資料可放行。

優先評估 BAAI BGE-M3 官方 ONNX dense 模型。官方 `onnx/` 約 2.29 GB，含外部資料檔；模型、tokenizer、runtime 須固定完整 revision 與逐檔摘要，離線載入並拒絕路徑逸出、未列檔案與自動下載。以 CPUExecutionProvider、單執行緒及無網路程序先用合成資料驗證。模型本身為 1024 維，圖的實際輸出與 CLS pooling 須對照官方參考實作，不得猜測。來源：[模型檔案](https://huggingface.co/BAAI/bge-m3/tree/main/onnx)、[官方推論實作](https://github.com/FlagOpen/FlagEmbedding/blob/master/FlagEmbedding/inference/embedder/encoder_only/m3.py)、[ONNX Runtime 執行緒文件](https://onnxruntime.ai/docs/performance/tune-performance/threading.html)。

候選流程為：先持久寫入 fence，啟動不含文字的獨立 systemd 程序，離線載入與合成 warmup 後送 PREPARED；Broker 核發短期 permit 並送含期限及 challenge 的 ARM；同一推論程序安裝 CLOCK_MONOTONIC 絕對 SIGKILL 計時器及 TSYNC seccomp，再送 READY。Broker 驗證 invocation、時間域及授權後才一次交付文字。PREPARED 或 READY 都不能取代授權。不得把 HTTP timeout、socket 關閉或 SIGKILL 發送視為已回收。

首輪合成實驗候選：單批一個 Chunk、最多 16 KiB UTF-8 與 512 tokens（含特殊 token，不截斷）、預載最多 120 秒、工作 permit 最多 30 秒、8 GiB memory、單核、無 swap/GPU/網路。這些僅為待測參數，不宣稱模型符合其時限。核心截止須在 permit 到期前預留可確認回收時間；剩餘時間不足即拒絕放行。

採限長、版本化私有框架綁定 build、batch、內容雜湊與模型設定；拒絕無效 UTF-8、NUL、重複索引、超限、截斷、錯誤筆數／維度與非有限數值。輸出按已審 L2 float32 規則處理；凍結結果方可重送。原生函式庫 stdout／stderr 不得輸出原文、向量或憑證至一般日誌。

持久 fence 位於模型專用目錄，含啟動意圖、unit、job/build/batch 與時鐘身分，不含文字及憑證；寫入並同步後才啟動。僅在原啟動請求終結、systemd 無未完成工作、原 invocation 停止且精確 cgroup 為空，並已確認結果接收或丟棄後解除。查核失聯或回收不明持續封鎖，且跨新 build、租約、binding 及 Worker 重啟；不可改用新 unit 名稱繞過。

合成可行性驗證須量測冷載入、warmup、CPU／記憶體與多種輸入長度，並驗證 guard 後無延遲建立執行緒、圖輸出與官方 dense 結果一致。另驗 READY 前後撤權、Broker 死亡、真實截止、輸出超限、管理查核失聯、精確回收及持久封鎖。若 runtime 與 seccomp 或期限不相容，先調整候選方案並重審，不得暗中放寬原契約。
