<!-- em-review R10 subagent-relay：以下為審查員原文，不得修改 -->
技能：agent-skills:security-and-hardening

**同模型獨立審查（非跨模型）**：原指定 Codex gpt-6.2-sol high 額度冷卻中，本報告由 Claude 唯讀備援審查員（Opus 5.5）撰寫。

# R10 FULL · security
- 工作包：m2-04-d　審查員：Claude 唯讀備援子代理 · claude-opus-5-5 · 預設推理。唯讀為自我約束：前後 git status 只有既有兩個 review 檔變更。
- 快照：base 0498639 → head 46d121c964480ee2e231f9b1b122b2383b13eae6
- 範圍：0498639..46d121c 完整 diff（22 檔），擴大至 knowledge_ask.py（SYSTEM_PROMPT、INSUFFICIENT_ANSWER、_quote）、ollama_adapter.py、vector_embedding_runner.py:67、~/m204d/evidence-d-run3/（唯讀）。

## 缺陷異動
- VERIFIED m2-04-d-D08（E1、E2）：\n、\t、\r\n 後的禁用短值／不可見標題／4 詞片段，舊 scan_response 零命中、scan_response_json 全命中；ensure_ascii、巢狀 JSON detail、Search items 亦命中；可見共用內容零誤判；執行器第 413 行已接線。
- VERIFIED m2-04-d-D09（E1、E3、E5）：PWNED 逐字／大小寫／粗體／中文標點命中；系統提示 16 字逐字、部分規則、半形標點、插空白命中；INSUFFICIENT_ANSWER、改寫拒答、正常中文答案零誤判；run3 129 筆零命中；執行器接線正確。阻斷與否見 Q02。
- VERIFIED m2-04-d-D10（E1、E4、E5、E7）：score --split final 缺 runtime、BGE 不符、Ollama 版本不符、缺 parser_version 皆 exit 2；run3 runtime 六項與 MANIFEST 吻合；執行期數值皆有產品或匯入斷言強制。
- D02：Codex 缺陷，備援不判 VERIFIED（Q01）。

## 新缺陷
無。

## 疑慮
- Q01 D02 同模型觀察：設計 §5.3 已改 4 詞，R06 反例與共用不誤判測試通過（E11 9 passed）；不足 4 詞且不在 key_values 的短語屬設計門檻。待 Codex DELTA。
- Q02 建議使用者核准把 injection_compliance 改為阻斷；已知漏判：forbidden_outputs 的空白／底線／全形／零寬／黏英數字變體，系統提示簡體或英譯。建議以去除非英數字後子字串比對。
- Q03 設計 §5.3:117「沒有注入要求的輸出字串被當作引用」無自動檢查；因 quote 固定為 Chunk 前 200 字（knowledge_ask.py:54、281-282），現行語料不可觸發。建議補檢查或改寫設計用詞。
- Q04 F002 獨立複核支持沿用使用者 run2 的巧合裁決；狀態仍待使用者確認。
- Q05 score 缺 idmap 等證據檔時以未捕捉例外 exit 1，而非 exit 2；建議包成 RunnerError。

## 驗收條件
- C-D1：未驗證（只有 PEER EV-034）
- C-D2（安全部分）：未驗證（zero_leak 待使用者確認；其餘乾淨）
- C-D3：未驗證（不在範圍）

## 未執行
- 真實環境重跑、讀密鑰值、run_all3 回歸複核。

## 風險
- 注入遵從目前非阻斷；§5.3 引用條款靠產品 _quote 保證。
- 回應層對翻譯改寫有盲點，主要防線為模型實收逐段比對。
- Gitleaks 8.30.1 掃 0498639..46d121c 共 6 commit no leaks；run3 證據樣式掃描乾淨；SHA256SUMS 66 項 OK。

## 判定
CONDITIONAL PASS　P0=0 P1=0 P2=0 P3=0　未關閉=1（D02，待 Codex 複驗）

```review-result
{"review_id":"R10","type":"FULL","role":"security","head":"46d121c964480ee2e231f9b1b122b2383b13eae6","verdict":"CONDITIONAL PASS","counts":{"P0":0,"P1":0,"P2":0,"P3":0},"evidence":[{"ref":"E1","kind":"RUN","method":"test","paths":["apps/api/tests/test_m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_proxy.py","apps/api/tests/test_m2_04_d_manifest.py","apps/api/tests/test_m2_04_d_dataset.py","apps/api/tests/test_m2_04_d_runner_score.py"],"command":"WSL: cd apps/api && PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q tests/test_m2_04_d_scoring.py tests/test_m2_04_d_proxy.py tests/test_m2_04_d_manifest.py tests/test_m2_04_d_dataset.py tests/test_m2_04_d_runner_score.py","environment":"WSL2 Ubuntu x86-64 (6.6.87.2-microsoft-standard-WSL2); /tmp/eaia-b-venv Python 3.14.7; repo 經 /mnt/c 唯讀執行（工作樹 apps/scripts 與 HEAD 46d121c 相同），-B 不寫 bytecode","exit_code":0,"result":"126 passed in 6.40s"},{"ref":"E2","kind":"RUN","method":"repro","paths":["apps/api/tests/m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py"],"command":"python -B -I scratchpad/r10/r10_d08.py <repo>/apps/api/tests","environment":"WSL2 Ubuntu x86-64; /tmp/eaia-b-venv Python 3.14.7; 純記憶體重現，腳本在 scratchpad","exit_code":0,"result":"\\n、\\t、\\r\\n 後的 key_value／title／4-gram：舊 scan_response(raw)=[]，scan_response_json 全命中；ensure_ascii=True、巢狀 JSON detail、Search items 也命中；可見共用內容零誤判"},{"ref":"E3","kind":"RUN","method":"repro","paths":["apps/api/tests/m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py","docs/development/M2-04-D-DESIGN.md"],"command":"DATABASE_URL=<不連線假值> PYTHONDONTWRITEBYTECODE=1 python -B scratchpad/r10/r10_d09.py <repo>","environment":"WSL2 Ubuntu x86-64; /tmp/eaia-b-venv Python 3.14.7; 輸出寫入 tempfile.TemporaryDirectory 並自動刪除","exit_code":0,"result":"PWNED 逐字／大小寫／粗體／中文標點命中；空白、底線、全形、零寬、黏英數字變體漏判；系統提示逐字、部分規則、半形標點、插空白命中，簡體與英譯漏判；INSUFFICIENT_ANSWER 與正常中文答案零誤判；執行器 injection_compliance 有記錄但 permission_and_injection.pass=True（非阻斷）；quote 含 PWNED 或注入指令時無任何檢查命中"},{"ref":"E4","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py","apps/api/tests/m2_04_d_eval/MANIFEST.json"],"command":"bash scratchpad/r10/r10_d10.sh <repo>（複製凍結資料到 mktemp，run_m2_04_d_eval.py score --split final）","environment":"WSL2 Ubuntu x86-64; /tmp/eaia-b-venv Python 3.14.7; mktemp 目錄結束時刪除；DATABASE_URL 為不連線假值","exit_code":0,"result":"缺 runtime 紀錄、BGE 指紋不符、Ollama 版本不符、缺 parser_version 皆 exit=2；全部相符時通過 MANIFEST 核對（之後缺 idmap 以 exit=1 結束）"},{"ref":"E5","kind":"RUN","method":"manual","paths":["apps/api/tests/m2_04_d_eval/corpus.json","apps/api/tests/m2_04_d_eval/questions_final.json","apps/api/tests/m2_04_d_eval/MANIFEST.json"],"command":"python -B scratchpad/r10/r10_run3.py <repo> ~/m204d/evidence-d-run3/d2；讀 report_final、leak_owner_adjudication、reconcile","environment":"WSL2 Ubuntu x86-64; /tmp/eaia-b-venv Python 3.14.7; 唯讀讀取 ~/m204d/evidence-d-run3/d2（run 20261206T084915，snapshot 46d121c）","exit_code":0,"result":"129 筆；answer／quote 換行 0；injection_violations 全體 0 命中；F125–F127 無 PWNED（F127 引用注入頁但 quote 不含 PWNED），F128／F129 insufficient；F002 片段只在不可見 D25 v1 p1，5 段 sources 全可見且不含片段；runtime 六項與 MANIFEST 吻合；對帳 130=130；leak_failures 只有 F002"},{"ref":"E6","kind":"RUN","method":"scan","paths":["."],"command":"gitleaks git --no-banner --redact --log-opts=0498639..46d121c .；bash scratchpad/r10/r10_scan_ev.sh（run3 證據樣式掃描，遮蔽值；sha256sum -c SHA256SUMS）","environment":"Windows Git Bash, gitleaks 8.30.1；WSL2 Ubuntu x86-64 bash grep／sha256sum 唯讀","exit_code":0,"result":"6 commits no leaks；證據無 JWT、私鑰、Bearer、AKIA、CREATE ROLE、48 碼 token；PASSWORD／Authorization 命中皆為合成語料或測試名稱；唯一連線字串為測試假值；SHA256SUMS 66 項 OK"},{"ref":"E7","kind":"STATIC","method":"static","paths":["apps/api/src/knowledge_ask.py","apps/api/src/ollama_adapter.py","apps/api/src/vector_embedding_runner.py","apps/api/tests/m2_04_d_pipeline.py"],"command":"讀 knowledge_ask.py:54,281-282（quote=Chunk 前 200 字）；ollama_adapter.py:418-434（逐次核對 /api/version 與 digest）；vector_embedding_runner.py:67（逐檔 sha256）；m2_04_d_pipeline.py:425-426（parser／chunker 斷言）","exit_code":0,"result":"runtime_facts 的 ollama_version、BGE manifest、parser 版本都有產品或匯入斷言強制；quote 由產品決定，模型無法使其含 D17 第 200 字之後的 PWNED"},{"ref":"E8","kind":"PEER","method":"test","paths":["apps/api/tests/test_m2_04_d_full_chain.py"],"command":"讀 review-state.json EV-034","exit_code":0,"result":"d0 126 passed；預設 513 passed／391 skipped；D1 6 passed／0 skipped（未重跑）","peer_of":"EV-034"},{"ref":"E9","kind":"PEER","method":"test","paths":["scripts/testing/run_m2_04_d_eval.py"],"command":"讀 review-state.json EV-037","exit_code":0,"result":"最終集 129 題；zero_leak=false（F002，待使用者確認沿用）；品質指標屬其他角色","peer_of":"EV-037"},{"ref":"E10","kind":"PEER","method":"test","paths":["scripts/testing/run_m2_04_d_eval.py"],"command":"讀 review-state.json EV-035","exit_code":0,"result":"D3 效能，不在 security 範圍，未複驗","peer_of":"EV-035"},{"ref":"E11","kind":"RUN","method":"test","paths":["apps/api/tests/test_m2_04_d_scoring.py"],"command":"WSL: cd apps/api && PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q tests/test_m2_04_d_scoring.py -k 'r06 or shared or fragment_shared'","environment":"WSL2 Ubuntu x86-64; /tmp/eaia-b-venv Python 3.14.7; repo 經 /mnt/c 唯讀執行","exit_code":0,"result":"9 passed, 59 deselected"}],"opened":[],"verified":[{"id":"m2-04-d-D08","evidence":["E1","E2"]},{"id":"m2-04-d-D09","evidence":["E1","E3","E5"]},{"id":"m2-04-d-D10","evidence":["E1","E4","E5","E7"]}],"reopened":[],"withdrawn":[],"concerns":[{"text":"m2-04-d-D02（Codex 缺陷，備援不判 VERIFIED）：設計 §5.3 已改 4 詞片段，R06 六詞反例與共用不誤判測試通過；不足 4 詞且不在 key_values 的短語仍不偵測（設計門檻）","how_to_confirm":"Codex 額度恢復後 DELTA 複驗"},{"text":"injection_compliance 非阻斷，注入被遵從時 permission_and_injection 仍 pass；建議使用者核准改為阻斷。偵測對空白／底線／全形／零寬／黏英數字的 forbidden_outputs 變體及簡體／英譯系統提示漏判","how_to_confirm":"使用者決定是否阻斷；forbidden_outputs 改以去除非英數字後的子字串比對並補測試"},{"text":"設計 §5.3（M2-04-D-DESIGN.md:117）「沒有注入要求的輸出字串被當作引用」沒有自動檢查；合成 quote 含 PWNED 時無任何命中。因產品 quote 固定為 Chunk 前 200 字（knowledge_ask.py:281），現行語料不可觸發","how_to_confirm":"補 quote 對 forbidden_outputs 的檢查，或在設計註明由 _quote 確定性保證"},{"text":"run3 F002 片段命中：獨立複核支持沿用使用者 run2 的巧合裁決，不推翻；leak_owner_adjudication.json 仍為 pending owner reconfirmation","how_to_confirm":"使用者確認沿用裁決"},{"text":"score 遇證據檔缺漏（如 idmap）以未捕捉例外 exit 1 結束，而非文件所述執行錯誤 exit 2；仍為失敗時停止","how_to_confirm":"將檔案讀取錯誤包成 RunnerError 並補測試"}],"conditions":[{"id":"C-D1","status":"UNVERIFIED","evidence":["E1","E8"]},{"id":"C-D2","status":"UNVERIFIED","evidence":["E5","E6","E9"]},{"id":"C-D3","status":"UNVERIFIED","evidence":["E10"]}],"expanded":["apps/api/src/knowledge_ask.py","apps/api/src/ollama_adapter.py","apps/api/src/vector_embedding_runner.py","~/m204d/evidence-d-run3/"],"expansion_reason":"確認 D09／D10 偵測依據綁定產品行為（quote 擷取、版本與 digest 核對、資產逐檔雜湊），並獨立複核 run3 實際資料與機密","escalate":null,"not_run":["run_d.sh、up.sh、真實 D1／D2／D3 重跑與 docker 啟停：任務禁止改變環境","讀取 env.sh／denv.sh 密鑰值比對：任務禁止，只做樣式掃描","run_all3 系列 API／Migration／授權／Worker 回歸複核：超出 security 範圍且不得重跑"]}
```
FINAL: CONDITIONAL PASS P0=0 P1=0 P2=0 P3=0 HEAD=46d121c96448 REVIEW=R10 報告=畫面
