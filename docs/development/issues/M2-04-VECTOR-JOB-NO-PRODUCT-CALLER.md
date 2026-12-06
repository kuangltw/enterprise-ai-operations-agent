# M2-04 向量工作登錄沒有產品呼叫端

- 狀態：**未解決（Known Issue）**，部署前阻斷。嚴重度依 R07 疑慮建議以 P2 追蹤；不是 M2-04-D 差異引入的缺陷。
- 來源：M2-04-D 設計 §2 限制 4（v1 起揭露）；R07 FULL architect（同模型獨立審查，備援）疑慮 Q06 以 `grep` 確認 `apps/api/src` 沒有呼叫端。
- 相關契約：[M2-03 I/O 契約](../M2-03-IO-CONTRACT.md)（`vector_index.accept_initial` 只授予 `agent_runtime`，由「持有 runtime DB 身分的可信程式」呼叫）。

## 現象

- 文件上傳並解析完成後，必須以 `agent_runtime` 身分呼叫 `vector_index.accept_initial(tenant, parse_job_id, hybrid_model_hash, request_key)` 建立向量工作，`vector_index_worker` 才會建立 Dense＋Sparse build。
- 目前 `apps/api/src` 沒有任何程式呼叫它。正式環境上傳的文件會停在「解析完成、沒有向量工作」，永遠無法發布與被檢索。

## M2-04-D 的處置

- D1／D2 由測試扮演可信登錄程式（設計 §3 步驟 4），只用既有授權函式，不直接寫入工作、build、完成或發布資料。
- 因此 D1 證明的是「登錄之後」的全鏈，不能當成自動化上傳到可檢索的證據。

## 修正方向（待決定）

- 由解析 Worker 在完成解析的同一交易或其後的可信步驟呼叫 `accept_initial`；或
- 新增專用的登錄 Worker／排程，掃描「解析完成且無向量工作」的版本後登錄。
- 兩者都要決定冪等鍵（`request_key`）、失敗重試、模型規格切換時的行為，並補整合測試。

## 驗收條件

- 正式部署路徑上傳一份 PDF 後，不需人工或測試介入即可建立向量工作、build，並由 Owner 發布後被 Search／Ask 取得。
- 新增整合測試涵蓋重複登錄（冪等）、解析失敗不登錄、跨租戶不可登錄。

## 部署前必要驗收（同一批，來源 R07 D03）

- Qdrant 唯讀權杖經 UDS Token Broker 簽發（API 與 Broker 不同 OS 帳號）的路徑；D 以測試簽發的權杖替代（設計 §2 限制 5），由 B 的三帳號整合涵蓋。
- 正式 ASGI 伺服器（uvicorn）與 Nginx 反向代理路徑；D 以行程內 `TestClient` 執行。
- 正式 `systemd --system` PDF Parser；D 以 Docker 無網路 Parser 執行（設計 §2 限制 1）。
