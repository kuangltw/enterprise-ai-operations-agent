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
