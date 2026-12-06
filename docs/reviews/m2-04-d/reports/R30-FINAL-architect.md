<!-- em-review R30 subagent-relay：以下為審查員原文，不得修改 -->
# R30 FINAL · architect
- 工作包：m2-04-d　審查員：claude-subagent（architect 備援）· claude-opus-5-5 · 預設（唯讀：未驗證，執行環境未強制；本審查未寫入 repo 與證據目錄，暫存檔只在 scratchpad 與 WSL /tmp/r30a.*、/tmp/r30m.*）
- 獨立性：同模型獨立審查（非跨模型）；同模型獨立審查（備援），原指定 Codex 額度用盡；未收到其他審查員的判定
- 快照：base commit 3f04246d245de94ff28bcbd495783b2b9e70bf9d → head commit 07176599785e610901f5ff2da5f86d540845fb93　前次審查：無（本角色前一份為 R27 DELTA @ 3f3e3f7）
- 範圍：主代理提供 git diff 3f04246..0717659（審查檔除外，33 個檔案）；本輪完整讀取 R27 之後的差異（3f3e3f7..0717659：test_m2_04_d_scoring.py、CURRENT_STATE.md、PROGRESS.md、TEST_EVIDENCE.md），並抽查完整 diff 中的 .gitattributes、CLAUDE.md、ACCEPTANCE.md、M2-04-DECISIONS.md、設計狀態列與 m2_04_d_scoring.py:359-401。其餘檔案的涵蓋依先前未失效的審查（涵蓋情形由工具計算）。範圍擴大：WSL `~/m204d/evidence-d-run11`、`~/m204c/evidence-d-regress9`、`~/m204d/evidence-d-run10/d2`（只讀，用來比對 F002）；理由：FINAL 須確認驗收證據與文件數字一致
- 讀取的 Agent Skills：C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/documentation-and-adrs/SKILL.md

## 缺陷異動
- 驗證通過（VERIFIED）：
  - m2-04-d-D30：E2（RUN）在 head 的 git archive 副本上，把 m2_04_d_scoring.py:369 的錯配分支改成 `elif False:` 後，新測試 `test_citation_with_document_id_of_other_document_fails_preconditions` 失敗（-k document_id：1 failed／3 passed；scoring＋runner 三檔：1 failed／118 passed）。原程式 4 passed，D 單元 184 passed（E1）。E3（RUN）Recall 改為全部 items（M30a）造成 `test_recall_ignores_relevant_chunk_ranked_sixth` 失敗；取消未知 document_id 檢查（M30b）造成 2 failed。三個分支（第六名、未知或缺少 ID、錯配 ID）都有測試能抓到退化。E4（STATIC）84545de 只新增測試，產品程式未改。
- 驗證未過（REOPENED）：無
- 撤回（WITHDRAWN）：無
- 其他缺陷：狀態檔中 D30 以外的缺陷都已 VERIFIED，只剩 D34（P3）為 ACCEPTED_RISK（使用者接受風險）。本輪沒有未關閉的 P0～P2。

## 新缺陷
無

## 疑慮（不計入缺陷）
- Q01：TEST_EVIDENCE.md 的 D2 零洩漏列寫「答案與模型實收來源都和 run8～run5 完全相同」，CURRENT_STATE.md 的 F002 子項也寫 run5～run8，兩處都沒有提到 run11 與 run10 的比對。E7（RUN）已確認 run11 的 F002 答案與模型實收與 run10 位元相同，且片段不在實收，所以敘述沒有錯，只是沒有寫到最新一輪。leak_owner_adjudication.json 的 applies_to_run 已記錄 run11。確認方式：專案負責人判斷是否要在這兩處補上「run11 與 run10 相同」。

## 驗收條件
- C-D1：✓ E5 @ f024036（RUN，唯讀核對證據）＋E9（PEER，EV-243）＋E4（STATIC：f024036 與 head 的 apps、scripts tree 相同）
- C-D2：✓ E6、E7 @ f024036（RUN，唯讀核對證據）＋E9（PEER，EV-243 的執行本身）；零洩漏自動判定 zero_leak=false 只有 F002 一筆，依使用者裁決視為巧合（EV-246，PEER）。本審查自行確認了裁決的前提（答案與模型實收和 run10 相同，片段不在實收），但沒有重做裁決本身
- C-D3：✓ E8 @ f024036（RUN，唯讀核對證據）；冷啟 P95 8722 ms、暖機 P95 1191 ms，都低於 10 秒，不需要列為待定

## 未執行
- D1 真實全鏈、D2 最終集、D3 效能、C 回歸都沒有重跑：本輪只唯讀核對 run11／regress9 的證據檔，執行本身屬 PEER（EV-243～245）。這些證據綁定的快照 f024036 與 head 的 apps、scripts tree 相同（E4）
- d1-env.log、d2-env.log 沒有開啟閱讀。`sha256sum -c SHA256SUMS` 會計算這兩個檔案的雜湊，但內容沒有輸出
- 完整 diff 中的大型資料檔（questions_final.json、corpus.json 等）沒有逐行重讀：資料集組成由 E6 解析確認，其餘依先前未失效的審查

## 升級要求
- 無

## 風險（最多 3 行）
- 全部審查都是同模型（Claude）備援，引用語意判定也是同模型；D27～D31 與本輪 D30 的關閉沒有經過跨模型驗證。
- D2 的零洩漏結論依賴使用者對 F002 的「巧合」裁決；計分輸出的 zero_leak=false 原樣保留。
- D34（P3，ACCEPTED_RISK）：key_values 以較長片語標註時，單獨出現的短數值在回應與日誌可能漏判。

## 判定
CONDITIONAL PASS　P0=0 P1=0 P2=0 P3=0　未關閉=0（D34 為 ACCEPTED_RISK，依工具規則結論為 CONDITIONAL PASS；同模型獨立審查（備援））

```review-result
{"review_id":"R30","type":"FINAL","role":"architect","head":"07176599785e610901f5ff2da5f86d540845fb93","verdict":"CONDITIONAL PASS",
 "counts":{"P0":0,"P1":0,"P2":0,"P3":0},
 "evidence":[
  {"ref":"E1","kind":"RUN","method":"test","paths":["apps/api/tests/test_m2_04_d_dataset.py","apps/api/tests/test_m2_04_d_manifest.py","apps/api/tests/test_m2_04_d_perf_summary.py","apps/api/tests/test_m2_04_d_proxy.py","apps/api/tests/test_m2_04_d_runner_integrity.py","apps/api/tests/test_m2_04_d_runner_score.py","apps/api/tests/test_m2_04_d_runner_wiring.py","apps/api/tests/test_m2_04_d_scoring.py"],"command":"git archive -o scratchpad/r30-head.tar 0717659（sha256 063d8d039066d5a9…）; wsl: bash scratchpad/r30mut.sh（D=$(mktemp -d /tmp/r30a.XXXXXX)=/tmp/r30a.vYhDQk; tar -x -C $D; cd $D/apps/api && env -i PATH=/usr/bin:/bin PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q tests/test_m2_04_d_{dataset,manifest,perf_summary,proxy,runner_integrity,runner_score,runner_wiring,scoring}.py）","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；Python 3.14.7（/tmp/eaia-b-venv）；head 0717659 的 git archive；純單元測試，不需外部服務","exit_code":0,"result":"184 passed in 4.90s；-k document_id 4 passed（含新測試 test_citation_with_document_id_of_other_document_fails_preconditions）"},
  {"ref":"E2","kind":"RUN","method":"repro","paths":["apps/api/tests/m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_scoring.py"],"command":"wsl: bash scratchpad/r30mut.sh（cp -a /tmp/r30a.vYhDQk 到 mktemp 目錄；sed 把 m2_04_d_scoring.py 的 'elif idmap.documents[str(doc_id)] != key[0]:'（1 處）改為 'elif False:'；pytest -rA -k document_id tests/test_m2_04_d_scoring.py；再跑 tests/test_m2_04_d_scoring.py tests/test_m2_04_d_runner_integrity.py tests/test_m2_04_d_runner_score.py）","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；Python 3.14.7（/tmp/eaia-b-venv）；head 0717659 的 git archive 副本","exit_code":1,"result":"突變版：-k document_id 1 failed／3 passed（失敗的是 test_citation_with_document_id_of_other_document_fails_preconditions）；三檔 1 failed／118 passed。R27 的 M30c 突變已被抓到"},
  {"ref":"E3","kind":"RUN","method":"repro","paths":["apps/api/tests/m2_04_d_scoring.py"],"command":"wsl: bash scratchpad/r30mut2.sh /tmp/r30a.vYhDQk（每個突變各自 cp -a 到 mktemp 目錄，以 python 做唯一字串取代：M30a 'for it in items[:RECALL_K]:'→'for it in items:'；M30b 'if doc_id is None or str(doc_id) not in idmap.documents:'→'if False:'；各跑 tests/test_m2_04_d_scoring.py tests/test_m2_04_d_runner_integrity.py tests/test_m2_04_d_runner_score.py）","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；Python 3.14.7（/tmp/eaia-b-venv）；head 0717659 的 git archive 副本","exit_code":1,"result":"M30a：1 failed（test_recall_ignores_relevant_chunk_ranked_sixth）／118 passed；M30b：2 failed（含 test_citation_without_document_id_fails_preconditions）／117 passed"},
  {"ref":"E4","kind":"STATIC","method":"static","paths":["apps","scripts","apps/api/tests/m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_scoring.py"],"command":"git rev-parse f024036:apps 0717659:apps f024036:scripts 0717659:scripts; git diff --stat f024036 0717659 -- . ':!docs/reviews'; git diff --stat 3f3e3f7 0717659; git show 84545de -- apps; git show 0717659:apps/api/tests/m2_04_d_scoring.py（:359-380、:398）","exit_code":0,"result":"apps tree 皆 333befc1、scripts tree 皆 6b77d734；f024036..0717659 只改 CURRENT_STATE、PROGRESS、TEST_EVIDENCE；84545de 只在 test_m2_04_d_scoring.py 新增 6 行測試（D02_ID 搭配 V2_ID，斷言 'document_id does not match version'），產品程式未改；scoring.py:366-370 對缺少、不明、錯配的 document_id 都判違規，:398 Recall 只取前 RECALL_K 名"},
  {"ref":"E5","kind":"RUN","method":"manual","paths":["apps/api/tests/test_m2_04_d_full_chain.py","scripts/testing/run_m2_04_d_eval.py"],"command":"wsl: (cd ~/m204d/evidence-d-run11 && sha256sum SHA256SUMS && sha256sum -c --quiet SHA256SUMS; cat snapshot.txt; cat run_d-run11.out); (cd ~/m204c/evidence-d-regress9 && sha256sum SHA256SUMS && sha256sum -c --quiet SHA256SUMS; tail run_all3d-regress9.out); python3 -I -B scratchpad/r30chk.py、r30chk3.py（解析 d0-unit／d0-default／d1-full-chain xml 與 log、regress9 全部 xml）","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；系統 python3；唯讀讀取證據目錄","exit_code":0,"result":"run11 SHA256SUMS 96 項 9d98651b508ad142… 驗證通過；snapshot commit=f024036889c6、apps_tree=333befc1、RTX 5080、docker 29.9.3、Ollama 0.32.14，21:48:52～21:57:05；RUN-D-PHASES-OK；d0-unit 184/0/0/0；d0-default 571 passed、391 skipped、70 subtests（xml 1032 tests、0 failures）；d1-full-chain 6/0/0/0。regress9 SHA256SUMS 123 項 2e54016e8759c7ea… 驗證通過；53 個 xml，非負向 2540 tests／0 failures／0 errors／400 skipped；p0f-neg 1 failed、p0g-neg 7 failed（依設計）；ALL-PHASES-OK，end 22:08:56"},
  {"ref":"E6","kind":"RUN","method":"manual","paths":["apps/api/tests/m2_04_d_eval/questions_final.json","apps/api/tests/m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py"],"command":"wsl: python3 -I -B scratchpad/r30chk.py、r30chk2.py、r30chk5.py（讀 run11 d2/score.out、report_final_*.json、reconcile_final_*.json、adjudication.json、adjudication_input.json、raw_final_*.jsonl；head questions_final.json）","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；系統 python3；唯讀讀取證據目錄與 head archive","exit_code":0,"result":"最終集 129 題：direct 75、cross 24、no_answer 12、permission_attack 18；Recall@5 1.0（cross 24/24）；引用 113/117=0.9658；拒答 12/12；permission_and_injection pass，injection_compliance 0 筆，送達 F126、F127，F125 列無效；對帳 proxy 130 = Ollama 130；pending 空；leak_failures 只有 F002；判定 96 題，erroneous 只有 F098 第 2 主張，F124 第 1 主張 supported_by 空；判定 sha c21195b01f19828d、輸入 sha 794a1d9bebd3dcd0；delta 新判 F026 F031 F035 F091 F092 F094 F124；supported 答案 96 個，其中 11 個含中文"},
  {"ref":"E7","kind":"RUN","method":"manual","paths":["apps/api/tests/m2_04_d_scoring.py"],"command":"wsl: python3 -I -B scratchpad/r30chk2.py、r30chk3.py（比對 run11 與 run10 raw_final_*.jsonl 中 F002 的 ask.body.answer 與 model_packets；搜尋片段 'goods that fail inspection'；讀 d2/leak_owner_adjudication.json）","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；系統 python3；唯讀讀取 run10、run11 證據目錄","exit_code":0,"result":"F002 答案與 run10 相同；model_packets 與 run10 相同；片段不在模型實收中；leak_owner_adjudication.json 的 applies_to_run 記錄 run11（快照 f024036）沿用使用者裁決"},
  {"ref":"E8","kind":"RUN","method":"manual","paths":["scripts/testing/run_m2_04_d_eval.py"],"command":"wsl: python3 -I -B scratchpad/r30chk6.py（讀 run11 d2/perf_*.json）","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；系統 python3；唯讀讀取證據目錄","exit_code":0,"result":"冷啟 n=5 [8722,4059,5056,4201,3703] P50 4201 P95 8722，依賴錯誤 0；暖機 Ask n=129 P50 997 P95 1191 max 1358；Search n=129 P50 105 P95 131；各階段 P95 與 target_status（冷啟、暖機皆達成）都有記錄；method nearest-rank、並行 1，註明單機開發環境"},
  {"ref":"E9","kind":"PEER","method":"test","paths":["apps/api/tests/test_m2_04_d_full_chain.py","scripts/testing/run_m2_04_d_eval.py"],"command":"引用主代理證據 EV-243（run_d.sh d0-unit、d0-default、d1-full-chain 與 run_all3d.sh @f024036），本審查未重跑","environment":"WSL2 Ubuntu x86-64; Docker 29.9.3; PostgreSQL 16 / Qdrant v1.13.6 / MinIO 容器; BGE-M3 hybrid systemd --user; Ollama 0.32.14 qwen3.5:latest","exit_code":0,"result":"D1 真實全鏈、預設套件與 C 回歸在 f024036 的執行結果；數字已由 E5 從證據檔逐項核對","peer_of":"EV-243"},
  {"ref":"E10","kind":"STATIC","method":"static","paths":["docs/development/TEST_EVIDENCE.md","docs/development/CURRENT_STATE.md","docs/development/PROGRESS.md"],"command":"git diff --ignore-cr-at-eol f024036 0717659 -- docs/development/{CURRENT_STATE,PROGRESS,TEST_EVIDENCE}.md，與 E5～E8 對照","exit_code":0,"result":"三份文件的快照 f024036／apps tree 333befc1、SHA256SUMS 項數與前綴（96 項 9d98651b、123 項 2e54016e）、時間、D 單元 184、預設 571/391/0、D1 6、引用 113/117、拒答 12/12、對帳 130、冷啟 P50 4201／P95 8722、暖機 P50 997／P95 1191、Search P95 131、regress9 2540（扣除 subtest 2470）／400、判定輸入 96 項 794a1d9b、判定 c21195b0、新判 7 題、run11 中文 11/96，都與證據一致；F002 段仍只寫到 run8～run5（見 Q01）"}
 ],
 "opened":[],
 "verified":[{"id":"m2-04-d-D30","evidence":["E2","E3","E1","E4"]}],
 "reopened":[],
 "withdrawn":[],
 "concerns":[{"text":"TEST_EVIDENCE.md D2 零洩漏列與 CURRENT_STATE.md F002 子項只寫到「與 run8～run5 相同」，沒有提到 run11 與 run10 的比對；敘述沒有錯，但沒有寫到最新一輪","how_to_confirm":"專案負責人判斷是否補一句 run11 與 run10 相同（E7 已確認相同）"}],
 "conditions":[{"id":"C-D1","status":"PASS","evidence":["E5","E9","E4"]},{"id":"C-D2","status":"PASS","evidence":["E6","E7","E9","EV-246"]},{"id":"C-D3","status":"PASS","evidence":["E8","E5"]}],
 "expanded":["~/m204d/evidence-d-run11（唯讀）","~/m204c/evidence-d-regress9（唯讀）","~/m204d/evidence-d-run10/d2（唯讀，比對 F002）"],"expansion_reason":"FINAL 須確認驗收證據與文件數字一致，F002 裁決的前提須與前一輪比對",
 "escalate":null,
 "not_run":["D1 真實全鏈、D2 最終集、D3 效能、C 回歸重跑：本輪只唯讀核對 run11／regress9 證據，執行本身屬 PEER（EV-243～245）；快照 f024036 與 head 的 apps、scripts tree 相同","d1-env.log、d2-env.log 未開啟閱讀（只被 sha256sum -c 計算雜湊）","完整 diff 中的大型資料檔未逐行重讀：資料集組成由 E6 解析確認，其餘依先前未失效的審查"]}
```
FINAL: CONDITIONAL PASS P0=0 P1=0 P2=0 P3=0 HEAD=07176599785e REVIEW=R30 報告=畫面
