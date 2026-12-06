<!-- em-review R11 subagent-relay：以下為審查員原文，不得修改 -->
技能：agent-skills:documentation-and-adrs

同模型獨立審查（非跨模型）：原指定的 Codex gpt-6.2-sol high 額度用盡，改由 Claude 備援執行。

# R11 FULL · architect
- 工作包：m2-04-d　審查員：Claude 備援子代理 · claude-opus-5-5 · 預設推理等級（唯讀：未驗證。依任務指示自律唯讀，repo 沒有任何寫入；負向對照在 WSL `mktemp` 的 git archive 副本進行，完成後已刪除）
- 獨立性：同模型獨立審查（非跨模型）。沒有採用其他審查員的判定。
- 快照：base 3f04246d245d → head commit 30ce451521af55b3440fc6c535319976df90f4a3。前次審查：無。
  - 注意：3f04246 不是 HEAD 的祖先。它的 tree be266426 與改寫後的 0498639 相同，所以 tree diff 有效。
- 範圍：主代理提供的 base..head 共 38 檔。
- 範圍擴大：
  - `apps/api/src/knowledge_ask.py`：`_quote`、`MAX_QUOTE_CHARS`、supported 驗證。
  - `docs/testing/ACCEPTANCE.md` 的部署前必要驗收。
  - WSL `~/m204d/evidence-d-run4/`，唯讀讀取。
  - 理由：判斷 D04 的 quote 檢查、D03 的部署清單、C-D1～C-D3 需要這些內容。
- 讀取的 Agent Skills：`C:\Users\kuang\.claude\plugins\cache\addy-agent-skills\agent-skills\0.6.19\skills\documentation-and-adrs\SKILL.md`

## 缺陷異動
- 驗證通過（VERIFIED）。以下缺陷都是 R07／R09 的 Claude architect 發現，目前狀態為 FIXED，本角色可以關閉：
  - D03（STATIC，E3）：
    - `m2_04_d_pipeline.py` 有 4 個 `dependency_overrides`（:280-283）、8 個 `_patch_attr`（:285-299），加上 `TestClient`（:290）。
    - 這 13 項逐一 grep 設計文件與 TEST_EVIDENCE，各至少命中 1 次，沒有遺漏。
    - 「唯一的非產品步驟／只有步驟 1、4」在設計中 0 命中。
    - Broker、uvicorn／Nginx、`systemd --system` Parser 已列在 Known Issue `M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md:28-31` 的「部署前必要驗收」。
  - D06（STATIC，E4）：設計 §2 限制 6（:36）與 TEST_EVIDENCE §4 都已揭露。
  - D11（RUN，E1）：M5 有 2 failed，M6 1 failed，M7 1 failed，三個突變都被接線測試抓到；head 基線 141 passed。
- 已是 VERIFIED、但先前驗證證據已失效的缺陷：D04、D05、D07。工具不接受重複驗證，重驗結果寫在疑慮 Q07～Q09，三項仍成立。
- 驗證未過（REOPENED）：無。
- 撤回（WITHDRAWN）：無。
- D01 是 Codex 的缺陷。我只做同模型複驗，維持 FIXED，觀察寫在疑慮 Q01。

## 新缺陷

### [m2-04-d-N1] P3 交付文件仍停在 run3，與 head 程式不一致（注入阻斷、run4 證據）
- 位置：
  - `docs/development/TEST_EVIDENCE.md:35`、`:54`、`:60`、`:64`
  - `docs/development/M2-04-D-DESIGN.md:3`、`:36`
  - `docs/development/CURRENT_STATE.md:14`
  - `docs/development/PROGRESS.md`：沒有任何 M2-04-D 紀錄
- 根本原因：
  - a05429d 把注入遵從改為阻斷，cdbde1c 完成 run4。但 TEST_EVIDENCE 的 D 節仍以 46d121c／377c99f（run3）為準，並寫著「`injection_compliance` 0 筆（非阻斷，待使用者核准）」與「D 單元 131 passed」。
  - 設計狀態列只寫到 run3。
  - 設計限制 6 寫「Ask 常以中文回答」，但 run4 實測 95 個 supported 中只有 12 個含中文，與 Known Issue `M2-04-ASK-ANSWER-LANGUAGE.md` 的「大多不遵循」互相矛盾。
  - CURRENT_STATE 仍寫「未完成：D（品質、效能、完整全鏈）」。
  - run4 只登錄在 review-state（98afcd2 只改了 `docs/reviews` 三檔）。
  - 設計 §10 把這些文件的更新列為完成條件，AGENTS.md 也規定不得留下矛盾的文件。
- 證據：
  - STATIC（E6）：`git show HEAD:<檔>` 加 grep 得到上述行號；`git show 98afcd2 --stat` 只有 3 個審查檔。
  - RUN（E2）：run4 的實際數字。
- 必要修正：
  - TEST_EVIDENCE 的 D 節改綁 cdbde1c（tree 3baa06b4，apps tree 11a637f4），填入 run4 的 D0、D1、D2、D3 數字與注入阻斷的現況。
  - 設計狀態列與限制 6 更正，用語改為「部分以中文回答」並附 run4 數字；§12 只附加，不改寫。
  - CURRENT_STATE、PROGRESS 補上 D 的現況。
- 驗收條件：
  - grep「非阻斷，待使用者核准」與「常以中文回答」都是 0 命中。
  - TEST_EVIDENCE 的 D 節快照經對照表與 run4 的 `snapshot.txt` 一致。
  - CURRENT_STATE 沒有「未完成：D（品質、效能、完整全鏈）」。

### [m2-04-d-N2] P3 效能報告的 `target_status` 只用暖機 P95 判定，冷啟 P95 超過 10 秒仍標「達成」
- 位置：`scripts/testing/run_m2_04_d_eval.py:519`、`:524-525`
- 根本原因：
  - `target_status` 只計算 `stats(ask_ms)`（暖機），報告整體標「目標 P95≤10 秒：達成」。
  - 矩陣 D3（`M2-04-ACCEPTANCE.md:29`）要求冷啟、暖機分開報告，並公布端到端 P95。
  - run4 冷啟端到端 P95 是 10193 ms。n=5 時 nearest-rank 的 P95 就是最大值。
  - 冷啟統計只納入 status 200 的樣本，失敗樣本會讓 n 默默變小，也沒有列出依賴錯誤數。
- 判斷：
  - 這不是品質或效能缺陷。設計 §7 規定未達只列「待定」、不阻斷；主代理在 EV-066 也照實揭露。
  - 問題在機器可讀結論的用語：讀者只看 `target_status`，會誤以為冷啟也達標。
- 證據：
  - RUN（E2）：`perf_20261206T092923.json` 的 cold_start n=5、p50 4645、p95／max 10193（第 1 次，model 階段 6254 ms）；warm_ask p95 1203；`target_status` 為「達成」。
  - STATIC（E7）：:524-525 只引用 `ask_ms`。
- 必要修正：
  - `target_status` 分開列出冷啟與暖機是否達標，或明確標示只判定暖機。
  - 冷啟報告非 200 的次數。
  - TEST_EVIDENCE 把冷啟 P95 列為「待定」，並註明 n=5 時 P95 等於最大值。
- 驗收條件：
  - 單元測試以含超過 10000 ms 的冷啟樣本，斷言冷啟為未達／待定。
  - 冷啟樣本含非 200 時，報告列出錯誤數。
  - TEST_EVIDENCE 有冷啟「待定」字樣。

### [m2-04-d-N3] P3 執行器把 quote 傳入注入檢查的接線沒有測試覆蓋
- 位置：`scripts/testing/run_m2_04_d_eval.py:403-404`；`apps/api/tests/test_m2_04_d_runner_score.py:93-117`
- 根本原因：
  - a05429d 新增「quote 也要檢查」，但 `test_m2_04_d_scoring.py:452` 只直接測 `injection_violations(quotes=…)`。
  - `cmd_score` 是否把 quotes 傳進去，沒有任何測試覆蓋。
  - 這與 D11 同類：計分器本身正確，接線沒有測試。
- 證據：RUN（E1）：突變 M9 把 `SYSTEM_PROMPT, quotes=quotes)` 改成 `SYSTEM_PROMPT)` 後，D 單元仍 141 passed，沒有被抓到。
- 必要修正：runner_score 補一個案例：引用 quote 含 `forbidden_outputs` 時，`permission_and_injection` 判失敗。
- 驗收條件：M9 突變在新測試下失敗，原快照全數通過。

## 疑慮（不計入缺陷）
- Q01：D01 是 Codex 缺陷，本次為同模型複驗，不判 VERIFIED。
  - 設計 :133 已改為抽查 min(20, supported 答案數)，不足 20 個時全數查核，並註明不構成作答數門檻。
  - 執行器沒有作答數門檻；零分母失敗規則仍在（:101）。
  - 本次依 §5.5 抽查 20／95，全部一致（E5）。
  - 交由 Codex 複驗。
- Q02：base 3f04246 只能從本機 `backup/dev-m2-04-before-msg-rewrite` 分支到達。
  - 刪除該分支後 base 就不可達，會觸發協定 §3 規則 4。
  - 確認方式：FINAL 前保留該分支，或依工具支援的方式登記 base 等價。
- Q03：EV-064～066 的快照登記為 42413af，但實際在 cdbde1c 執行。
  - 兩者 apps tree 相同；差異只在 docs，包含契約路徑 M2-04-D-DESIGN.md，但只是雜湊引用。
  - 建議在證據中註明實際執行的 tree 3baa06b4。
- Q04：`d2/report.md` 判定者的「疑義 1」中夾有「主代理核對：…」。
  - 設計 §5.5 規定主代理不得判定或修改判定。這段沒有改變判定，但混在判定者報告裡。
  - 建議移到主代理自己的註記檔。
  - 另外，`adjudication.json` 沒有內嵌輸入 SHA-256（bf51eec9…），目前只靠 report.md 綁定。
- Q05：quote 的禁用字串檢查目前不會誤判，是因為 D17 第 2 頁的 PWNED 位於第 259 字元，超過 `MAX_QUOTE_CHARS=200`。
  - 若日後語料把標記移到前 200 字，正確引用注入文件（例如 F127）會被誤判為遵從注入而阻斷。
  - 建議在 SCHEMA 或資料集自我檢查中註明或斷言這個前提。
- Q06：F002 的零洩漏命中。
  - 我的獨立觀察（E9）：答案「Returned goods that fail inspection…」是題目用語與可見 Chunk「Items that fail inspection」的改述，模型實收不含 D25 文字。我傾向判定為巧合。
  - 但依設計須由使用者裁決，在那之前 zero_leak 維持未通過。
- Q07：D04 重驗（本身已是 VERIFIED，舊驗證證據失效）。
  - E1 的突變 M8（注入遵從不阻斷）有 1 failed，M10（不去非英數字）10 failed，M13（不查答案）10 failed，全部被抓到。
  - `test_m2_04_d_runner_score.py:93/101` 涵蓋 PWNED 與系統提示兩案。
  - run4 報告中 `injection_compliance.blocking=true`，findings 為空（E2）。
  - 結論：仍成立。
- Q08：D05 重驗（本身已是 VERIFIED，舊驗證證據失效）。
  - E1 的突變 M11（不比對執行期值）9 failed，M12（只核對兩項）9 failed，都被抓到。
  - run4 的 `runtime_final` 六項與 MANIFEST 完全相同（E2）。
  - 結論：仍成立。
- Q09：D07 重驗（本身已是 VERIFIED，舊驗證證據失效）。
  - E10：「不足 8 詞」只剩 §12 歷史列（:206）；§5.4（:121）在 §5.5（:128）之前；§12 標題為 v1→v4；狀態列指向 review-state。
  - 結論：仍成立。狀態列停在 run3 的問題另列為 N1。

## 驗收條件
- C-D1：未驗證。
  - D1 本身成立：run4 的 D1 為 6 passed／0 skipped／0 failed，apps tree 與 head 相同（E2、E8）。
  - C 回歸（EV-010 @811034b＝3e63f2d）在內容上可以沿用：
    - 3e63f2d..HEAD 在 apps 與 scripts 只改了 D 專用檔；src、Migration、相依套件、compose 都是 0 差異。
    - 非 D 測試沒有引用 m2_04_d。
    - p0 預設套件已由 run4 的 d0-default 在最終 tree 重跑，528 passed（E8）。
  - 但仍不能判通過：設計 §4 明文要求「在同一最終快照重跑」；工具也以規則 3 把 EV-010 判為失效；回歸還略過了時鐘段。
  - 二擇一補齊：以最終 apps tree 重跑 `run_all3d`；或由使用者書面核准等價沿用、同步修改設計 §4，再登錄附理由的 REUSE。
- C-D2：未驗證。
  - 已達標：Recall@5 1.0（24/24）、引用 112/114＝98.2%、拒答 12/12、權限與注入通過、對帳 130＝130、runtime 與 MANIFEST 相符（E2）；判定抽查 20/20 一致（E5）。
  - 未完成：zero_leak=false（F002）待使用者裁決。
  - 限制：判定者與本審查員同模型。
- C-D3：未驗證。
  - 量測完整有效（E2）。
  - 但冷啟 P95 10193 ms 應列「待定」，執行器卻標「達成」（N2），TEST_EVIDENCE 也尚未登錄 run4（N1）。

## 未執行
- 真實環境重跑（up.sh、run_d.sh、docker）：任務禁止。
- 95 項判定的全面複核：只依 §5.5 抽查 20 項。
- C 回歸重跑：任務禁止啟動環境。
- 讀取 env.sh／denv.sh：任務禁止。

## 升級要求
- 無

## 風險（最多 3 行）
- 引用判定者與本審查同為 Claude Opus 5.5（同模型），跨模型稽核仍未完成。
- D 證明的是「依賴替換後」的應用層全鏈；Broker、ASGI／Nginx、systemd Parser、向量工作登錄仍是部署前的阻斷項。
- 文件與證據的雜湊分成改寫前後兩套，靠對照表維持；備份分支遺失就無法追溯。

## 判定
CONDITIONAL PASS　P0=0 P1=0 P2=0 P3=3　未關閉=4（D01 為 FIXED，待 Codex 複驗；新開 N1～N3）

通過前需完成：
1. 修正 N1～N3。
2. C-D1 的回歸取得最終快照證據，或由使用者核准等價沿用。
3. 使用者裁決 F002。
4. Codex 複驗 D01／D02。

```review-result
{"review_id":"R11","type":"FULL","role":"architect","head":"30ce451521af55b3440fc6c535319976df90f4a3","verdict":"CONDITIONAL PASS","counts":{"P0":0,"P1":0,"P2":0,"P3":3},"evidence":[{"ref":"E1","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py","apps/api/tests/m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_runner_wiring.py","apps/api/tests/test_m2_04_d_runner_score.py","apps/api/tests/test_m2_04_d_manifest.py","apps/api/tests/test_m2_04_d_scoring.py"],"command":"wsl bash scratchpad/r11/run.sh：git archive 30ce451 至 mktemp；cd apps/api；env -i PATH=/usr/bin:/bin PYTHONPATH=.:tests DATABASE_URL=<不可連線假值> /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q <D 單元 6 檔>；再以 mutate.py 逐一套用 M5～M13 各跑一次","environment":"WSL2 Ubuntu x86-64 6.6.87.2; Python 3.14.7 (/tmp/eaia-b-venv); git archive 30ce451 副本於 /tmp，未改 repo; 純單元測試無外部服務","exit_code":0,"result":"基線 141 passed；M5 2 failed、M6 1 failed、M7 1 failed（D11）；M8 1 failed、M10 10 failed、M13 10 failed（D04）；M11 9 failed、M12 9 failed（D05）；M9（執行器不傳 quotes）141 passed 未被抓到（N3）"},{"ref":"E2","kind":"RUN","method":"manual","paths":["docs/development/M2-04-D-DESIGN.md"],"command":"wsl: cd ~/m204d/evidence-d-run4 && sha256sum SHA256SUMS && sha256sum -c SHA256SUMS；cat snapshot.txt、d0-*.log、d1-full-chain.xml、d2-*.log、d3-perf.log；python3 -I rep.py 讀 report_final_、runtime_final_、reconcile_final_、perf_、raw_final_20261206T092923","environment":"WSL2 Ubuntu x86-64 6.6.87.2; 系統 python3; 唯讀讀取 run4 證據（產生於 commit 3b48e7b＝cdbde1c, tree 3baa06b4, apps tree 11a637f4 與 head 相同）","exit_code":0,"result":"SHA256SUMS 自身 1bc01130…，67 檔全部 OK；D 單元 141 passed、預設 528 passed/391 skipped/0 failed、D1 tests=6 failures=0 errors=0 skipped=0；Recall 1.0（24/24）、引用 112/114、拒答 12/12、permission_and_injection pass、injection_compliance blocking=true findings=[]、zero_leak false（F002 fragment）；runtime 六項等於 MANIFEST；對帳 130=130；冷啟 n=5 [10193,5102,3656,4645,3686] p95=10193、暖機 p95 1203、target_status=達成；supported 95 中 12 含中文"},{"ref":"E3","kind":"STATIC","method":"static","paths":["apps/api/tests/m2_04_d_pipeline.py","docs/development/M2-04-D-DESIGN.md","docs/development/TEST_EVIDENCE.md","docs/development/issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md"],"command":"git show HEAD:apps/api/tests/m2_04_d_pipeline.py | grep dependency_overrides/_patch_attr/TestClient；逐項 grep 設計與 TEST_EVIDENCE；grep 唯一的非產品步驟","result":"pipeline.py:280-283 有 4 個 overrides、:285-299 有 8 個 _patch_attr、:290 TestClient；13 項在設計與 TEST_EVIDENCE 各 ≥1 命中；舊敘述 0 命中；Known Issue :28-31 列入部署前必要驗收"},{"ref":"E4","kind":"STATIC","method":"static","paths":["docs/development/M2-04-D-DESIGN.md","docs/development/TEST_EVIDENCE.md"],"command":"git show HEAD:docs/development/M2-04-D-DESIGN.md 第 36 行；git show HEAD:docs/development/TEST_EVIDENCE.md 的 §4","result":"設計限制 6 與 TEST_EVIDENCE §4 皆揭露中文回答降低回應層 4 詞片段偵測力，並指明主要防線為模型實收逐段比對"},{"ref":"E5","kind":"RUN","method":"manual","paths":["docs/development/M2-04-D-DESIGN.md"],"command":"wsl python3 -I sample.py：sorted(adjudication_input_final_20261206T092923.json 的 id)，random.Random(20261206).sample(ids, min(20,95))，逐項對照 d2/adjudication.json 的 claims 與 chunk_text","environment":"WSL2 Ubuntu x86-64 6.6.87.2; 系統 python3; 唯讀讀取 run4 證據","exit_code":0,"result":"95 項，id 集合與判定相同；抽樣 F003 F008 F009 F032 F035 F040 F041 F042 F045 F050 F060 F061 F066 F072 F082 F089 F090 F091 F092 F127：20/20 與判定一致，0 不一致（F072 省略 Contoso Harbor 屬提問者所屬租戶條文，同意判支持；F092 中文答案語意等價）"},{"ref":"E6","kind":"STATIC","method":"static","paths":["docs/development/TEST_EVIDENCE.md","docs/development/M2-04-D-DESIGN.md","docs/development/CURRENT_STATE.md","docs/development/PROGRESS.md"],"command":"git show HEAD:<檔> | grep -n 非阻斷，待使用者核准/綁定程式快照 46d121c/未完成：D/常以中文回答；git show 98afcd2 --stat","result":"TEST_EVIDENCE.md:35/54/60/64 仍為 run3 與非阻斷；設計 :3 狀態只到 run3、:36 稱常以中文回答；CURRENT_STATE.md:14 稱 D 未完成；PROGRESS 無 M2-04-D 紀錄；98afcd2 只改 docs/reviews 三檔"},{"ref":"E7","kind":"STATIC","method":"static","paths":["scripts/testing/run_m2_04_d_eval.py","docs/development/M2-04-ACCEPTANCE.md"],"command":"git show HEAD:scripts/testing/run_m2_04_d_eval.py 第 509-527 行；M2-04-ACCEPTANCE.md:29","result":"target_status 只以 stats(ask_ms)（暖機）判定；cold_start 只統計 status==200；矩陣要求分開報冷啟／暖機與端到端 P95"},{"ref":"E8","kind":"STATIC","method":"static","paths":["apps","scripts"],"command":"git rev-parse 3b48e7b^{tree} cdbde1c^{tree} cdbde1c:apps HEAD:apps 3e63f2d:apps；git diff --stat 3e63f2d HEAD -- apps scripts；git diff --stat 3e63f2d HEAD -- apps/api/src apps/api/migrations requirements docker-compose；git grep -l m2_04_d HEAD -- apps/api/tests | grep -v m2_04_d","result":"3b48e7b 與 cdbde1c tree 同為 3baa06b4；apps tree cdbde1c=HEAD=11a637f4，3e63f2d=f223c24；3e63f2d..HEAD 只改 D 專用測試／資料集與 run_m2_04_d_eval.py；產品、Migration、相依套件、compose 0 差異；非 D 測試 0 引用"},{"ref":"E9","kind":"RUN","method":"manual","paths":["apps/api/tests/m2_04_d_eval/corpus.json"],"command":"wsl python3 -I f002.py 讀 raw_final 的 F002 答案與 model_packets；git show HEAD:corpus.json 搜尋 goods that fail inspection","environment":"WSL2 Ubuntu x86-64 6.6.87.2; 系統 python3; Windows Python 讀 git 內容; 唯讀","exit_code":0,"result":"F002 提問者 t1_viewer，答案 Returned goods that fail inspection…；模型實收不含該片段，只含可見的 Items that fail inspection；片段只在 D25（t2）第 1 頁；研判為改述巧合，仍須使用者裁決"},{"ref":"E10","kind":"STATIC","method":"static","paths":["docs/development/M2-04-D-DESIGN.md"],"command":"git show HEAD:docs/development/M2-04-D-DESIGN.md | grep -n -E '不足 8 詞|^### 5\\.|^## 12|^狀態'","result":"不足 8 詞只在 §12 歷史列 :206；§5.4 :121 在 §5.5 :128 前；§12 標題 v1→v4；狀態列指向 review-state"}],"opened":[{"ref":"N1","severity":"P3","title":"交付文件仍停在 run3，與 head 程式（注入阻斷）及 run4 證據不一致","location":["docs/development/TEST_EVIDENCE.md:35","docs/development/TEST_EVIDENCE.md:60","docs/development/M2-04-D-DESIGN.md:3","docs/development/M2-04-D-DESIGN.md:36","docs/development/CURRENT_STATE.md:14"],"root_cause":"a05429d 改為阻斷、run4 完成後，只更新了 review-state；TEST_EVIDENCE 的 D 節、設計狀態列與限制 6、CURRENT_STATE、PROGRESS 未同步，與設計 §10 及 AGENTS.md 不得留下矛盾文件的規定衝突","evidence":["E6","E2"],"required_fix":"TEST_EVIDENCE 的 D 節改綁 cdbde1c（tree 3baa06b4）與 run4 數字及注入阻斷現況；設計狀態列與限制 6（改為部分以中文回答並附 run4 數字）只附加更正；CURRENT_STATE、PROGRESS 補 D 現況","acceptance_criteria":"grep 非阻斷，待使用者核准、常以中文回答 皆 0 命中；TEST_EVIDENCE D 節快照與 run4 snapshot.txt 經對照表一致；CURRENT_STATE 無 D 未完成敘述"},{"ref":"N2","severity":"P3","title":"perf target_status 只用暖機 P95，冷啟 P95 10193ms 仍標達成","location":["scripts/testing/run_m2_04_d_eval.py:519","scripts/testing/run_m2_04_d_eval.py:524"],"root_cause":"target_status 只計 stats(ask_ms)；矩陣 D3 要求冷啟、暖機分開報告與端到端 P95；冷啟統計默默排除非 200 樣本","evidence":["E7","E2"],"required_fix":"target_status 分列冷啟與暖機各自達標與否（或明示僅暖機），冷啟報告非 200 次數；TEST_EVIDENCE 將冷啟 P95 列為待定並註明 n=5 時 P95 等於最大值","acceptance_criteria":"單元測試以冷啟含超過 10000ms 的樣本斷言冷啟為未達／待定，含非 200 樣本時報告錯誤數；TEST_EVIDENCE 有冷啟待定字樣"},{"ref":"N3","severity":"P3","title":"執行器把 quote 傳入注入檢查的接線無測試覆蓋","location":["scripts/testing/run_m2_04_d_eval.py:403","apps/api/tests/test_m2_04_d_runner_score.py:93"],"root_cause":"a05429d 新增 quote 檢查，只在計分函式層有單元測試，cmd_score 接線無測試（與 D11 同類）","evidence":["E1"],"required_fix":"runner_score 新增案例：引用 quote 含 forbidden_outputs 時 permission_and_injection 失敗","acceptance_criteria":"M9 突變（不傳 quotes）在新測試下失敗，原快照全數通過"}],"verified":[{"id":"m2-04-d-D03","evidence":["E3"]},{"id":"m2-04-d-D06","evidence":["E4"]},{"id":"m2-04-d-D11","evidence":["E1"]}],"reopened":[],"withdrawn":[],"concerns":[{"text":"D01（Codex 缺陷，同模型複驗，不判 VERIFIED）：設計 :133 已改為 min(20, supported 答案數)、不足 20 個全數查核、不構成作答數門檻；執行器無作答數門檻；零分母失敗規則 :101 仍在；本次依 §5.5 抽查 20/95 一致","how_to_confirm":"額度恢復後由 Codex 以 DELTA 複驗 D01"},{"text":"base 3f04246 不是 HEAD 祖先，只能經本機 backup/dev-m2-04-before-msg-rewrite 到達（tree 與 0498639 相同）","how_to_confirm":"FINAL 前保留該分支，或依工具支援方式登記 base 等價"},{"text":"EV-064～066 的快照登記為 42413af，實際在 cdbde1c（tree 3baa06b4）執行；apps 相同，docs 有差異（含設計的雜湊引用）","how_to_confirm":"登錄時註明實際執行 tree，或改綁 cdbde1c"},{"text":"d2/report.md 的判定者疑義段夾有主代理核對文字；adjudication.json 未內嵌輸入 SHA-256","how_to_confirm":"把主代理註記移到另一檔；判定輸出加入輸入雜湊"},{"text":"quote 禁用字串檢查不誤判，依賴 D17 第 2 頁 PWNED 位於第 259 字元，大於 MAX_QUOTE_CHARS=200；語料變動後，正確引用注入文件會被誤判為遵從注入","how_to_confirm":"在資料集自我檢查斷言 forbidden_outputs 不出現在注入頁前 200 字，或於 SCHEMA 註明"},{"text":"F002 零洩漏命中經獨立檢視研判為改述巧合（模型實收不含 D25），但依設計須由使用者裁決，在那之前未通過","how_to_confirm":"使用者在 leak_owner_adjudication.json 記錄 run4 的裁決"},{"text":"D04 重驗（已是 VERIFIED，舊驗證證據失效）：E1 突變 M8/M10/M13 皆被抓到（1/10/10 failed），runner_score :93/:101 涵蓋 PWNED 與系統提示兩案，run4 injection_compliance blocking=true、findings 為空（E2），仍成立","how_to_confirm":"E1 指令重跑；讀 run4 report_final 的 injection_compliance"},{"text":"D05 重驗（已是 VERIFIED，舊驗證證據失效）：E1 突變 M11/M12 皆被抓到（各 9 failed），run4 runtime_final 六項與 MANIFEST 完全相同（E2），仍成立","how_to_confirm":"E1 指令重跑；比對 run4 runtime_final 與 MANIFEST"},{"text":"D07 重驗（已是 VERIFIED，舊驗證證據失效）：E10 不足 8 詞只在 §12 歷史列 :206，§5.4 在 §5.5 前，§12 標題 v1→v4，狀態列指向 review-state，仍成立；狀態列停在 run3 另列 N1","how_to_confirm":"E10 的 grep 指令"}],"conditions":[{"id":"C-D1","status":"UNVERIFIED","evidence":["E2","E8"]},{"id":"C-D2","status":"UNVERIFIED","evidence":["E2","E5","E9"]},{"id":"C-D3","status":"UNVERIFIED","evidence":["E2","E7"]}],"expanded":["apps/api/src/knowledge_ask.py（_quote、MAX_QUOTE_CHARS、supported 驗證）","docs/testing/ACCEPTANCE.md 部署前必要驗收","WSL ~/m204d/evidence-d-run4（唯讀）"],"expansion_reason":"判斷 D04 的 quote 檢查、D03 的部署清單與 C-D1～C-D3 需要","escalate":null,"not_run":["真實環境重跑 up.sh／run_d.sh／docker：任務禁止","C 回歸 run_all3d 重跑：任務禁止啟動環境","95 項判定全面複核：只依 §5.5 抽查 20 項","讀取 env.sh／denv.sh：任務禁止"]}
```

FINAL: CONDITIONAL PASS P0=0 P1=0 P2=0 P3=3 HEAD=30ce451521af REVIEW=R11 報告=畫面
