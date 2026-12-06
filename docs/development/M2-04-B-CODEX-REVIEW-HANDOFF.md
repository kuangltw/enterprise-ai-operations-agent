# M2-04-B Codex 獨立驗收：AGY 修正交接

日期：2026-12-03。分支 `dev/m2-04`，驗收範圍 `93384aa2d21790a3f7000f6f0ea04effdb83c860..39837171554fc909a7f009982eb69589b64e8d0b`。**驗收結論：未通過（Request Changes）**。開發端既有測試結果保留，但不能取代下列修正與原定驗收案例。此結論不代表正式部署驗收。

## 必須修正：P2 Qdrant 管理密鑰分離

`apps/api/src/knowledge_search.py` 的 `_mint_readonly_qdrant_token` 使用 API 程序內的 `qdrant_jwt_secret` 簽發 token。Qdrant HS256 簽章主密鑰同時是管理 API key；API 因而能自行使用管理權限或簽發其他 collection 的寫入憑證。產出的 `access: r` token 無法限制持有主密鑰的 API 程序。這違反該模組的唯讀契約及管理密鑰分離邊界。

請先依 AGENTS.md 完成必要安全前置設計，讓 API 僅取得對應 collection 的受限唯讀憑證，主密鑰只留在獨立可信管理邊界。設計須說明短效憑證如何安全取得、租戶與 collection 如何綁定、逾時／失聯如何封閉失敗；不可僅把同一主密鑰改名或留在 API 可讀的環境變數。補測 API 實際可取得的憑證無法寫刪、管理其他 collection 或跨租戶存取，並核對 PostgreSQL 最終授權仍有效。既有測試只驗證衍生唯讀 token 的 DELETE 被拒，不能證明主密鑰已隔離。

## 補齊原定驗收證據

- **B2：**依 `M2-04-ACCEPTANCE.md`，以真實 PostgreSQL／Qdrant 補證 Hybrid Worker 發生缺 Dense、向量錯配及寫入回覆遺失時的原 Manifest 對帳、完成證據與發布拒絕；驗證未核驗不得發布。既有測試的部分寫入後重啟與 adapter 缺 Sparse 證據可按範圍沿用。
- **B3：**建立實際可挑戰搜尋過濾的同租戶未發布版本、舊版、無權文件、偽候選及跨租戶資料，驗證不回傳亦不取文、空與不可見一致。`test_m2_04_b_postgres_qdrant.py` 現有同租戶 v2／admin-only 註解所述資料並未建立，請修正測試與註解，勿把現有通過結果描述為已覆蓋這些案例。
- **B4 待查：**初始 `get_current_user`／租戶上下文資料庫查詢發生在 Search handler 前，資料庫失聯可能回通用 500 而非契約的 503。此項為靜態疑點，**尚未實測，並非已確認缺陷**；請以有效身分及受控 DB 故障實測，若重現則修正並加入回歸。

## 已有證據與限制

- Codex 獨立執行九個單元及契約測試檔：**84 passed、17 subtests passed**，另有 18 項警告。未在本輪重跑真實服務整合或官方模型對照；開發端的 9 passed 和模型對照紀錄見 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)，僅可依其實際覆蓋範圍沿用。
- Codex Architect 靜態審查未確認其他 P0／P1／P2 產品缺陷，指出上述 B2／B3 證據缺口；Security Reviewer 確認 P2 主密鑰問題。兩角色依唯讀角色指令審查；本紀錄未核對實際執行模型及工具層級唯讀證據，後續複驗仍須依 AGENTS.md 核對。
- 本次驗收未修改產品程式、未合併、推送或部署。目標主機 systemd、帳號及私網等部署前限制仍有效；M2-04-C 不在本次範圍。

## 交回 Codex 複驗

依專案風險政策完成前置設計、修正、受影響測試、最終差異的 Architect／Security Reviewer 獨立覆核與重大發現重驗。記錄實際角色啟動、模型、權限、測試指令、失敗／跳過、版本與剩餘風險；完成必要 Gitleaks、暫存差異檢查與本機中文提交後，提供基線及新 HEAD 給 Codex 複驗。不得自行宣稱本次未通過已轉為 PASS。

## 2026-12-05 修正回覆（待 Codex 複驗）

- **複驗基線**：起點 `3983717`，終點為修正提交 `cb3f03b100f42854c885069948302fe989f24174`（請以 `git diff 3983717..cb3f03b` 複驗；其後僅有填入本 SHA 的文件提交）。提交前工作樹基準為 `5b1c994`，其間含 WIP 提交 `6439336`。
- **狀態**：hc 雙角色複驗（Sol High，唯讀）為 Security PASS、Architect CONDITIONAL PASS（P0–P2 為 0）。尚未經 Codex 獨立驗收，**不得視為 M2-04-B 已通過**。

### 原必須修正：P2 Qdrant 管理密鑰分離

- 處置：API 行程不再持有 Qdrant 主密鑰。Search 所需之單一 Collection、短效（`<= 60s`）、唯讀 JWT 由獨立 Token Broker（Unix Domain Socket）簽發。API 端以 `validate_trusted_broker_endpoint` 核對 Broker 身分，UID 未設定、≤0、與 API 相同、nobody 或 API euid 0 時回 503。Broker 端以 SO_PEERCRED 核對呼叫者。
- 主密鑰只留在維運者 uid（具需密碼 sudo 的可信管理角色）。
- 證據：
  - 三帳號隔離測試 `test_b3_separate_api_process_without_master_secret_searches_and_cannot_write_qdrant`：API 子行程（`eaia-qapi`，uid 995）無主密鑰，仍可搜尋，且無法寫入或刪除 Qdrant 資料。
  - 每次搜尋仍於 PostgreSQL 權威核對 Tenant、Session、Membership、ACL 與已發布 build。
  - 位置：[SECURITY.md](../security/SECURITY.md) 第 4 節；[TEST_EVIDENCE](TEST_EVIDENCE.md#2026-12-05-m2-04-b-修正複驗與三帳號隔離實測證據) 第 3 節；[PROGRESS](PROGRESS.md#2026-12-05-m2-04-b-修正完成與-hc-雙角色複驗)。
- 補充：既有 DELETE 被拒測試仍保留，但不作為主密鑰隔離的證明，隔離證據以三帳號測試為準。
- 限制：三帳號為 WSL2 開發環境之 uid 分離；DrvFS 全域可讀為開發環境限制，正式部署仍依 [部署前必要驗收](../testing/ACCEPTANCE.md#部署前必要驗收) 核對。

### B2：真實 PostgreSQL／Qdrant 補證

- 處置：原 restart 測試更名為 `..._same_process_reconcile_after_simulated_crash`（以 BaseException 模擬，屬同一行程內對帳）。新增 `test_b2_new_python_process_reconciles_partial_write_from_persisted_state_only`，由新 Python 子行程僅依持久資料對帳；lease 識別值由主行程傳入。
- 證據：三帳號模式 12 passed、0 failed（2 次）。
- 主代理確認：缺 Dense、向量錯配、寫入回覆遺失由 `test_b2_real_worker_missing_dense_mismatch_and_unknown_write_reconcile_rejects_publish` 覆蓋（原 Manifest 對帳與發布 409），部分寫入與缺 Sparse 由 `..._same_process_reconcile_after_simulated_crash` 覆蓋；兩者皆在本輪修正後的三帳號完整執行 2 次中 PASSED。

### B3：實際可挑戰搜尋過濾的資料

- 處置：三帳號隔離測試已建立 API 行程與主密鑰分離的搜尋情境（見上節）。
- 主代理確認：`test_b3_real_qdrant_query_search_api_acl_revocation_and_cross_tenant` 已實際建立同租戶 admin-only Doc2（完成索引並發布）、Doc1 未發布 v2（v1 發布後才建立並索引）、col1 未發布偽候選點位、Tenant 2 已發布文件；斷言 viewer 不見 v2／Doc2／偽候選／Tenant 2 且不取文，發布 v2 後 v1 成為舊版不再出現，point_id 錯配之偽候選由 `verify_query_chunks` 阻擋，撤權後不見。測試註解已與實際建立資料一致。本輪三帳號模式 2 次皆 PASSED（含雙帳號 Broker）。

### B4：初始驗權 DB 故障回應

- 主代理確認：B3 測試第 9 段以有效身分與真實 Session 連向不可達 DB（127.0.0.1:1），斷言回 503 且無 500 或連線字串洩漏；本輪三帳號模式 2 次皆 PASSED。另有單元測試 `test_b4_auth_and_tenant_context_db_outage_returns_503`。實測未重現通用 500，原靜態疑點未成立為缺陷。

### 第 1 至 3 輪審查項目之處置

- Security 第 1 輪：root API（P2）已拒絕 euid 0；隔離證據不足（P2）已以三帳號測試補足；鎖檔錯誤型別（P3）已轉為 `QdrantBrokerConfigurationError`。
- Architect 第 1 輪：B2 跨行程（P2）已補 `test_b2_new_python_process_reconciles_...`；3 項 P3 已處理。
- Security 第 2 輪：API 子行程與主密鑰持有者共用 UID（P2）已以不同 UID（`eaia-qapi` 995 與維運者 1000）分離。
- 第 3 輪：Security PASS；Architect CONDITIONAL PASS（P0–P2 為 0，3 項 P3 為措辭），已修改註解與文件，未改動行為；此處理無另行複驗紀錄。

### 已知間歇失敗（不影響通過判定，但需知情）

- B2 偶發 `stage_permits_check2` 與 `protect_operation` 失敗，初步判斷與 WSL2 VM 時鐘倒退有關。未受控重現，列為 P3 `Unreproduced / Tracked`，見 [M2-04-WSL2-CLOCK-REGRESSION](issues/M2-04-WSL2-CLOCK-REGRESSION.md)。不得視為已修復。

### 請 Codex 複驗

- 請依 AGENTS.md 獨立驗收最終差異。
- 本回覆不構成驗收通過，也不代表正式部署驗收。

## 2026-12-05 Codex 獨立驗收結果

- 驗收者：hc 終端 `t47`（`m204b-accept`），未參與修正與前三輪複驗。主代理以 `hc get` 核對啟動參數為 `codex -m gpt-6.1-sol -c model_reasoning_effort=high -s read-only -a never`，報告自述執行紀錄為 gpt-6.1-sol／high／read-only／approval never。
- 第 1 輪（範圍 `3983717..cb3f03b`）：原 P2 主密鑰隔離、B2、B3、B4 均判定可關閉；新發現 P2×1（空白 `QDRANT_TOKEN_BROKER_UID` 使 `settings.py` 載入失敗）、P3×2，結論 REQUEST CHANGES。
- 修正 `7f8600d`：空白 UID 視為未設定（Search 回 503），非整數仍於載入時拒絕，並補設定載入回歸；兩項 P3 已處理。B 單元 35 passed；`apps/api` 預設全集 242 passed、0 failed、355 skipped、70 subtests passed。
- 第 2 輪（範圍 `3983717..7f8600d`）：**PASS**，上一輪三項均關閉，無新增 P0–P3；同意本增量沿用前次兩次三帳號整合證據，不重跑真實整合。
- 驗收者未自行執行測試（沙箱內無可用 Python、WSL 存取遭拒），測試數字為主代理執行並記錄之結果，經驗收者核對原始輸出。
- 維持有效限制：正式主機帳號與提權防護（含 capabilities）、秘密來源與 Broker 程式完整性、私網端點、`systemd --system` 仍待部署驗證；WSL2 時鐘倒退相關間歇失敗維持 P3 `Unreproduced / Tracked`。
- 2026-12-05 專案負責人正式核准 M2-04-B 結案，並放行 M2-04-C。
