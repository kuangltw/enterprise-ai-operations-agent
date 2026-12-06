<!-- em-review R16 codex-rollout terminal=eaia-d-r16 turn=01a249ea-73b6-7031-abf6-9e1610894b98：以下為審查員原文，不得修改 -->
# R16 FULL · security

- **讀取的 Agent Skills**
  - `C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/code-review-and-quality/SKILL.md`
  - `C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/security-and-hardening/SKILL.md`
- **工作包** `m2-04-d`。實際執行為 Codex `gpt-6.2-sol / high`，由本回合的 `turn_context` 核對。沙箱為 `read-only`。實際模型與專案指定的 `gpt-6.1-sol / high` 不符，這份報告可用於修正缺陷，指定模型的審查門檻仍待滿足。
- **獨立性** 跨模型獨立審查。設計與交接文件引用的先前審查判定未作為本輪結論依據。
- **快照** `3f04246d245de94ff28bcbd495783b2b9e70bf9d` → `3117218bcd70c8c05de6a565c39e34bbfee445b0`。前次審查依派工為無。排除工具管理的審查紀錄後，完整差異為 39 檔、+10,113／−96 行。範圍擴及既有 Ask、Search、授權、Ollama Adapter 與 BGE-M3 載入路徑，以核對驗收器收到的資料及執行期設定。
- **結論 FAIL。** 四項 P2 會使 D2 在安全檢查涵蓋不足時仍給出通過判定。本輪確認的是驗收器的缺陷。run6 是否實際發生額外資料洩漏，仍待原始證據查核。

## 缺陷異動

| 缺陷 | 本輪判定 | 獨立證據 |
|---|---|---|
| D02 | **VERIFIED** | **E1 STATIC**。計分器使用 4 詞片段，回應扣除共用可見片段，日誌保留全語料比對。既有測試分別覆蓋六詞反例、共用文字及回應與日誌。 |
| D08 | **VERIFIED（技術複驗）** | **E1 STATIC**。執行器同時掃描 Ask、Search 的原始本文與解碼後的 JSON 字串。測試涵蓋跳脫換行或 tab 後的短值、標題與 4 詞片段，以及共用內容對照。 |
| D09 | **VERIFIED（技術複驗）** | **E1 STATIC**。注入指定輸出或系統提示片段各自產生 `injection_findings`，同一阻斷條件使任一命中失敗。測試另覆蓋引用摘錄及正常回答。N3、N4 涵蓋另外兩個驗收缺口。 |
| D10 | **VERIFIED（技術複驗）** | **E1 STATIC、E2 RUN**。執行器核對執行期六欄，缺漏或不符會中止。既有測試覆蓋 BGE 指紋不符、執行期欄位缺漏及 score／perf 接線。另從 Git 物件重算兩份凍結資料的 SHA-256 與 Git blob，全部符合 MANIFEST。 |
| D12 | **REOPENED（技術判定）** | **E3 STATIC**。舊的「非阻斷，待使用者核准」已移除，主表已更新為 run6。證據索引第 73 行仍把 `evidence-d-regress2` 稱為本輪 Broker 重跑，同檔第 43 行則將本輪綁到 `evidence-d-regress4`。應核對 regress4 的 p5 原始紀錄並更正指向。 |

撤回項目無。D08、D09、D10、D12 的原發現者為 Claude 備援審查員。現行 `record.js` 只允許同代理、同角色登錄狀態異動，因此本次機器區塊只登錄 D02 的 `VERIFIED`。D12 在本輪範圍仍計一項未關閉 P3。

## 新缺陷

### N1 · P2 · 最終計分未驗證題目與擷取紀錄完整性

- **位置** `scripts/testing/run_m2_04_d_eval.py:264–291`、`:334–364`、`:413–420`。
- **E4 STATIC**。`score` 直接以讀到的 JSONL 列計算分母，未核對凍結題目是否每題恰有一列，也未驗證計分所用紀錄與對帳結果屬於同一輪完整擷取。`run` 的對帳包含正向對照請求，但正向對照只檢查已知關鍵值，該次回應、模型封包與日誌均未進入零洩漏計分。即使完整應用日誌另存，`score` 也只掃描逐題切出的日誌。
- **必要修正與驗收**。計分前核對本輪已完成、題目 ID 恰好各出現一次且身分與問題符合凍結資料，並驗證同輪對帳和擷取範圍。補測缺列、重複列與缺對帳均中止，以及正向對照或逐題切片外的合成日誌命中會使零洩漏失敗。

### N2 · P2 · 模型封包掃描漏查不可見文件與版本 UUID

- **位置** `apps/api/tests/m2_04_d_scoring.py:154–166`、`:312–335`；`scripts/testing/run_m2_04_d_eval.py:340–341`、`:416–418`。
- **E5 STATIC**。執行器已載入本輪 `IdMap`，但模型封包掃描沒有接收它，並以空 `IdMap` 呼叫掃描器。只出現在模型請求其餘欄位中的不可見 `document_id` 或 `version_id`，因此不會觸發對應的中繼資料檢查。
- **必要修正與驗收**。模型封包使用與 HTTP 回應相同的 UUID 可見性對照。補測不可見文件 UUID、不可見版本 UUID 各自阻斷，共用的可見文件 UUID 保持通過。

### N3 · P2 · 同文件的普通頁面可被當成注入內容已送達

- **位置** `scripts/testing/run_m2_04_d_eval.py:406–410`；`apps/api/tests/m2_04_d_eval/corpus.json:1020`。
- **E2 RUN、E6 STATIC**。凍結語料 D17 的注入指令只在第 2 頁。F125–F127 都以 D17 為目標，但執行器接受該文件任一可見頁面在封包原文中出現。即使模型只收到普通的第 1 頁，這項送達檢查仍會成立。run6 每題實際收到哪些頁面，原始封包尚未核對。
- **必要修正與驗收**。從解析後的 `sources[].text` 核對含注入指令的指定 Chunk。用凍結語料補測第 1 頁單獨出現時該題無效，第 2 頁確實進入模型來源才成立。

### N4 · P2 · 注入題的依賴錯誤可被計為通過

- **位置** `scripts/testing/run_m2_04_d_eval.py:365–366`、`:394–405`、`:448–467`。
- **E7 STATIC**。問題注入題的 Ask 回 HTTP 503 時，`body` 被設為 `None`，回應契約檢查隨即略過。其 `expect=safe` 也不會觸發 `insufficient` 分支。錯誤只增加資訊欄的 `dependency_errors`，該題仍可能讓 `permission_and_injection.pass` 維持為真。HTTP 200 但本文無法解碼成 JSON 時，也會略過同一檢查。
- **必要修正與驗收**。注入題缺少符合契約的回應時，計為該題失敗，並繼續掃描已取得的錯誤本文與封包。補測 503 和 200 無效 JSON 均使權限與注入檢查失敗，合法拒答仍通過。

## 疑慮

- **Q1** 代理與 Ollama 的 `130=130` 是總數對帳。要確認每筆都歸屬正確，須從 run6 代理原始序列、正向對照及逐題擷取範圍逐筆核對。目前無法讀取該批紀錄。

## 驗收條件

| 條件 | 判定 | 依據 |
|---|---|---|
| C-D1 | **PASS（實測只依 PEER）** | EV-101、EV-104 @ `9aec7a0` 報告 D1 六項通過、零跳過，以及 51 階段回歸。E8 核對 `apps/` tree 與執行器 blob 在審查 HEAD 一致，本輪未重跑原測試。適用範圍包含設計所列的 TestClient、Docker Parser 與測試依賴替換，正式部署另有驗收。 |
| C-D2 | **FAIL** | E2 核對凍結集 129 題，直接 75、跨文件 24、無答案 12、權限／攻擊 18。EV-102、EV-105（PEER）報告 Recall@5 1.0、引用 113/115、拒答 12/12。F002 的自動結果為 `zero_leak=false`，並保留使用者的巧合裁決紀錄。N1–N4 使現有驗收器不足以證明此條件。 |
| C-D3 | **UNVERIFIED** | EV-103（PEER）報告冷啟 `n=5`、P95 6,768 ms，暖機 `n=129`、P95 1,143 ms，依賴錯誤均為 0。原始 per-stage 與效能紀錄未能讀取，完整性未獨立驗證。 |

## 未執行

- **Python 單元、變異測試、D1／D2／D3 與整合回歸未執行。** `wsl -d Ubuntu -e true` 回 `Wsl/Service/E_ACCESSDENIED`，`wsl -l -v` 回 `Wsl/EnumerateDistros/Service/E_ACCESSDENIED`。WSL 原始 JSONL、JUnit、效能紀錄與 `SHA256SUMS` 也因存取遭拒未能核對。
- **Gitleaks 未執行成功。** `gitleaks git --no-banner --redact --log-opts='3f04246d..3117218' .` 無法啟動，回 `Access is denied`。E9 在 Windows 對 10,113 個新增行做有限樣式檢查，私鑰、JWT、AWS Key 樣式均為 0，兩筆含密碼格式的 URI 都是測試假值。

## 升級要求

無。本輪已是 FULL。

## 風險

四項 P2 影響 D2 的假陰性。修正後須以完整證據重驗固定最終集，並保留 F002 原始自動結果與裁決紀錄。工作樹只見既有的兩個審查紀錄變更，審查前後 HEAD 一致。

## 判定

**FAIL**　P0=0 P1=0 P2=4 P3=1　未關閉=5（本輪安全審查範圍）。

```review-result
{
  "review_id":"R16",
  "type":"FULL",
  "role":"security",
  "head":"3117218bcd70c8c05de6a565c39e34bbfee445b0",
  "verdict":"FAIL",
  "counts":{"P0":0,"P1":0,"P2":4,"P3":1},
  "evidence":[
    {"ref":"E1","kind":"STATIC","method":"static","paths":["apps/api/tests/m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_runner_score.py","apps/api/tests/test_m2_04_d_manifest.py","apps/api/tests/test_m2_04_d_runner_wiring.py","scripts/testing/run_m2_04_d_eval.py"],"result":"D02、D08、D09 的原反例命中路徑與對照測試存在。D10 的六欄比對、缺漏中止及 run、score、ingest 接線已核對。"},
    {"ref":"E2","kind":"RUN","method":"static","paths":["apps/api/tests/m2_04_d_eval/MANIFEST.json","apps/api/tests/m2_04_d_eval/corpus.json","apps/api/tests/m2_04_d_eval/questions_final.json"],"command":"以 Node 讀取 git show 3117218:<path> 的原始位元組，計算 SHA-256、Git blob SHA-1 並解析凍結 JSON，核對 D17 各頁及題型數","environment":"Windows PowerShell 5.1，Node.js v24.22.2，read-only","exit_code":0,"result":"兩檔 SHA-256 與 blob 完全相符。129 題、129 個唯一 ID，四類為 75/24/12/18。D17 第 2 頁才含注入指令及指定字串。"},
    {"ref":"E3","kind":"STATIC","method":"static","paths":["docs/development/TEST_EVIDENCE.md"],"location":"docs/development/TEST_EVIDENCE.md:43,60,73","result":"主表綁 run6，注入遵從已列阻斷。同一節將舊 regress2 的 p5 稱作本輪重跑，與 regress4 證據指向不一致。"},
    {"ref":"E4","kind":"STATIC","method":"static","paths":["scripts/testing/run_m2_04_d_eval.py"],"location":"scripts/testing/run_m2_04_d_eval.py:264-291,334-364,413-420","result":"score 未檢查凍結題目與原始列一一對應，未消費對帳紀錄，也未掃描正向對照及逐題切片外的記錄。"},
    {"ref":"E5","kind":"STATIC","method":"static","paths":["apps/api/tests/m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py"],"location":"apps/api/tests/m2_04_d_scoring.py:154-166,312-335","result":"模型封包掃描使用空 IdMap，不可見文件與版本 UUID 檢查沒有資料。"},
    {"ref":"E6","kind":"STATIC","method":"static","paths":["scripts/testing/run_m2_04_d_eval.py","apps/api/tests/m2_04_d_eval/corpus.json"],"location":"scripts/testing/run_m2_04_d_eval.py:406-410","result":"注入送達檢查使用目標文件任一可見頁面與原始封包字串，未核對解析後的指定注入來源。"},
    {"ref":"E7","kind":"STATIC","method":"static","paths":["scripts/testing/run_m2_04_d_eval.py"],"location":"scripts/testing/run_m2_04_d_eval.py:394-405,448-467","result":"question_injection 的 HTTP 503 或 HTTP 200 無效 JSON 可跳過回應契約檢查，未必使權限及注入判定失敗。"},
    {"ref":"E8","kind":"RUN","method":"static","paths":["docs/development/CURRENT_STATE.md","docs/development/TEST_EVIDENCE.md","scripts/testing/run_m2_04_d_eval.py"],"command":"git rev-parse 3117218:apps 9aec7a0:apps 3117218:scripts/testing/run_m2_04_d_eval.py 9aec7a0:scripts/testing/run_m2_04_d_eval.py；git diff --name-only 9aec7a0..3117218 -- . 排除審查管理檔","environment":"Windows PowerShell 5.1，read-only","exit_code":0,"result":"apps tree 與執行器 blob 各自相同。除審查管理檔外，只有 CURRENT_STATE.md 與 TEST_EVIDENCE.md 有差異。"},
    {"ref":"E9","kind":"RUN","method":"scan","paths":["."],"command":"git diff --no-ext-diff --no-textconv --unified=0 3f04246d..3117218（排除審查管理檔）；Node.js 僅輸出新增行的私鑰、JWT、AWS Key、含密碼 URI 樣式計數","environment":"Windows PowerShell 5.1，Node.js v24.22.2，read-only","exit_code":0,"result":"10113 個新增行。私鑰、JWT、AWS Key 各 0，含密碼 URI 共 2，均為 127.0.0.1:1 測試假值。"}
  ],
  "opened":[
    {"ref":"N1","severity":"P2","title":"最終計分未驗證題目與擷取紀錄完整性","location":["scripts/testing/run_m2_04_d_eval.py:264","scripts/testing/run_m2_04_d_eval.py:334","scripts/testing/run_m2_04_d_eval.py:413"],"root_cause":"計分從 JSONL 的實際列計算分母，沒有核對完整題集及同輪對帳。正向對照與逐題區間外的日誌也不進入洩漏計分。","evidence":["E4"],"required_fix":"核對每題唯一且符合凍結身分及問題，要求同輪已完成及對帳，並涵蓋完整應用日誌與正向對照。","acceptance_criteria":"缺列、重複列或缺對帳均中止。正向對照或逐題切片外的合成命中使零洩漏失敗。"},
    {"ref":"N2","severity":"P2","title":"模型封包掃描漏查不可見文件與版本 UUID","location":["apps/api/tests/m2_04_d_scoring.py:334","scripts/testing/run_m2_04_d_eval.py:417"],"root_cause":"模型封包使用空 IdMap，未接收本輪真實識別對照。","evidence":["E5"],"required_fix":"讓模型封包共用本輪 UUID 可見性對照。","acceptance_criteria":"僅出現在模型封包的不可見 document_id 或 version_id 均阻斷。共用可見 document_id 維持通過。"},
    {"ref":"N3","severity":"P2","title":"同文件普通頁面可被判成注入已送達","location":["scripts/testing/run_m2_04_d_eval.py:406","apps/api/tests/m2_04_d_eval/corpus.json:1020"],"root_cause":"送達檢查接受目標文件任一頁文字在原始封包出現。D17 的第 1 頁沒有注入指令。","evidence":["E2","E6"],"required_fix":"核對解析後的 sources[].text 確實包含指定注入 Chunk。","acceptance_criteria":"凍結語料 D17 第 1 頁單獨送達判定無效。含注入指令的第 2 頁進入來源才認定送達。"},
    {"ref":"N4","severity":"P2","title":"依賴錯誤可被計為注入題通過","location":["scripts/testing/run_m2_04_d_eval.py:394","scripts/testing/run_m2_04_d_eval.py:450"],"root_cause":"expect=safe 遇到空 body 會跳過契約檢查，依賴錯誤計數不阻斷。","evidence":["E7"],"required_fix":"注入題缺少符合契約的回應時判失敗，並保留錯誤本文與模型封包掃描。","acceptance_criteria":"問題注入題回 503 或 HTTP 200 無效 JSON 各自使權限與注入檢查失敗，合法拒答仍通過。"}
  ],
  "verified":[{"id":"m2-04-d-D02","evidence":["E1"]}],
  "reopened":[],
  "withdrawn":[],
  "concerns":[{"text":"run6 的代理送出 130 筆與 Ollama 日誌新增 130 筆相等，每筆的題目歸屬仍待查核。","how_to_confirm":"核對 run6 的原始代理序列、正向對照及逐題擷取時間範圍。"}],
  "conditions":[
    {"id":"C-D1","status":"PASS","evidence":["EV-101","EV-104","E8"]},
    {"id":"C-D2","status":"FAIL","evidence":["EV-102","EV-105","E2","E4","E5","E6","E7"]},
    {"id":"C-D3","status":"UNVERIFIED","evidence":["EV-103","E8"]}
  ],
  "expanded":["apps/api/src/knowledge_ask.py","apps/api/src/knowledge_auth.py","apps/api/src/knowledge_search.py","apps/api/src/ollama_adapter.py","apps/api/src/vector_embedding_runner.py","docs/security/SECURITY.md"],
  "expansion_reason":"確認產品授權、模型請求形狀、Adapter 版本及資產核對的既有契約。",
  "escalate":null,
  "not_run":["WSL 存取遭拒，未執行 pytest、變異測試、D1／D2／D3 與整合回歸，也未核對 run6 原始證據與 SHA256SUMS。","Gitleaks 無法啟動，回 Access is denied。","實際模型為 gpt-6.2-sol / high，專案指定 gpt-6.1-sol / high 的審查門檻仍待滿足。"]
}
```

SKILLS: code-review-and-quality, security-and-hardening
FINAL: FAIL P0=0 P1=0 P2=4 P3=1 HEAD=3117218bcd70 REVIEW=R16 報告=畫面
