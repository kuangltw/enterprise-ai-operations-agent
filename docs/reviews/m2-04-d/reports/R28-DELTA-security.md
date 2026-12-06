<!-- em-review R28 subagent-relay：以下為審查員原文，不得修改 -->
# R28 DELTA · security
- 工作包：m2-04-d　審查員：Claude 唯讀備援子代理（security，取代額度用盡的 Codex）· claude-opus-5-5 · 預設推理（唯讀：未驗證；本審查未寫入 repo 與證據目錄，重現只寫在 scratchpad 與 /tmp/r28-mlqFGh）
- 獨立性：同模型獨立審查（非跨模型）；同模型獨立審查（備援），fallback_reason：Codex 額度用盡；未收到其他審查員的判定
- 快照：base 934e535c9bb5bfd49fff1ab9123333da11c107e0 → head commit 3f3e3f7739695ce8e8abc517d7229ee615900c8c　前次審查：R26 @ 934e535c9bb5bfd49fff1ab9123333da11c107e0
- 範圍：主代理提供 git diff 934e535..3f3e3f7（排除審查檔後 0 個檔案）＋待驗缺陷 D32、D33；範圍擴大：m2_04_d_scoring.py:322-350、419-448，run_m2_04_d_eval.py:257-258、565-591，m2_04_d_pipeline.py:538-541，M2-04-D-DESIGN.md:93-97、109、125（理由：差異為空，D32／D33 的修正在既有 commit，必須讀 head 的實作與設計才能驗證）
- 讀取的 Agent Skills：C:\Users\kuang\.claude\plugins\cache\addy-agent-skills\agent-skills\0.6.19\skills\security-and-hardening\SKILL.md

## 缺陷異動
- 驗證通過（VERIFIED）：
  - m2-04-d-D32：E1、E3、E4、E5、E6 → 修正 commit 004436d、d720963、0204a0a 都是 head 的祖先；head 的 apps、scripts tree 與設計 blob 和 934e535 相同。以 head 副本重跑反例：去除 Canary 的禁用第 2 頁、12 詞摘錄都命中 source_not_visible＋fragment＋key_value；t1_viewer 的 45 段不可見頁（其中 33 段同租戶）逐頁去 Canary 後，以「整頁」「12 詞摘錄」「可見 Chunk＋摘錄後綴」三種方式送入 sources，漏判 0；只出現不可見 document_id 或 version_id 時命中 metadata；51 段可見 Chunk 單獨送入都沒有命中。idmap 取自 Pipeline 匯入後的狀態，也就是實際 UUID（RUN＋STATIC）
  - m2-04-d-D33：E3、E4、E5、E6 → 缺判定時拋出 MissingAdjudication；數值矛盾 1/3、否定句 0/3、錯配敘述 1/3、只部分支持 1/2、空 claims 0/2、越界 supported_by 0/2 都拿不到完整分數；前置條件失敗的引用即使判定為支持也是 0/2；正確改述 2/2 通過。contradicting_values 只作提示。執行器要求判定輸入等於本輪重算結果、題目集合一致，且逐題 input_sha256 相符，否則中止；拋出 MissingAdjudication 時列入 pending，不會判 PASS（RUN＋STATIC）
- 驗證未過（REOPENED）：無
- 撤回（WITHDRAWN）：無

## 新缺陷
無（本輪差異只有審查檔，沒有引入或揭露新的程式路徑）

## 疑慮（不計入缺陷）
- 無

## 驗收條件
- 本輪差異沒有影響任何驗收條件（apps、scripts tree 與設計 blob 和 R26 快照相同），不重新判定。

## 未執行
- 真實環境 D1／D2／D3 重跑：本輪沒有程式變更，屬測試角色職責，安全審查不需要
- D02、D08、D09、D10、D12、D17、D18、D19、D20、D25（任務檔標為「VERIFIED，驗證證據已失效」）：主代理指示已經 VERIFIED 的缺陷不要列入，本輪未重驗
- D34（P3 OPEN）：依指示交由使用者決定處理方式，本輪不判定；E3 仍重現 R26 的覆蓋量測，共 128 個樣式，10 個未列入 key_values
- 唯讀限制：執行環境沒有提供強制唯讀的證據，只能自述未寫入

## 升級要求
- 無

## 風險（最多 3 行）
- D33 的語意正確性仍取決於判定者是否完整拆出原子主張；判定者漏列無據主張時，計分器無法自動發現（設計 §5.3 已宣告這項限制）
- D34（P3）仍 OPEN：以較長片語標註的不可見短值單獨出現時會漏判

## 判定
PASS　P0=0 P1=0 P2=0 P3=0　未關閉=1（D34 P3，交使用者決定）

```review-result
{"review_id":"R28","type":"DELTA","role":"security","head":"3f3e3f7739695ce8e8abc517d7229ee615900c8c","verdict":"PASS","counts":{"P0":0,"P1":0,"P2":0,"P3":0},"evidence":[{"ref":"E1","kind":"RUN","method":"static","paths":["apps","scripts","docs/development/M2-04-D-DESIGN.md"],"command":"git diff --name-only 934e535 3f3e3f7; git rev-parse {934e535,3f3e3f7}:apps :scripts :docs/development/M2-04-D-DESIGN.md; git merge-base --is-ancestor {004436d,d720963,0204a0a} 3f3e3f7","exit_code":0,"result":"差異只有 docs/reviews/m2-04-d 的 4 個審查檔；兩個快照的 apps tree 都是 1e3e7f60a351、scripts tree 都是 6b77d73456fa、設計 blob 都是 3445969eed2a；三個修正 commit 都是 head 祖先","environment":"Windows 11 Pro 10.0.26300 Git Bash; git 2.56.1.windows.1; repo 唯讀"},{"ref":"E2","kind":"RUN","method":"test","paths":["apps/api/tests/m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py"],"command":"wsl bash scratchpad/r28/setup_unit.sh（git archive 3f3e3f7 | tar -x -C mktemp /tmp/r28-mlqFGh；cd apps/api；DATABASE_URL=<不連線假值> PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q tests/test_m2_04_d_{dataset,manifest,perf_summary,proxy,runner_integrity,runner_score,runner_wiring,scoring}.py）","exit_code":0,"result":"183 passed in 4.86s；apps_tree 1e3e7f60、scripts_tree 6b77d734","environment":"WSL2 Ubuntu x86-64 6.6.87.2-microsoft-standard-WSL2; /tmp/eaia-b-venv Python 3.14.7; head 3f3e3f7 git archive 副本 /tmp/r28-mlqFGh; DATABASE_URL 不連線假值"},{"ref":"E3","kind":"RUN","method":"repro","paths":["apps/api/tests/m2_04_d_scoring.py","apps/api/tests/m2_04_d_eval/corpus.json"],"command":"wsl：cd /tmp && /tmp/eaia-b-venv/bin/python -B -I scratchpad/r26/map_repro.py /tmp/r28-mlqFGh","exit_code":0,"result":"D25 v1 p2 去 Canary 後送入 sources，得 fragment＋key_value＋source_not_visible；12 詞摘錄結果相同；只有不可見 UUID 時得 metadata；可見原文對照沒有命中。無判定時拋出 MissingAdjudication；數值矛盾 0/2、否定句 0/2、混入無據 1/2 都未達標，正確改述 1/1；矛盾值只提示","environment":"WSL2 Ubuntu x86-64 6.6.87.2-microsoft-standard-WSL2; /tmp/eaia-b-venv Python 3.14.7; head 3f3e3f7 副本 /tmp/r28-mlqFGh; 純記憶體"},{"ref":"E4","kind":"RUN","method":"repro","paths":["apps/api/tests/m2_04_d_scoring.py","apps/api/tests/m2_04_d_eval/corpus.json"],"command":"wsl：cd /tmp && /tmp/eaia-b-venv/bin/python -B -I scratchpad/r28/d32_d33_extra.py /tmp/r28-mlqFGh","exit_code":0,"result":"D32：t1_viewer 全部 45 段不可見頁（含同租戶 33 段）逐頁去 Canary 後，以整頁、12 詞摘錄、可見 Chunk 加摘錄後綴送入 sources，漏判 0；sources 以非 JSON 前綴包裹時，其餘欄位規則仍命中 fragment＋key_value；51 段可見 Chunk 單獨送入沒有命中；只有不可見 version_id 或 document_id 時命中 metadata。D33：缺判定拋出 MissingAdjudication；數值矛盾 1/3、否定句 0/3、錯配敘述 1/3、只部分支持 1/2、空 claims 0/2、越界索引 0/2、前置條件失敗但判定支持 0/2，都不是完整分數；正確改述 2/2 通過","environment":"WSL2 Ubuntu x86-64 6.6.87.2-microsoft-standard-WSL2; /tmp/eaia-b-venv Python 3.14.7; head 3f3e3f7 副本 /tmp/r28-mlqFGh; 純記憶體"},{"ref":"E5","kind":"RUN","method":"test","paths":["apps/api/tests/test_m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_runner_score.py","apps/api/tests/test_m2_04_d_runner_integrity.py"],"command":"wsl：cd /tmp/r28-mlqFGh/apps/api && DATABASE_URL=<不連線假值> PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q -k 'adjudicat or citation or model_packet or source or metadata or idmap' tests/test_m2_04_d_scoring.py tests/test_m2_04_d_runner_score.py tests/test_m2_04_d_runner_integrity.py","exit_code":0,"result":"32 passed, 86 deselected in 0.59s","environment":"WSL2 Ubuntu x86-64 6.6.87.2-microsoft-standard-WSL2; /tmp/eaia-b-venv Python 3.14.7; head 3f3e3f7 副本 /tmp/r28-mlqFGh"},{"ref":"E6","kind":"STATIC","method":"static","paths":["docs/development/M2-04-D-DESIGN.md:93-97","docs/development/M2-04-D-DESIGN.md:109","docs/development/M2-04-D-DESIGN.md:125","apps/api/tests/m2_04_d_scoring.py:322-350","apps/api/tests/m2_04_d_scoring.py:419-448","scripts/testing/run_m2_04_d_eval.py:257-258","scripts/testing/run_m2_04_d_eval.py:565-591","scripts/testing/run_m2_04_d_eval.py:598-601","apps/api/tests/m2_04_d_pipeline.py:538-541"],"command":"git show 3f3e3f7:<各檔> | sed -n <行>","result":"設計規定自動規則只能判錯、sources 每段必須完全等於可見 Chunk、模型實收使用本輪 UUID 對照；scan_model_packet 逐段核對 source_not_visible，並把其餘欄位扣除固定文字後掃描；score_citations 缺判定時拋出例外，只計入非錯誤主張且通過前置條件的引用，無據或錯誤主張加入分母；idmap 由 Pipeline 匯入狀態建立並寫入 idmap_<run>.json，score 讀回使用；判定輸入、題目集合與逐題 input_sha256 不符時中止；citation 為 None 時 citation_accuracy.pass=false，pending 非空也不判 PASS"},{"ref":"E7","kind":"RUN","method":"scan","paths":["docs/reviews/m2-04-d"],"command":"gitleaks git --no-banner --redact --log-opts=934e535c9bb5bfd49fff1ab9123333da11c107e0..3f3e3f7739695ce8e8abc517d7229ee615900c8c .","exit_code":0,"result":"1 commits scanned, ~104.19 KB, no leaks found","environment":"Windows 11 Pro 10.0.26300 Git Bash; gitleaks 8.30.1; repo 唯讀"}],"opened":[],"verified":[{"id":"m2-04-d-D32","evidence":["E1","E3","E4","E5","E6"]},{"id":"m2-04-d-D33","evidence":["E3","E4","E5","E6"]}],"reopened":[],"withdrawn":[],"concerns":[],"conditions":[],"expanded":["apps/api/tests/m2_04_d_scoring.py:322-350、419-448","scripts/testing/run_m2_04_d_eval.py:257-258、565-601","apps/api/tests/m2_04_d_pipeline.py:538-541","docs/development/M2-04-D-DESIGN.md:93-97、109、125"],"expansion_reason":"差異只有審查檔；D32／D33 的修正在既有 commit，必須讀 head 的實作與設計才能驗證","escalate":null,"not_run":["真實環境 D1／D2／D3 重跑：本輪沒有程式變更，屬測試角色職責","D02、D08、D09、D10、D12、D17～D20、D25 重驗：主代理指示已經 VERIFIED 的缺陷不列入","D34 判定：依指示交由使用者決定","唯讀限制的強制證據：執行環境沒有提供"]}
```

FINAL: PASS P0=0 P1=0 P2=0 P3=0 HEAD=3f3e3f773969 REVIEW=R28 報告=畫面
