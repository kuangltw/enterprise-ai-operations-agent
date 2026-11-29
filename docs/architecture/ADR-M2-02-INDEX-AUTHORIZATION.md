# ADR M2-02：索引工作的服務身分與授權生命週期

日期：2026-11-16

狀態：**設計提案；尚未實作或安全驗收**

## 背景

`0012_upload_recovery` 在使用者的有效 Session（工作階段）、租戶成員資格及文件 ACL 驗證通過後，於同一交易確認原始 PDF 已儲存並建立索引工作。工作可能在該 Session 結束之後執行。現行工作表不保存 Session；`0013` 草稿檢查文件 owner、成員資格及直接 ACL，但尚未建立完整的授權生命週期或受信任的 Parser 執行邊界。

## 決策

本提案採用**單租戶 Service Identity（服務身分）執行、持續驗證原發起者目前權限**。只在 0012 的上傳完成交易成功提交後，視為接受該筆索引工作。接受前，原始 Session 必須符合 0012 的檢查；之後，登出或 Session 自然到期不取消已接受的工作，也不授予任何額外資源存取權。工作不是以另一個 Session 重新授權。

受管上傳的不可變 grant 必須由 0012 `finish` 在鎖定並驗證當前 attempt 時建立，包含可信 `actor_id`、attempt ID、namespace、租戶、文件、版本、儲存鍵及世代，並與 attempt 轉為 `stored`、版本儲存確認及工作建立同交易提交。此處指透過前向 Migration 更換受控函式，不能修改已發布的 0012 檔案。同鍵同版本重播僅確認原有已接受工作，不刷新或另建 grant，也不重建已撤銷工作。不得事後以可變 owner、Worker 請求或文件內容推導。若無法建立可信原發起者，包含無法安全歸屬的舊工作，須 fail closed（拒絕處理）並等待受控對帳；不得猜測或自動換用其他使用者。

服務登入限於一個租戶，資料庫只開放經審查的受限操作，MinIO 只授權該租戶必要前綴的 `GetObject`。Parser 不取得資料庫、MinIO、Docker socket 或正式憑證。服務身分只是執行能力，不取代文件來源與使用者授權檢查。

## 授權變更與處理時序

領用、讀取前、送交 Parser 前及完成時均須重新確認：原發起者啟用、租戶及文件啟用、原發起者仍具允許上傳的成員角色與直接 ACL、文件 owner 與可信來源相符、版本已儲存、目前鍵及 Registry 為同租戶同文件同版本的 live 世代，且租約／token 仍有效。此處使用原發起者的直接 ACL 是本切片保守政策，不擴大為任一角色 ACL 即可處理。

ACL 或 Membership（成員資格）撤銷、角色降為無上傳權限、原發起者停用、Tenant 停用或文件失效，均使其尚未完成的工作失去處理資格。撤權交易提交後的新檢查必須拒絕。grant 須綁定涵蓋所有授權變更入口、刪除重建也不可重用的授權世代向量，與撤權原子更新，確保短時間撤銷後再授權不會復活舊工作；單純輪詢現況不足以防止此 ABA 情境。服務登入與租戶的綁定另有自己的世代，領用、階段許可及完成均須核對，不能混同原發起者 grant。重新授權及舊工作重排需另設受控契約，不由本提案自動開放。

已發出的 MinIO GET 或已送出的 Parser 輸入無法追溯收回。每張短期處理許可須綁定工作、租約 token、grant 授權世代、服務綁定世代、階段及有效儲存世代，期限不得晚於租約。獨立可信啟動器／watchdog 必須強制該許可的硬截止，並在下載及解析期間以有界週期重新驗證；資料庫不可用或驗證逾時時不得延長許可。撤權提交後不得核發新許可、續發或跨階段沿用許可，但先前核發的許可仍可能在撤權後啟動，並僅能執行至 watchdog 硬截止。既有處理須在實作與測試明確定義的最長時間內終止／回收並丟棄未提交結果；禁止將輪詢宣稱為瞬間停止。若產品要求撤權回應完成時絕無在途處理或新啟動，必須另實作先拒絕新工作、等待所有處理排空的確認協定。

取消與逾時復原只能改變受限工作狀態及租約；不修改 PDF、Registry 或上傳版本的儲存狀態，也不授權 MinIO DELETE。結果不明時先向主資料庫對帳；不得盲目重送外部副作用。

撤權與領用、各階段許可的核發／續發及完成，均依共同鎖序序列化；許可僅在受控資料庫發放交易成功提交後才算核發。撤權先提交時不得取得新許可或寫入 Chunk；完成先取得必要鎖並提交時，其先前完成的內部 Chunk 可保留，但任何後續讀取與發布仍須重新授權，本切片也不發布版本。撤銷、停權、owner 轉移及服務登入綁定變更，都必須在同一權限變更交易更新相應世代；僅靠獨立通知不構成授權保障。

## 租約與完成的交易契約

建議以資料庫列鎖保護單一工作，於同一交易內驗證 token、世代及授權，以單次資料庫時鐘取值判定完成轉移是否在 lease（租約）期限內，再原子寫入全部 Chunk 並將工作轉為 completed。鎖持有至提交或回滾：競爭者提交後只能看見 completed；回滾後才可領用新 token。這是**期限內接受完成轉移**的契約，不能宣稱實際 durable COMMIT 或其回覆必定早於期限。需要可信的專用寫回交易執行者、短交易與鎖／陳述式時限；Parser 與佇列不得持有其憑證。結果不明時向主庫以原 token、世代與結果雜湊對帳，避免重送文件原文。若要求提交本身嚴格早於期限，現有方案不足，須重新設計。

完成不把版本標記為 `ready`，也不切換 `current_version`；Embedding、Qdrant、檢索授權與發布是後續獨立驗收範圍。

## 比較方案

綁定原始 Session 可使登出撤銷該 Session 的後續工作，但短 Session 到期也會中斷使用者已成功送交的非同步工作。0012 尚未保存建立工作時的 Session，舊工作無法可靠回填；使用其他 Session 補授權會改變授權來源。若產品另要求登出即取消處理，須明確改變本決策並實作持久 Session 綁定及在途排空，不能僅依 Worker 自行查找 Session。

僅以 Service Identity 執行而不重驗原發起者權限，會讓服務在成員資格或 ACL 撤銷後繼續產生結果，故不採用。僅在領用與完成時各做一次現況查詢，亦不足以限制在途工作或偵測撤銷後再授權。

## 對現有草稿的影響與放行條件

- 0012 已以有效 Session 驗證入隊，但不保存 Session；採本決策不需要事後綁定原 Session。仍須以新前向 Migration／受控函式在可信入隊交易原子建立綁定來源與授權世代的 grant，保留 0011／0012 不變條件，不修改已發布 Migration。既有工作預設隔離待對帳；即使能找到 stored attempt，也不能證明過去未發生撤權後重授。任何舊工作再核准都須採另行審查的受控流程，不能自行回填目前 owner 或任意 Session。
- `0013` 草稿目前依可變 owner 查詢，尚無授權世代、處理階段許可、受限取消／排空及可信寫回邊界；寫入後再檢查租約仍不能保證提交早於期限。草稿不得正式套用。（已由正式 `0013_index_auth_epoch` → `0014_index_auth_grant` → `0015_index_auth_consume` 前向 Migration 取代，`0013_index_worker.sql.draft` 保留為歷史廢棄草稿。）
- `document_index_worker.py` 的 `run_job` 保持停用；受控執行入口改由 `document_index_broker.execute_supervised_index_job` 搭配 `document_index_launchers`（`MinioFetchHandle` + `DockerParserHandle`）提供。
- 須在隔離 PostgreSQL／MinIO 以合成資料測試登出及到期、ACL／Membership／角色／租戶撤權、撤權後重授 ABA、每個階段的取消、在途 GET／Parser、資料庫失聯、租約期限及 commit／rollback／結果不明交錯。須測試真實 Parser 隔離、程序與資源清理、跨工作隔離及各層文件原文日誌保護。（已於本機隔離 PostgreSQL + MinIO + `--network=none` Parser 容器完成驗證；詳見 `PROGRESS.md`。）
- 狀態補充（2026-11-27）：本設計已由 `0013`–`0016` Migration（`0016_index_cancel_lease` 強制以四維租約身分呼叫 `cancel_lease` 隔離新舊持有者，並對 `agent_index_broker` 撤銷 `cancel_job`）、`document_index_broker.py` 與 `document_index_launchers.py` 落地，並於 Antigravity 環境通過強制唯讀 `agy-architect` 與 `agy-security-reviewer`（`Model: pro`）多輪替代審查；仍維持 `run_job()` 停用、不發布版本（`current_version IS NULL`）、不實作 Cleaner `DELETE`（延後至獨立高風險審查）、啟動監督窗口 P1 待補。正式合併前仍應由 `gpt-6.1-sol / high` 補做最終覆核。
- 狀態補充（2026-11-29）：M2-02 正式 Parser 由 Linux systemd system manager 直接監督。`run_job(job_id, deployment=...)` 只接受可信部署層提供的單租戶設定並使用 systemd。原許可、硬截止、隔離與未知回收契約繼續適用。Docker Parser 僅供隔離回歸。部署與驗收證據見 [整合決策](../development/M2-02-COMPOSE-INTEGRATION.md)及[驗收證據](../development/TEST_EVIDENCE.md)。
