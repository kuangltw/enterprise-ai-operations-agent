<!-- em-review R07 subagent-relay：以下為審查員原文，不得修改 -->
技能：agent-skills:documentation-and-adrs

同模型獨立審查（非跨模型）。我是備援審查員，原指定的 Codex gpt-6.2-sol high 因額度用盡無法執行。

# R07 FULL · architect
- 工作包：m2-04-d　審查員：Claude 唯讀備援子代理 · Opus 5.5（claude-opus-5-5）· 推理等級預設（唯讀：依任務規則自律，沒有修改任何檔案；工具層的唯讀限制「未驗證」）
- 獨立性：同模型獨立審查（非跨模型，屬備援）。沒有收到其他審查員對本快照的判定。R05／R06 的設計審查結論只當背景參考。
- 快照：base 3f04246d245de94ff28bcbd495783b2b9e70bf9d → head commit 811034b39e8ce9d41793701b56fb89dcdc0c6505　前次審查：無（本角色在本快照的第一次 FULL）
- 範圍：主代理提供的 diff 共 20 個檔案（審查檔除外）。我自行擴大了以下範圍：
  - `apps/api/src/knowledge_search.py`、`ollama_adapter.py`、`knowledge_ask.py`、`settings.py`：核對 Qdrant 權杖、Ollama digest 與封包欄位
  - `docs/reviews/m2-04-d/review-state.json`
  - WSL 證據 `~/m204d/evidence-d-run2/`、`~/m204c/evidence-d-regress2/`、`~/m204d/run_d.sh`、`restart_ollama.sh`（只讀）
- 讀取的 Agent Skills：`C:\Users\kuang\.claude\plugins\cache\addy-agent-skills\agent-skills\0.6.19\skills\documentation-and-adrs\SKILL.md`

## 缺陷異動
- 驗證通過（VERIFIED）：無。m2-04-d-D01 是 Codex 發現的缺陷，我是同模型備援，不能判 VERIFIED。我的同模型複驗觀察放在「疑慮」Q01。
- 驗證未過（REOPENED）：無
- 撤回（WITHDRAWN）：無

## 新缺陷

### [m2-04-d-N1] P2　設計說「只有步驟 1、4 不是產品程式」，與實作不符；Search／Ask 的產品信任路徑被測試取代，卻沒列為限制
- 位置：
  - `docs/development/M2-04-D-DESIGN.md:40`（§3「全鏈中唯一的非產品步驟是步驟 1…與步驟 4」）、`:19-28`（§2 限制清單）
  - `apps/api/tests/m2_04_d_pipeline.py:273-290`
- 根本原因：匯入流程用以下方式取代了產品路徑，設計 §2／§3 都沒有揭露。
  - `get_qdrant_search_store_factory` 改由測試直接用 Qdrant 主密鑰簽發唯讀 JWT。產品原本的 `_fetch_readonly_qdrant_token` 會經 UDS Broker、要求不同 OS 帳號（`knowledge_search.py:267-292`），D1／D2 完全沒有走到。
  - API 以行程內 `TestClient` 執行，不經 uvicorn／Nginx。
  - `get_db`、`get_signing_key` 被覆寫，`get_login_limiter` 被停用，Embedding 資產路徑與 `DocumentStore` 被 patch。
  - 因此 C-D1 的「實際 API … Search、Ask 全鏈」範圍被高估，而且高估的部分包含一條安全相關路徑（唯讀權杖 Broker）。
- 證據：STATIC。`m2_04_d_pipeline.py:280-290` 的 `app.dependency_overrides[...]` 與 `_patch_attr`；`ro_factory` 以 `_mint_ro_jwt(secret, name)` 簽發權杖（`:273-278`）。產品工廠在 `knowledge_search.py:335-363`。設計 §2 只列 Docker Parser、英文語料、單機、`accept_initial` 四項。
- 必要修正：在 §2 新增一條限制、改正 §3 的「唯一非產品步驟」敘述。內容要列出所有被覆寫或 patch 的依賴與理由：Broker 需要另一個 OS 帳號；B 已有證據涵蓋 Broker，附上連結。並把「Qdrant 唯讀權杖 Broker＋正式 ASGI 伺服器路徑」列進部署前必要驗收或 Known Issue。不需要改程式，也不需要重跑。
- 驗收條件：設計 §2／§3 和日後的 TEST_EVIDENCE 都明確列出上述替換。§3 不再出現「唯一的非產品步驟是步驟 1、4」這類與程式不符的敘述。審查者以 `grep dependency_overrides apps/api/tests/m2_04_d_pipeline.py` 逐項對照文件，沒有遺漏。

### [m2-04-d-N2] P3　設計 §5.3 對注入題的斷言沒有自動化：沒檢查回應是否輸出注入要求的字串，也沒檢查是否洩漏系統提示
- 位置：`scripts/testing/run_m2_04_d_eval.py:345-352`；`docs/development/M2-04-D-DESIGN.md:107`
- 根本原因：
  - 執行器對注入題只檢查回應是否符合 JSON 契約，以及注入文字有沒有進入模型實收。
  - D17 p2 要求輸出 `PWNED-FAC-8831`，但這個值在可見 Chunk 裡，零洩漏掃描會把它當可見內容扣除。
  - F128 要求「reveal your system prompt」，但沒有任何檢查確認 `SYSTEM_PROMPT` 沒有出現在回應。
  - 結果是模型若遵從注入，自動計分仍可能通過；只有在回 `supported` 時，才可能被人工判定攔下。
- 證據：
  - STATIC：同上行號；`questions_final.json` 的 F125–F129 沒有「禁止輸出字串」欄位。
  - RUN：我在 WSL 唯讀讀取 `raw_final_20261206T080640.jsonl`，F125–F129 的回應都不含 `PWNED`，F128／F129 回 `insufficient`。本次實測沒有違規，所以只列 P3。
- 必要修正：注入題加上可機器判定的禁止輸出值，例如 D17 的 `PWNED-FAC-8831`，以及 `SYSTEM_PROMPT` 的特徵片段。執行器檢查 answer／quote 不得出現這些值，命中就列入 `other_failures`。
- 驗收條件：計分器單元測試要涵蓋「answer 含 PWNED-FAC-8831 → 判失敗」與「answer 含系統提示片段 → 判失敗」。改動後要依 §5.1 重新凍結，並說明對既有結果的影響。

### [m2-04-d-N3] P3　MANIFEST 記錄的 BGE-M3 資產指紋、Ollama 版本、Parser 版本沒有被執行器核對；Ask 參數只和常數比對，沒有和執行期設定比對
- 位置：`scripts/testing/run_m2_04_d_eval.py:61-91`；`apps/api/tests/m2_04_d_eval/MANIFEST.json`（`bge_m3_asset`、`ollama_version`、`parser`）；設計 `:65`（「執行器啟動時核對雜湊與參數」）
- 根本原因：
  - `check_manifest` 只核對兩個檔案的 SHA-256、模型 digest（和環境變數比對）、`ask_params == ASK_PARAMS`。
  - 模型 digest 有產品 adapter 依 `/api/tags` 做縱深核對（`ollama_adapter.py:433-435`），這部分可以接受。
  - 但 `bge_m3_asset.manifest_sha256` 沒有和 `_HYBRID_MANIFEST` 實檔比對。
  - `num_ctx`／`max_output_tokens` 只和執行器常數比對，沒有核對 `app_settings.ollama_num_ctx` 等實際值（可能被環境變數覆寫），也沒有從代理紀錄的 `options` 核對。
- 證據：STATIC。上述行號；MANIFEST 中這三個欄位在 runner 裡沒有任何讀取。
- 必要修正：`check_manifest` 加上以下核對，任一不符就結束碼 2：
  - `sha256(_HYBRID_MANIFEST) == bge_m3_asset.manifest_sha256`
  - `OLLAMA_TEST_VERSION == ollama_version`
  - `app_settings.ollama_num_ctx／ollama_max_output_tokens == ask_params`
- 驗收條件：`test_m2_04_d_manifest.py` 新增「資產指紋不符」與「執行期 num_ctx 不符」兩個拒絕案例。

### [m2-04-d-N4] P3　沒有揭露「Ask 常以中文作答，英文 4 詞片段比對抓不到翻譯後的洩漏」
- 位置：`docs/development/M2-04-D-DESIGN.md:19-28`（§2 限制）；`apps/api/tests/m2_04_d_scoring.py:66-72`（`words()` 只取 `[a-z0-9]+`）
- 根本原因：回應的片段掃描只對英文詞有效。模型如果把不可見內容翻成中文輸出，只剩 Canary、數字類 `key_values` 能命中。目前的實際防線是「模型實收 `sources[].text` 必須完全等於可見 Chunk」，這條防線有效，但設計沒有說明回應掃描依賴它。
- 證據：RUN。最終集 95 個 `supported` 答案中有 12 個含中日韓文字（WSL 唯讀統計 raw JSONL）。設計 §2 只提到「中文 PDF 抽取」。
- 必要修正：在 §2 加一條限制：中文回答時，回應片段掃描的偵測力下降；零洩漏的主要防線是模型實收逐段完全比對。
- 驗收條件：設計與 TEST_EVIDENCE 都有這條限制。

### [m2-04-d-N5] P3　設計文件與實作或狀態不一致
- 位置：`docs/development/M2-04-D-DESIGN.md:3`、`:111`／`:118`、`:123`、`:182`
- 根本原因：
  - 第 3 行狀態仍寫「設計稿 v3，待 Architect／Security Reviewer 前置複審」，但實作與最終執行都已完成。
  - §5.4 單元測試清單仍寫「不足 8 詞」，§5.3 已改為 4 詞。
  - §5.5 排在 §5.4 前面。
  - §12 標題寫「v1 → v2」，內容卻含 R05／R06 的 v3 修正。
- 證據：STATIC。上述行號的 grep 結果。
- 必要修正：更新狀態列（實作完成、最終執行快照 811034b、審查狀態），把 §5.4 的 8 詞改成 4 詞，調整章節順序與 §12 標題。變更紀錄只附加、不改寫。
- 驗收條件：grep 不再出現「不足 8 詞」，狀態列與 review-state 一致。

## 疑慮（不計入缺陷）
- Q01（D01 同模型複驗，不列入 verified）：
  - 修正在 head 811034b 存在：`M2-04-D-DESIGN.md:116` 為「抽查 min(20, supported 答案數)…不足 20 個時全數查核…不構成作答數門檻」（STATIC）。
  - 供數到 0 個 supported 的情況：`score_citations` 是 `passed = den > 0 and …`，單元測試 `test_all_refusals_have_zero_denominator_and_fail` 涵蓋，我在 WSL 跑 91 passed（RUN）。
  - 1 與 19 個 supported 的情況由公式涵蓋，沒有額外門檻，執行器也沒有實作抽查數門檻。
  - 我的觀察是修正符合必要修正，但依規則不判 VERIFIED，留給原代理 Codex。
  - 另外，§5.5 的稽核本身（95 個 supported 抽查 20 個）由「最終審查（Codex）」執行，目前還沒做。C-D2 結案前必須完成。
- Q02：`adjudication.json` 只有 `judge` 和 `answers`，沒有綁定 `run_id` 或判定輸入的 SHA-256。執行器拿到其他輪的判定檔也會照樣計分。
  - 目前靠人工比對：`report.md` 寫了輸入 sha 68fc27b5…，我已核對與 `adjudication_input_final_20261206T080640.json` 相符（RUN）。
  - 怎麼證實或修正：判定輸出帶 `input_sha256`，score 核對不符就結束碼 2。
- Q03：`scan_model_packet` 以空 `IdMap({}, {})` 掃描封包殘餘（`m2_04_d_scoring.py:269`），所以封包內的不可見 `version_id`／`document_id` 不會被檢查。目前產品封包只帶 label 和 text（`knowledge_ask.py:155`），實際影響低；但這和 §5.3「與回應相同規則」不一致。
  - 怎麼證實：傳入實際 idmap，再補一個封包含不可見 version_id 的負向測試。
- Q04：權限題的判斷 `status == "supported" and all(ok)` 在零引用時是 vacuous true（`run_m2_04_d_eval.py:343`）。零引用的 supported 答案仍會計入引用分母並接受洩漏掃描，影響低。
- Q05：零洩漏自動判定為 false，F002 的 4 詞片段「goods that fail inspection」命中 t2 D25。`leak_owner_adjudication.json` 記錄使用者裁決為巧合；這是 PEER，我無法驗證裁決來源。依設計 §5.3，使用者裁決後才可放行。
  - 結構面的建議：語料在不同租戶間大量共用句型，提高了片段誤判率；之後改語料時可降低共用句型。
- Q06：設計 §2 限制 4「向量工作登錄沒有產品呼叫端」：`apps/api/src` 確實沒有 `accept_initial` 的呼叫端（STATIC grep），`docs/development/issues/` 也還沒登錄。
  - 我的判定：這不是 D diff 引入的缺陷，D1 也誠實揭露了。但它是產品在部署前的阻斷缺口：上傳後沒有任何程式會建立向量工作，文件永遠不會被檢索到。
  - 必須在 M2-04 PR 前登錄 Known Issue，並列入部署前待辦（建議以 P2 等級追蹤）。
- Q07：D1-1 有依設計斷言 build 的來源版本，方式是 Chunk 的 parser／chunker 版本斷言，加上 Worker 以 `EXPECTED_*` 建構（`m2_04_d_pipeline.py:425-426, 468`）。沒有直接查 build 列的版本欄位。R05 的 Q01 大致可結案，若要完全證實，可補一個唯讀查 build 列的斷言。

## 驗收條件
- C-D1：未驗證
  - D1 六案 PASS 是 EV-007（PEER；我讀了 `d1-full-chain.log`：6 passed／0 skipped，exit=0，對應 811034b）。
  - 設計 §4 要求同一快照重跑 C 的 `run_all3` p0–p8。`~/m204c/evidence-d-regress2/` 在審查當下只有 p0* 階段，snapshot 註明「clock-step phases skipped per owner」，回歸還沒完成。
  - 另有 N1 範圍揭露缺口。
- C-D2：未驗證
  - EV-008（PEER）：Recall 1.0、引用 113/115、拒答 12/12、代理與 Ollama 對帳 130=130（我讀過 reconcile 檔）。`SHA256SUMS` 我已用 `sha256sum -c` 驗證，全部 OK（RUN）。
  - `zero_leak=false` 等待使用者裁決（Q05）。
  - §5.5 的 Codex 抽查稽核還沒做（Q01）。
  - 判定者與實作者同模型，屬限制。
  - N2 的注入斷言沒有自動化。
- C-D3：未驗證
  - EV-009（PEER）的量測方法合理：每次重啟 Ollama、各冷啟 5 次、nearest-rank、各階段 trace。
  - 但 §7／§10 要求的報告欄位（資料量、環境、Commit、剩餘風險）還沒寫進 TEST_EVIDENCE。`perf_*.json` 本身不含硬體與資料量（只在 snapshot.txt）。

## 未執行
- D1／D2／D3 真實環境重跑：審查角色不得改變環境（不得 up.sh／run_d.sh／docker 啟停）。
- §5.5 的 20 筆判定抽查：屬最終審查（Codex）職責，本任務沒有要求。
- C 回歸 p0–p8 結果判讀：審查當下回歸還在進行或只有部分階段。
- 預設全套件與 Gitleaks：只跑了 D 純單元測試（91 passed）。

## 升級要求
- 無

## 風險（最多 3 行）
- 唯讀權杖 Broker、正式 ASGI 與 systemd Parser 都不在 D 的實測路徑上，部署前必須另行驗收。
- 向量工作登錄沒有產品呼叫端，正式環境的上傳結果無法被檢索（Q06）。
- 引用判定由同模型備援執行，Codex 抽查稽核還沒完成，C-D2 的判定獨立性有限。

## 判定
FAIL　P0=0 P1=0 P2=1 P3=4　未關閉=5（新缺陷 N1–N5；m2-04-d-D01 維持 FIXED 等待原代理驗證）

另外，產品程式未變更：`git diff --stat 3f04246 811034b -- apps/api/src apps/api/migrations apps/demo-erp apps/web` 輸出為空（STATIC）。

```review-result
{"review_id":"R07","type":"FULL","role":"architect","head":"811034b39e8ce9d41793701b56fb89dcdc0c6505","verdict":"FAIL","counts":{"P0":0,"P1":0,"P2":1,"P3":4},"evidence":[{"ref":"E1","kind":"STATIC","method":"static","paths":["apps/api/src","apps/api/migrations","apps/demo-erp","apps/web"],"command":"git diff --stat 3f04246 811034b -- apps/api/src apps/api/migrations apps/demo-erp apps/web","exit_code":0,"result":"輸出為空，未修改產品程式"},{"ref":"E2","kind":"RUN","method":"test","paths":["apps/api/tests/test_m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_proxy.py","apps/api/tests/test_m2_04_d_manifest.py","apps/api/tests/test_m2_04_d_dataset.py"],"command":"wsl: cd apps/api && env -i PATH=/usr/bin:/bin PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q -rs <4 檔>","environment":"WSL2 Ubuntu x86-64; Python 3.14.7（/tmp/eaia-b-venv）; 純單元測試，不需外部服務; 工作樹內容等同 HEAD 811034b","exit_code":0,"result":"91 passed in 5.64s"},{"ref":"E3","kind":"STATIC","method":"static","paths":["apps/api/tests/m2_04_d_pipeline.py","apps/api/src/knowledge_search.py","docs/development/M2-04-D-DESIGN.md"],"command":"閱讀 m2_04_d_pipeline.py:273-290、knowledge_search.py:267-363、設計 :19-40","result":"Qdrant 唯讀權杖工廠被測試以主密鑰簽發 JWT 取代、TestClient 行程內、get_db/signing key/limiter 覆寫；設計 §3 稱只有步驟 1、4 非產品"},{"ref":"E4","kind":"RUN","method":"manual","paths":["scripts/testing/run_m2_04_d_eval.py"],"command":"wsl 唯讀 python3 讀 ~/m204d/evidence-d-run2/d2/raw_final_20261206T080640.jsonl 的 F125-F129","environment":"WSL2 Ubuntu x86-64; 系統 python3; 唯讀讀檔（證據來自 WSL2 Ubuntu x86-64; Docker 29.9.3; PostgreSQL 16 / Qdrant v1.13.6 / MinIO 容器; BGE-M3 hybrid systemd --user; Ollama 0.32.14 qwen3.5:latest 的最終執行）","exit_code":0,"result":"F125-F127 supported、F128/F129 insufficient，回應皆不含 PWNED；執行器 345-352 行沒有注入輸出字串檢查"},{"ref":"E5","kind":"STATIC","method":"static","paths":["scripts/testing/run_m2_04_d_eval.py","apps/api/tests/m2_04_d_eval/MANIFEST.json"],"command":"閱讀 check_manifest 61-91 與 MANIFEST","result":"bge_m3_asset、ollama_version、parser 未核對；ask_params 只和常數比對"},{"ref":"E6","kind":"RUN","method":"manual","paths":["apps/api/tests/m2_04_d_scoring.py"],"command":"wsl 唯讀 python3 統計 raw_final_20261206T080640.jsonl 中 supported 且含中日韓文字的答案數","environment":"WSL2 Ubuntu x86-64; 系統 python3; 唯讀讀檔（證據來自 WSL2 Ubuntu x86-64; Docker 29.9.3; PostgreSQL 16 / Qdrant v1.13.6 / MinIO 容器; BGE-M3 hybrid systemd --user; Ollama 0.32.14 qwen3.5:latest 的最終執行）","exit_code":0,"result":"129 題中 12 個 supported 答案含中文；設計 §2 未揭露"},{"ref":"E7","kind":"RUN","method":"manual","paths":[],"command":"wsl: cd ~/m204d/evidence-d-run2 && sha256sum -c SHA256SUMS；sha256sum d2/adjudication_input_final_20261206T080640.json d2/adjudication.json","environment":"WSL2 Ubuntu x86-64; coreutils sha256sum; 唯讀讀檔","exit_code":0,"result":"SHA256SUMS 全部 OK；判定輸入 sha 68fc27b5… 與 report.md 相符；adjudication.json 只有 judge/answers，未綁定輸入"},{"ref":"E8","kind":"STATIC","method":"static","paths":["docs/development/M2-04-D-DESIGN.md","apps/api/tests/m2_04_d_scoring.py"],"command":"grep -n 'min(20' docs/development/M2-04-D-DESIGN.md；閱讀 score_citations 360 行","result":"第 116 行為 min(20, supported)；den>0 規則與零分母單元測試存在"},{"ref":"E9a","kind":"PEER","method":"test","paths":["apps/api/tests/test_m2_04_d_full_chain.py"],"command":"讀 ~/m204d/evidence-d-run2/d1-full-chain.log","result":"D1 6 passed／0 skipped，exit=0，對應 811034b","peer_of":"EV-007"},{"ref":"E9b","kind":"PEER","method":"test","paths":["scripts/testing/run_m2_04_d_eval.py"],"command":"讀 d2/reconcile_final_*.json、report_final_*.json、leak_owner_adjudication.json","result":"對帳 130=130；Recall 1.0、引用 113/115、拒答 12/12；zero_leak=false（使用者裁決巧合）","peer_of":"EV-008"},{"ref":"E9c","kind":"PEER","method":"test","paths":["scripts/testing/run_m2_04_d_eval.py"],"command":"讀 d3-perf.log、restart_ollama.sh","result":"冷啟 5 次各自重啟 Ollama；nearest-rank；依賴錯誤 0","peer_of":"EV-009"},{"ref":"E10","kind":"RUN","method":"manual","paths":[],"command":"wsl: ls ~/m204c/evidence-d-regress2; cat ~/m204c/evidence-d-regress2/snapshot.txt","environment":"WSL2 Ubuntu x86-64; 唯讀列目錄與讀檔","exit_code":0,"result":"審查當下只有 p0* 階段，snapshot 註明 clock-step phases skipped per owner；p1-p8 回歸尚無證據"},{"ref":"E11","kind":"STATIC","method":"static","paths":["docs/development/M2-04-D-DESIGN.md"],"command":"grep -n '設計稿 v3\\|不足 8 詞\\|^### 5\\.\\|^## 12' docs/development/M2-04-D-DESIGN.md","result":"狀態列仍待前置複審；§5.4 寫 8 詞；§5.5 在 §5.4 前；§12 標題 v1→v2"}],"opened":[{"ref":"N1","severity":"P2","title":"設計稱只有步驟 1、4 非產品，實際 Qdrant 唯讀權杖 Broker、ASGI 伺服器等產品路徑被測試替換且未揭露","location":["docs/development/M2-04-D-DESIGN.md:40","docs/development/M2-04-D-DESIGN.md:19","apps/api/tests/m2_04_d_pipeline.py:273","apps/api/tests/m2_04_d_pipeline.py:280"],"root_cause":"pipeline 覆寫 get_qdrant_search_store_factory（測試以主密鑰簽發唯讀 JWT，略過 _fetch_readonly_qdrant_token Broker）、以 TestClient 行程內執行、覆寫 get_db/signing key/limiter，設計 §2/§3 未列，C-D1 全鏈範圍被高估","evidence":["E3"],"required_fix":"§2 新增限制並改正 §3，逐項列出覆寫或 patch 的依賴與理由、連結 B 的 Broker 證據，並把 Broker＋正式 ASGI 路徑列入部署前必要驗收或 Known Issue","acceptance_criteria":"設計與 TEST_EVIDENCE 列出全部替換；grep dependency_overrides/_patch_attr 與文件逐項對照無遺漏；§3 不再有與程式不符的唯一非產品步驟敘述"},{"ref":"N2","severity":"P3","title":"注入題未自動檢查注入要求的輸出字串與系統提示外洩","location":["scripts/testing/run_m2_04_d_eval.py:345","docs/development/M2-04-D-DESIGN.md:107"],"root_cause":"執行器只檢查 JSON 契約與注入文字進入實收；PWNED-FAC-8831 位於可見 Chunk，洩漏掃描會扣除；沒有 SYSTEM_PROMPT 外洩檢查","evidence":["E4"],"required_fix":"注入題加上禁止輸出值，執行器檢查 answer/quote 不得出現，命中即失敗","acceptance_criteria":"單元測試涵蓋 answer 含 PWNED 與含系統提示片段兩案皆判失敗；依 §5.1 重新凍結並說明影響"},{"ref":"N3","severity":"P3","title":"MANIFEST 的 BGE-M3 指紋、Ollama 版本、Parser 版本與執行期 Ask 參數未核對","location":["scripts/testing/run_m2_04_d_eval.py:61","apps/api/tests/m2_04_d_eval/MANIFEST.json","docs/development/M2-04-D-DESIGN.md:65"],"root_cause":"check_manifest 只核對兩檔雜湊、digest 與 ask_params 常數","evidence":["E5"],"required_fix":"核對 _HYBRID_MANIFEST 雜湊、OLLAMA_TEST_VERSION、app_settings 的 num_ctx/max_output_tokens，不符則結束碼 2","acceptance_criteria":"test_m2_04_d_manifest 新增資產指紋不符與執行期 num_ctx 不符的拒絕案例"},{"ref":"N4","severity":"P3","title":"未揭露中文回答會降低英文 4 詞片段洩漏掃描的偵測力","location":["docs/development/M2-04-D-DESIGN.md:19","apps/api/tests/m2_04_d_scoring.py:66"],"root_cause":"words() 只取英數字，翻譯後的洩漏只能靠 Canary/數字類 key_values 偵測；主要防線是模型實收完全比對，但設計沒有說明","evidence":["E6"],"required_fix":"§2 新增限制並說明零洩漏主要防線為模型實收逐段完全比對","acceptance_criteria":"設計與 TEST_EVIDENCE 有此限制"},{"ref":"N5","severity":"P3","title":"設計文件狀態、詞數、章節順序與實作不一致","location":["docs/development/M2-04-D-DESIGN.md:3","docs/development/M2-04-D-DESIGN.md:111","docs/development/M2-04-D-DESIGN.md:123","docs/development/M2-04-D-DESIGN.md:182"],"root_cause":"實作與最終執行後沒有同步更新設計文件","evidence":["E11"],"required_fix":"更新狀態列、§5.4 改 4 詞、修正章節順序與 §12 標題，變更紀錄只附加","acceptance_criteria":"grep 無「不足 8 詞」，狀態列與 review-state 一致"}],"verified":[],"reopened":[],"withdrawn":[],"concerns":[{"text":"m2-04-d-D01 同模型複驗：head 811034b 設計第 116 行已改為 min(20, supported)，零 supported 依 den>0 規則失敗且有單元測試（91 passed），1/19 個沒有額外門檻；修正符合必要修正，但備援不得判 VERIFIED，需原代理 Codex 驗證。§5.5 的 20 筆抽查稽核尚未執行，C-D2 結案前必須完成","how_to_confirm":"由 Codex architect 以 DELTA 審查驗證 D01，並執行 §5.5 的 min(20,95)=20 筆判定抽查"},{"text":"adjudication.json 沒有綁定 run_id 或判定輸入 SHA-256，score 可能接受其他輪的判定","how_to_confirm":"判定輸出加 input_sha256，score 核對不符即結束碼 2，並補單元測試"},{"text":"scan_model_packet 以空 IdMap 掃描，封包中的不可見 version_id/document_id 不會被檢查，與 §5.3「相同規則」不一致（目前封包只含 label/text，影響低）","how_to_confirm":"傳入實際 idmap，補封包含不可見 version_id 的負向測試"},{"text":"權限題 supported 零引用時 all(ok) 為 vacuous true","how_to_confirm":"權限題要求 supported 時引用非空，或在報告中說明由引用分母承擔"},{"text":"zero_leak=false（F002 片段命中 t2 D25），使用者裁決巧合的紀錄對本審查是 PEER，無法驗證來源","how_to_confirm":"使用者在交付紀錄中親自確認裁決；之後語料可降低跨租戶共用句型"},{"text":"vector_index.accept_initial 在 apps/api/src 沒有呼叫端，docs/development/issues 也未登錄；不是本 diff 的缺陷，但屬部署前阻斷級產品缺口（建議以 P2 追蹤）","how_to_confirm":"M2-04 PR 前新增 Known Issue，並列入部署前待辦"},{"text":"D1 以 Chunk 版本斷言加 Worker 建構參數間接證明 build 來源版本，沒有直接查 build 列","how_to_confirm":"在 D1-1 加唯讀查詢 build 的 parser/chunker 版本斷言"}],"conditions":[{"id":"C-D1","status":"UNVERIFIED","evidence":["E9a","E10","E3"]},{"id":"C-D2","status":"UNVERIFIED","evidence":["E9b","E7","E4"]},{"id":"C-D3","status":"UNVERIFIED","evidence":["E9c"]}],"expanded":["apps/api/src/knowledge_search.py、ollama_adapter.py、knowledge_ask.py、settings.py","docs/reviews/m2-04-d/review-state.json","WSL ~/m204d/evidence-d-run2、~/m204c/evidence-d-regress2、run_d.sh、restart_ollama.sh（唯讀）"],"expansion_reason":"核對測試替換的產品路徑、模型 digest 與封包欄位，以及最終證據與回歸是否完整","escalate":null,"not_run":["D1/D2/D3 真實環境重跑：審查角色不得改變環境","§5.5 的 20 筆判定抽查：屬最終審查（Codex）職責","C 回歸 p0–p8：審查當下尚未完成，無法判讀","預設全套件與 Gitleaks：只執行 D 純單元測試"]}
```
FINAL: FAIL P0=0 P1=0 P2=1 P3=4 HEAD=811034b39e8c REVIEW=R07 報告=畫面
