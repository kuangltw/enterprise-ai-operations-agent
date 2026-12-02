# M2-03 Embedding 與向量索引候選設計

> **狀態：候選概念規格，尚待 Architect 與 Security Reviewer 依完整契約獨立覆核；尚未實作，亦未經整合或執行環境驗證。** 本文件補充 [M2-03 工作計畫](M2-03-PLAN.md)，不取代既有授權、掃描與發布契約。任何實作須先完成前置覆核，並依完整差異重新評分及覆核。

> 以下保留當時的候選設計。M2-04 內部授權文件發布政策另由 [ADR 0007](../adr/0007-m2-04-internal-publication-and-hybrid.md) 修訂。

## 1. 範圍與不變條件

本階段候選範圍是：從已寫回 PostgreSQL 的 Chunk 受控取得文字、產生 Embedding、寫入 Qdrant，並持久記錄索引 build 的狀態與可對帳結果。此階段不含 Hybrid Retrieval、問答或 ERP Agent。

- PostgreSQL 是授權、來源文件、索引工作及發布狀態的權威來源；Qdrant 是可重建的索引投影。
- Chunk 工作 `completed` 只表示 Chunk 已寫回，不表示向量 build 完成、文件可發布或可查詢。
- build 完成不得自動發布文件。發布仍須原有安全掃描證據及授權證據，並遵守既有 `ready`／`current_version` 契約；條件不全時保留原可查詢版本。
- 租戶、文件版本、工作、grant、build 世代、模型規格與 Qdrant collection 必須有可驗證的綁定。不得只靠 Qdrant payload 達成租戶隔離。
- Cleaner DELETE 維持禁止。孤兒 build 或 point 不因重試、發布或重建而自動刪除。

## 2. 持久化工作與 build 世代

候選資料模型將向量處理獨立於解析工作，至少分開表示 vector grant、vector job、build、head 與 operation。欄位、主鍵、唯一約束、狀態轉移及資料庫角色仍待具體 Schema 設計與覆核，不應把本節視為 Migration 規格。

具體候選狀態：job 為 `pending → processing → completed`，另有 `retry_wait`、`failed` 與 `revoked`；build 為 `collecting → frozen → verified`，另有 `write_unknown`、`abandoned` 與 `mismatch`。每次 claim 核發新 token 及 build UUID，過期接手將舊 build 排除於有效 head；同一租約只可重送已凍結的同一結果。重建失敗時保留原 head。完成 operation 以工作、token、build 及 manifest hash 對帳，最終交易結果不明須重新連接主庫；尚未查到完成不等於原交易已回滾。

- 每次成功 claim 都建立全新的 build UUID；接手重算亦須建立新世代。唯一例外是重送已持久化且不可變、結果已完整驗證的 operation，不得重用舊世代重新計算。
- point ID 必須包含或可無碰撞地派生自租戶、文件版本、Chunk 識別及 build 世代。實際 Chunk 識別應遵循現有主鍵（租戶、版本、chunk index），不得假設存在 Chunk UUID。
- 所有外部寫入均先屬於明確 build。內部已驗證 build 的候選 head 與已發布、可查詢 head 分開；只有通過獨立發布契約的 build 才能成為可查詢索引。舊 build 的遲到寫入只能落在舊世代 ID，不得覆寫新 build 或改變任何 head。
- 寫入 Qdrant 前，先凍結完整 manifest：預期 point ID、payload、模型 revision、向量維度、float32 向量與可供精確對帳的內容。凍結後不得原地修改；變更輸入或重算必須建立新 build。
- manifest 不完整、無法確認持久化或其雜湊不符時，不得送出 Qdrant 寫入。失敗、逾期、撤權或結果不明均需留下可恢復且可審計的持久狀態。

## 3. 授權、鎖序與來源 epoch

向量處理須有獨立、受控且可撤銷的 grant/job/build 授權，不能沿用解析工作完成狀態當作外送授權。grant 在 claim 之前接受，綁定租戶、來源文件版本、來源工作、授權世代及用途；claim 才產生 build，後續短期 permit 再綁定 job、build UUID、完整租約、模型規格、文字批次與期限。具體欄位與建立流程待設計覆核。

- 使用 PostgreSQL epoch 與來源資料共同鎖定、驗證。所有會讀取或放行文字、領用工作、寫入結果或完成 build 的步驟，均須按一致鎖序檢查 grant、job、build/head 與來源 epoch；新鎖必須排在既有來源授權鎖之後，避免反向鎖序。
- 發布文件版本時會更新 document epoch。epoch 改變後，舊 grant 失效；發布後若需重建索引，必須重新取得受控授權。不得延長、刷新或重新解釋舊 grant 以跨越 epoch 變更。
- 候選重建入口由可信 API 接受帶冪等鍵的新請求，交易內驗證有效 Session、使用者、租戶、角色及直接 ACL，並核對目前 owner 仍為原發起者；建立新的不可變 grant 捕捉當下 epoch，舊 grant 僅作來源證據。相同冪等鍵不得刷新授權；接受後 Session 到期或登出依既有契約不取消已接受工作。Owner 變更後的重新授權政策尚待釐清。
- 文字放行前依共同鎖序重驗授權、期限、租約、epoch、job/build 所有權及預留處理時間。許可核發的交易提交是授權線性化點；既有 ADR 允許已核發短許可在撤權後啟動，並受原硬截止及回收契約限制。不得宣稱資料庫重驗與後續通道傳送具原子性。
- Qdrant 寫入不代表使用者獲得查詢權限。後續查詢仍須由 PostgreSQL 授權決定；本階段不實作查詢路徑。

## 4. 向量規格與凍結資料驗證

向量表示候選固定為 float32；每一向量執行 L2 正規化，Qdrant 距離採 Dot。這是候選契約，尚待以所選模型輸出、數值邊界及 Qdrant 1.13.6 實測覆核。

- 送出前驗證向量維度、有限數值、正規化結果、模型 revision、輸入對應關係、Chunk 數量及 manifest 雜湊。NaN、Infinity、維度錯誤、缺漏、重複或順序不符一律拒絕。
- 凍結 manifest 後才可呼叫 Qdrant。任何 Qdrant 回覆不明或重試前，須讀回全部預期 ID，逐筆核對 ID、完整 payload 及向量值；不得只依賴 upsert 回覆、count 或 payload filter。
- 浮點比較的序列化方式、允許誤差及是否以固定位元表示核對仍待決；須證明對帳標準不會把不同向量誤認為相同結果。無法精確或依已核准容差驗證時，標記結果不明並封鎖完成。
- PostgreSQL 最終完成交易須重驗授權 epoch、grant、job/build、不可變 manifest 與完整 Qdrant 對帳證據，僅在條件一致時推進內部候選 head／狀態；不可因此更新可查詢 head。若 commit 回覆不明，使用新的主庫連線查詢權威狀態對帳；不得盲目再做一次可能改變狀態的提交。

## 5. Qdrant 租戶邊界與憑證

候選採用 Qdrant 1.13.6 下每租戶、每模型建立實體 collection，避免以共享 collection 的 payload filter 作為唯一隔離邊界。collection 命名、建立生命週期、備援與遷移方式仍待覆核。

- Worker 僅持有該租戶及該模型 collection 範圍的 scoped `prw` JWT；不得持有 Qdrant admin key。管理憑證只能留在可信管理面，不得注入一般 Worker 或模型子程序。
- Qdrant 1.13.6 的 `prw` 權限包含同一 collection 的讀、寫與刪除能力。因此此憑證**可刪除該 collection 內資料**；不得將它描述成 upsert-only，產品流程也不得加入刪除呼叫。2026-11-30 Security Reviewer 區分此可重建索引的同租戶權限風險與 MinIO 原始物件 Cleaner DELETE 禁令：在實際證明單租戶隔離、管理密鑰分離及 PostgreSQL 授權後，受限 proxy／upsert-only 是非阻塞強化，不另設為 P1 門檻。
- 建立或重用 collection 時，必須核對租戶／模型對應、維度及 Dot 距離設定；任何不符即停止，不可自動覆寫既有 collection 設定。
- 建立實際 collection 權限隔離、JWT scope 及所有讀回對帳請求的負向測試；確認錯租戶、錯模型、越界 collection 與缺少授權均被拒絕。

## 6. 本機模型程序隔離與失敗封鎖

候選本機模型執行方式為每一批次使用 systemd 獨立 CPU 進程；不得在一般 Worker 內直接載入模型並以 HTTP timeout 作為停止證明。

1. 啟動獨立進程並載入指定不可變模型 revision；載入完成後安裝核心 deadline／強制終止監督及 TSYNC seccomp 限制。
2. 只有在監督器確認 deadline、程序身分、隔離與限制已生效後才發出 READY。READY 是必要條件，不等同授權。
3. Broker 收到 READY 後，在文字放行前重新驗證 grant、document epoch、job/build、期限、租約與剩餘處理預算；重新驗證成功才以一次性通道交付該批文字。
4. 父程序與模型進程須受原始授權期限及核心 deadline 約束；期限到期即強制終止，並確認進程及其受控執行範圍回收完成。
5. 若進程失聯、deadline 狀態不明、強制終止結果不明、systemd 管理查核失聯或回收無法確認，持久封鎖該批次／build 的後續放行與 claim，直到可信管理面完成對帳。不得把 HTTP timeout、socket close 或工作取消回覆視為模型已停止。

Ollama HTTP timeout 只能表示呼叫端停止等待，不能保證 Ollama 服務端已終止推論或不再處理文字。因此 Ollama HTTP 路徑不能單獨滿足上述硬截止與回收契約；若仍要採用，必須提出可強制且可實測的替代監督邊界並經覆核，否則不得作為受授權文字的執行路徑。

## 7. 狀態完成與文件發布分離

候選狀態機應區分 grant、job、build、operation 與索引 head，涵蓋待領用、領用中、模型執行中、manifest 凍結、Qdrant 寫入中、對帳中、完成、失敗、結果不明及封鎖等必要狀態。精確狀態名稱、轉移條件、租約與復原流程尚待資料庫／外部 I/O 契約設計及獨立覆核。

即使 build 與 Qdrant 對帳完成，也只表示該 build 已準備好供後續受控發布流程參考。文件 `ready`、`current_version` 或其他可查詢狀態仍須由原安全掃描、授權證據及發布交易共同決定；缺少任一證據、epoch 已變或結果不明時，不得發布，也不得自動移動 head 以取代文件發布契約。

## 8. 待決細節與實作前置條件

以下項目須在實作前補成可審查契約：

- vector grant/job/build/head/operation 的 Migration、約束、狀態機、資料庫角色權限，以及與既有索引工作及來源鎖的精確關係。
- 每批文字大小、模型 deadline 預算、硬體資源上限、失敗恢復期限與持久封鎖的解除／管理查核程序。
- float32 序列化、L2 正規化容差、manifest 雜湊格式、Qdrant 完整向量讀回比對及 commit 不明對帳演算法。
- Qdrant 1.13.6 scoped `prw` 的實際 collection scope、JWT 生命週期與其刪除能力的風險處置；確認無法取得足夠最小權限時，不得把風險隱去。
- systemd 單批次模型進程的核心 deadline、TSYNC seccomp、READY 訊息身分驗證、一次性交付、失聯與回收不明的持久狀態，以及真實模型下的 CPU、記憶體與延遲需求。
- 發布後重建時的新 grant 核發流程，以及如何保留原掃描與授權證據，不讓 build 完成自動發布。
- 確認目前限定的純模型規格及向量驗證工作不越過前置審查範圍；任何 PostgreSQL、Qdrant 或模型程序 I/O 整合均先補齊設計並完成 Architect 與 Security Reviewer 覆核。

## 9. 必要測試與驗證證據

下列是未來實作的驗收需求，不代表測試已執行或通過。測試須使用合成資料，記錄版本、環境、指令及結果。

- **模型與向量單元測試：** deterministic fake、模型 revision／維度／輸入限制、float32、L2 正規化、Dot 相容性；拒絕 NaN、Infinity、錯誤維度、Chunk 對應錯誤及 manifest 變更。
- **世代與競態測試：** claim 必產生新 build UUID；舊 build 遲到寫入不能覆寫新 build；同一不可變 operation 可安全重送；重新計算必換世代；lease 逾期、worker 重啟及雙重 claim 不破壞 head。
- **授權與鎖序測試：** 領用、文字 READY 後放行、Qdrant 寫入前、完成交易均重驗 grant／租約／epoch；撤權、文件發布改 epoch、授權到期及跨租戶競態均拒絕後續放行；發布後重建須取得新 grant，舊 grant 不可刷新。
- **manifest 與結果不明測試：** Qdrant 寫入成功但回覆遺失、部分寫入、重複 ID、payload 被改、向量被改、缺少 point、讀回逾時；均須完整讀回所有預期 IDs 並逐項對帳，未能證明一致時不得完成。
- **PostgreSQL 整合測試：** 真實 Migration、角色權限、鎖序、交易 rollback、head 原子切換、完成交易回覆不明後以新主庫連線對帳，並證明權威狀態只有一個有效 head。
- **Qdrant 1.13.6 整合測試：** 真實 scoped JWT、每租戶／模型 collection、維度與距離設定、完整 ID/payload/vector 讀回；錯租戶、錯模型、越界 collection、未授權讀寫及刪除能力均有負向測試。不可只用 fake 取代此項權限證據。
- **模型程序隔離 E2E：** 每批 systemd CPU 進程、READY 前不送文字、READY 後撤權零文字放行、deadline 強殺、TSYNC seccomp 確認、worker／broker／管理查核失聯、進程回收不明後持久封鎖及管理面對帳解除；以真實選定模型驗證，不以 HTTP timeout 推論回收成功。
- **發布端到端測試：** build 成功但掃描未完成、掃描失敗、授權撤回、epoch 改變、Qdrant 結果不明時均不得發布或取代原 `current_version`；僅完整滿足原掃描與授權契約時才可沿既有流程發布。
- **完整差異審查與機密掃描：** 實作後依差異重新評估風險，完成 Architect 與 Security Reviewer 覆核、受影響測試、完整必要整合／E2E、Gitleaks 暫存區掃描及驗收紀錄；不得以本概念文件或前置審查取代實作覆核。

## 10. 狀態聲明

本文件是設計候選，不是已核准的完整 I/O 契約。依 2026-11-30 M2-03 工作計畫，Architect 與 Security Reviewer 前置結果為 **CONDITIONAL PASS**，只允許既定範圍內的純模型規格與向量驗證先行；資料庫及外部 I/O 完整契約、Qdrant 權限處置與真實模型進程回收方案仍待補齊和獨立覆核。本文未執行實作、整合、E2E 或效能測試，不宣稱任何設計已實測或驗收。
