# M2-03 PostgreSQL、模型與 Qdrant I/O 候選契約

> **狀態：供 Architect 與 Security Reviewer 進行 Sol High 前置覆核的候選文件。** 這份文件將既有 M2-03 設計及 0013–0016 授權語意整理成可審查的 I/O 邊界；不是已核准 Migration、SQL 簽章或實作規格。資料欄位、資料庫函式簽章、程序訊息格式和數值容差尚有未定項目。本文未宣稱任何新契約已實作或測試。

## 1. 名詞與身分不可混用

向量處理以獨立身分串接，但每項都有自己的用途及生命週期：

| 身分 | 用途與不變條件 |
|---|---|
| `grant` | 可信 API 接受的不可變處理授權快照，綁定租戶、文件／版本、來源解析工作、原發起者、來源儲存世代、授權 epoch 與用途。它不是工作租約或文字放行許可。撤權或 epoch 變更後不得刷新舊 grant。 |
| `job` | 可重試的向量處理工作，與解析工作的 `completed` 分開。該狀態只表示 Chunk 已寫回 PostgreSQL。 |
| `lease` | 一次 claim 的持有權，由 token、generation、服務 binding 及到期時間共同識別；過期持有者不可操作接手後的工作。 |
| `build` | 一次計算世代；每次新 claim 或重新計算均建立新 UUID。只可對同一租約重送已凍結、不可變且已核對的結果。 |
| `permit` | 一次短期、限階段、限批次的文字放行許可，綁定 grant、完整 lease、build、模型規格及硬期限。許可本身不延長 grant 或 lease。 |
| `head` | PostgreSQL 管理的候選 build 指標，與已發布、可查詢的文件版本／head 分開。Build 驗證不得自動發布或切換 `current_version`。 |
| `operation` | 可對帳的外部 I/O 單位，例如批次模型輸出或 Qdrant 寫入；以 build、凍結 manifest hash 與操作識別互相綁定。 |

以上是語意邊界，不預設它們必須各自成表，也不替它們指定欄位或主鍵。所有引用必須可驗證地包含租戶範圍；不可只憑 Qdrant payload 證明隔離。

## 2. 建立授權、claim 與鎖序候選

1. 向量 grant 由受信任入口在資料庫交易中建立，來源必須是已完成 Chunk 寫回的解析工作及其不可變入隊授權。不得由 Worker、模型程序或目前可變 owner 推導 grant。冪等重播不得刷新 grant。
2. Claim 以單一原子資料庫操作競爭取得可領工作；成功時驗證 tenant/service binding、job、grant、目前 epoch 與來源仍有效，建立新 lease 身分及全新 build UUID。若來源、授權或隔離條件不成立則拒絕。失敗接手重新計算須使用新 build；舊 build 永不成為新 build 的寫入目標。
3. 所有涉及來源授權的交易沿用 0015 的共同來源鎖序與鎖語意；檢查順序是先取得既有來源授權鎖並驗證 grant／epoch，再依一致次序鎖定向量 job、build/head、permit 或 operation。新鎖只能接在既有來源鎖之後。新函式不得另造反向順序，也不得以稍後讀取取代交易鎖下的檢查。
4. 已實作的 0016 lease fencing 語意可作參考：變更或取消只能作用於同時符合 job、lease token、generation、binding 的當前持有人，並核對不可變 grant。M2-03 新函式簽章仍待設計，不代表目標部署已驗證。
5. 發布會改變 document epoch；舊 grant 隨即不可再授權新批次。若發布後需要重建索引，由受控入口重新驗證當前 Session、使用者、租戶、角色、直接 ACL 及既有重建政策，核發新的受控 grant，捕捉當下 epoch。新 grant 的冪等鍵只識別同一請求，不得重新授權舊 grant。Owner 變更後由誰可重建仍待定。

首次接受只可由已完成解析工作與原不可變 grant 推導 actor，並驗證原 epoch；不能接受呼叫端替換 actor。發布後重建候選要求目前 owner 仍為原 actor，否則拒絕；新 grant 檢查沿用 `lock_source` 的鎖序與來源條件，但以新 grant 的 epoch 驗權，原 grant 僅證明來源。新增鎖固定依序為 parse job → vector job → build → permit → operation → candidate head；同類多列依主鍵排序，短路徑不可鎖定新工作後回頭取得來源鎖。外部 I/O 不在交易內，取得所有必要鎖後以一次資料庫時鐘判斷期限。

## 3. Chunk 文字讀取與短期許可

- Chunk 只可由受限資料庫介面讀取指定租戶、指定版本及指定 job/build 批次；不授予一般 broker、writer 或模型程序直接讀取 Chunk 表的權限。現有 Chunk 識別以租戶、版本與 `chunk_index` 為準，不假設有 Chunk UUID。
- 讀取前及 permit 核發前，依共同鎖序重新驗證 grant、來源 epoch、job/build、lease、服務 binding、permit 用途及剩餘期限。Permit 的資料庫交易提交是該批文字放行的授權線性化點。
- 僅於隔離模型程序完成初始化並送達可信 READY 後，broker 才重新驗證並以一次性通道交付該批文字。READY 只證明候選執行環境初始化狀態，不能取代授權檢查。傳送後不得宣稱資料庫重驗和通道交付具原子性。
- 不得跨批次、跨階段或跨 build 重用 permit；撤權提交後不得核發新 permit、續期或把舊 permit 用於下一批。0015 既有契約允許已核發短許可在撤權後啟動；其處理只能持續至原許可硬期限，且須遵守確認終止與回收契約。
- Permit 到期不得晚於 lease 或原授權硬期限。每批大小、期限預算、permit 資料欄位及 READY 身分驗證格式尚待定義與覆核。

## 4. 凍結、Qdrant 寫入與 unknown 對帳

1. 產生向量後，先持久化完整、不可變 manifest，內容至少可重建預期 point ID、完整 payload、模型及 revision、維度、float32 向量與每個 Chunk 的對應。Manifest 尚未持久確認、欄位不完整或雜湊不符時，不得呼叫 Qdrant。
   每次初次寫入或重送前，須在共同鎖序下重驗 grant、epoch、完整 lease、服務 binding 與 build，並核發對應階段的短許可；撤權後不得核發新許可或啟動新的跨階段寫入。已核發許可的請求可能晚到，只能影響其舊 build，不能據此發布。
2. Point ID 必須在租戶、文件版本、Chunk 識別及 build 世代間無碰撞；舊 build 的遲到寫入只可落在自己的舊世代 ID，不能覆寫新世代 point 或改變 head。
3. Qdrant 目標固定候選為 v1.13.6 的每租戶、每模型實體 collection。Worker 僅取得該 collection scoped `prw` JWT，不取得 admin key。此權限包含讀、寫及刪除；不可稱為 upsert-only，也不可由產品流程呼叫刪除。依既有安全判定，proxy/upsert-only 屬非阻斷強化；必要邊界是實測證明單租戶 collection scope、管理密鑰分離及 PostgreSQL 授權。Cleaner DELETE 指 MinIO 原始物件，仍禁止啟用。
4. 建立或重用 collection 時讀回確認租戶／模型綁定、向量維度及 Dot 距離設定；不符即停止，禁止自動改寫 collection 設定。候選向量採 float32、L2 正規化、Dot 距離。
5. Qdrant 寫入逾時、連線中斷或回覆不明時，持久記錄 operation 為結果不明；不得盲目重送或完成工作。先依凍結 manifest 讀回所有預期 point ID，逐項核對 ID、完整 payload 與向量。Count 或 upsert 回覆不足以證明完整性。缺漏、額外不符、讀取失敗或任何差異均保持 `unknown`／`mismatch` 並封鎖完成；只有全數一致才可記錄驗證證據。
6. 浮點序列化、位元表示或比較容差尚未決定。若採容差，須由覆核確認不會把不同結果視為相同；無法證明相同時不得完成。

對帳發現缺點時，在原租約與授權仍有效的前提下，只能重送已凍結 manifest 的完全相同內容；已存在點不符則標記 mismatch，不自動覆寫。租約失效後重新計算須換 build。PostgreSQL 完成以固定 operation ID、token、build 與 manifest hash 冪等，回覆不明先對帳。
7. PostgreSQL 完成交易再次鎖定並驗證授權 epoch、grant、完整 lease、build、凍結 manifest 及 Qdrant 全量對帳證據，然後只更新內部候選狀態/head。若 commit 回覆不明，改用新的主庫連線讀回權威狀態與 operation 對帳；尚未讀到完成不是回滾證明，不得盲目重做狀態變更。孤兒 build/point 不自動刪除。

## 5. 模型程序與期限／回收

- 每批使用 systemd 監督的獨立 CPU 模型程序與不可變模型 revision；不在一般 Worker 內載入模型，也不以 Ollama HTTP timeout、socket close 或取消回覆代表運算停止。
- 模型載入及合成輸入 warmup 完成後，同一推論程序安裝核心 deadline 與 TSYNC seccomp；監督器確認程序身分、隔離設定及期限，只有上述狀態可驗證後才接受 READY。文字只在 READY 後、permit 重驗通過時以一次性通道放行。
- 父程序和模型程序均受 permit 原期限與核心 deadline 約束；到期強制終止並確認進程與受控執行範圍（含 cgroup）已回收。期限不得因重試、重連或 permit 更新而延長。
- 管理查核、程序狀態、強制終止或 cgroup 回收任一失聯／不明時，以穩定 job／執行資源身分持久封鎖新 claim、文字放行及完成；封鎖跨 build、新租約、Worker 重啟與 binding 換代。只有可信管理面證明原受控執行範圍已回收才可解除。解除方式、持久狀態位置及核准角色尚待設計，不能以逾時推定已回收。
- 真實模型 revision、systemd unit／cgroup 配置、硬截止實際值、資源上限、READY 認證及失聯故障復原均未在本文件驗證。

## 6. 狀態隔離及發布界線

> 本節保存 M2-03 驗收時的發布界線。自 M2-04 起，內部授權文件發布的掃描條件依 [ADR 0007](../adr/0007-m2-04-internal-publication-and-hybrid.md) 與 [M2-04 I/O](M2-04-IO-CONTRACT.md) 執行。索引完成與發布分離的界線繼續適用。

候選轉移方向如下，精確狀態名稱與可重試邊界仍待覆核：

| 物件 | 候選狀態／結果 |
|---|---|
| Job | `pending → processing → completed`；另有 `retry_wait`、`failed`、`revoked`。Lease 逾期後不可延用舊持有人身分。 |
| Build | `collecting → frozen → verified`；另有 `write_unknown`、`abandoned`、`mismatch`。重新計算使用新世代。 |
| Operation | `prepared → submitted/unknown → reconciled`；僅凍結的同一 operation 可安全重送，且須遵守先讀回對帳規則。名稱待定。 |
| Head | 內部候選 head 僅由已核驗完成交易更新；對外已發布／可查詢 head 僅由既有發布契約更新。 |

任何模型或 Qdrant 成功都不授與查詢權。索引完成不代表文件 `ready`，不移動 `current_version`，也不取代安全掃描、授權證據與發布交易；條件不全或結果不明時保留原可查詢版本。M2-03 不包含 Hybrid Retrieval 或問答。

## 7. 待覆核的 SQL／資料及執行細節

本候選刻意不捏造下列規格，須由前置設計與獨立覆核確定：

- 新增的 Migration 物件、表／欄位／型別、主鍵與外鍵、唯一與檢查約束、索引、保留政策，以及 grant/job/build/head/operation 的實際儲存方式。
- 所有新增受控 SQL 函式的 schema、精確簽章、參數順序、回傳型別、錯誤碼、owner、`SECURITY DEFINER`／`search_path`、欄位 ACL 及 broker/writer/runtime 權限矩陣；0015／0016 已實作函式提供既有鎖序與安全語意依據，不能代替新函式設計。
- 向量 grant 的核發身分、冪等 key 持久化、撤銷表示方式、owner 變更後重建資格與文件發布後原掃描證據如何關聯。
- 索引工作從解析完成到 vector job 的建立／重播規則，lease 長度與接手條件，持久封鎖及人工解除權限。
- 批次大小、模型輸入上限、預留時間、deadline 數值、float32 manifest 編碼/hash 規格與向量逐項比對標準。
- Qdrant collection 命名、JWT 建立／輪替／到期／撤銷流程，以及 v1.13.6 對 scoped `prw` 權限的實際隔離行為。
- systemd READY 訊息認證、cgroup 回收判定、管理面失聯的持久封鎖資料結構及可信解除流程。

若候選方向不可行，須帶具體證據回到審查中調整契約；不得把未定欄位或額外強化逕自轉成阻斷條件。既有授權、撤權、線性化、原硬期限、確認回收、租戶邊界、結果 unknown 不得假定成功等必要條件仍須保留。

## 8. 審查與驗證狀態

- **已存在的前置審查：**M2-03 DESIGN／PLAN 記錄 Architect 與 Security Reviewer 的 Sol High 結果為 CONDITIONAL PASS；範圍只容許純模型規格及向量驗證先行，未涵蓋本文完整 PostgreSQL／Qdrant／模型程序 I/O 契約。本文補上後仍待雙角色各自前置覆核，不能沿用條件式結果視為本文已核准。
- **本文實作狀態：**僅新增候選文件；沒有改程式、Migration、測試或執行邏輯。
- **本文測試狀態：**尚未執行測試、資料庫 Migration、Qdrant 整合、模型隔離或 E2E。文件內容與實際部署可行性仍未驗證。
- **後續驗收：**待雙角色明確核定 I/O 契約範圍後，實作仍須按完整差異重新評分、接受必要獨立覆核，並執行合成資料 PostgreSQL／Qdrant 整合、模型程序期限／回收及授權撤權案例。本文不能替代上述證據。

## 9. 受限工作生命週期前置安全條件（2026-12-01）

以下為 Security Reviewer 對下一工作包的前置設計，不表示已實作。範圍限受控接受、單租戶服務綁定及 metadata 租約，不含文字讀取、處理 permit、向量完成或發布。

- 0017 的靜態資料不能自動變成可領用授權。須有不可變受控接受證據，與 grant、租戶、issuer binding 及操作綁定，僅由受限接受函式在同一交易建立；缺此證據的舊資料維持隔離。
- Initial 從已完成解析及原 accepted grant 推導 actor、來源及原五項 epoch，不讓呼叫者替換 actor；原 Session 到期或登出不撤銷已接受工作。Rebuild 必須由原 actor 的有效新 Session、現有角色與直接 ACL 重新接受，目前 owner 不符即拒絕，並捕捉新的 epoch；原 grant 只證明來源，不能要求其舊 epoch 仍有效。相同 request 重播只對帳同一請求，不刷新授權或重試次數。
- 經雙角色核對既有 API 信任邊界，本輪接受切片沿用可信多租戶 `agent_runtime`，僅授予兩個受控接受函式；單租戶 worker 的候選與租約能力另案設計。runtime、既有 broker、writer 都不能直接讀寫 metadata 表或取得 Chunk、物件鍵、文字、處理 permit、完成或發布能力。功能 owner 為 NOLOGIN 且只取得必要權限。持有 runtime DB 身分的可信程式可替其他仍合法租戶接受 initial metadata；不得新增轉送任意 tenant／source ID 的公開端點，未來 HTTP 必須從可信登入與租戶上下文導出並重驗。單租戶 issuer 是後續拆權強化，非本切片新增門檻。
- 服務登入以 `session_user` 名稱與 OID、租戶及用途永久綁定，binding 換代不復活舊綁定；不得透過 GUC、tenant 參數或 `SET ROLE` 選擇租戶。Claim 在共同鎖序下驗證接受證據、epoch、來源、完整 binding 與租約條件，每次領用使用新 token 和 build UUID；來源儲存 generation 與租約世代分離。
- Retry 使用固定錯誤碼、有限次數與 backoff；取消比對完整租約及 binding，只收斂精確舊租約而不得影響接手者。所有必要鎖取得後以一次資料庫時鐘判斷期限。此包不得產生會繞過未來模型程序回收封鎖的通用解鎖能力。
- 驗證需涵蓋舊 metadata 拒絕、initial／rebuild、授權及 binding 的撤權與 ABA、跨租戶／角色／繼承／`SET ROLE` 越權、雙 claim、逾期接手、舊持有人拒絕、重試上限、取消冪等、交易回滾及提交結果不明對帳。

### 0018 受控接受切片

前置審查先放行接受能力，不含 claim／租約。新增不可變 admission 收據，複合外鍵綁定 tenant、grant 與 job；只有受控函式可與新 grant／pending job 同交易建立，0017 無收據舊列不得採認。`agent_vector_owner` 為限權 NOLOGIN。公開 `accept_initial(t,source_job,model_hash,request_key)` 及 `accept_rebuild(t,actor,session_id,source_job,model_hash,request_key)`，只授予 `agent_runtime` 執行；返回 grant、job、`accepted/replay` 與狀態，不回傳文字或儲存鍵。

依共同鎖序取得 maintenance shared lock、user、rebuild 的 session、tenant、membership、document、直接 ACL、version、live storage key、stored attempt、source parse job，再取得 request advisory lock，重播時再鎖 vector job；所有可能等待的鎖與 INSERT 完成後，以一次 DB 時鐘判斷期限，逾期回滾。Initial 重驗原五項 epoch；rebuild 驗原 actor 的新有效 Session 並擷取目前五項 epoch，不直接呼叫以舊 epoch 判斷的 `lock_source()`。來源已完成、目前 owner 與直接 ACL、stored/live generation 均須有效。此判定不保證 durable COMMIT 一定發生在 Session 到期前。

相同 tenant/request 只有 kind、source job 與 model hash 全相符才回傳原結果，不刷新 epoch 或重試狀態；缺 admission 的靜態列拒絕採認。不同 request 對同來源／模型重複 initial 拒絕，重新授權使用新 rebuild 請求。公開函式 `SECURITY DEFINER`、固定 `search_path=pg_catalog,pg_temp`；私有 helper 不授予 runtime。錯誤不含原文、儲存鍵或敏感參數。詳細角色閉包與測試需依最終 Migration 驗證；此設計不放行資料讀取、模型或 Qdrant。

### 0020 向量處理、對帳與候選 Head（已實作，AGY `pro` 雙角色 CONDITIONAL PASS）

已於 [0020_vector_processing.py](../../apps/api/migrations/versions/0020_vector_processing.py) 與 [0020_vector_processing.sql](../../apps/api/migrations/versions/0020_vector_processing.sql) 實作階段許可、受控區塊讀取、持久執行封鎖、清單／Qdrant 對帳與 `candidate_heads` 完成交易，並搭配 [vector_embedding_runner.py](../../apps/api/src/vector_embedding_runner.py)、[qdrant_vector_store.py](../../apps/api/src/qdrant_vector_store.py) 與 [vector_index_worker.py](../../apps/api/src/vector_index_worker.py) 完成 `initial`／`rebuild` 整合。

- **受控讀取與許可**：`agent_vector_owner` 僅具 `public.document_chunks` 欄級 `SELECT`（表上掛載 `ENABLE ALWAYS` 不可變觸發器），`agent_vector_worker` 維持零直接表／欄權限；`read_chunk_batch` 強制重驗 `lock_source`、無 `execution_blocks` 與有效 `'embed'` 許可後單次放行並轉為 `'consumed'`。
- **持久封鎖與 Qdrant 對帳**：`execution_blocks` 跨 build／租約／binding／重啟阻擋 `claim` 與後續階段，僅限特權 `origin` 帶證據單向解除；Qdrant 寫入與全量 float32 位元讀回對帳（`unknown(missing_points)` 才可重送，`mismatch` 封鎖完成）完全與 `documents.current_version` 發布隔離。

### 0019 Worker 領用機制（已實作並通過 AGY `pro` 雙角色覆驗）

已於 [0019_vector_worker_claim.py](../../apps/api/migrations/versions/0019_vector_worker_claim.py) 與 [0019_vector_worker_claim.sql](../../apps/api/migrations/versions/0019_vector_worker_claim.sql) 實作單租戶 Worker metadata `worker_ready`、`candidates`、`claim`、`retry_job`、`cancel_lease` 與唯讀 `reconcile_lease`，範圍不含 Chunk 文字讀取、`storage_key` 揭露、處理 `permit`、模型推論、Qdrant 寫入、`verified`/`completed` 或發布。

- **雙層身分與權限閉包**：`vector_index.worker_login_identities`（不可變 `login_name` / `login_oid` / `tenant_id` / `purpose='vector_worker'`）與 `vector_index.worker_bindings`（單向 `active -> retired`）；`scope('vector_worker')` 強制檢查 `agent_vector_worker` 唯一繼承且 `SET FALSE, ADMIN FALSE`、`role = 'none'`、雙向互斥 `agent_runtime`（同步更新 `accept_internal()`）、阻擋 `pg_read_all_data` / `pg_write_all_data` 及所有敏感表／函式權限。
- **狀態機與租約歷史**：擴充 `vector_index.jobs`（`pending`/`processing`/`retry_wait`/`failed`/`revoked`，上限 3 次、指數退避 5s/10s）並建立 `vector_index.builds` 與 `vector_index.leases`（`ENABLE ALWAYS` 觸發器保護，`claim_nonce` 綁定 `(tenant_id, job_id, binding_id)`；於授權仍有效時僅對未過期活躍租約唯讀重播，若授權失效則收斂為 `revoked`）。
- **鎖序與五項 Epoch**：`lock_source` 依共同鎖序 `3..12` 驗證同租戶 `admission`、`initial` 匹配 `ag` 五項 epoch、`rebuild` 匹配 `vg` 新捕捉五項 epoch（不回套 `ag` 舊 epoch）；`jobs -> builds -> leases` 鎖定後以單次 `clock_timestamp()` 判定。`cancel_lease` 以完整四維租約身分與 `binding` 精確收斂舊租約而不傷及接手者。
