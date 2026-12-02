# M2-04 I/O 契約

**狀態：規格，待 AGY 實作。** [核准決策](M2-04-DECISIONS.md)提供背景，[HTTP 契約](../api/CONTRACT.md#2-sop-knowledge知識庫api)保存對外格式，[安全政策](../security/SECURITY.md)定義來源界線，[驗收矩陣](M2-04-ACCEPTANCE.md)定義驗證方式。現有 M2-03 dense 作業與歷史證據以原驗收基準為準。

## A：發布、文件版本與查詢授權

**新版上傳。** 信任現有 JWT／Session、Tenant Context 與 `document.upload` 入口。首版技術契約限同租戶現任 Owner，須具當前上傳資格與有效直接使用者 ACL，以符合既有索引要求。保留原文件標題、Owner、ACL 與 `current_version`，不因上傳新增或復活 ACL。Manager／Admin 仍可處理自己符合條件的文件。沿用 PDF 大小、檔頭、內容雜湊、MinIO 私有物件、儲存登錄、解析沙箱與持久工作入口。公開來源政策見安全文件。

- 在目前授權及文件列鎖下配置單調遞增版本號，使用既有同租戶、同文件版本唯一約束。正常預約只新增版本，避免更新文件列而使既有 document epoch 失效。
- 冪等鍵沿用租戶內同一命名空間。固定操作種類、文件、操作者、PDF SHA-256 與大小，初次建立文件仍沿用其標題比對。相同鍵及相同請求在目前授權下回原版本。跨操作、跨文件、不同操作者或不同內容的鍵衝突回通用 `409`，避免揭露既有資料。新版端點的不同鍵代表明確的新版本請求，即使位元組相同也可建立新版本。RAG-T02 的防重複驗收在同一請求鍵及指紋範圍，不新增跨鍵內容去重，舊上傳與重播語意不變。
- 沿用 0012／0014 受限預約、換鍵及完成語意。在向前 Migration 增加「既有文件新增版本」的受控路徑，精準以**目標版本**判斷換鍵可否繼續。舊 `current_version` 存在不應阻止另一未發布版本恢復。目標版本仍須未儲存、未索引且無發布紀錄，並符合原租用、逾時及結果不明判定。保持永久鍵登錄、原鍵退役、舊世代晚到隔離及舊完成寫入拒絕。保留初次上傳舊路徑的全部前置條件。
- 只有核對原始物件且完成交易提交後，才回 `202`。完成交易原子確認目前版本世代、`stored`、不可變索引 grant 與唯一解析工作。Grant 固定可信 actor 與當前世代。依既有授權生命週期，發布會改變 document epoch。受影響的在途舊 grant 封閉失敗，已接受請求重播不刷新 grant。可由仍具資格的 Owner 透過受控的新請求建立新版本。B 的重建依既有新 grant 路徑，禁止以舊 permit 補算。

**發布。** 實作受控 HTTP 操作。發布權限由伺服器政策明確授予現任 Owner，並在交易中與有效 Session、active user／tenant／document、membership、目前上傳資格及有效文件 ACL 一起核對。上傳路徑的 direct ACL 條件不擴張為一般查詢限制。Manager／Admin 角色本身不授與發布能力。

- 每文件只需一筆目前發布關聯，綁同租戶文件、版本、不可變已完成 build、Manifest／Profile、來源 storage generation／completion hash 與單調 revision。可由強外鍵關聯導出已固定欄位，避免重複儲存。對應有效完整 Hybrid build、當下受管來源與目前版本時，才可原子寫入發布關聯、目標 `ready`、`documents.current_version`。新版號須大於目前版號。同版重建若重新發布須明確指定新 build 並更新 revision 與 document epoch。歷史版保留原物件，查詢只認目前發布關聯。
- 發布核對既有格式、大小、SHA-256、隔離解析完成、儲存世代與完整索引證據。集中於發布政策判斷。內部授權文件未實作病毒掃描，無掃描狀態或假收據。來源規則由受信任部署入口決定，API 不接受 `trusted`、`scanned` 或其他可自選來源政策欄位。
- 使用預期 revision 比對更新，初次發布預期 `0`。明確指定目標 build，避免重播時從可變 candidate head 重新選擇。回覆不明後先在目前授權下讀目前發布關聯。只有同一目標且目前 revision 正好等於該請求單次更新的預期後繼，才可確認該狀態已達成。其他過期 revision 回衝突，不推定舊請求曾成功，不覆寫目前版本。相同目標且預期等於現行 revision 時回現行狀態。任何 no-op 或已達成結果均不更新文件列或 epoch。
- 鎖序依現行來源鎖及 M2-03 I/O。以來源 user、Session、tenant、membership、文件、實際允許的 ACL、版本及儲存來源在前，後接相關 parse job、向量工作與建置，最後是候選／發布指標。所有參與路徑先核對完整鎖圖，避免由晚鎖回取早鎖。外部 I/O 在交易外。沒有可信完成證據、撤權先提交或交易不明時，不對外宣告新的發布成功。A 可在隔離測試用可信索引 fixture 驗證交易和 B 的交界，產品資料僅接受 B 實際完成的 Hybrid 證據。

**查詢授權介面。** 由可信 API 傳入 Principal 與租戶上下文、候選或固定來源集合。先取得使用者目前可查詢的發布識別作前置篩選，再以主庫短交易核對候選與 Chunk。只放行 session、user、tenant、membership、`knowledge.ask`、文件狀態、角色或直接使用者 ACL、目前發布 revision、版本／build／來源世代皆成立的來源。以實際允許 ACL 列和撤權協調，角色 ACL 不具既有 epoch；不能只比 `document.auth_epoch`。來源 PK 為 `(tenant_id, document_version_id, chunk_index)`，另經同文件、來源世代、Manifest 及雜湊驗證。最終釋出前依原來源集合重驗；依賴或查核不確定即封閉失敗。

**Migration。** 以向前變更增加版本預約的必要識別、最小發布關聯及受控發布／查詢函式。API runtime 只取必要 EXECUTE，固定 `search_path`、撤除 PUBLIC 權限，不增加 Chunk、儲存鍵、Manifest 等敏感表的直接存取。若現有受限 owner 的權限組合不適合，可增加一個窄權限 `NOLOGIN` owner 並驗證獨立角色矩陣。保留 v1 既有資料與入口語意。歷史 `current_version` 若無新格式發布證據，禁止推導為可查詢，不自動補認。

## B：Hybrid Build 與 Search

- 以單一受控 BGE-M3 Build 產出 Dense 與 Sparse。先查驗既有 ONNX graph，現行 runner 只能證實 Dense。Sparse 以固定版本官方 BGE-M3 lexical weights 為對照，確認資產、詞彙索引、輸出、重複 token 聚合及 padding／特殊 token 處理。限制長度與資源使用。沒有 Sparse query token 可用時可用 Dense 候選；服務故障或索引缺 Sparse 證據回失敗，不能默默降級。文件 Sparse 空向量若由合法推論產生，須有明確表示並以固定 Qdrant 版本讀回驗證，不能把缺失當合法空值。
- Hybrid Profile 固定資產指紋、後處理、向量格式及同租戶 collection。依可信模型綁定使用一個含 Dense 與 Sparse 的 collection。舊 v1 collection、Manifest hash、point ID、payload 與對帳不被重解釋。用受控新工作產出 Hybrid 候選，保留舊資料及原操作相容。
- 以同一 Worker、grant／lease、Permit、Fence、Manifest 與 Operation 擴充版本化格式。持久化同一 point 的兩種向量與必要完整性資料。Sparse indices 排序唯一、在 tokenizer 詞彙範圍，值為有限 float32。Dense 仍用既有 L2 規則。寫入前持久化，同一次 Operation 完整讀回兩種向量及來源識別。缺點、錯配或不明依既有界線處理，僅使用同一凍結操作的資料對帳。向前 Migration 支援 v1 與 Hybrid 格式並存，不新增第二套生命週期。
- Search 使用 Qdrant 1.13.6 官方 Query API、同 collection Dense／Sparse prefetch 及預設 RRF。對兩個 prefetch 使用同一 PostgreSQL 取得的租戶與可查詢發布範圍，資格過濾須在排名前生效。以有界候選與輸入預算限制資源，候選上限以評估資料定稿。正規化查詢、去重、穩定處理同分，取回後以 A 批次核對與取文，回應放行時再次確認選定來源。分數用於排序。具體套件版本以實際 Qdrant 1.13.6 整合證據為準。 [官方 Hybrid Query](https://qdrant.tech/documentation/search/hybrid-queries/)

## C：Ask、Ollama 與引用

- 重用 B 的檢索與 A 的驗權。以去重 Chunk、請求內來源標籤及固定 token／Chunk／回應大小限制組裝 Context。設定單一本機模型、固定受信任端點與模型 digest，關閉雲端路由。請求不得覆寫模型或端點。以既有 Ollama 官方 API 做一個非串流 Adapter，配置請求與推論期限、併發及輸入／輸出上限。先實測單一基準，僅品質或效能未達目標再引入替代比較。推論結果不明時不自動重送。記錄 trace、耗時、模型標識與 token 計數，避免記錄完整問題、Context、回答及憑證。
- Context 固定後，主庫短交易重驗並放行全部來源。撤權先於放行提交時，不送入模型。已放行的請求與網路傳送無法原子化，撤權不會追回模型已收到的資料。回傳前再用新主庫快照重驗**所有**投入 Context 的來源及 publication revision。任一失效即丟棄整份答案。最後的授權放行點與 HTTP 傳輸仍有時間差。
- 模型與文件內容均為不可信輸入。模型只回受限 JSON，包含回答、證據狀態與後端提供的標籤，無工具能力。伺服器組裝來源欄位與摘錄，只接受已授權 Chunk 中的合法標籤。`supported` 必須有可驗證來源。有效的無證據判定使用固定不足答覆，結構或引用違反契約則歸模型依賴失敗。任一依賴失聯、逾時或驗權結果未知時不回傳已生成文字。

## D：整合與驗收

依[驗收矩陣](M2-04-ACCEPTANCE.md)完成 A–C 的整合、負向案例、安全競態、故障與品質量測。文件發布與環境部署分開判定。M2-03 原驗收、目標主機待驗及 Cleaner DELETE 限制按原範圍保留。
