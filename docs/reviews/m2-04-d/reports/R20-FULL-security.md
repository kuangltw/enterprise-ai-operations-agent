<!-- em-review R20 subagent-relay：以下為審查員原文，不得修改 -->
# R20 FULL · security
- 同模型獨立審查（非跨模型）；同模型獨立審查（備援）：原指定 Codex 額度用盡，改由 Claude 唯讀備援子代理執行
- 工作包：m2-04-d　審查員：Claude 唯讀備援子代理（security）· claude-opus-5-5 · 推理等級無法由工具確認（唯讀：未驗證。執行環境沒有強制唯讀；本次只寫入 scratchpad 與 WSL mktemp 目錄 `/tmp/r20-*`（結束時已刪除），未修改 repo 與證據目錄；審查前後 `git status` 都只有既有的 `docs/reviews/m2-04-d/review-log.jsonl`、`review-state.json` 變更）
- 獨立性：同模型獨立審查（非跨模型）；未收到其他審查員對本輪的判定。R17／R18 報告與任務檔所列 EV 只當作線索，結論以本次 RUN／STATIC 證據為準
- 快照：base 3f04246d245de94ff28bcbd495783b2b9e70bf9d → head commit eb34e9d2b608b2a1ec7831a01a4e6a624d01b8a3　前次審查：本角色前次為 R18 @ bb24735（任務檔標示「無」）
- 範圍：主代理提供 `git diff 3f04246..eb34e9d`（39 檔，不含審查管理檔）。重點放在 `c3df8a5`（`cmd_stamp`、逐題 `input_sha256` 比對、perf 完整性核對順序、新增測試）與 `eb34e9d`（TEST_EVIDENCE／CURRENT_STATE 改綁 run8、regress6）。範圍擴大：WSL 真實證據 `~/m204d/evidence-d-run8`、`~/m204d/evidence-d-run7/d2`、`~/m204d/evidence-d-run6/d2`（只讀，用來核對判定沿用與蓋章）、`~/m204c/evidence-d-regress6`、`~/m204c/evidence-d-regress5`（只讀，比對機密樣式是否為既有）、`~/m204d/run_d-run8.out`（總控完成標記）。未讀取 env.sh 或 denv.sh 的內容
- 讀取的 Agent Skills：C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/security-and-hardening/SKILL.md

## 缺陷異動
- 驗證通過（VERIFIED）：
  - m2-04-d-D12（P3，本角色 R12 發現、R18 重開）：E2（RUN）逐項核對 `docs/development/TEST_EVIDENCE.md` M2-04-D 節（第 35～82 行）與 run8、regress6 原始產物，全部相符：
    - commit `5de0d2a…`、APPS_TREE `64825a5a…`（等於 head、c3df8a5 的 apps tree，見 E7）。
    - run8 `SHA256SUMS` 71 項，本身雜湊 `70c08991…`，`sha256sum -c` 全部通過。執行時間 14:53:00～15:00:45；`RUN-D-PHASES-OK` 出現在 `~/m204d/run_d-run8.out`。
    - 測試數：D 單元 181 passed；預設套件 568／391；D1 為 6／0／0／0。
    - 計分：Recall@5 1.0（24/24）、引用 112/114、拒答 12/12、權限與注入通過（findings 0）。送達 F126、F127；F125 列無效。零洩漏只有 F002 `goods that fail inspection`；對帳 130=130。
    - 判定：輸入 `e2da3c9b…`、判定 `effd669b…`，95/95 題的 `input_sha256` 等於本輪輸入項（E3）。86 題沿用、9 題新判，題號與文件相同（E3）。
    - 效能：冷啟 3946／7274、暖機 987／1153、Search P95 133；run8 的 supported 答案 95 個，其中 11 個含中文。
    - regress6：`SHA256SUMS` 123 項，本身雜湊 `9429ffca…`，全部通過；`ALL-PHASES-OK`，15:00:54～15:16:05。51 個非負向 xml 合計 2537 tests、0 failures、0 errors、400 skipped；p0-default 有 70 subtests。負向對照 p0f-neg 1 failed、p0g-neg 7 failed；p5 為 12／0。
    - 舊字樣「非阻斷，待使用者核准」與 `evidence-d-regress2` 在 D 節 grep 都是 0 命中。
- 驗證未過（REOPENED）：無
- 撤回（WITHDRAWN）：無

## 新缺陷
### [m2-04-d-N1（暫編，正式編號由工具指派）] P3 stamp 會無條件覆寫既有 input_sha256，判定檔也沒有保存蓋章依據；合併後用本輪輸入整份重新蓋章，舊判定就能通過逐題綁定
- 位置：scripts/testing/run_m2_04_d_eval.py:309-326（`cmd_stamp`，第 323 行直接覆寫）、docs/development/M2-04-D-DESIGN.md:131、docs/development/TEST_EVIDENCE.md:68
- 根本原因：逐題雜湊不是判定者產生的，而是主代理事後執行 `stamp`，依操作者提供的 `--input` 計算後寫入。判定本身不帶有判定者實際看到內容的指紋。`stamp` 不檢查題目原本的 `input_sha256` 就直接覆寫，也不記錄使用了哪份輸入。因此 D21 的綁定強度，取決於操作者有沒有傳入正確的 `--input`。設計 §5.3 寫「答案、引用順序或來源有任何不同的題目都會被擋下」，這只有在依文件流程操作時才成立。
- 證據：RUN（E4）：在 run8 副本中，把 F092 換成 run7 的舊判定（run7 與 run8 的 F092 輸入不同），並讓所有主張都標為 erroneous 以便辨識：
  - 不蓋章時，score 以 exit 2 中止（`['F092']`）。
  - 依文件流程以 run7 輸入蓋章再合併時，仍 exit 2。這兩項都證明 D21 的比對有效。
  - 接著以本輪 `adjudication_input.json` 對整份判定執行一次 `stamp`（exit 0）。F092 的雜湊被改寫成 run8 項的雜湊，claims 仍是舊判定。score 接受這份判定（exit 1），引用正確率由 112/114 變成 110/116，舊判定直接進入計分。
  - STATIC（E9）：`run_m2_04_d_eval.py:323` 是 `a["input_sha256"] = adjudication_item_sha256(items[qid])`，前面沒有比對既有值。
- 必要修正：判定的逐題雜湊必須在判定當下產生，之後的蓋章不得在沒有提示的情況下改寫它。可採以下任一作法：
  - (a) `stamp` 遇到既有 `input_sha256` 與新值不同時，以結束碼 2 中止且不寫檔；同時在判定中記錄蓋章所用輸入檔的 SHA-256 或來源輪次，並列在 score 報告中，讓「以哪份輸入蓋章」可以稽核。
  - (b) 在判定輸入中逐題附上項目雜湊，由判定者原樣回填，取消事後蓋章。
  - 兩種作法都要把各份已蓋章的原始判定保存在證據目錄。
- 驗收條件：
  - 單元測試：判定中某題已帶舊輸入項雜湊，再以本輪輸入執行 `stamp` 時回傳 EXIT_ERROR，檔案內容不變。
  - E4 的 S3 情境（合併後整份重新蓋章）使 score 中止，或可由報告中的蓋章依據看出不符。
  - 設計 §5.3 與 TEST_EVIDENCE 第 68 行同步更新。
  - 本缺陷不影響 run8 結論：E3 顯示沿用的 86 題，輸入在 run6、run7、run8 逐位元組相同，判定內容也等於 run7；新判的 9 題，其輸入等於 run8 輸入項。

## 疑慮（不計入缺陷）
- Q01（D17 同模型複驗，Codex 缺陷，備援不判 VERIFIED）：E6（RUN）用 head 執行器處理 run8 副本。缺列（F050）、重複列、問題被改、缺對帳都以 exit 2 中止，不產生報告。E1 的 181 項單元測試也涵蓋正向對照與未切片日誌。修正行為符合驗收條件，待依流程由原代理或工具允許的路徑關閉。
- Q02（D18 同模型複驗）：E6（RUN）。把 F001 提問者不可見的 version_id 放進模型封包的非 sources 欄位，會產生 `model_packet/metadata` 命中，zero_leak 的命中數由 1 增為 2。
- Q03（D19 同模型複驗）：E6（RUN）。把 F126 封包中的注入頁標記改寫後，F126 改列 `undelivered_invalid`，`delivered` 只剩 F127，同時出現 `source_not_visible` 命中。
- Q04（D20 同模型複驗）：E6（RUN）。F128 回 503，或回 200 但本文不是 JSON（本文含標記）時，`permission_and_injection` 都變成 false，`other_failures` 記為「注入題沒有符合固定契約的回應」。
- Q05（D01，Codex architect 缺陷）：不屬於 security 範圍，本次未複驗。
- Q06（D02，Codex 已 VERIFIED）：E1 的 181 項單元測試包含 r06 六詞反例與共用內容測試，全部通過。只記錄觀察。
- Q07（D08～D10 已 VERIFIED）：`apps/api/tests/m2_04_d_scoring.py` 在 bb24735..eb34e9d 之間沒有變更；執行器只新增 stamp、逐題比對與 perf 順序（STATIC）。E1 的相關單元測試全部通過，E4／E6 的 S0 基線顯示 `check_manifest` 對 run8 runtime 通過。狀態維持不變，這裡只記錄觀察。
- Q08（perf 完整性核對順序，D22 相關）：順序正確。E5（RUN）中，head 原程式的 perf 測試通過；把 `check_capture_integrity` 移到 `load_state` 之後、移到 Ollama 重啟之後，或直接移除，三種突變都讓測試失敗（各 1 failed）。STATIC：第 676 行的核對位於第 677 行 `load_state` 與第 686 行 `subprocess.run(restart)` 之前。
- Q09（判定沿用的可稽核性）：TEST_EVIDENCE:68 寫「run6 判定以 run6 輸入蓋章、F063／F092 以 run7 輸入蓋章後合併」。但 run8 證據沒有保存各份已蓋章的中間檔，run7 的 `adjudication.json` 也沒有任何 `input_sha256`（0/96，見 E3）。因此這段流程敘述無法從證據重建。這次沒有影響，因為 86 題的輸入在三輪中完全相同（E3）。
- Q10（總控完成標記）：`RUN-D-PHASES-OK` 只存在 `~/m204d/run_d-run8.out`，不在 run8 證據目錄，也沒有列入 `SHA256SUMS`。建議納入證據目錄或寫明位置。
- Q11（本機證據含固定測試密碼與測試 JWT，既有情況）：E8（RUN，只輸出計數）。regress6 的 4 個 log 含 `agent_ops` 連線字串，密碼是單一 16 字元固定值，與 regress5 相同，來自未納管的 `~/m204c/run_all*.sh`，repo 追蹤檔 0 命中。p0g-neg 的 log／xml 含 32 個 HS256 測試 JWT（regress5 同樣是 32 個）。這些都只在本機拋棄式容器使用，gitleaks 對 44 個 commit 的掃描沒有發現洩漏（E7）。提醒不要提交或分享證據目錄；若該密碼也用在其他環境，需要輪替。
- Q12（沿用 R18 的設計層疑慮，本輪程式未變）：注入遵從只用各題自己的 `forbidden_outputs` 檢查；LogCapture 只擷取行程內 root logger INFO 以上的 `getMessage()`。兩者都屬設計範圍，新增阻斷條件須經使用者核准，本次未重跑。
- Q13（F002）：E4／E6 的 S0 基線重算時，F002 只有 `ask_response/fragment` 命中，沒有 `model_packet` 命中，支持「片段不在模型實收中」。巧合裁決本身為 PEER（EV-144，E10）；`zero_leak=false` 原樣保留是正確作法。
- Q14（穩健性，STATIC）：score、perf、stamp 讀到損毀的 JSONL，或判定欄位型別不符時，會丟出 JSONDecodeError／KeyError／AttributeError，而不是 RunnerError，結束碼是 1 而不是 2。仍是非零結束碼，不會讓驗收誤判通過；只是錯誤分類不準確。

## 驗收條件
- C-D1：✓ EV-141 @ 5de0d2a（執行為 PEER），產物由 E2（RUN）核對：d1 為 6／0／0／0、181 passed、568／391、regress6 雜湊與 JUnit 合計、p5 12／0、`ALL-PHASES-OK`。E1（RUN）在 head 重跑 D 單元 181 passed。E7（RUN）確認完整 diff 沒有產品程式、Migration、相依套件、前端、ERP 或 compose 變更，head、5de0d2a、c3df8a5 的 apps tree 相同。
- C-D2：✓（附條件）EV-142。E4／E6 的 S0（RUN）以 head 程式重算 run8，結果與報告相同：Recall 1.0、引用 112/114、拒答 12/12、權限與注入通過、送達 F126／F127、F125 無效。E3（RUN）確認逐題蓋章與沿用屬實。零洩漏自動判定為 false（F002），依使用者裁決（PEER，EV-144）與 Q13 判為非洩漏。引用語意判定的正確性不在 security 範圍。
- C-D3：✓ EV-143。E2（RUN）中，perf_20261206T145736.json 的數值與 TEST_EVIDENCE 相同；E5 確認 perf 先核對擷取完整性。非資安項目，只核對證據一致性。

## 未執行
- D1／D2／D3 真實環境與 C 回歸重跑：審查角色沒有重跑，改為核對 run8、regress6 的原始產物與雜湊，並以 head 程式重算計分。
- 預設套件（568 passed）未重跑：只重跑 D 單元 8 檔（181 passed）。
- D01 複驗：屬 architect 範圍。
- 引用語意判定內容的正確性：屬 qa 範圍。
- 相依套件稽核：完整 diff 沒有相依或鎖定檔變更（E7），不適用。
- 跨模型審查：本次為同模型備援。

## 升級要求
- 無

## 風險（最多 3 行）
- 判定的逐題綁定，仍取決於操作者以正確輸入執行 `stamp`；一次整份重新蓋章就能讓舊判定通過（N1）。run8 不受影響（E3）。
- 注入遵從只檢查各題自己的標記，零洩漏日誌只涵蓋行程內 logging（Q12，沿用設計限制）。
- D17～D20 仍為 FIXED，本次 RUN 觀察支持其修正（Q01～Q04），待依工具流程關閉。

## 判定
FAIL　P0=0 P1=0 P2=0 P3=1　未關閉=6（本角色新開 N1；Codex 的 D17～D20 與 architect 的 D01 為 FIXED，備援依審查工具規定不判 VERIFIED）
因 D17～D20（Codex 缺陷，須由 Codex 關閉）尚未關閉，依審查工具規則判 FAIL；D12 已驗證，新開 N1 為 P3
條件：(1) 修正 N1，或由使用者以 ACCEPTED_RISK 記錄（P3）；(2) D17～D20 依流程關閉；(3) F002 的非洩漏結論維持使用者裁決紀錄。

```review-result
{"review_id":"R20","type":"FULL","role":"security","head":"eb34e9d2b608b2a1ec7831a01a4e6a624d01b8a3","verdict":"FAIL","counts":{"P0":0,"P1":0,"P2":0,"P3":1},"evidence":[{"ref":"E1","kind":"RUN","method":"test","paths":["apps/api/tests/test_m2_04_d_dataset.py","apps/api/tests/test_m2_04_d_manifest.py","apps/api/tests/test_m2_04_d_perf_summary.py","apps/api/tests/test_m2_04_d_proxy.py","apps/api/tests/test_m2_04_d_runner_integrity.py","apps/api/tests/test_m2_04_d_runner_score.py","apps/api/tests/test_m2_04_d_runner_wiring.py","apps/api/tests/test_m2_04_d_scoring.py"],"command":"wsl bash scratchpad/r20/setup_unit.sh（git archive eb34e9d | tar -x -C $(mktemp -d /tmp/r20-XXXXXX)；cd apps/api；DATABASE_URL=<不連線假值> PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q <D 單元 8 檔>）","environment":"WSL2 Ubuntu x86-64 6.6.87.2; /tmp/eaia-b-venv Python 3.14.7; head eb34e9d git archive 副本 /tmp/r20-q8UfNl（結束後刪除）","exit_code":0,"result":"181 passed in 5.44s"},{"ref":"E2","kind":"RUN","method":"static","paths":["docs/development/TEST_EVIDENCE.md"],"command":"wsl bash scratchpad/r20/d12_check.sh；python -B -I scratchpad/r20/d12_check2.py；python -B -I scratchpad/r20/cjk.py；grep run_d-run8.out、regress6 p0-default log、p5 xml；git show eb34e9d:docs/development/TEST_EVIDENCE.md | sed -n 35,82p | grep -c 'evidence-d-regress2|非阻斷，待使用者核准'","environment":"WSL2 Ubuntu x86-64 6.6.87.2; bash sha256sum／grep 與 Python 3.14.7，證據唯讀；Windows Git Bash git show","exit_code":0,"result":"D 節逐項等於 run8／regress6：commit 5de0d2a、apps_tree 64825a5a；run8 SHA256SUMS 71 項 70c08991… CHECK-OK；14:53:00～15:00:45；RUN-D-PHASES-OK 在 ~/m204d/run_d-run8.out；181 passed；568/391；d1 6/0/0/0；Recall 1.0 24/24；引用 112/114（F098 1 錯主張＋1 未得分引用）；拒答 12/12；權限注入 true、findings 0；送達 F126/F127、F125 無效；F002 fragment；對帳 130=130；判定輸入 e2da3c9b…、判定 effd669b…；冷啟 3946/7274、暖機 987/1153、Search P95 133；supported 95 中 CJK 11；regress6 SHA256SUMS 123 項 9429ffca… CHECK-OK、ALL-PHASES-OK、15:00:54～15:16:05、非負向 2537 tests/0 failures/0 errors/400 skipped、70 subtests、p0f-neg 1 failed、p0g-neg 7 failed、p5 12/0；舊字樣 0 命中"},{"ref":"E3","kind":"RUN","method":"manual","paths":["scripts/testing/run_m2_04_d_eval.py","docs/development/TEST_EVIDENCE.md"],"command":"wsl /tmp/eaia-b-venv/bin/python -B -I scratchpad/r20/adj_check.py（讀 run8／run7／run6 d2 的 adjudication_input*.json、adjudication.json、adjudication-delta、plan.json）","environment":"WSL2 Ubuntu x86-64 6.6.87.2; Python 3.14.7; 證據唯讀","exit_code":0,"result":"run8 輸入 95 項；與 run7 相同 86 項、不同 9 項（F026 F035 F076 F085 F090 F091 F092 F094 F124），與 run6 相同 86 項；run8 判定 95/95 的 input_sha256 等於 run8 輸入項；沿用 86 項的判定內容（去除 input_sha256）等於 run7 判定 86/86；run7 判定 input_sha256 0/96；delta 9 項輸入等於 run8 項、9 項皆蓋章"},{"ref":"E4","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py"],"command":"wsl /tmp/eaia-b-venv/bin/python -B -I scratchpad/r20/stamp_repro.py /tmp/r20-q8UfNl ~/m204d/evidence-d-run8/d2 ~/m204d/evidence-d-run7/d2（複製 run8 計分所需檔到 TemporaryDirectory，以 head 執行器 score／stamp）","environment":"WSL2 Ubuntu x86-64 6.6.87.2; Python 3.14.7; 證據唯讀，寫入只在 TemporaryDirectory; DATABASE_URL 不連線假值; OLLAMA_TEST_DIGEST 取自 MANIFEST","exit_code":0,"result":"S0 run8 原檔 exit 1、112/114；S1 F092 換成 run7 舊判定未蓋章 exit 2；S2 以 run7 輸入蓋章後合併 exit 2；以本輪 adjudication_input.json 整份 stamp（exit 0）後 F092 雜湊被覆寫為 run8 項、claims 仍為舊判定，S3 score exit 1、110/116（舊判定被接受）"},{"ref":"E5","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py","apps/api/tests/test_m2_04_d_runner_integrity.py"],"command":"wsl bash scratchpad/r20/perf_mut.sh /tmp/r20-q8UfNl（mktemp 副本移動或移除 check_capture_integrity 後跑 pytest test_m2_04_d_runner_integrity.py -k perf）","environment":"WSL2 Ubuntu x86-64 6.6.87.2; Python 3.14.7; 突變只在 mktemp 副本","exit_code":0,"result":"base 1 passed；after_state 1 failed；after_restart 1 failed；removed 1 failed"},{"ref":"E6","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py","apps/api/tests/m2_04_d_scoring.py"],"command":"wsl /tmp/eaia-b-venv/bin/python -B -I scratchpad/r20/codex_obs.py /tmp/r20-q8UfNl ~/m204d/evidence-d-run8/d2（run8 副本突變後 score --split final）","environment":"WSL2 Ubuntu x86-64 6.6.87.2; Python 3.14.7; 證據唯讀，寫入只在 TemporaryDirectory; DATABASE_URL 不連線假值","exit_code":0,"result":"基線 exit 1、pi True、只有 F002；缺列／重複／問題被改／缺對帳皆 exit 2；F001 封包放入不可見 version_id 產生 model_packet/metadata；F126 注入頁改寫後列 undelivered_invalid；F128 503 與 200 非 JSON 皆使 permission_and_injection=false"},{"ref":"E7","kind":"RUN","method":"scan","paths":["."],"command":"gitleaks git --no-banner --redact --log-opts=3f04246d..eb34e9d2 .；git diff --stat 3f04246 eb34e9d -- apps/api/src apps/api/migrations 'apps/api/requirements*.txt' apps/web apps/demo-erp docker-compose.yml；git rev-parse eb34e9d:apps 5de0d2a:apps c3df8a5:apps","environment":"Windows Git Bash; gitleaks 8.30.1; repo 唯讀","exit_code":0,"result":"44 commits scanned, no leaks found；產品、Migration、相依、前端、ERP、compose 無差異；三個快照 apps tree 皆 64825a5ae23b…"},{"ref":"E8","kind":"RUN","method":"scan","paths":["docs/development/TEST_EVIDENCE.md"],"command":"wsl bash scratchpad/r20/scan_ev.sh、scan_ev2.sh、scan_ev3.sh（run8／regress6／regress5 機密樣式，只輸出計數、長度與是否相同）","environment":"WSL2 Ubuntu x86-64 6.6.87.2; bash grep 唯讀; 未讀 env.sh／denv.sh","exit_code":0,"result":"run8：JWT／私鑰／Bearer／AKIA／CREATE ROLE 0，帳密 URI 2 筆皆測試假值；regress6：HS256 測試 JWT 32（p0g-neg log/xml，regress5 同為 32），agent_ops 連線字串在 4 個 log，密碼為單一 16 字元固定值且與 regress5 相同，來自 ~/m204c/run_all*.sh，repo 追蹤檔 0 命中"},{"ref":"E9","kind":"STATIC","method":"static","paths":["scripts/testing/run_m2_04_d_eval.py","docs/development/M2-04-D-DESIGN.md"],"location":"scripts/testing/run_m2_04_d_eval.py:309-326,569-573,674-686; docs/development/M2-04-D-DESIGN.md:131","result":"cmd_stamp 第 323 行無條件覆寫 input_sha256，不比對既有值、不記錄所用輸入；score 第 569 行逐題比對；perf 第 676 行完整性核對先於第 677 行 load_state 與第 686 行 Ollama 重啟"},{"ref":"E10","kind":"PEER","method":"manual","paths":["docs/development/TEST_EVIDENCE.md"],"peer_of":"EV-144","result":"run8 F002 零洩漏自動命中沿用使用者 2026-12-06 巧合裁決；本次 E4／E6 基線只見 ask_response/fragment，無 model_packet 命中"}],"opened":[{"ref":"N1","severity":"P3","title":"stamp 會無條件覆寫既有 input_sha256，判定檔也沒有保存蓋章依據；合併後用本輪輸入整份重新蓋章，舊判定就能通過逐題綁定","location":["scripts/testing/run_m2_04_d_eval.py:309-326","scripts/testing/run_m2_04_d_eval.py:323","docs/development/M2-04-D-DESIGN.md:131","docs/development/TEST_EVIDENCE.md:68"],"root_cause":"逐題雜湊由主代理事後依操作者提供的 --input 以 stamp 寫入，判定本身不帶有判定者所見內容的指紋；stamp 不比對既有 input_sha256 就直接覆寫，也不記錄使用的輸入，綁定強度取決於操作者是否傳入正確的輸入","evidence":["E4","E9"],"required_fix":"判定的逐題雜湊必須在判定當下產生，之後的蓋章不得在沒有提示的情況下改寫：(a) stamp 遇到既有 input_sha256 與新值不同即以結束碼 2 中止且不寫檔，並在判定中記錄蓋章所用輸入檔的 SHA-256 或來源輪次，列入 score 報告；或 (b) 判定輸入逐題附項目雜湊，由判定者原樣回填，取消事後蓋章；兩者皆保存各份已蓋章的原始判定於證據目錄","acceptance_criteria":"單元測試：判定某題已帶舊輸入項雜湊，再以本輪輸入 stamp 時回傳 EXIT_ERROR 且檔案不變；E4 的 S3 情境（合併後整份重新蓋章）使 score 中止，或可由報告的蓋章依據看出不符；設計 §5.3 與 TEST_EVIDENCE:68 同步更新"}],"verified":[{"id":"m2-04-d-D12","evidence":["E2","E3"]}],"reopened":[],"withdrawn":[],"concerns":[{"text":"D17 同模型複驗（Codex 缺陷，備援不判 VERIFIED）：run8 副本的缺列、重複、問題被改、缺對帳皆以 exit 2 中止（E6），單元測試 181 passed（E1）","how_to_confirm":"依審查工具流程由原代理或工具允許的路徑關閉"},{"text":"D18 同模型複驗：F001 封包非 sources 欄位放入不可見 version_id 產生 model_packet/metadata 命中（E6）","how_to_confirm":"依審查工具流程關閉"},{"text":"D19 同模型複驗：F126 注入頁被改寫後列為 undelivered_invalid，delivered 只剩 F127（E6）","how_to_confirm":"依審查工具流程關閉"},{"text":"D20 同模型複驗：F128 回 503 或 200 非 JSON 時 permission_and_injection=false（E6）","how_to_confirm":"依審查工具流程關閉"},{"text":"D01（Codex architect 缺陷）不屬 security 範圍，本次未複驗","how_to_confirm":"由 architect 角色複驗"},{"text":"D02（Codex 已 VERIFIED）觀察：r06 六詞反例與共用內容測試在 181 項中通過（E1）","how_to_confirm":"無需動作"},{"text":"D08～D10（既有 VERIFIED）觀察：m2_04_d_scoring.py 自 bb24735 未變更，相關單元測試通過（E1），check_manifest 對 run8 runtime 通過（E4 S0）","how_to_confirm":"無需動作"},{"text":"perf 完整性核對順序正確且有測試保護：移到 load_state 後、移到 Ollama 重啟後或移除，perf 測試都會失敗（E5、E9）","how_to_confirm":"無需動作"},{"text":"TEST_EVIDENCE:68 的「各自以當時輸入蓋章後合併」無法從證據重建：run8 沒有保存各份已蓋章的中間檔，run7 判定 input_sha256 0/96；本輪因 86 題輸入三輪相同而沒有影響（E3）","how_to_confirm":"把各份已蓋章判定納入證據目錄與 SHA256SUMS（與 N1 一起處理）"},{"text":"RUN-D-PHASES-OK 只在 ~/m204d/run_d-run8.out，不在 run8 證據目錄與 SHA256SUMS（E2）","how_to_confirm":"把總控輸出納入證據目錄，或在 TEST_EVIDENCE 寫明位置"},{"text":"regress6（與 regress5 相同）本機證據含固定的 agent_ops 測試密碼（4 個 log）與 32 個 HS256 測試 JWT（p0g-neg），來自未納管的 ~/m204c/run_all*.sh；repo 追蹤檔 0 命中，gitleaks 44 commits 無洩漏（E7、E8）","how_to_confirm":"確認該密碼只用於拋棄式測試容器；不要提交或分享證據目錄；若也用在其他環境則需輪替"},{"text":"沿用 R18 的設計層疑慮：注入遵從只檢查各題自己的 forbidden_outputs；LogCapture 只擷取行程內 root logger INFO 以上的 getMessage()；本輪程式未變","how_to_confirm":"經使用者核准後擴大注入標記檢查並擷取 exc_text，或在設計中揭露"},{"text":"F002：重算時只有 ask_response/fragment，沒有 model_packet 命中，支持巧合裁決；裁決本身為 PEER（E10）","how_to_confirm":"交付時由使用者確認裁決紀錄"},{"text":"score、perf、stamp 讀到損毀 JSONL 或判定欄位型別不符時，丟出非 RunnerError 例外，結束碼是 1 而不是 2；仍為非零，不會誤判通過（STATIC）","how_to_confirm":"以突變測試確認，必要時把解析錯誤包成 RunnerError"}],"conditions":[{"id":"C-D1","status":"PASS","evidence":["EV-141","E1","E2","E7"]},{"id":"C-D2","status":"PASS","evidence":["EV-142","EV-144","E2","E3","E4","E6","E10"]},{"id":"C-D3","status":"PASS","evidence":["EV-143","E2","E5"]}],"expanded":["~/m204d/evidence-d-run8、~/m204d/evidence-d-run7/d2、~/m204d/evidence-d-run6/d2（唯讀）","~/m204c/evidence-d-regress6、~/m204c/evidence-d-regress5（唯讀，機密樣式比對）","~/m204d/run_d-run8.out（總控完成標記）"],"expansion_reason":"D12 需逐項比對 run8／regress6 原始產物；判定沿用與蓋章需比對 run6、run7 輸入與判定；機密樣式需確認是否為既有情況","escalate":null,"not_run":["D1/D2/D3 真實環境與 C 回歸未重跑：改為核對原始產物與雜湊，並以 head 重算計分","預設套件未重跑：只跑 D 單元 181 項","D01 複驗：屬 architect 範圍","引用語意判定內容正確性：屬 qa 範圍","相依套件稽核：完整 diff 沒有相依變更，不適用","跨模型審查：本次為同模型備援"]}
```

FINAL: FAIL P0=0 P1=0 P2=0 P3=1 HEAD=eb34e9d2b608 REVIEW=R20 報告=畫面
