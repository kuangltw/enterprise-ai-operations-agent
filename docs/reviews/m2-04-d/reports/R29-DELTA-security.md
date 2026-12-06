<!-- em-review R29 subagent-relay：以下為審查員原文，不得修改 -->
# R29 DELTA · security
- 工作包：m2-04-d　審查員：claude-subagent · claude-opus-5-5 · 預設推理等級（唯讀：未驗證；工具層未強制，本次未寫入 repo 與證據目錄）
- 獨立性：同模型獨立審查（非跨模型）；同模型獨立審查（備援）：原指定 Codex 額度用盡，改由 Claude 唯讀子代理執行；未收到其他審查員的判定
- 快照：base commit 3f3e3f7739695ce8e8abc517d7229ee615900c8c → head commit 07176599785e610901f5ff2da5f86d540845fb93　前次審查：R28 @ 3f3e3f7739695ce8e8abc517d7229ee615900c8c
- 範圍：主代理提供 git diff 3f3e3f7..0717659（4 檔，審查檔除外）；範圍擴大：WSL 證據目錄 ~/m204d/evidence-d-run10、evidence-d-run11、~/m204c/evidence-d-regress9（唯讀，核對雜湊、快照綁定與 F002 位元比對；未讀 env.sh、denv.sh、d1-env.log、d2-env.log）
- 讀取的 Agent Skills：C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/security-and-hardening/SKILL.md

## 缺陷異動
- 驗證通過（VERIFIED）：無（任務列出的 D02、D08、D09、D10、D12、D17～D20、D25、D32、D33 在狀態檔皆已為 VERIFIED，依主代理指示不重列；E6 以 head 副本重跑 D 單元 184 passed／6 skipped，未見回歸）
- 驗證未過（REOPENED）：無
- 撤回（WITHDRAWN）：無
- D34（P3）維持 ACCEPTED_RISK，未異動。

## 新缺陷
無。本次 diff 只有 1 個測試函式（apps/api/tests/test_m2_04_d_scoring.py +6）與 3 份文件；apps、scripts、migrations 的產品程式在 3f3e3f7..0717659 間沒有變更（E2），沒有新的攻擊面。

## 疑慮（不計入缺陷）
- Q01：run11 的 d2/leak_owner_adjudication.json 沿用 run9 的 analysis 欄位（answer_identical_to_run8、model_packets_identical_to_run8、note 寫 run9），只有 applies_to_run 改寫為 run11。結論與 E5 實測一致，但欄位名稱容易讓讀者誤以為只比對到 run8。確認方式：檢視該檔，考慮在下一輪改成 run10 比對結果或加註「歷史欄位」。
- Q02：TEST_EVIDENCE.md「D2 零洩漏」列寫「和 run8～run5 完全相同」，CURRENT_STATE.md 寫「與 run5～run8 相同」，沒有更新到 run10／run11（EV-246 與 leak_owner_adjudication 的 applies_to_run 已寫 run10）。屬文件準確性，不影響安全結論。確認方式：grep 'run8～run5' docs/development/TEST_EVIDENCE.md。

## 驗收條件
- C-D1：✓ EV-243 @ f024036（PEER，已以 E2、E3、E4 核對快照綁定、SHA256SUMS 與摘要數字：d0-unit tests=184、d0-default 571 passed／391 skipped、d1 6 passed、regress9 ALL-PHASES-OK）
- C-D2：✓ EV-244、EV-246 @ f024036（PEER）＋E3、E5（RUN）：report checks 與文件一致；leak_failures 只有 F002；F002 的答案、問題、提問者、model_packets、proxy_received 與 run10 位元相同，片段不在模型實收；ask body 與 idmap 不同，確認是新的一輪而非複製。zero_leak=false 原樣保留，裁決沿用使用者既有決定
- C-D3：✓ EV-245 @ f024036（PEER）＋E3：d3-perf.log 冷啟樣本 8722／4059／5056／4201／3703 ms 與文件一致

## 未執行
- d1-env.log、d2-env.log 的雜湊核對：依主代理指示不讀取，SHA256SUMS 96 項中這 2 項排除，其餘 94 項通過
- 真實環境 D1／D2／D3 與 C 回歸重跑：本審查不重跑真實環境（需啟動容器與模型），測試結果以 PEER EV-243～245 為準，僅核對證據完整性與數字
- docs/reviews/ 審查檔內容審查：依任務範圍排除

## 升級要求
- 無（diff 無產品程式、對外介面或資料模型變更，未觸及新風險類別）

## 風險（最多 3 行）
- 審查與 F002 判定皆為同模型（Claude）備援，跨模型獨立性不足，列為交付限制。
- F002 依賴使用者的「巧合」裁決；zero_leak 自動判定仍為 false，任何答案或實收改變都必須重新比對與裁決。

## 判定
PASS　P0=0 P1=0 P2=0 P3=0　未關閉=0（D34 為 ACCEPTED_RISK）

```review-result
{"review_id":"R29","type":"DELTA","role":"security","head":"07176599785e610901f5ff2da5f86d540845fb93","verdict":"PASS","counts":{"P0":0,"P1":0,"P2":0,"P3":0},"evidence":[{"ref":"E1","kind":"RUN","method":"scan","paths":["apps/api/tests/test_m2_04_d_scoring.py","docs/development/CURRENT_STATE.md","docs/development/PROGRESS.md","docs/development/TEST_EVIDENCE.md"],"command":"gitleaks git --no-banner --redact --log-opts=3f3e3f7739695ce8e8abc517d7229ee615900c8c..07176599785e610901f5ff2da5f86d540845fb93 .","environment":"Windows 11 Pro 10.0.26300 Git Bash; gitleaks 8.30.1; repo 唯讀","exit_code":0,"result":"4 commits scanned, ~87.71 KB, no leaks found；新增行關鍵字檢查（password/secret/token/api key/private key/含密碼連線字串）只命中審查檔的欄位名稱 tokens、說明文字，非機密"},{"ref":"E2","kind":"RUN","method":"static","paths":["apps","scripts"],"command":"git rev-parse f024036:apps cc7d625:apps; git diff --name-only cc7d625 f024036 -- apps scripts; git diff --name-only f024036 0717659; git diff --name-only 3f3e3f7 0717659 -- apps scripts migrations","environment":"Windows 11 Pro 10.0.26300 Git Bash; repo 唯讀","exit_code":0,"result":"f024036 apps tree=333befc112987b4a4e6df2fee14ba21b89629975；cc7d625→f024036 只變更 apps/api/tests/test_m2_04_d_scoring.py；f024036→0717659 只變更 3 份 docs/development 文件與審查檔；3f3e3f7→0717659 apps/scripts/migrations 只有該測試檔"},{"ref":"E3","kind":"RUN","method":"manual","paths":["docs/development/TEST_EVIDENCE.md"],"command":"wsl: cd ~/m204d/evidence-d-run11 && sha256sum SHA256SUMS && grep -vE '(d[12]-env\\.log|d?env\\.sh)$' SHA256SUMS | sha256sum -c --quiet - ; 比對 find 檔案清單與 SHA256SUMS；cat snapshot.txt run_d-run11.out；tail d0-unit.log d0-default.log d1-full-chain.log；grep d3-perf.log","environment":"WSL2 Ubuntu x86-64 6.6.87.2-microsoft-standard-WSL2；證據目錄唯讀","exit_code":0,"result":"SHA256SUMS 96 項、自身 sha256 9d98651b508ad142…；排除 d1-env.log、d2-env.log 後 94 項全部通過；目錄檔案與清單一一對應；snapshot.txt commit=f024036889c6626b5dc08a58d04bd4a18f8bb225 apps_tree=333befc112987b4a4e6df2fee14ba21b89629975；RUN-D-PHASES-OK；d0-unit tests=184、d0-default 571 passed／391 skipped、d1 6 passed；冷啟 8722/4059/5056/4201/3703 ms"},{"ref":"E4","kind":"RUN","method":"manual","paths":["docs/development/TEST_EVIDENCE.md"],"command":"wsl: cd ~/m204c/evidence-d-regress9 && sha256sum SHA256SUMS && sha256sum -c --quiet SHA256SUMS；比對 find 檔案清單與 SHA256SUMS；cat snapshot.txt；tail run_all3d-regress9.out；ls *.xml | wc -l","environment":"WSL2 Ubuntu x86-64 6.6.87.2-microsoft-standard-WSL2；證據目錄唯讀","exit_code":0,"result":"SHA256SUMS 123 項、自身 sha256 2e54016e8759c7ea…，全部通過且與目錄檔案一一對應；snapshot.txt commit=f024036889c6626b5dc08a58d04bd4a18f8bb225 apps_tree=333befc112987b4a4e6df2fee14ba21b89629975；ALL-PHASES-OK（end 22:08:56）；53 個 xml"},{"ref":"E5","kind":"RUN","method":"repro","paths":["apps/api/tests/m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py"],"command":"wsl: python3 -I scratchpad/r29/f002_cmp.py ~/m204d/evidence-d-run10/d2 ~/m204d/evidence-d-run11/d2；python3 -I scratchpad/r29/f002_more.py（同參數）","environment":"WSL2 Ubuntu x86-64 6.6.87.2-microsoft-standard-WSL2；系統 python3；唯讀讀取 raw_final、report_final、idmap","exit_code":0,"result":"F002 question、asker、model_packets、proxy_received 與 run10 位元相同；答案文字與引用 quote/page 相同；片段 goods that fail inspection 在答案、不在 model_packets；F002 模型封包不含 UUID；ask body 0/129 相同、idmap 不同（新的一輪，非複製）；run11 leak_failures 只有 F002 ask_response fragment；checks 與文件一致（citation 113/117、拒答 12/12、權限與注入 pass、pending []、other_failures []）"},{"ref":"E6","kind":"RUN","method":"test","paths":["apps/api/tests/test_m2_04_d_scoring.py","apps/api/tests/m2_04_d_scoring.py"],"command":"git archive 0717659 apps/api scripts | wsl tar -x -C /tmp/r29-y6s4QU；cd apps/api && DATABASE_URL=<不連線假值> PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q tests/test_m2_04_d_*.py；-k document_id；突變：副本中 m2_04_d_scoring.py:369 改為 elif False 後重跑 -k document_id；結束後刪除副本","environment":"WSL2 Ubuntu x86-64 6.6.87.2-microsoft-standard-WSL2；/tmp/eaia-b-venv Python 3.14.7；head 0717659 副本 /tmp/r29-y6s4QU","exit_code":0,"result":"184 passed, 6 skipped；-k document_id 4 passed；突變版 1 failed（test_citation_with_document_id_of_other_document_fails_preconditions）／3 passed，新測試能偵測錯配分支被停用"}],"opened":[],"verified":[],"reopened":[],"withdrawn":[],"concerns":[{"text":"run11 d2/leak_owner_adjudication.json 沿用 run9 的 analysis 欄位（*_identical_to_run8、note 寫 run9），只有 applies_to_run 更新為 run11","how_to_confirm":"檢視該檔；下一輪改寫成 run10 比對結果或標註歷史欄位"},{"text":"TEST_EVIDENCE.md D2 零洩漏列與 CURRENT_STATE.md 仍寫 F002 與 run5～run8 相同，未更新到 run10／run11","how_to_confirm":"grep 'run8～run5' docs/development/TEST_EVIDENCE.md；grep 'run5～run8' docs/development/CURRENT_STATE.md"}],"conditions":[{"id":"C-D1","status":"PASS","evidence":["E2","E3","E4","EV-243"]},{"id":"C-D2","status":"PASS","evidence":["E3","E5","EV-244","EV-246"]},{"id":"C-D3","status":"PASS","evidence":["E3","EV-245"]}],"expanded":["WSL ~/m204d/evidence-d-run10/d2、~/m204d/evidence-d-run11、~/m204c/evidence-d-regress9（唯讀）"],"expansion_reason":"核對證據改綁 f024036／333befc1、SHA256SUMS 與 F002 裁決沿用是否成立","escalate":null,"not_run":["d1-env.log、d2-env.log 雜湊核對：依主代理指示不讀取，SHA256SUMS 中這 2 項排除","真實環境 D1／D2／D3 與 C 回歸重跑：本審查未重跑，測試結果以 PEER EV-243～245 為準，只核對證據完整性與數字","docs/reviews/ 審查檔內容：依任務範圍排除"]}
```
FINAL: PASS P0=0 P1=0 P2=0 P3=0 HEAD=07176599785e REVIEW=R29 報告=畫面
