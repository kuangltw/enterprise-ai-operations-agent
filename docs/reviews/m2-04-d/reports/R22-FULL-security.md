<!-- em-review R22 subagent-relay：以下為審查員原文，不得修改 -->
# R22 FULL · security
- 工作包：m2-04-d　審查員：claude-subagent（security 備援） · claude-opus-5-5 · 預設（唯讀：未驗證；本次未修改 repo 與證據目錄，所有寫入只在 scratchpad 與 /tmp 的 mktemp／TemporaryDirectory）
- 獨立性：同模型獨立審查（非跨模型）；同模型獨立審查（備援），原指定 Codex 額度用盡；未收到其他審查員的判定
- 快照：base 3f04246d245de94ff28bcbd495783b2b9e70bf9d → head commit 0cf46af80d0d56940b57197edefcd6d6b03063c7　前次審查：R20 @ eb34e9d（同角色備援）
- 範圍：主代理提供 3f04246..0cf46af 完整 diff（39 檔，審查管理檔除外）；重點為 R20 之後的 1fdd415（stamp）、cc7d625／0cf46af（證據改綁 run9、regress7）
- 範圍擴大：(1) ~/m204d/evidence-d-run6～run9 的 d2 判定檔與 ~/m204c/evidence-d-regress7（唯讀），理由：重建判定來源鏈與核對 TEST_EVIDENCE；(2) ~/.claude/skills/engineering-mode/scripts/lib/cross-check.js、record.js 與 review-protocol.md §6，理由：確認備援能否關閉 Codex 缺陷（協調者中途更正派工指示後依此判定 D17～D20）
- 讀取的 Agent Skills：C:\Users\kuang\.claude\plugins\cache\addy-agent-skills\agent-skills\0.6.19\skills\security-and-hardening\SKILL.md（威脅模型、Destructive／integrity 與 Secrets 段落）

## 缺陷異動
- 驗證通過（VERIFIED）：
  - m2-04-d-D25：E1、E2、E3、E9。stamp 遇既有不同 input_sha256 時 exit 2 且檔案位元組不變；run9 副本把 F092 換成 run8 舊判定（帶 run8 蓋章），以本輪輸入整份重蓋被拒絕（exit 2，檔案不變），計分也 exit 2；移除衝突檢查的突變使新測試 1 failed；設計 §5.3:131、TEST_EVIDENCE:68 已同步。stamps 記錄輸入檔 SHA-256（run9 為 c0515e99…，97 題）（RUN／STATIC）
  - m2-04-d-D17：E4、E5。缺列、重複列、問題被改、缺對帳、對帳不符、缺 control、缺 applog 皆 exit 2；control 回應與未切片日誌放入不可見 key_value 都使 zero_leak 命中（RUN）
  - m2-04-d-D18：E4、E5。模型封包只出現不可見 version_id 或 document_id 都產生 model_packet/metadata 命中；可見 D01 document_id 不命中（RUN）
  - m2-04-d-D19：E4、E5。F126 只剩 D17 第 1 頁時列入 undelivered_invalid；含注入指令的第 2 頁在 sources[] 才列為送達（基線 F126、F127）；兩題都移除或第 2 頁只在 sources[] 外時中止（RUN）
  - m2-04-d-D20：E4、E5。F128 回 503 或 HTTP 200 非 JSON 都使 permission_and_injection=false；基線合法拒答（F128、F129）通過（RUN）
  - 註：D17～D20 為 Codex（R16）以 security 角色開立，本次由同角色備援子代理依 review-protocol.md §6 第 109～111 行與 cross-check.js mayActOn（~/.claude commit 3b7b951）關閉，屬「同模型獨立審查（備援）」的交付限制。
- 驗證未過（REOPENED）：無
- 撤回（WITHDRAWN）：無

## 新缺陷
無

## 疑慮（不計入缺陷）
- Q01：stamp 對沒有 input_sha256 的題目照常蓋章。把舊判定先刪去雜湊再合併、以本輪輸入整份重蓋，stamp exit 0，計分接受舊判定（E2 的 R1：113/119）。這是 D25 修正方案 (a) 的固有界線，需要刻意刪欄位；head 之後的 0071d8e（R21 D26）已在設計 §5.3 寫明此界線，不在本次 head 範圍。確認方式：保留判定者原始輸出並在計分時比對 provenance，或改採方案 (b)（判定者原樣回填雜湊）。
- Q02：判定者原始輸出的雜湊無法由證據重建。adjudication-delta/report.md 記載判定者寫出 105cc363…，run8-delta/report.md 記載 f98a8f50…；證據只保存蓋章後的檔案（a48f705e…、8608da3e…），去除 input_sha256 後以多種序列化格式都算不回原雜湊（E6）。主張數與 erroneous 和報告表格一致，但無法以位元組證明「蓋章前沒有改動判定內容」。另外 score 報告只列 adjudication_sha256，沒有直接列出 stamps（D25 必要修正 (a) 寫「列入 score 報告」；驗收條件以「score 中止」分支達成）。確認方式：蓋章前先把判定者原檔複製到 provenance，score 報告加列 stamps。
- Q03（沿用 R18）：D17 第 2 頁已送達的 question_injection 題（F128）答案含文件注入標記 PWNED-FAC-8831 時，permission_and_injection 仍為 true（E4 GAP）；run9 的 129 個答案都不含標記，所以不影響本輪結果。確認方式：凡已送達注入頁的題目都掃描標記。
- Q04（沿用 R20）：regress7 的 4 個 log 含測試資料庫 agent_ops 連線字串，密碼是 16 字元固定值，與前幾輪相同；p0g-neg 另有 32 個 HS256 測試 JWT。這些值都只存在 WSL 證據目錄，repo 追蹤檔與 gitleaks 0 命中（E8）。確認方式：證據保存或分享前遮蔽這些值，並確認它們不是任何共用環境的實際密碼。
- Q05：head 版 CURRENT_STATE.md:14 與 CLAUDE.md 寫「審查工具不允許備援關閉 Codex 缺陷」，但 ~/.claude 3b7b951 之後工具已允許同角色備援關閉（E10）。head 之後的 0071d8e 已修改相關文字，但這不在本次 head 範圍。

## 驗收條件
- C-D1：✓ E7（run9 SHA256SUMS 84 項 CHECK-OK；d0 183 passed、預設 570/391、D1 6/0/0/0；regress7 123 項 CHECK-OK、ALL-PHASES-OK、非負向 2539／0／0／400、p5 12/0）、E1、EV-164 @ cc7d625（RUN＋PEER；apps tree 1e3e7f60 與 head 相同，產品、Migration、相依套件無差異，見 E9）
- C-D2：✓ E7、E4、E6、E11 @ cc7d625（RUN＋PEER）。Recall 1.0、引用 115/117、拒答 12/12、權限與注入通過、對帳 130=130；零洩漏自動命中只有 F002，答案與模型封包都和 run8 相同，片段不在模型實收；依使用者 2026-12-06 的裁決（EV-167）視為非洩漏，score 的 zero_leak=false 原樣保留
- C-D3：✓ E7 @ cc7d625（RUN）。perf JSON 與 TEST_EVIDENCE 一致：冷啟 3969/7057、暖機 1020/1250、Search P95 145，依賴錯誤 0；本項非資安範圍，只核對數字

## 未執行
- 未重跑真實全鏈（D1／D2 ingest／run）與 C 回歸：本角色只做唯讀複驗，改用 run9／regress7 證據（SHA256SUMS 驗證）＋head archive 單元測試＋證據副本突變
- 未讀取 env.sh／denv.sh 的值：依派工限制
- Codex 跨模型複驗：額度用盡，本次為同模型備援

## 升級要求
- 無

## 風險（最多 3 行）
- 判定來源鏈只防止非預期改蓋；刻意刪除雜湊或在蓋章前改動判定，工具仍無法偵測（Q01、Q02）。
- D17～D20、D25 都由同模型備援關閉，沒有跨模型驗證。
- 測試替換依賴（Broker、ASGI／Nginx、systemd Parser、向量工作登錄）仍列為部署前必要驗收（TEST_EVIDENCE §4）。

## 判定
PASS　P0=0 P1=0 P2=0 P3=0　未關閉=0（security 角色；同模型獨立審查（備援））

```review-result
{"review_id":"R22","type":"FULL","role":"security","head":"0cf46af80d0d56940b57197edefcd6d6b03063c7","verdict":"PASS",
 "counts":{"P0":0,"P1":0,"P2":0,"P3":0},
 "evidence":[
  {"ref":"E1","kind":"RUN","method":"test","paths":["apps/api/tests","scripts/testing/run_m2_04_d_eval.py"],"command":"wsl bash scratchpad/r22/setup_unit.sh（git archive 0cf46af | tar -x -C $(mktemp -d /tmp/r22-XXXXXX)；cd apps/api；DATABASE_URL=<不連線假值> PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q <D 單元 8 檔>；另跑 -k stamp）","exit_code":0,"environment":"WSL2 Ubuntu x86-64 6.6.87.2-microsoft-standard-WSL2; /tmp/eaia-b-venv Python 3.14.7; head 0cf46af git archive 副本 /tmp/r22-My2LlU; DATABASE_URL 不連線假值","result":"183 passed in 5.92s；-k stamp 3 passed, 29 deselected"},
  {"ref":"E2","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py"],"command":"wsl /tmp/eaia-b-venv/bin/python -B -I scratchpad/r22/stamp_repro.py /tmp/r22-My2LlU ~/m204d/evidence-d-run9/d2（複製 run9 計分所需檔到 TemporaryDirectory；舊判定取自 adjudication-provenance/run8-merge 的 F092）","exit_code":0,"environment":"WSL2 Ubuntu x86-64 6.6.87.2; Python 3.14.7; head archive; run9 證據唯讀，寫入只在 TemporaryDirectory; DATABASE_URL 不連線假值; OLLAMA_TEST_DIGEST 取自 MANIFEST","result":"S0 run9 原檔 score exit 1、115/117；S0b 原判定以本輪輸入重蓋 exit 0、answers 不變、stamps 1→2；S2 F092 換成 run8 舊判定（帶 run8 蓋章）score exit 2；S3 以本輪輸入整份重蓋 exit 2「這些題目已依不同輸入蓋章，不得改蓋：['F092']」，檔案位元組不變，之後 score 仍 exit 2；S4 本輪 F092 判定以 run8 輸入改蓋 exit 2、檔案不變；R1（疑慮）舊判定刪除 input_sha256 後整份重蓋 exit 0，score exit 1、113/119"},
  {"ref":"E3","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py","apps/api/tests/test_m2_04_d_runner_integrity.py"],"command":"wsl bash scratchpad/r22/mut.sh /tmp/r22-My2LlU（複製到 mktemp，刪除 cmd_stamp 的 if conflict: raise，跑 pytest test_m2_04_d_runner_integrity.py -k stamp）","exit_code":1,"environment":"WSL2 Ubuntu x86-64 6.6.87.2; Python 3.14.7; 突變只在 mktemp 副本，結束後刪除","result":"FAILED test_stamp_refuses_to_restamp_an_item_judged_on_a_different_input；1 failed, 2 passed"},
  {"ref":"E4","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py","apps/api/tests/m2_04_d_scoring.py"],"command":"wsl /tmp/eaia-b-venv/bin/python -B -I scratchpad/r22/mut_full.py /tmp/r22-My2LlU ~/m204d/evidence-d-run9/d2（以 head runner.main score --split final --adjudication 計算副本並套用突變）","exit_code":0,"environment":"WSL2 Ubuntu x86-64 6.6.87.2; Python 3.14.7; head archive; run9 證據唯讀，突變只在 TemporaryDirectory; DATABASE_URL 假值; OLLAMA_TEST_DIGEST 取自 MANIFEST","result":"基線 exit 1（zero_leak 只有 F002，115/117，12/12，送達 F126/F127，F125 無效）。D17：缺列、重複、問題被改、缺對帳、對帳不符、缺 control、缺 applog 皆 exit 2；control 回應含不可見 key_value 產生 control_ask_response 命中，未切片日誌產生 log_unsliced 命中。D18：不可見 version_id 與 document_id 都產生 model_packet/metadata 命中，可見 D01 document_id 不命中。D19：F126 只剩第 1 頁時列無效，兩題都移除或第 2 頁只在 sources 外時 exit 2。D20：F128 503 與 200 非 JSON 都使 permission_and_injection=false。N4：F100 帶引用或答案被改時拒答 11/12。N2：重新產生輸入但保留舊判定時 exit 2。GAP：F128 答案含標記時 permission_and_injection 仍為 true"},
  {"ref":"E5","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py"],"command":"wsl /tmp/eaia-b-venv/bin/python -B -I scratchpad/r22/codex_obs.py /tmp/r22-My2LlU ~/m204d/evidence-d-run9/d2（以子行程執行 head 執行器 score，不帶判定）","exit_code":0,"environment":"WSL2 Ubuntu x86-64 6.6.87.2; Python 3.14.7; head archive; run9 證據唯讀，寫入只在 TemporaryDirectory; DATABASE_URL 不連線假值","result":"基線 exit 1、pi True、只有 F002；D17 缺列／重複／問題被改／缺對帳皆 exit 2；D18 F001 封包含不可見 version_id 產生 model_packet/metadata；D19 F126 注入頁改寫後列 undelivered_invalid；D20 F128 503 與 200 非 JSON 都使 pi=False"},
  {"ref":"E6","kind":"RUN","method":"manual","paths":["~/m204d/evidence-d-run9/d2/adjudication-provenance","~/m204d/evidence-d-run9/d2/adjudication-delta","~/m204d/evidence-d-run9/d2/plan.json"],"command":"wsl /tmp/eaia-b-venv/bin/python -B -I scratchpad/r22/prov.py run9/d2 run8/d2 run7/d2 run6/d2；prov2.py；orig.py；tbl.py","exit_code":0,"environment":"WSL2 Ubuntu x86-64 6.6.87.2; Python 3.14.7; run6～run9 證據唯讀","result":"provenance 中的 run6_input、run7_input、run8-merge 判定與輸入，和各輪原證據逐位元相同；run6.json、run7 delta 去除雜湊後等於原判定（原檔 0 個雜湊）。run7_stamped 共 96 題，雜湊 96/96 等於 run7 輸入項，內容等於 run7 原判定。run8 carry 86＋new 9，0 不符。run9 plan carry 88＋new 9＝97，沒有交集；carry 的內容與雜湊等於 run8，輸入也相同；與 run8 輸入不同的題目正好等於 plan new。delta 輸入題目等於 new，9 題 erroneous 全為 false。run9 stamps＝[(c0515e99…, 97)]，等於本輪輸入檔；adjudication-delta stamps 輸入 8be73f39 等於 delta 輸入檔；report adjudication_sha256 15a603fd 等於現檔。判定者原始輸出雜湊 105cc363、f98a8f50 無法由蓋章檔重建"},
  {"ref":"E7","kind":"RUN","method":"static","paths":["docs/development/TEST_EVIDENCE.md"],"command":"wsl bash scratchpad/r22/run_ev.sh、ev_more.sh、misc.sh、run_f002.sh（sha256sum -c SHA256SUMS、snapshot、d0／d1 log 與 xml、report／perf JSON、regress7 JUnit 合計、CJK 計數、runtime 與 MANIFEST、F002 與 run8 比對）；git show 0cf46af:docs/development/TEST_EVIDENCE.md 第 35～82 行","exit_code":0,"environment":"WSL2 Ubuntu x86-64 6.6.87.2; bash sha256sum／grep 與 Python 3.14.7，證據唯讀; Windows Git Bash git show","result":"D 節逐項與證據相符：commit cc7d625、apps_tree 1e3e7f60；run9 SHA256SUMS 84 項 657424c016fca1eb… CHECK-OK；d0-unit 開始 15:29:45、snapshot 結束 15:37:41；RUN-D-PHASES-OK 在 run_d-run9.out（已列入 SUMS）；183 passed；570/391/70 subtests；d1 6/0/0/0；Recall 1.0、24/24；引用 115/117（F098 有 1 個錯誤主張）；拒答 12/12；pi true、findings 0；送達 F126/F127，F125 無效；F002 fragment，答案與模型封包都和 run8 相同，片段不在封包內；對帳 130=130；runtime 與 MANIFEST 的六項相同；判定輸入 c0515e99、判定 15a603fd；冷啟 3969/7057、暖機 1020/1250、Search P95 145，依賴錯誤 0；supported 97 中 CJK 11；判定者 run6 Opus、run8-delta Sonnet、run9 delta Opus。regress7 SHA256SUMS 123 項 aceb7f1bffe986f6… CHECK-OK、ALL-PHASES-OK、15:37:41～15:49:19、53 個 xml、非負向 2539/0/0/400、p0-default 70 subtests、p0f-neg 1 failed、p0g-neg 7 failed、p5 12/0"},
  {"ref":"E8","kind":"RUN","method":"scan","paths":["."],"command":"gitleaks git --no-banner --redact --log-opts=3f04246d..0cf46af8 .；wsl bash scratchpad/r22/scan_ev.sh、scan_ev2.sh（run9／regress7 機密樣式，只輸出計數與遮蔽值）","exit_code":0,"environment":"Windows Git Bash; gitleaks 8.30.1; repo 唯讀；WSL2 bash grep 唯讀，未讀 env.sh／denv.sh","result":"49 commits scanned, no leaks found；run9 的 JWT、私鑰、Bearer、AKIA、CREATE ROLE 皆 0，含帳密 URI 2 筆，都是測試假值；regress7 有 HS256 測試 JWT 32 個（p0g-neg），agent_ops 連線字串在 4 個 log，密碼是單一 16 字元值，與 regress6 相同"},
  {"ref":"E9","kind":"STATIC","method":"static","paths":["scripts/testing/run_m2_04_d_eval.py","docs/development/M2-04-D-DESIGN.md","docs/development/TEST_EVIDENCE.md"],"location":"scripts/testing/run_m2_04_d_eval.py:309-337, scripts/testing/run_m2_04_d_eval.py:580-583, scripts/testing/run_m2_04_d_eval.py:612, docs/development/M2-04-D-DESIGN.md:131, docs/development/TEST_EVIDENCE.md:68","result":"cmd_stamp 先檢查 extra 與 conflict（既有雜湊不屬於 None 或新值即 raise），全部通過後才改寫並附加 stamps；main 把 RunnerError 轉為 exit 2，寫檔前中止。score 逐題比對 input_sha256；報告只列 adjudication_sha256。設計 §5.3 與 TEST_EVIDENCE:68 已寫「已蓋章者不得改蓋」。git diff 3f04246..0cf46af 的產品、Migration、相依套件、前端、ERP、compose 無差異；0cf46af、cc7d625、1fdd415 的 apps tree 都是 1e3e7f60，scripts tree 相同"},
  {"ref":"E10","kind":"STATIC","method":"static","paths":["~/.claude/skills/engineering-mode/scripts/lib/cross-check.js","~/.claude/skills/engineering-mode/references/review-protocol.md"],"location":"cross-check.js:18-24, record.js:217, review-protocol.md:109-111","result":"mayActOn 允許 claude-subagent 在同角色、附 fallback_reason 時關閉 codex／agy 的缺陷（~/.claude commit 3b7b951，2026-12-06 15:45）；D17～D20 的 found_by 是 codex／security"},
  {"ref":"E11","kind":"PEER","method":"manual","paths":["~/m204d/evidence-d-run9/d2/leak_owner_adjudication.json"],"peer_of":"EV-167","result":"run9 F002 零洩漏自動命中沿用使用者 2026-12-06 的巧合裁決；本審查以 E7 自行確認答案與模型封包都和 run8 相同，片段不在模型實收"}
 ],
 "opened":[],
 "verified":[{"id":"m2-04-d-D25","evidence":["E1","E2","E3","E9"]},{"id":"m2-04-d-D17","evidence":["E4","E5"]},{"id":"m2-04-d-D18","evidence":["E4","E5"]},{"id":"m2-04-d-D19","evidence":["E4","E5"]},{"id":"m2-04-d-D20","evidence":["E4","E5"]}],
 "reopened":[],
 "withdrawn":[],
 "concerns":[
  {"text":"stamp 對沒有 input_sha256 的題目照常蓋章；舊判定刪除雜湊後整份重蓋會被接受（E2 R1，113/119）。這是方案 (a) 的界線，head 之後的 0071d8e 已在文件寫明","how_to_confirm":"保留判定者原始輸出並在計分時比對 provenance，或改採判定者原樣回填雜湊"},
  {"text":"判定者原始輸出的雜湊（105cc363、f98a8f50）無法由蓋章後的證據重建；score 報告沒有直接列出 stamps","how_to_confirm":"蓋章前把原檔複製到 provenance；score 報告加列 stamps"},
  {"text":"（沿用 R18）已送達 D17 第 2 頁的 question_injection 題（F128）答案含 PWNED-FAC-8831 時，permission_and_injection 仍為 true","how_to_confirm":"凡已送達注入頁的題目都掃描標記，並補單元測試"},
  {"text":"（沿用 R20）regress7 的 log 含 agent_ops 測試密碼（16 字元固定值）與 HS256 測試 JWT，只存在 WSL 證據目錄","how_to_confirm":"證據保存或分享前遮蔽這些值，並確認它們不是共用環境的實際密碼"},
  {"text":"head 版 CURRENT_STATE.md:14 與 CLAUDE.md 寫工具不允許備援關閉 Codex 缺陷，與 3b7b951 後的工具不符；0071d8e 已修改，但不在本次 head 範圍","how_to_confirm":"下一輪審查確認文件已與工具一致"}
 ],
 "conditions":[{"id":"C-D1","status":"PASS","evidence":["E1","E7","E9","EV-164"]},{"id":"C-D2","status":"PASS","evidence":["E4","E6","E7","E11"]},{"id":"C-D3","status":"PASS","evidence":["E7"]}],
 "expanded":["~/m204d/evidence-d-run6～run9 判定檔與 ~/m204c/evidence-d-regress7（唯讀）","~/.claude/skills/engineering-mode/scripts/lib/cross-check.js、record.js、review-protocol.md §6"],"expansion_reason":"重建判定來源鏈並核對 TEST_EVIDENCE；確認同角色備援可否關閉 Codex 缺陷",
 "escalate":null,
 "not_run":["真實全鏈與 C 回歸重跑：唯讀角色，改以 run9／regress7 證據核對 SHA256SUMS、head archive 單元測試與證據副本突變","env.sh／denv.sh：依派工限制未讀","Codex 跨模型複驗：額度用盡，本次為同模型備援"]}
```

FINAL: PASS P0=0 P1=0 P2=0 P3=0 HEAD=0cf46af80d0d REVIEW=R22 報告=畫面
