<!-- em-review R27 subagent-relay：以下為審查員原文，不得修改 -->
# R27 DELTA · architect
- 工作包：m2-04-d　審查員：claude-subagent（architect 備援）· claude-opus-5-5 · 預設（唯讀：未驗證，執行環境未強制；本審查未寫入 repo 與證據目錄，暫存檔只在 scratchpad 與 WSL /tmp）
- 獨立性：同模型獨立審查（非跨模型）；同模型獨立審查（備援），原指定 Codex 額度用盡；未收到其他審查員的判定
- 快照：base commit 934e535c9bb5bfd49fff1ab9123333da11c107e0 → head commit 3f3e3f7739695ce8e8abc517d7229ee615900c8c　前次審查：R25 @ 934e535
- 範圍：主代理提供 git diff 934e535..3f3e3f7（排除審查檔後為 0 個檔案）＋待驗缺陷 D27～D31；範圍擴大：讀取修正 commit 004436d、d720963、0204a0a、0071d8e 的 head 內容、run10 證據目錄（唯讀）、engineering-mode record.js／cross-check.js，理由：DELTA 本身無程式差異，驗證缺陷須回到修正位置與最終快照證據
- 讀取的 Agent Skills：C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/documentation-and-adrs/SKILL.md

## 缺陷異動
- 驗證通過（VERIFIED）：
  - m2-04-d-D27：E5（STATIC）設計 §3 步驟 4（M2-04-D-DESIGN.md:45）與 m2_04_d_pipeline.py:435-445 一致，皆經 `_accept_job`（test_vector_worker_claim_postgres.py:62-68，`SET LOCAL SESSION AUTHORIZATION` 後呼叫 `vector_index.accept_initial`）取得向量工作 ID，再交給 :466-469 的 `VectorIndexWorker.process_job`；Known Issue `docs/development/issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md` 揭露產品呼叫端缺口。E4（STATIC）0913d47、934e535、3f3e3f7 的 apps tree 都是 1e3e7f60、scripts tree 都是 6b77d734。E6（RUN）run10 的 SHA256SUMS 驗證通過，snapshot commit 是 0913d47，d1-full-chain 為 6 tests、0 failures、0 skipped，exit=0。
  - m2-04-d-D28：E2（RUN）矛盾值、事實錯配、部分支持、前置條件失敗、缺判定 5 個反例測試通過。E3（RUN）突變 M28a（錯誤主張也計分）、M28b（分母去掉錯誤主張）、M28c（缺判定跳過）分別造成 3、6、1 個測試失敗。E6（RUN）run10 判定檔有 95 題，每題都列出 claims、supported_by、erroneous 與 input_sha256。
  - m2-04-d-D29：E8（STATIC）run_m2_04_d_eval.py:483-485 使用原始回應本文，並比對產品的 `INSUFFICIENT_ANSWER`（:442 由 src.knowledge_ask 匯入）。E2（RUN）虛構答案、帶引用、產品固定拒答三個案例都通過。E3（RUN）M29a、M29b、M29c 突變各自造成 2 個測試失敗。
  - m2-04-d-D31：E7（STATIC）head 的 CLAUDE.md:15 與 CURRENT_STATE.md:14 都以附加更新敘述現行規則：同角色備援依 fallback_reason 可關閉外部代理缺陷。這與 cross-check.js:20-24 `mayActOn` 及 record.js:217 一致。狀態檔中，Codex 發現的 D01 由 R21（claude-subagent／architect，附 fallback_reason）判為 VERIFIED；D17、D20 由 R22（claude-subagent／security，附 fallback_reason）判為 VERIFIED。
- 驗證未過（REOPENED）：
  - m2-04-d-D30：驗收條件要求單元測試涵蓋「未知或錯配的 document_id 前置條件失敗」。未知與缺少 document_id 有測試（test_m2_04_d_scoring.py:489-496），但「document_id 與 version 錯配」分支（m2_04_d_scoring.py:369-370）沒有測試。E3（RUN）把該分支改成 `elif False:` 的突變 M30c 後，118 個測試全數通過。產品程式本身的檢查正確（E8 STATIC）；Recall 第六名不計分已由測試涵蓋（M30a 造成 1 個測試失敗）。必要修正：補一個單元測試，以 D02_ID 搭配 D01 的 V2_ID，斷言前置條件含 "document_id does not match version"。驗收條件：M30c 突變在新測試下至少 1 failed，原快照全數通過。
- 撤回（WITHDRAWN）：無

## 新缺陷
無

## 疑慮（不計入缺陷）
- Q01：CURRENT_STATE.md:14 仍保留「審查工具不允許備援關閉 Codex 缺陷」的歷史句，後面以「（更新）」附加現行規則。依附加更新原則可以接受，但讀者只看前半句時可能誤解。要確認時，請專案負責人判斷是否在該句前加上「當時」等時間標記；這不影響 D31 的判定。

## 驗收條件
- C-D1：✓ E6 @ 0913d47（RUN，讀取證據目錄）＋E9（PEER，EV-205）；apps／scripts tree 與 head 相同（E4 STATIC）
- C-D2：未驗證　D30 重開；計分程式的錯配檢查本身正確，但驗收要求的單元測試涵蓋尚未補齊

## 未執行
- D1 真實全鏈、D2 最終集、D3 效能未在本輪重跑：apps 與 scripts tree 自 0913d47 起未變更，本輪只唯讀核對 run10 證據；D1 執行本身屬 PEER（EV-205）

## 升級要求
- 無

## 風險（最多 3 行）
- 錯配 document_id 的計分分支目前只靠靜態閱讀確認，未來重構時可能在無測試警示的情況下退化。
- 本輪為同模型備援審查，D27～D31 的判定未經跨模型驗證。

## 判定
FAIL　P0=0 P1=0 P2=1 P3=0　未關閉=1（D30，只需補 1 個單元測試）

```review-result
{"review_id":"R27","type":"DELTA","role":"architect","head":"3f3e3f7739695ce8e8abc517d7229ee615900c8c","verdict":"FAIL",
 "counts":{"P0":0,"P1":0,"P2":1,"P3":0},
 "evidence":[
  {"ref":"E1","kind":"RUN","method":"test","paths":["apps/api/tests/test_m2_04_d_dataset.py","apps/api/tests/test_m2_04_d_manifest.py","apps/api/tests/test_m2_04_d_perf_summary.py","apps/api/tests/test_m2_04_d_proxy.py","apps/api/tests/test_m2_04_d_runner_integrity.py","apps/api/tests/test_m2_04_d_runner_score.py","apps/api/tests/test_m2_04_d_runner_wiring.py","apps/api/tests/test_m2_04_d_scoring.py"],"command":"git archive -o scratchpad/r27-head.tar 3f3e3f7（sha256 9005dda2bc9e72aa…）; wsl: D=$(mktemp -d /tmp/r27a.XXXXXX)（/tmp/r27a.n10ts5）; tar -x -C $D; cd $D/apps/api && env -i PATH=/usr/bin:/bin PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q tests/test_m2_04_d_{dataset,manifest,perf_summary,proxy,runner_integrity,runner_score,runner_wiring,scoring}.py","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；Python 3.14.7（/tmp/eaia-b-venv）；head 3f3e3f7 的 git archive；純單元測試，不需外部服務","exit_code":0,"result":"183 passed in 5.43s"},
  {"ref":"E2","kind":"RUN","method":"test","paths":["apps/api/tests/test_m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_runner_integrity.py","apps/api/tests/test_m2_04_d_runner_score.py","apps/api/tests/test_m2_04_d_full_chain.py"],"command":"wsl: cd /tmp/r27a.n10ts5/apps/api && env -i PATH=/usr/bin:/bin PYTHONPATH=.:tests PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q -rA -k 'sixth or top5 or top_five or unknown_document or refusal or no_answer or accept_initial or adjud or negat or claim or pending or contradict or mismatch or partial' tests/test_m2_04_d_scoring.py tests/test_m2_04_d_runner_score.py tests/test_m2_04_d_runner_integrity.py tests/test_m2_04_d_full_chain.py","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；Python 3.14.7（/tmp/eaia-b-venv）；head 3f3e3f7 的 git archive","exit_code":0,"result":"20 passed, 104 deselected：矛盾值、事實錯配、部分支持、前置條件失敗與缺判定反例；Recall 忽略第六名；未知 document_id 前置條件失敗；拒答須為 insufficient 且無引用；虛構答案或帶引用的拒答不算正確；產品固定拒答算正確；權限題虛構拒答失敗；過期或缺少逐題 input_sha256 時中止"},
  {"ref":"E3","kind":"RUN","method":"repro","paths":["apps/api/tests/m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py"],"command":"wsl: bash scratchpad/r27mut.sh（每個突變各自 cp -a /tmp/r27a.n10ts5 到 mktemp 目錄，以字串取代套用單一突變，再跑 pytest tests/test_m2_04_d_scoring.py tests/test_m2_04_d_runner_integrity.py tests/test_m2_04_d_runner_score.py）","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；Python 3.14.7（/tmp/eaia-b-venv）；head 3f3e3f7 的 git archive 副本","exit_code":0,"result":"M29a refusal_correct 忽略 expected_answer：2 failed；M29b 不檢查引用：2 failed；M29c 執行器不傳 INSUFFICIENT_ANSWER：2 failed；M30a Recall 改為全部 items：1 failed；M30b 取消未知 document_id 檢查：2 failed；M30c 取消 document_id／version 錯配檢查（scoring.py:369）：0 failed，118 passed，突變存活；M28a 錯誤主張也計分：3 failed；M28b 分母去掉錯誤主張：6 failed；M28c 缺判定改為跳過：1 failed"},
  {"ref":"E4","kind":"STATIC","method":"static","paths":["apps","scripts"],"command":"git rev-parse 0913d47:apps 934e535:apps 3f3e3f7:apps 0913d47:scripts 934e535:scripts 3f3e3f7:scripts; git diff --stat 934e535 3f3e3f7; git diff --stat 0913d47 3f3e3f7 -- . ':!docs/reviews'; git merge-base --is-ancestor <004436d|d720963|0204a0a|0071d8e> 3f3e3f7","exit_code":0,"result":"apps tree 皆為 1e3e7f60、scripts tree 皆為 6b77d734；934e535..3f3e3f7 只改審查檔；0913d47..3f3e3f7 只改 CURRENT_STATE、PROGRESS、TEST_EVIDENCE；四個修正 commit 都是 head 的祖先"},
  {"ref":"E5","kind":"STATIC","method":"static","paths":["docs/development/M2-04-D-DESIGN.md","apps/api/tests/m2_04_d_pipeline.py","apps/api/tests/test_vector_worker_claim_postgres.py","docs/development/issues/M2-04-VECTOR-JOB-NO-PRODUCT-CALLER.md"],"command":"git show 3f3e3f7:docs/development/M2-04-D-DESIGN.md（:40-50）；git show 3f3e3f7:apps/api/tests/m2_04_d_pipeline.py（:3-9、:435-470）；test_vector_worker_claim_postgres.py:62-68；git grep accept_initial docs/development/issues","exit_code":0,"result":"設計 §3 步驟 4 與 pipeline 步驟 4 一致：以 agent_runtime 的 SET LOCAL SESSION AUTHORIZATION 呼叫 vector_index.accept_initial，並把取得的向量工作 ID 交給 process_job；pipeline 模組說明禁止直接寫入工作或完成資料；Known Issue 揭露缺少產品呼叫端"},
  {"ref":"E6","kind":"RUN","method":"manual","paths":["apps/api/tests/test_m2_04_d_full_chain.py","apps/api/tests/m2_04_d_scoring.py"],"command":"wsl: cd ~/m204d/evidence-d-run10 && sha256sum SHA256SUMS && sha256sum -c --quiet SHA256SUMS; grep commit/apps_tree snapshot.txt; grep testsuite d1-full-chain.xml; tail d1-full-chain.log; python3 -I 讀 d2/adjudication.json","environment":"WSL2 Ubuntu x86-64（kernel 6.6.87.2-microsoft-standard-WSL2）；系統 python3；唯讀讀取 run10 證據目錄","exit_code":0,"result":"SHA256SUMS 7864761…c5 驗證通過；snapshot commit=0913d4757950、apps_tree=1e3e7f60；d1-full-chain 6 tests、0 errors、0 failures、0 skipped，exit=0（2026-12-06T16:14:31+08:00）；adjudication.json 有 95 題，每題都含 claims（claim、erroneous、reason、supported_by）與 input_sha256"},
  {"ref":"E7","kind":"STATIC","method":"static","paths":["CLAUDE.md","docs/development/CURRENT_STATE.md","docs/reviews/m2-04-d/review-state.json"],"command":"git show 3f3e3f7:CLAUDE.md（:15）；git show 3f3e3f7:docs/development/CURRENT_STATE.md（:14）；grep -n fallback_reason ~/.claude/skills/engineering-mode/scripts/lib/record.js（:6、:217）；cross-check.js:20-24 mayActOn；python -I 解析 head review-state.json 中 D01、D17、D20 的 verification 與 R21、R22 reviewer","exit_code":0,"result":"文件以附加更新敘述同角色備援依 fallback_reason 可關閉外部代理缺陷，與 mayActOn 的判斷一致（外部代理、claude-subagent、同角色、需附 fallback_reason）；D01（codex/architect）由 R21 claude-subagent/architect 判為 VERIFIED，D17、D20（codex/security）由 R22 claude-subagent/security 判為 VERIFIED，兩份審查都附 fallback_reason"},
  {"ref":"E8","kind":"STATIC","method":"static","paths":["apps/api/tests/m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py","apps/api/tests/test_m2_04_d_scoring.py"],"command":"git show 3f3e3f7:apps/api/tests/m2_04_d_scoring.py（:359-379、:391-402、:419-458）；git show 3f3e3f7:scripts/testing/run_m2_04_d_eval.py（:442、:476-498）；git grep document_id apps/api/tests/test_m2_04_d_*.py","exit_code":0,"result":"Recall 只取 items[:RECALL_K]；document_id 缺少或不明即違規，與 version 錯配即違規（:369-370）；拒答以原始本文判定並比對產品 INSUFFICIENT_ANSWER；測試只涵蓋未知與缺少 document_id（:489-496），沒有錯配案例，而 test_m2_04_d_scoring.py:17 已有 D02_ID 可用"},
  {"ref":"E9","kind":"PEER","method":"test","paths":["apps/api/tests/test_m2_04_d_full_chain.py"],"command":"引用主代理證據 EV-205（run_d.sh d1-full-chain @0913d47），本審查未重跑","environment":"WSL2 Ubuntu x86-64; Docker 29.9.3; PostgreSQL 16 / Qdrant v1.13.6 / MinIO 容器; BGE-M3 hybrid systemd --user; Ollama 0.32.14 qwen3.5:latest","exit_code":0,"result":"D1 真實全鏈在 0913d47 的結果為 6/0/0/0；apps tree 與 head 相同（E4）","peer_of":"EV-205"}
 ],
 "opened":[],
 "verified":[{"id":"m2-04-d-D27","evidence":["E5","E6","E4"]},{"id":"m2-04-d-D28","evidence":["E2","E3","E6"]},{"id":"m2-04-d-D29","evidence":["E2","E3","E8"]},{"id":"m2-04-d-D31","evidence":["E7"]}],
 "reopened":[{"id":"m2-04-d-D30","reason":"驗收條件要求單元測試涵蓋未知與錯配的 document_id；錯配分支（m2_04_d_scoring.py:369-370）沒有測試，突變 M30c 後 118 個測試全數通過（E3、E8）。必要修正：新增 document_id=D02_ID 搭配 D01 的 V2_ID 的案例，斷言前置條件含 'document_id does not match version'。驗收：M30c 突變在新測試下至少 1 failed，原快照全數通過"}],
 "withdrawn":[],
 "concerns":[{"text":"CURRENT_STATE.md:14 保留「審查工具不允許備援關閉 Codex 缺陷」歷史句，後以（更新）附加現行規則，只讀前半句可能誤解","how_to_confirm":"專案負責人判斷是否為歷史句加上時間標記；不影響 D31"}],
 "conditions":[{"id":"C-D1","status":"PASS","evidence":["E6","E9","E4"]},{"id":"C-D2","status":"UNVERIFIED","evidence":["E3","E8"]}],
 "expanded":["修正 commit 004436d、d720963、0204a0a、0071d8e 的 head 內容","~/m204d/evidence-d-run10（唯讀）","~/.claude/skills/engineering-mode/scripts/lib/record.js、cross-check.js"],"expansion_reason":"本輪 diff 只有審查檔，驗證缺陷必須回到修正位置、最終快照證據與審查工具規則",
 "escalate":null,
 "not_run":["D1 真實全鏈、D2 最終集與 D3 效能重跑：apps／scripts tree 自 0913d47 起未變更，本輪只唯讀核對 run10 證據（D1 執行本身屬 PEER EV-205）"]}
```
FINAL: FAIL P0=0 P1=0 P2=1 P3=0 HEAD=3f3e3f773969 REVIEW=R27 報告=畫面
