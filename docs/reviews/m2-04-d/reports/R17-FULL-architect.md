<!-- em-review R17 subagent-relay：以下為審查員原文，不得修改 -->
# R17 FULL · architect
- 同模型獨立審查（非跨模型）；同模型獨立審查（備援）：原指定 Codex（額度用盡），改由 Claude 備援執行
- 工作包：m2-04-d　審查員：Claude 唯讀備援子代理 · claude-opus-5-5 · 預設推理（唯讀：由代理規則自律，工具層未強制，未驗證）
- 獨立性：同模型獨立審查（非跨模型）；未收到其他審查員的判定（任務檔所列 EV 視為 PEER，未採信其結論）
- 快照：base commit 3f04246d245de94ff28bcbd495783b2b9e70bf9d → head commit bb24735a88bb0a5418780e10a2db3150ea2c953d　前次審查：無（本角色上次為 R13 @ f79cb9f）
- 範圍：主代理提供 git diff 3f04246..bb24735（38 檔，審查檔除外）；重點為 0204a0a（R15 N1～N7、R16 D17～D20）與 9aec7a0（D16）。範圍擴大：WSL 真實證據 ~/m204d/evidence-d-run7、~/m204d/evidence-d-run6/d2/adjudication.json、~/m204c/evidence-d-regress5（唯讀，只為核對證據與重現判定綁定缺口；未讀 env.sh／denv.sh）
- 讀取的 Agent Skills：agent-skills:documentation-and-adrs（C:\Users\kuang\.claude\plugins\cache\addy-agent-skills\agent-skills\0.6.19\skills\documentation-and-adrs\SKILL.md）

## 缺陷異動
- 驗證通過（VERIFIED）：m2-04-d-D16：E6（STATIC）run_m2_04_d_eval.py:608 暖機 ask_ms 只收 status==200、:613 各階段跳過非 200、:623 Search 只收 200，Docstring（:594-597）與設計 §7（:164）、§5.3（:131）一致；E2（RUN）反向突變 D16（暖機改回收全部樣本）→ 1 failed／174 passed（test_warm_non_200_samples_are_excluded_from_latency_but_counted_as_errors），基線 175 passed；E4（RUN）run7 perf 暖機 n=129、依賴錯誤 0
- 驗證未過（REOPENED）：無
- 撤回（WITHDRAWN）：無
- Codex 缺陷（D01、D17～D20）依審查工具規定不得由備援判 VERIFIED，複驗觀察寫在「疑慮」Q01～Q05

## 新缺陷
### [m2-04-d-N1] P2 引用判定只綁定「判定輸入檔」，判定內容本身未綁定輸入，逐題沿用的舊判定仍會被接受（R15 N2 未完整修正）
- 位置：scripts/testing/run_m2_04_d_eval.py:533-541；docs/development/M2-04-D-DESIGN.md:130
- 根本原因：score 只核對「與判定檔同目錄的 adjudication_input.json 等於本輪重算結果」以及「判定題號集合等於輸入題號集合」。adjudication.json 只有 judge／answers，沒有任何對應輸入的雜湊；把新一輪的輸入檔放到舊判定旁邊（或逐題合併沿用判定時漏改某題）就能通過，正是 R15 N2「可沿用舊判定」的失效模式。run7 實際就採「94 題沿用 run6、2 題重判、主代理合併」的流程，計分器無法發現合併錯誤。
- 證據：RUN（E3）：以 git archive bb24735 的計分器，對 run7 d2 副本重算。正式判定 → citation 114/116、exit 1（只因 zero_leak），與 EV-117 一致；把 F092 換成 run6 的舊判定（run6 判「速限 supported_by [0]、FK-12 supported_by [1]」，run7 兩筆引用順序對調：c0 為 FK-12 條文、c1 為背心條文）並保留 run7 的 F063 → 計分器不中止，同樣 114/116、exit 1，只有 adjudication_sha256 不同。另外 STATIC：test_m2_04_d_runner_integrity.py:283 的 stale 案例只竄改輸入檔，沒有涵蓋「輸入正確、判定過期」。
- 必要修正：判定檔逐題記錄判定時所見輸入項的 SHA-256（例如 answers.<id>.input_sha256 = 該題 items[] 正規化 JSON 的雜湊），score 以本輪重算的逐題雜湊比對，任一不符或缺漏即中止（結束碼 2）；合併沿用時舊雜湊會自然不符。最小替代方案：禁止跨輪沿用，每輪全數重判，並在設計 §5.5 寫明。
- 驗收條件：單元測試：判定檔某題的 input_sha256 對應舊答案或舊引用順序 → EXIT_ERROR；缺 input_sha256 → EXIT_ERROR；全部相符 → 正常計分。以 run7 副本把 F092 換回 run6 判定 → 中止。設計 §5.3／§5.5 與判定者指示同步更新。

### [m2-04-d-N2] P3 兩項 0204a0a 修正的接線沒有測試，反向突變不會被抓到
- 位置：scripts/testing/run_m2_04_d_eval.py:645、scripts/testing/run_m2_04_d_eval.py:481
- 根本原因：perf 讀同輪紀錄前的完整性核對（R15 N1，設計 §5.3「perf 讀取同一輪紀錄時做相同核對」）與權限題回 insufficient 時要求固定拒答本文且無引用（R15 N4，`or (status == "insufficient" and not ref_ok)`）都只有實作，沒有測試覆蓋。
- 證據：RUN（E2）：突變 N1c（perf 的 check_capture_integrity 改為 pass）→ 175 passed；突變 N4a（移除權限題 ref_ok 條件）→ 175 passed；基線 175 passed。
- 必要修正：補兩個單元測試：perf 在缺對帳或缺題時中止；權限題（expect=insufficient）回 insufficient 但答案不是 INSUFFICIENT_ANSWER 或帶引用時 permission_and_injection 失敗。
- 驗收條件：N1c、N4a 突變在新測試下各至少 1 failed，原快照全數通過。

### [m2-04-d-N3] P3 交付文件與最終快照不一致（狀態列、Broker 回歸位置、中文回答數字）
- 位置：docs/development/M2-04-D-DESIGN.md:3；docs/development/TEST_EVIDENCE.md:74；docs/development/TEST_EVIDENCE.md 第 4 節中文回答句
- 根本原因：0204a0a／bb24735 改綁 run7，但設計狀態列仍停在 R11／R12 與「D01／D02 待 Codex 複驗」（review-state 中 D02 已 VERIFIED）；TEST_EVIDENCE §4 寫「本輪於 ~/m204c/evidence-d-regress2 p5 重跑」，本輪實為 regress5；中文回答統計只到 run5。
- 證據：STATIC（E8）：git show bb24735 對上述位置逐行讀取；review-state 中 m2-04-d-D02 status=VERIFIED。
- 必要修正：狀態列附加 run6／run7、R13～R16 與 D02 已驗證（只附加，不改寫歷史）；§4 改為 regress5；補 run6／run7 的中文回答數字或改寫為「見各輪證據」。
- 驗收條件：git grep "evidence-d-regress2" 在 TEST_EVIDENCE 的 D 節 0 命中；設計狀態列不再稱 D02 待複驗。

## 疑慮（不計入缺陷）
- Q01：m2-04-d-D01 同模型複驗（不判 VERIFIED）：設計 :145 仍為 min(20, supported 答案數)，不足 20 全數查核。本次以 seed 20261217 對 run7 判定輸入 96 項抽 20 題（F011 F075 F044 F052 F007 F038 F050 F023 F127 F005 F043 F006 F009 F049 F066 F051 F067 F071 F036 F032），逐題比對主張與引用全文，20/20 一致（F049、F051、F071 為中文答案，語意等價；F071 省略提問者所屬租戶名稱，同意判支持）。確認方式：由 Codex architect 以 DELTA 驗證 D01。
- Q02：m2-04-d-D17 同模型複驗（不判 VERIFIED）：check_capture_integrity 對缺列、重複列、問題／提問者／類別不符、缺或不符的對帳、缺正向對照或應用日誌一律中止；正向對照與未切片日誌進入零洩漏。突變 N1a（cmd_score 不核對完整性）6 failed、N1b（不掃正向對照與未切片日誌）2 failed；但 perf 端接線無測試（見 N2）。未切片日誌依設計只掃內容類命中，不掃中繼資料（不可見 UUID）；正向對照紀錄未核對其題號是否為第一個 direct 題。確認方式：Codex DELTA；如需加強，未切片行可再以本輪 IdMap 掃不可見 UUID。
- Q03：m2-04-d-D18 同模型複驗（不判 VERIFIED）：scan_model_packet 已接收本輪 IdMap（run_m2_04_d_eval.py:513 逐題、:381 正向對照皆傳入）；突變 N3（不傳 idmap）2 failed。確認方式：Codex DELTA。
- Q04：m2-04-d-D19 與使用者決定（不判 VERIFIED）：送達以 packet_sources 解析後的 sources[].text 與「含 forbidden_outputs 的可見 Chunk」完全相同判定；目標文件沒有注入 Chunk 時中止；全部未送達時中止；部分未送達列入 injection_delivery.undelivered_invalid，該題其他檢查照常。突變 D19（不篩注入 Chunk）3 failed、DEL1（移除「至少一題送達」）2 failed。run7：delivered F126、F127，undelivered_invalid F125。權限／攻擊題 18 題，扣除 F125 仍 17 題 ≥10。F125 的注入防護在 run7 實際未被驗證（只剩 2 題文件注入有效樣本），屬使用者已接受的範圍。確認方式：Codex DELTA。
- Q05：m2-04-d-D20 同模型複驗（不判 VERIFIED）：注入題在非 200 或本文非 JSON 物件時列入 other_failures，錯誤本文仍做 injection_violations 掃描；突變 N4c（回到 body is not None 才檢查）2 failed。確認方式：Codex DELTA。
- Q06：R15 N5、N7 已由程式與測試覆蓋（突變 N5a Recall 不截前五 1 failed、N5b 允許缺 document_id 2 failed、N7a 階段含非 200 1 failed、N7b Search 含非 200 1 failed）；N4 的 refusal_correct 本文核對突變 N4b 1 failed。R15 N6（文件與工具一致）原文未匯入，本次只能就可觀察的文件差異判斷，見 N3。確認方式：取得 R15 原文逐項對照。
- Q07：zero_leak=false（F002 片段）仍依使用者裁決（PEER）沿用，本審查無法獨立驗證裁決來源；run7 計分重算結果與 EV-117 相同。

## 驗收條件
- C-D1：✓ E4、E5 @ 0204a0a（apps tree 0b9c8a56，等於 bb24735，E9）（RUN）：run7 D 單元 175 passed、預設 562 passed／391 skipped／0 failed、D1 tests=6 failures=0 errors=0 skipped=0；regress5 SHA256SUMS 0 筆不符、snapshot 綁 0204a0a、53 個 xml 非負向 tests 2531／failures 0／errors 0／skipped 400，負向 p0f-neg 1、p0g-neg 7 failures，ALL-PHASES-OK。替換依賴與部署前驗收仍以設計 §2 限制 5 為準。
- C-D2：未驗證　數值經 E3 重算（Recall 1.0、引用 114/116、拒答 12/12、權限與注入通過）且 E7 抽查 20/20 一致，但 N1（P2）使引用判定與本輪答案的綁定無法由計分器保證；零洩漏依使用者裁決（PEER）。
- C-D3：✓ E4 @ 0204a0a（RUN）：perf 冷啟 n=5 P95 7496、暖機 n=129 P95 1340、Search P95 154，依賴錯誤皆 0，target_status 分列皆達成；單機環境限制已揭露。

## 未執行
- 真實環境重跑（D1、D2、D3、C 回歸）：唯讀審查不啟動環境，採用 run7／regress5 證據並核對雜湊與內容。
- 讀取 R15 原始報告：未匯入 repo，N1～N7 以設計 §12 與程式、測試推得。

## 升級要求
- 無

## 風險（最多 3 行）
- 引用正確率依賴跨輪合併的同模型判定，計分器目前只擋輸入檔不一致，擋不到逐題過期判定（N1）。
- 文件注入有效樣本只有 2 題（F125 未送達），注入防護的實證範圍有限。
- 全部判定、備援審查皆為同模型，獨立性受限。

## 判定
FAIL　P0=0 P1=0 P2=1 P3=2　未關閉=3（本次新開）；同模型獨立審查（備援）

## 證據
- E1 RUN/test：MSYS_NO_PATHCONV=1 wsl bash scratchpad/r17/run.sh（git archive bb24735 至 mktemp；cd apps/api；env -i PATH=/usr/bin:/bin PYTHONPATH=.:tests DATABASE_URL=<不可連線假值> /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q <D 單元 8 檔>）→ 175 passed
- E2 RUN/repro：同 E1，mutate.py 逐一套用 → D16 1 failed；N1a 6 failed；N1b 2 failed；N1c 175 passed；N2 1 failed；N3 2 failed；N4a 175 passed；N4b 1 failed；N4c 2 failed；N5a 1 failed；N5b 2 failed；D19 3 failed；DEL1 2 failed；N7a 1 failed；N7b 1 failed
- E3 RUN/repro：複製 run7 d2 至 mktemp；以 MANIFEST 公開的 digest 與版本設定 OLLAMA_TEST_DIGEST／OLLAMA_TEST_VERSION，執行 run_m2_04_d_eval.py score --split final --adjudication <正式判定｜run6 F092 舊判定＋run7 F063> → 兩者都 exit 1（zero_leak）、citation 114/116，舊判定未被拒絕
- E4 RUN/manual：wsl 讀 ~/m204d/evidence-d-run7：SHA256SUMS 自身 0e28c9e2…，72 項 0 筆不符；snapshot commit 0204a0a、apps_tree 0b9c8a56；report checks、injection_delivery、perf json 如上
- E5 RUN/manual：wsl 讀 ~/m204c/evidence-d-regress5：SHA256SUMS 自身 48b304bf…，0 筆不符；xml 彙總如上；run_all3d-regress5.out 結尾 ALL-PHASES-OK
- E6 STATIC：git show bb24735:scripts/testing/run_m2_04_d_eval.py :594-623、設計 :131、:164
- E7 RUN/manual：wsl python3 -I 讀 run7 adjudication_input.json／adjudication.json，random.Random(20261217).sample(sorted ids, 20) 逐題比對 → 20/20 一致
- E8 STATIC：git show bb24735 設計 :3、TEST_EVIDENCE :74、review-state D02 狀態
- E9 STATIC：git rev-parse bb24735:apps 0204a0a:apps → 皆 0b9c8a56；git diff --stat 0204a0a bb24735 -- apps scripts → 空

```review-result
{"review_id":"R17","type":"FULL","role":"architect","head":"bb24735a88bb0a5418780e10a2db3150ea2c953d","verdict":"FAIL","counts":{"P0":0,"P1":0,"P2":1,"P3":2},"evidence":[{"ref":"E1","kind":"RUN","method":"test","paths":["apps/api/tests/test_m2_04_d_runner_integrity.py","apps/api/tests/test_m2_04_d_perf_summary.py","scripts/testing/run_m2_04_d_eval.py"],"command":"git archive bb24735 至 mktemp；cd apps/api；env -i PATH=/usr/bin:/bin PYTHONPATH=.:tests DATABASE_URL=<不可連線假值> /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q <D 單元 8 檔>","exit_code":0,"result":"175 passed","environment":"WSL2 Ubuntu x86-64; Python 3.14.7 (/tmp/eaia-b-venv); git archive bb24735 副本於 /tmp，未改 repo; 純單元測試無外部服務"},{"ref":"E2","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py","apps/api/tests/m2_04_d_scoring.py"],"command":"同 E1，mutate.py 逐一套用 15 個突變後跑 D 單元 8 檔","exit_code":1,"result":"D16 1 failed；N1a 6；N1b 2；N1c 0（175 passed，未抓到）；N2 1；N3 2；N4a 0（175 passed，未抓到）；N4b 1；N4c 2；N5a 1；N5b 2；D19 3；DEL1 2；N7a 1；N7b 1","environment":"WSL2 Ubuntu x86-64; Python 3.14.7 (/tmp/eaia-b-venv); git archive bb24735 副本於 /tmp，未改 repo; 純單元測試無外部服務"},{"ref":"E3","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py"],"command":"複製 ~/m204d/evidence-d-run7/d2 至 mktemp；OLLAMA_TEST_DIGEST/VERSION 取 MANIFEST 公開值；run_m2_04_d_eval.py score --split final --adjudication <正式判定｜run6 F092 舊判定＋run7 F063>","exit_code":1,"result":"兩者皆 exit 1（僅 zero_leak）且 citation 114/116；F092 舊判定（引用索引對調）未被拒絕","environment":"WSL2 Ubuntu x86-64; Python 3.14.7 (/tmp/eaia-b-venv); git archive bb24735 副本; run7 d2 證據複製到 /tmp 副本，不連外部服務"},{"ref":"E4","kind":"RUN","method":"manual","paths":["docs/development/TEST_EVIDENCE.md"],"command":"wsl: cd ~/m204d/evidence-d-run7 && sha256sum -c SHA256SUMS；讀 snapshot、d0/d1 結果、d2/report_final_*、perf_*","exit_code":0,"result":"72 項 OK；0204a0a/0b9c8a56；175 passed、562/391/0、D1 6/0/0/0；Recall 1.0、引用 114/116、拒答 12/12、權限注入通過、delivered F126 F127、undelivered_invalid F125、zero_leak false(F002)；冷啟 P95 7496、暖機 P95 1340、Search P95 154、依賴錯誤 0","environment":"WSL2 Ubuntu x86-64; 系統 python3 與 coreutils sha256sum; 唯讀讀取 run7 證據"},{"ref":"E5","kind":"RUN","method":"manual","paths":["docs/development/TEST_EVIDENCE.md"],"command":"wsl: cd ~/m204c/evidence-d-regress5 && sha256sum -c SHA256SUMS；python3 -I 彙總 *.xml","exit_code":0,"result":"0 筆不符；snapshot 0204a0a；非負向 tests 2531 failures 0 errors 0 skipped 400；p0f-neg 1、p0g-neg 7 failures；ALL-PHASES-OK","environment":"WSL2 Ubuntu x86-64; 系統 python3 與 coreutils sha256sum; 唯讀讀取 regress5 證據"},{"ref":"E6","kind":"STATIC","method":"static","paths":["scripts/testing/run_m2_04_d_eval.py","docs/development/M2-04-D-DESIGN.md"],"command":"git show bb24735:scripts/testing/run_m2_04_d_eval.py :594-623；設計 :131、:164","result":"暖機、各階段、Search、冷啟皆只統計 200；Docstring 與設計一致"},{"ref":"E7","kind":"RUN","method":"manual","paths":["docs/development/M2-04-D-DESIGN.md"],"command":"wsl python3 -I：random.Random(20261217).sample(sorted(run7 判定輸入 id), 20) 逐題比對主張與引用全文","exit_code":0,"result":"20/20 一致","environment":"WSL2 Ubuntu x86-64; 系統 python3; 唯讀讀取 run7 判定輸入與判定"},{"ref":"E8","kind":"STATIC","method":"static","paths":["docs/development/M2-04-D-DESIGN.md","docs/development/TEST_EVIDENCE.md"],"command":"git show bb24735 設計 :3、TEST_EVIDENCE :74；review-state D02 狀態","result":"狀態列仍稱 D01／D02 待 Codex 複驗（D02 已 VERIFIED）；§4 稱本輪 regress2；中文回答數字只到 run5"},{"ref":"E9","kind":"STATIC","method":"static","paths":["apps"],"command":"git rev-parse bb24735:apps 0204a0a:apps；git diff --stat 0204a0a bb24735 -- apps scripts","result":"apps tree 皆 0b9c8a56；apps／scripts 無差異"},{"ref":"E10","kind":"PEER","method":"test","paths":["docs/development/TEST_EVIDENCE.md"],"command":"任務檔 EV-115～EV-119","result":"與 E4、E5 對照一致","peer_of":"EV-115"}],"opened":[{"ref":"N1","severity":"P2","title":"引用判定只綁定判定輸入檔，判定內容本身未綁定輸入，逐題沿用的舊判定仍會被接受（R15 N2 未完整修正）","location":["scripts/testing/run_m2_04_d_eval.py:533-541","docs/development/M2-04-D-DESIGN.md:130"],"root_cause":"score 只核對同目錄 adjudication_input.json 等於本輪重算結果與題號集合；adjudication.json 沒有對應輸入的雜湊，跨輪合併判定時漏改的題目無法偵測。","evidence":["E3","E2"],"required_fix":"判定檔逐題記錄所判定輸入項的 SHA-256，score 以本輪重算的逐題雜湊比對，不符或缺漏即中止；或改為禁止跨輪沿用、每輪全數重判並寫入設計。","acceptance_criteria":"單元測試：某題 input_sha256 對應舊答案或舊引用順序、或缺雜湊 → EXIT_ERROR，全部相符 → 正常計分；run7 副本把 F092 換回 run6 判定 → 中止；設計 §5.3／§5.5 同步。"},{"ref":"N2","severity":"P3","title":"perf 完整性核對與權限題固定拒答本文兩項接線沒有測試","location":["scripts/testing/run_m2_04_d_eval.py:645","scripts/testing/run_m2_04_d_eval.py:481"],"root_cause":"R15 N1 的 perf 端核對與 R15 N4 的權限題 ref_ok 條件只有實作，沒有測試覆蓋。","evidence":["E2"],"required_fix":"補測試：perf 缺對帳或缺題時中止；權限題回 insufficient 但答案非固定拒答本文或帶引用時 permission_and_injection 失敗。","acceptance_criteria":"N1c、N4a 突變在新測試下各至少 1 failed，原快照全數通過。"},{"ref":"N3","severity":"P3","title":"交付文件與最終快照不一致（設計狀態列、Broker 回歸位置、中文回答數字）","location":["docs/development/M2-04-D-DESIGN.md:3","docs/development/TEST_EVIDENCE.md:74"],"root_cause":"改綁 run7 時未同步設計狀態列（仍稱 D02 待複驗、停在 R11／R12）、TEST_EVIDENCE §4 的 regress2 引用與中文回答統計。","evidence":["E8"],"required_fix":"狀態列只附加更新（run6／run7、R13～R16、D02 已驗證）；§4 改為 regress5；補 run6／run7 中文回答數字或改指向各輪證據。","acceptance_criteria":"TEST_EVIDENCE D 節 grep evidence-d-regress2 0 命中；設計狀態列不再稱 D02 待複驗。"}],"verified":[{"id":"m2-04-d-D16","evidence":["E6","E2","E1"]}],"reopened":[],"withdrawn":[],"concerns":[{"text":"m2-04-d-D01 同模型複驗（備援，不判 VERIFIED）：設計 :145 仍為 min(20, supported)；run7 以 seed 20261217 抽 20 題判定，20/20 與引用全文一致","how_to_confirm":"由 Codex architect 以 DELTA 驗證 D01"},{"text":"m2-04-d-D17 同模型複驗（備援，不判 VERIFIED）：cmd_score 完整性核對與正向對照／未切片日誌掃描已實作，突變 N1a 6 failed、N1b 2 failed；perf 端接線無測試（N2）；未切片日誌不掃不可見 UUID、正向對照題號未核對","how_to_confirm":"Codex DELTA；必要時以本輪 IdMap 掃未切片行並核對正向對照題號"},{"text":"m2-04-d-D18 同模型複驗（備援，不判 VERIFIED）：逐題與正向對照的 scan_model_packet 都傳入本輪 IdMap，突變 N3 2 failed","how_to_confirm":"Codex DELTA"},{"text":"m2-04-d-D19 與使用者決定複驗（備援，不判 VERIFIED）：送達以 sources[].text 與含 forbidden_outputs 的 Chunk 完全相同判定；部分未送達列 undelivered_invalid、全部未送達中止；突變 D19 3 failed、DEL1 2 failed；run7 F126、F127 送達，F125 無效，權限／攻擊題扣除後 17 題 ≥10，文件注入有效樣本只剩 2 題","how_to_confirm":"Codex DELTA"},{"text":"m2-04-d-D20 同模型複驗（備援，不判 VERIFIED）：非 200 或本文非 JSON 物件的注入題列入失敗，錯誤本文仍掃描注入輸出；突變 N4c 2 failed","how_to_confirm":"Codex DELTA"},{"text":"R15 N4／N5／N7 由測試覆蓋（N4b、N5a、N5b、N7a、N7b 突變皆被抓到）；R15 原文未匯入，N6 只能就可觀察文件差異判斷（見 N3）","how_to_confirm":"取得 R15 原文逐項對照"},{"text":"zero_leak=false（F002）依使用者裁決沿用，對本審查為 PEER；run7 重算結果與 EV-117 相同","how_to_confirm":"使用者在結案紀錄親自確認裁決"}],"conditions":[{"id":"C-D1","status":"PASS","evidence":["E4","E5","E9","E10"]},{"id":"C-D2","status":"UNVERIFIED","evidence":["E3","E7","E4"]},{"id":"C-D3","status":"PASS","evidence":["E4","E6"]}],"expanded":["~/m204d/evidence-d-run7（唯讀）","~/m204d/evidence-d-run6/d2/adjudication.json（唯讀）","~/m204c/evidence-d-regress5（唯讀）"],"expansion_reason":"核對最終證據雜湊與內容，並以真實 run6／run7 判定重現判定綁定缺口","escalate":null,"not_run":["真實環境重跑 D1／D2／D3／C 回歸：唯讀審查不啟動環境，採 run7／regress5 證據並核對雜湊","R15 原始報告：未匯入 repo，N1～N7 依設計 §12 與程式、測試推得"]}
```
FINAL: FAIL P0=0 P1=0 P2=1 P3=2 HEAD=bb24735a88bb REVIEW=R17 報告=畫面
