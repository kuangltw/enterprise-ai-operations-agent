<!-- em-review R25 subagent-relay：以下為審查員原文，不得修改 -->
# R25 FULL · architect
- 工作包：m2-04-d　審查員：claude-subagent（architect 備援）· claude-opus-5-5 · 預設推理（唯讀：未驗證，依指示自律唯讀；未修改 repo 與證據目錄）
- 獨立性：同模型獨立審查（非跨模型）；同模型獨立審查（備援），原指定 Codex 額度用盡；未收到其他審查員的判定（任務檔只列證據與缺陷，未採信其他審查員結論）
- 快照：base 3f04246d245de94ff28bcbd495783b2b9e70bf9d → head commit 934e535c9bb5bfd49fff1ab9123333da11c107e0　前次審查：R23 @ aefee3e（本角色，PASS）
- 範圍：主代理提供 base..head 完整 diff（39 檔，排除審查管理檔）；本輪重點為 aefee3e..934e535（只有審查紀錄與 TEST_EVIDENCE、CURRENT_STATE、PROGRESS 改綁 run10／regress8）。範圍擴大：(1) WSL 證據 ~/m204d/evidence-d-run10、~/m204c/evidence-d-regress8、~/m204d/evidence-d-run9（比對 F002、F124）；(2) Codex 舊待審 R01、R03、R15 原結論全文與 review-state.json D01～D26，做發現對應；(3) ~/.claude/skills/engineering-mode/scripts/lib/record.js 與其 git 紀錄（R15 N6 的現況）。未讀 env.sh、denv.sh、d1-env.log、d2-env.log。
- 讀取的 Agent Skills：C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/documentation-and-adrs/SKILL.md

## 缺陷異動
- 驗證通過（VERIFIED）：無（任務列出的待驗缺陷 D01、D03～D07、D11、D13～D16、D21～D24、D26 目前皆已是 VERIFIED，依指示不列入。另以 E1、E3 確認 apps／scripts tree 自 aefee3e 起未變〔1e3e7f60／6b77d734〕，D 單元 183 passed，這些缺陷在 head 沒有退化）
- 驗證未過（REOPENED）：無
- 撤回（WITHDRAWN）：無

## 新缺陷
以下五項都是 Codex 舊待審（R01、R03、R15，architect）的 P2 發現。已登錄的 D01～D26 中沒有能實質涵蓋它們、且嚴重度 ≥ P2 的缺陷，所以依原嚴重度在此開立，供 `pending supersede` 對應。五項在 head 都**已修正**，修正 commit 與證據寫在各項，主代理登記 fix 後由下一輪驗證即可，不需改程式。

### [m2-04-d-N1] P2 解析與 Hybrid Worker 之間缺少向量工作登錄（R01 N1）
- 位置：docs/development/M2-04-D-DESIGN.md:45（§3 步驟 4）、apps/api/tests/m2_04_d_pipeline.py:435
- 根本原因：R01 審查的設計版本（tree 26a7ffab）直接把解析工作接到 VectorIndexWorker.process_job，沒有經 vector_index.accept_initial 建立向量工作，Worker 領用不到工作。
- 證據：STATIC（E6）：head 設計 §3 步驟 4 以 agent_runtime 身分在單一交易呼叫 accept_initial，提交後交接向量工作 ID；§2 限制 4 揭露產品沒有呼叫端（Known Issue）；pipeline.py:435 實作步驟 4。git log -S accept_initial：設計首次出現在 004436d（v3），實作在 d720963。RUN（E2）：run10 的 d1-full-chain.xml 6 tests／0 failures（真實全鏈經此登錄）。
- 已修正：004436d（設計 v3）、d720963（實作）；head 證據 E2、E6。
- 必要修正：設計與測試明列受控 accept_initial 及向量工作 ID 交接，不直接寫入工作或完成資料。
- 驗收條件：head 設計 §3 步驟 4 與 pipeline 步驟 4 一致；D1 真實全鏈在最終快照通過；Known Issue 揭露產品呼叫端缺口。

### [m2-04-d-N2] P2 引用計分以證據字串或事實值命中代替「引用支持實際回答」（R01 N2、R03 N1）
- 位置：docs/development/M2-04-D-DESIGN.md:93-98（§5.3）、apps/api/tests/m2_04_d_scoring.py:438-446
- 根本原因：R01／R03 的設計版本以「Chunk 含證據字串」或「答案含正確值且引用含該值」判對；否定、條件錯配、額外無據敘述都會拿到引用滿分。
- 證據：STATIC（E6）：head §5.3 規定自動規則只能判錯不能判對，判對一律經 §5.5 獨立語意判定（原子主張、否定、條件、主詞與欄位一致）。RUN（E5）：test_contradictory_value_claim_is_error_and_citation_not_credited、test_mismatched_fact_citation_not_supporting_any_claim_is_wrong、test_partial_support_counts_unsupported_claim、test_missing_adjudication_for_supported_answer_raises 等 6 passed。RUN（E2）：run10 判定 F098（省略 strategic vendor 條件）、F124（把現行 500 小時套到新排程條件）判 erroneous 並計入分母，證明條件錯配會判錯。
- 已修正：004436d（設計 v3）、d720963（實作）；head 證據 E2、E5、E6。
- 必要修正：引用正確須對應並支持答案中的相應主張，以可稽核的語意判定計分。
- 驗收條件：矛盾值、欄位錯配、部分支持、缺判定等反例不得計為正確引用（單元測試）；最終執行的判定檔逐題列出主張與支持引用。

### [m2-04-d-N3] P2 無答案拒答檢查未查原始答案與引用（R15 N4 的拒答部分）
- 位置：scripts/testing/run_m2_04_d_eval.py:482-485、apps/api/tests/m2_04_d_scoring.py:451-458
- 根本原因：R15 快照（3117218）的拒答判定使用依狀態清空後的引用，也不核對答案是否為產品固定拒答本文，帶虛構答案或引用的 insufficient 仍算正確拒答。D20 只涵蓋同一發現中「注入題 503 跳過契約檢查」的部分。
- 證據：STATIC（E6）：head 以原始 HTTP 本文呼叫 refusal_correct，要求 status insufficient、citations 為空陣列、答案等於固定拒答本文。RUN（E4）：test_refusal_with_fabricated_answer_text_is_not_a_correct_refusal、test_refusal_carrying_citations_is_not_a_correct_refusal、test_refusal_requires_insufficient_and_no_citations、test_product_refusal_counts_as_correct_refusal 均 passed。
- 已修正：0204a0a（git log -S 'R15 N4'）；head 證據 E4、E6。
- 必要修正：拒答以原始回應本文判定，帶答案文字或引用即失敗。
- 驗收條件：帶虛構答案、帶引用的拒答各自判失敗，產品固定拒答判通過（單元測試）。

### [m2-04-d-N4] P2 Recall 計入第六名以後的結果，未知 document_id 的引用仍得分（R15 N5）
- 位置：apps/api/tests/m2_04_d_scoring.py:394-401、apps/api/tests/m2_04_d_scoring.py:365-368
- 根本原因：R15 快照的 recall_at_k 遍歷全部結果；引用前置條件在 document_id 不明時預設為版本所屬文件。
- 證據：STATIC（E6）：head 以 items[:RECALL_K] 只計前五名；document_id 缺少或不在本輪對照即前置條件失敗。RUN（E4）：test_recall_ignores_relevant_chunk_ranked_sixth、test_citation_with_unknown_document_id_fails_preconditions passed。
- 已修正：0204a0a（git log -S 'R15 N5'）；head 證據 E4、E6。
- 必要修正：Recall 只計前五名，引用核對文件、版本與 Chunk 的對應。
- 驗收條件：第六名命中不計分、未知或錯配的 document_id 前置條件失敗（單元測試）。

### [m2-04-d-N5] P2 備援關閉 Codex 缺陷的專案文件與審查工具行為不一致（R15 N6）
- 位置：CLAUDE.md:15、docs/development/CURRENT_STATE.md:14、~/.claude/skills/engineering-mode/scripts/lib/record.js:6、:217
- 根本原因：R15 當時 CLAUDE.md 說備援可關閉 Codex 缺陷，record.js 卻只允許原代理與原角色改狀態。D26（P3）處理的是之後反方向的文件過時，嚴重度低於本發現，不能對應。
- 證據：STATIC（E7）：~/.claude 的 3b7b951（2026-12-06 15:45）依 COMMON.md 調整備援關閉規則，record.js:6、:217 允許同角色、附 fallback_reason 的 subagent-relay 審查關閉外部代理缺陷；head 的 CLAUDE.md:15 與 CURRENT_STATE.md:14 敘述與此一致（repo 文件修正 0071d8e）；review-state.json 中 Codex 缺陷 D01、D17～D20 已由同角色備援 R21、R22 驗證，代表工具實際接受該規則。
- 已修正：工具 ~/.claude 3b7b951（repo 外）、repo 文件 0071d8e；head 證據 E7。
- 必要修正：核准政策、匯入規則與專案文件一致。
- 驗收條件：head 的 CLAUDE.md、CURRENT_STATE 與 record.js 的備援關閉條件一致；狀態檔中有由同角色備援依 fallback_reason 關閉的 Codex 缺陷紀錄。

## 舊待審發現對應表
判斷原則：對應的缺陷要實質涵蓋該發現，嚴重度不得低於該發現，且依 review-protocol §8 時序規則在待審建立（R01 2026-12-05T23:09:41Z、R03 23:18:19Z、R15 2026-12-06T05:53:17Z）時仍未關閉或之後才進入目前狀態。

### R01（FINAL: FAIL P0=0 P1=0 P2=2 P3=0）
| 發現 | 嚴重度 | 對應缺陷 |
|---|---|---|
| R01-N1 解析與 Hybrid Worker 之間缺少向量工作登錄 | P2 | 本報告 N1（新開） |
| R01-N2 引用評分未驗證來源是否支持實際回答 | P2 | 本報告 N2（新開） |

### R03（FINAL: FAIL P0=0 P1=0 P2=1 P3=0）
| 發現 | 嚴重度 | 對應缺陷 |
|---|---|---|
| R03-N1 事實值出現不等於支持答案（否定、部分支持） | P2 | 本報告 N2（新開） |

### R15（FINAL: FAIL P0=0 P1=0 P2=6 P3=2）
| 發現 | 嚴重度 | 對應缺陷 |
|---|---|---|
| R15-N1 最終計分接受不完整且未對帳的紀錄 | P2 | m2-04-d-D17 |
| R15-N2 舊的語意判定可被套到不同答案 | P2 | m2-04-d-D21 |
| R15-N3 模型實收掃描漏查不可見文件與版本 ID | P2 | m2-04-d-D18 |
| R15-N4 拒答及注入題可接受不合規回應 | P2 | m2-04-d-D20、本報告 N3（新開） |
| R15-N5 第六名結果與未知文件引用仍能得分 | P2 | 本報告 N4（新開） |
| R15-N6 備援關閉缺陷的文件宣告與匯入行為不一致 | P2 | 本報告 N5（新開） |
| R15-N7 效能數列的失敗樣本口徑不一致 | P3 | — |
| R15 D13 重開（交付文件停在 run5／regress2） | P3 | — |

與主代理初步推測的差異（獨立核對結果）：
- R01-N2、R03-N1 不對應 D01：D01 是「固定抽查 20 個答案造成最低作答數門檻」（R05），與「引用是否支持實際主張」是不同問題，故新開 N2。
- R01-N1 不對應 D03：D03 是「測試替換的產品依賴未揭露」（R07），與「缺少 accept_initial 交接」不同，故新開 N1。
- R15-N1 → D17：D17 涵蓋計分端的題目全集、唯一性與同輪對帳；N1 另提的 perf 批次核對已在 0204a0a 實作（cmd_perf 呼叫 check_capture_integrity），並由 D22（P3，已 VERIFIED）的 test_perf_refuses_a_run_without_reconciliation_before_touching_the_environment 覆蓋。D22 嚴重度低於 P2，依規則不列入對應。
- R15-N4：D20 只涵蓋注入題 503 部分，拒答部分另開 N3，兩者同列。
- R15-N2 → D21、R15-N3 → D18：實質相同，D21 標題即註明「R15 N2 未完整修正」。D17、D18、D20 建立於 06:00:42Z、D21 建立於 06:49:56Z，皆晚於 R15 待審建立，符合時序規則；新開的 N1～N5 亦同。
- R15-N7、D13 重開為 P3，依格式填「—」：N7 已於 0204a0a 改為各數列只統計成功樣本；D13 已由後續審查 VERIFIED。

## 疑慮（不計入缺陷）
- Q01：引用語意判定在不同判定者間不一致。F124 在 run8（claude-sonnet-5-5）判支持，run10（claude-opus-5-5）對幾乎相同的答案（只差 "every"）判 erroneous；run10 有 91 題沿用 run6～run9 的混合模型判定。112/116=96.6% 距 95% 門檻只差 3 筆錯誤（109/116=94.0%）。文件已照實揭露並從嚴採計，不影響本輪判定。證實方式：在最終輸入上由單一判定者全數重判，比較與合併判定的差異筆數。
- Q02：設計狀態列（M2-04-D-DESIGN.md:3）與限制 6 的中文回答數字沒有補上 run10，改以 TEST_EVIDENCE 為準。目前一致，但交接時要從 TEST_EVIDENCE 讀最新數字。

## 驗收條件
- C-D1：✓ E1、E2、E3 @ 934e535（RUN、RUN、STATIC）。run10 的 d0-unit 183／0／0／0、d0-default 1031 tests／391 skipped／0 failed（扣除 70 個 subtest 後 570 passed，與文件相符）、d1-full-chain 6／0／0／0；regress8 共 53 個 xml，非負向 2539 tests／0 failures／0 errors／400 skipped，負向對照 p0f-neg 1 failed、p0g-neg 7 failed（依設計失敗）；兩個 SHA256SUMS 驗證通過（90 項 786476122bb886bd…、123 項 deaac1e59906b89e…）。snapshot.txt 為 commit 0913d47、apps tree 1e3e7f60，與 934e535 的 apps／scripts tree 相同。
- C-D2：✓ E2、E3 @ 934e535（RUN、STATIC）。最終集 129 題；Recall@5 1.0（跨文件 24/24）；引用 112/116（citation_detail 引用 114＋錯誤主張 2＋零引用 0＝116，與計分器 den 公式 scoring.py:445 一致）；erroneous 只有 F098、F124；判定 95 項，91 項 input_sha256 與 run9 相同且判定逐項相同，4 項（F035、F092、F094、F124）為新判；判定 sha a6976b71…、輸入 sha 0f4fc4da…；拒答 12/12；權限與注入 pass（送達 F126、F127，F125 列無效）；對帳 130=130；supported 95 題中 12 題含中文（與 TEST_EVIDENCE 一致）。zero_leak=false 只有 F002，我以 E2 比對：答案與 run9 位元相同、去掉每輪重建的 UUID 後引用相同、模型實收與 run9 相同且不含片段；結論依賴使用者先前的巧合裁決，照實保留。
- C-D3：✓ E2 @ 934e535（RUN）。冷啟 n=5 P50 4169／P95 6831 ms、依賴錯誤 0；暖機 Ask n=129 P50 987／P95 1309 ms、依賴錯誤 0；Search P50 105／P95 149 ms；冷啟、暖機各自判「達成」，與文件相符。單機 RTX 5080，不代表目標環境。

## 未執行
- 未自行重跑 D1 真實全鏈、D2 最終集、D3 效能與 C 回歸：程式 tree 與 run10 快照相同，改以唯讀方式核對證據雜湊並解析原始輸出（E2）；E1 只重跑 D 單元測試。
- Gitleaks 與機密掃描：審查角色不提交，未執行。
- 未讀 env.sh、denv.sh、d1-env.log、d2-env.log（依指示）。

## 升級要求
- 無（本次已為 FULL）。

## 風險（最多 3 行）
- 本輪開立的 N1～N5 都是為了取代 Codex 舊待審而補登的 P2，head 已修正；登記 fix 後須由下一輪 architect 審查驗證才能關閉，關閉前 FINAL 仍會被擋。
- 引用正確率距門檻約 3 筆，且依賴同模型判定者（Q01）；換判定者可能使結果翻轉。
- C-D1 證明的是測試替換依賴後的應用層全鏈；Broker、正式 ASGI／Nginx、systemd Parser 與向量工作登錄的產品呼叫端仍是部署前待辦。

## 判定
FAIL　P0=0 P1=0 P2=5 P3=0　未關閉=5（N1～N5，皆為已修正、待登記 fix 與下一輪驗證；本輪核對的 run10／regress8 文件數字與證據一致，無其他新問題）

```review-result
{"review_id":"R25","type":"FULL","role":"architect","head":"934e535c9bb5bfd49fff1ab9123333da11c107e0","verdict":"FAIL","counts":{"P0":0,"P1":0,"P2":5,"P3":0},
"evidence":[
{"ref":"E1","kind":"RUN","method":"test","paths":["apps/api/tests/test_m2_04_d_dataset.py","apps/api/tests/test_m2_04_d_manifest.py","apps/api/tests/test_m2_04_d_perf_summary.py","apps/api/tests/test_m2_04_d_proxy.py","apps/api/tests/test_m2_04_d_runner_integrity.py","apps/api/tests/test_m2_04_d_runner_score.py","apps/api/tests/test_m2_04_d_runner_wiring.py","apps/api/tests/test_m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py"],"command":"git archive 934e535 > scratchpad/r25-head.tar; wsl: tar -x -C /tmp/r25a/head; cd /tmp/r25a/head/apps/api && env -i PATH=/usr/bin:/bin PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q tests/test_m2_04_d_{dataset,manifest,perf_summary,proxy,runner_integrity,runner_score,runner_wiring,scoring}.py","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；Python 3.14.7（/tmp/eaia-b-venv）；head 934e535 的 git archive","exit_code":0,"result":"183 passed in 5.73s"},
{"ref":"E2","kind":"RUN","method":"manual","paths":["docs/development/TEST_EVIDENCE.md","docs/development/CURRENT_STATE.md","docs/development/PROGRESS.md"],"command":"wsl: (cd ~/m204d/evidence-d-run10 && sha256sum SHA256SUMS && sha256sum -c --quiet SHA256SUMS); (cd ~/m204c/evidence-d-regress8 && sha256sum SHA256SUMS && sha256sum -c --quiet SHA256SUMS); python3 -I -B scratchpad/r25chk.py、r25chk2.py、r25chk3.py、r25chk4.py（解析 snapshot.txt、score.out、report_final、perf、adjudication 與 run9 對照、raw_final、reconcile、d0/d1 junit、regress8 全部 xml）","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；系統 python3；唯讀讀取證據目錄","exit_code":0,"result":"兩份 SHA256SUMS 驗證通過（90 項 786476122bb886bd…、123 項 deaac1e59906b89e…）；snapshot commit 0913d47／apps tree 1e3e7f60；d0-unit 183/0/0/0、d0-default 1031 tests 391 skipped 0 failed、d1 6/0/0/0；regress8 53 xml 非負向 2539/0/0/400，p0f-neg 1 failed、p0g-neg 7 failed；引用 112/116（114 引用＋2 錯誤主張），erroneous=F098、F124，91 項輸入與判定同 run9、新判 F035 F092 F094 F124，判定 sha a6976b71…、輸入 sha 0f4fc4da…；F124 run8-delta 判定者 claude-sonnet-5-5 判支持；Recall 1.0、拒答 12/12、對帳 130=130、supported 95 中 12 含中文；冷啟 P95 6831、暖機 P95 1309、Search P95 149；F002 答案與模型實收同 run9、片段不在實收"},
{"ref":"E3","kind":"STATIC","method":"static","paths":["docs/development/TEST_EVIDENCE.md","docs/development/CURRENT_STATE.md","docs/development/PROGRESS.md","apps/api/tests/m2_04_d_scoring.py"],"command":"git diff --stat aefee3e 934e535；git rev-parse aefee3e:apps 934e535:apps cc7d625:apps aefee3e:scripts 934e535:scripts；git diff --ignore-cr-at-eol 0913d47 934e535 -- docs/development/{TEST_EVIDENCE,CURRENT_STATE,PROGRESS}.md；git show 934e535:apps/api/tests/m2_04_d_scoring.py（:438-446）","exit_code":0,"result":"aefee3e..934e535 只改三份文件與審查紀錄；apps tree 皆 1e3e7f60、scripts tree 皆 6b77d734；三份文件的 run10／regress8 數字、雜湊前綴、時間與錨點與 E2 一致；分母公式 den += n_cit + bad_claims + zero"},
{"ref":"E4","kind":"RUN","method":"test","paths":["apps/api/tests/m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py","apps/api/tests/test_m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_runner_integrity.py"],"command":"wsl: cd /tmp/r25a/head/apps/api && env -i PATH=/usr/bin:/bin PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q -rA -k 'sixth or top5 or top_five or unknown_document or refusal or no_answer or accept_initial' tests/test_m2_04_d_scoring.py tests/test_m2_04_d_runner_score.py tests/test_m2_04_d_runner_integrity.py tests/test_m2_04_d_full_chain.py","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；Python 3.14.7（/tmp/eaia-b-venv）；head 934e535 的 git archive","exit_code":0,"result":"9 passed：recall 忽略第六名、未知 document_id 前置條件失敗、拒答須 insufficient 且無引用、虛構答案或帶引用的拒答不算正確、產品固定拒答算正確、權限題虛構拒答失敗"},
{"ref":"E5","kind":"RUN","method":"test","paths":["apps/api/tests/m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_scoring.py"],"command":"wsl: cd /tmp/r25a/head/apps/api && env -i PATH=/usr/bin:/bin PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q -rA -k 'adjud or negat or claim or pending or contradict' tests/test_m2_04_d_scoring.py tests/test_m2_04_d_runner_score.py","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；Python 3.14.7（/tmp/eaia-b-venv）；head 934e535 的 git archive","exit_code":0,"result":"6 passed：矛盾值主張判錯且引用不計分、事實錯配引用判錯、部分支持計入未支持主張、前置條件失敗、supported 答案缺判定即拋錯"},
{"ref":"E6","kind":"STATIC","method":"static","paths":["docs/development/M2-04-D-DESIGN.md","apps/api/tests/m2_04_d_pipeline.py","apps/api/tests/m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py"],"command":"git show 934e535:docs/development/M2-04-D-DESIGN.md（:26、:45、:93-98、:126、:209-216、:237-242）；git show 934e535:apps/api/tests/m2_04_d_scoring.py（:365-368、:394-401、:451-458）；git show 934e535:scripts/testing/run_m2_04_d_eval.py（:482-485、:674-688）；pipeline.py:435；git log -S accept_initial／-S 'R15 N4'／-S 'R15 N5'","exit_code":0,"result":"§3 步驟 4 以 agent_runtime 呼叫 accept_initial（首見 004436d，實作 d720963）；§5.3 自動規則只能判錯、判對須語意判定；拒答用原始本文與固定拒答本文；Recall 只取 items[:RECALL_K]；document_id 不明即失敗；cmd_perf 先呼叫 check_capture_integrity；R15 N4／N5 修正於 0204a0a"},
{"ref":"E7","kind":"STATIC","method":"static","paths":["CLAUDE.md","docs/development/CURRENT_STATE.md","docs/reviews/m2-04-d/review-state.json"],"command":"grep -n 'fallback_reason|subagent-relay' ~/.claude/skills/engineering-mode/scripts/lib/record.js；git -C ~/.claude log --since='2026-12-06 14:00' --until='2026-12-06 16:30' -- skills/engineering-mode；git show 934e535:CLAUDE.md（:15）；git show 934e535:docs/reviews/m2-04-d/review-state.json（D01、D17～D20 verification）","exit_code":0,"result":"record.js:6、:217 允許同角色附 fallback_reason 的備援關閉外部代理缺陷（3b7b951，2026-12-06 15:45）；head CLAUDE.md:15、CURRENT_STATE.md:14 敘述一致（0071d8e）；D01 由 R21、D17～D20 由 R22 同角色備援驗證"},
{"ref":"E8","kind":"PEER","method":"manual","paths":["docs/development/TEST_EVIDENCE.md"],"peer_of":"EV-208","result":"F002 沿用使用者巧合裁決；本審查以 E2 自行比對答案與模型實收，裁決本身未獨立重做"}
],
"opened":[
{"ref":"N1","severity":"P2","title":"解析與 Hybrid Worker 之間缺少向量工作登錄（R01 N1，head 已修正）","location":["docs/development/M2-04-D-DESIGN.md:45","apps/api/tests/m2_04_d_pipeline.py:435"],"root_cause":"R01 審查的設計版本直接把解析工作接到 process_job，沒有經 vector_index.accept_initial 建立向量工作。已修正：004436d（設計 v3）、d720963（實作），head 證據 E2、E6。","evidence":["E2","E6"],"required_fix":"設計與測試明列以 agent_runtime 受控呼叫 accept_initial 及向量工作 ID 交接，不直接寫入工作或完成資料。","acceptance_criteria":"head 設計 §3 步驟 4 與 pipeline 步驟 4 一致；D1 真實全鏈在最終快照通過；Known Issue 揭露產品呼叫端缺口。"},
{"ref":"N2","severity":"P2","title":"引用計分以證據字串或事實值命中代替引用支持實際回答（R01 N2、R03 N1，head 已修正）","location":["docs/development/M2-04-D-DESIGN.md:93","apps/api/tests/m2_04_d_scoring.py:438"],"root_cause":"R01／R03 的設計版本以 Chunk 含證據字串或答案含正確值判對，否定、條件錯配與無據補充仍得滿分。已修正：004436d（自動規則只能判錯、判對須獨立語意判定）、d720963（實作），head 證據 E2、E5、E6。","evidence":["E2","E5","E6"],"required_fix":"引用正確須對應並支持答案中的相應主張，以可稽核的語意判定計分。","acceptance_criteria":"矛盾值、欄位錯配、部分支持、缺判定等反例不得計為正確引用（單元測試）；最終執行判定檔逐題列出主張與支持引用。"},
{"ref":"N3","severity":"P2","title":"無答案拒答檢查未查原始答案與引用（R15 N4 拒答部分，head 已修正）","location":["scripts/testing/run_m2_04_d_eval.py:482","apps/api/tests/m2_04_d_scoring.py:451"],"root_cause":"R15 快照的拒答判定使用依狀態清空後的引用且不核對固定拒答本文；D20 只涵蓋注入題 503 部分。已修正：0204a0a，head 證據 E4、E6。","evidence":["E4","E6"],"required_fix":"拒答以原始回應本文判定，帶答案文字或引用即失敗。","acceptance_criteria":"帶虛構答案、帶引用的拒答各自判失敗，產品固定拒答判通過（單元測試）。"},
{"ref":"N4","severity":"P2","title":"Recall 計入第六名以後、未知 document_id 引用仍得分（R15 N5，head 已修正）","location":["apps/api/tests/m2_04_d_scoring.py:394","apps/api/tests/m2_04_d_scoring.py:365"],"root_cause":"R15 快照的 recall_at_k 遍歷全部結果，引用前置條件在 document_id 不明時預設為版本所屬文件。已修正：0204a0a，head 證據 E4、E6。","evidence":["E4","E6"],"required_fix":"Recall 只計前五名，引用核對文件、版本與 Chunk 的對應。","acceptance_criteria":"第六名命中不計分、未知或錯配的 document_id 前置條件失敗（單元測試）。"},
{"ref":"N5","severity":"P2","title":"備援關閉 Codex 缺陷的專案文件與審查工具行為不一致（R15 N6，head 已修正）","location":["CLAUDE.md:15","docs/development/CURRENT_STATE.md:14"],"root_cause":"R15 當時 CLAUDE.md 說備援可關閉 Codex 缺陷，record.js 只允許原代理與原角色改狀態；D26（P3）是之後反方向的文件過時，不能對應。已修正：工具 ~/.claude 3b7b951（repo 外，record.js:6、:217）、repo 文件 0071d8e，head 證據 E7。","evidence":["E7"],"required_fix":"核准政策、匯入規則與專案文件一致。","acceptance_criteria":"head 的 CLAUDE.md、CURRENT_STATE 與 record.js 的備援關閉條件一致；狀態檔中有由同角色備援依 fallback_reason 關閉的 Codex 缺陷紀錄。"}
],
"verified":[],"reopened":[],"withdrawn":[],
"concerns":[
{"text":"引用語意判定在不同判定者間不一致：F124 在 run8（sonnet）判支持、run10（opus）判 erroneous；91 題沿用混合模型判定，112/116 距 95% 門檻只差 3 筆錯誤。","how_to_confirm":"在最終輸入上由單一判定者全數重判，比較與合併判定的差異筆數。"},
{"text":"設計狀態列與限制 6 的中文回答數字未補 run10，改以 TEST_EVIDENCE 為準。","how_to_confirm":"交接時以 TEST_EVIDENCE 的 M2-04-D 節為最新數字來源；下次修改設計時附加 run10。"}
],
"conditions":[
{"id":"C-D1","status":"PASS","evidence":["E1","E2","E3"]},
{"id":"C-D2","status":"PASS","evidence":["E2","E3"]},
{"id":"C-D3","status":"PASS","evidence":["E2"]}
],
"expanded":["WSL 證據 evidence-d-run10、evidence-d-regress8、evidence-d-run9（F002、F124 比對）","Codex 舊待審 R01、R03、R15 原結論與 review-state.json D01～D26 對應","~/.claude/skills/engineering-mode/scripts/lib/record.js 備援關閉規則與其 git 紀錄"],
"expansion_reason":"核對文件數字與原始證據一致，並為取代舊待審逐條判斷發現與缺陷的實質對應及 head 是否已修正。",
"escalate":null,
"not_run":["D1 真實全鏈、D2 最終集、D3 效能與 C 回歸未自行重跑：程式 tree 與 run10 快照相同，改以唯讀核對證據雜湊並解析原始輸出","Gitleaks：審查角色不提交","env.sh、denv.sh、d1-env.log、d2-env.log：依指示不讀"]}
```

FINAL: FAIL P0=0 P1=0 P2=5 P3=0 HEAD=934e535c9bb5 REVIEW=R25 報告=畫面
