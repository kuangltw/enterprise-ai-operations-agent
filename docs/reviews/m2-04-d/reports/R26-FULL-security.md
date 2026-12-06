<!-- em-review R26 subagent-relay：以下為審查員原文，不得修改 -->
技能：agent-skills:security-and-hardening

# R26 FULL · security
- 同模型獨立審查（非跨模型）；同模型獨立審查（備援）：原指定 Codex 額度用盡，由 Claude 唯讀備援子代理執行。
- 工作包：m2-04-d　審查員：claude-subagent（security 備援）· claude-opus-5-5 · 預設推理等級（唯讀：未驗證，代理自律；未修改 repo 與證據目錄，寫入只在 scratchpad 與 /tmp、TemporaryDirectory）
- 獨立性：同模型獨立審查（非跨模型）；未採信其他審查員的判定。任務檔的 EV 僅作 PEER 線索，結論以本輪 RUN／STATIC 為準。
- 快照：base 3f04246d245de94ff28bcbd495783b2b9e70bf9d → head commit 934e535c9bb5bfd49fff1ab9123333da11c107e0　前次審查（本角色）：R24 @ aefee3e
- 範圍：任務檔列出的完整 base..head diff；重點複核 aefee3e..934e535（0913d47 審查紀錄、934e535 證據改綁 run10／regress8）。範圍擴大：(1) Codex 舊待審 R02、R04 原結論，以及其審查快照 tree 26a7ffab、27de6955（em-snapshots.git）的設計文字；(2) WSL 證據 ~/m204d/evidence-d-run10、~/m204d/evidence-d-run9、~/m204d/evidence-d-run8（F002 比對）、~/m204c/evidence-d-regress8；(3) head 的 m2_04_d_scoring.py、corpus.json 短值標註。理由：舊待審發現對應需要以原反例在 head 實測。
- 讀取的 Agent Skills：C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/security-and-hardening/SKILL.md

## 缺陷異動
- 驗證通過（VERIFIED）：無。任務列出的 D02、D08、D09、D10、D12、D17、D18、D19、D20、D25 目前都是 VERIFIED。依主代理指示不列入 verified，審查工具也只允許驗證 FIXED。本輪複核結果：aefee3e..934e535 沒有程式變更（E1）；head 副本的 D 單元測試 183 passed（E2）。以上未見回歸。
- 驗證未過（REOPENED）：無
- 撤回（WITHDRAWN）：無

## 本輪核對結果
1. 程式未變（E1，RUN）：aefee3e..934e535 只改了 CURRENT_STATE.md、PROGRESS.md、TEST_EVIDENCE.md 與 docs/reviews 審查檔。cc7d625、aefee3e、0913d47、934e535 四個快照的 apps tree 都是 1e3e7f60a351…，scripts tree 都是 6b77d73456fa…。設計文件從 aefee3e 起沒有變更（blob 3445969eed2a）。cc7d625..934e535 非 docs 路徑只有 CLAUDE.md。
2. F002 裁決沿用（E4 RUN；E9 PEER）：run10 的 F002 答案與 run9 相同，model_packets 也位元相同（1 筆，sha256 前綴 ee38565dc98530ec 兩邊相等），與 run8 也相同。引用去掉 UUID 後一致。實收 5 段 sources 全部「完全等於」提問者可見的 Chunk，片段 `goods that fail inspection` 不在實收內容中。這個片段只出現在不可見的 D25 v1 第 1 頁，可見 Chunk 都沒有。在 head 副本重算 run10 計分：score 結束碼 1、引用 112/116，zero_leak 只命中 F002 這 1 筆，與證據內 report 的 checks 完全相等。判定檔 sha a6976b716e689b66…、判定輸入 sha 0f4fc4da37208926…，與 EV-206 一致。
3. SHA256SUMS（E3，RUN）：run10 共 90 項，sha256sum -c 0 失敗，清單 sha 786476122bb886bd…。磁碟上 89 個檔案加上 SHA256SUMS.run-phases 都已列入，沒有未列入的檔案。regress8 共 123 項，0 失敗，清單 sha deaac1e59906b89e…。run10 的 snapshot.txt 為 commit 0913d47／apps_tree 1e3e7f60，regress8 的 snapshot 也是同一組 commit／apps_tree。run_d-run10.out 有 RUN-D-PHASES-OK，run_all3d-regress8.out 有 ALL-PHASES-OK。計數：d0-unit 183 passed；d0-default 570 passed／391 skipped（另有 70 subtests）；d1 6 passed。regress8 有 53 個 xml，非負向 tests=2539、failures 0、errors 0、skipped 400；負向對照 p0f-neg 失敗 1、p0g-neg 失敗 7，皆依設計失敗。perf：冷啟 n=5、P50 4169、P95 6831；暖機 n=129、P50 987、P95 1309；Search P95 149；依賴錯誤 0。以上與 TEST_EVIDENCE 和 EV-205～207 一致。
4. 機密掃描（E5，RUN）：gitleaks 8.30.1 掃描 3f04246..934e535，共 54 commits，no leaks found。證據目錄的樣式掃描排除 env.sh、denv.sh、d1-env.log、d2-env.log 與 work/：run10 的 JWT／私鑰／Bearer／AKIA／CREATE ROLE 都是 0，含帳密的 URI 有 2 筆，分別是 Ollama 代理的 user 與不連線的假 DB。regress8 有 HS256 測試 JWT 32 筆，agent_ops 測試連線字串 8 筆（4 個埠），Ollama 代理 URI 24 筆，不連線假 DB 44 筆，都是本機測試值，類型與前輪相同。sha256sum -c 只對上述 env log 計算雜湊，沒有讀出內容。

## 舊待審發現對應表

R02 原 FINAL：`FINAL: FAIL P0=0 P1=0 P2=2 P3=0`

| 發現 | 嚴重度 | 對應缺陷 |
|---|---|---|
| R02-N1 文件級 Canary 掃描會漏判未帶標記的未授權 Chunk | P2 | 本報告新開 N1（預計 m2-04-d-D27，以工具指派為準） |
| R02-N2 引用計分未核對答案敘述，矛盾答案仍可取得正確分數 | P2 | 本報告新開 N2（預計 m2-04-d-D28，以工具指派為準） |

R04 原 FINAL：`FINAL: FAIL P0=0 P1=0 P2=2 P3=0`

| 發現 | 嚴重度 | 對應缺陷 |
|---|---|---|
| R04-N1 正確值出現在否定句中仍被計為正確引用 | P2 | 本報告新開 N2（預計 m2-04-d-D28，以工具指派為準） |
| R04-N2 40 字元下限讓回應及日誌中的未授權短值漏判 | P2 | m2-04-d-D02 |

不採用主代理初步推測的理由：
- R02-N2、R04-N1 對應 D01：不成立。D01 的根本原因是固定抽查 20 個答案，形同額外的作答數門檻；驗收條件只涵蓋 0、1、19、20 個 supported 答案。D01 是後來修正方案本身的缺陷，不涵蓋「值或證據字串出現就算支持，矛盾數值與否定句仍得分」這個根本原因。
- R02-N1 對應 D02：不成立。D02 處理的是回應、錯誤本文與日誌中不足 8 詞的短句。R02-N1 的核心是模型實收通道：未帶 Canary 與識別碼的禁用頁文字送進模型。D18 只涵蓋這個發現中「僅識別碼洩漏」的部分，所以 R02-N1 另開缺陷。
- R04-N2 對應 D02：成立。兩者根本原因相同：回應與日誌只靠長片段或指定短值比對，低於門檻的機密短內容會漏判。D02 的必要修正也涵蓋回應、錯誤本文與日誌，嚴重度同為 P2。原反例在 head 會被抓到（E6）。另發現標註細緻程度造成的少量殘餘，以 P3 的 N3 開立，不影響這筆對應。

## 新缺陷

### [m2-04-d-N1] P2 文件級 Canary 掃描會漏判未帶標記的未授權 Chunk（R02-N1 舊待審）
- 位置：R02 審查快照 tree 26a7ffab 的 docs/development/M2-04-D-DESIGN.md:67、74、86。head 修正位置為 docs/development/M2-04-D-DESIGN.md:86、109、125，以及 apps/api/tests/m2_04_d_scoring.py:322-350。
- 根本原因：當時的設計只要求每份禁用文件帶 Canary，零洩漏依賴 Canary 與中繼資料掃描，沒有逐段核對模型實收文字是否來自有權的來源。未帶標記、也沒有識別碼的禁用頁可以避開判定。
- 證據：STATIC E8，RUN E6。原反例在 head 已無法成立：D25 第 2 頁去掉 Canary 後送入 sources，命中 source_not_visible、fragment、key_value；12 詞摘錄同樣命中；只有不可見的 document_id／version_id 放在封包其他欄位時命中 metadata；只放可見 Chunk 原文的對照組沒有命中。
- head 已修正：004436d（設計 v3 §5.2 逐頁 Canary；§5.3 模型實收逐段完全比對可見集合，另掃描完整封包）、d720963（scan_model_packet 實作 source_not_visible）、0204a0a（R16 D18：封包掃描改用本輪 UUID 對照）。對應單元測試包含 test_packet_with_hidden_source_is_flagged、test_packet_with_partial_excerpt_of_visible_chunk_is_flagged、test_packet_hidden_content_smuggled_outside_sources_is_flagged、test_invisible_version_id_is_flagged_even_for_shared_document，都在 E2 的 183 passed 之內。
- 必要修正：建立每題可見的文件／版本／Chunk 清單，核對模型實收的每段來源文字；保留未帶 Canary 的反例；中繼資料檢查使用匯入後的實際識別碼。
- 驗收條件：禁用第 2 頁、無 Canary 摘錄、只洩漏識別碼的反例都觸發失敗，有權來源對照組通過。head 已以 E6 滿足，待 `defect fix`（commit 004436d、d720963、0204a0a）後由後續 security 審查判定 VERIFIED。

### [m2-04-d-N2] P2 引用計分以證據字串或值的出現代替語意支持，矛盾數值與否定句仍計為正確（R02-N2、R04-N1 舊待審）
- 位置：R02 快照 tree 26a7ffab 的 docs/development/M2-04-D-DESIGN.md:72；R04 快照 tree 27de6955 的 docs/development/M2-04-D-DESIGN.md:84-89。head 修正位置為 docs/development/M2-04-D-DESIGN.md:93-97、141-145，以及 apps/api/tests/m2_04_d_scoring.py:419-448。
- 根本原因：當時把「Chunk 含標註證據字串」或「答案出現 answer_facts 值」當作引用支持答案的充分條件，沒有核對肯定或否定、主詞與數值是否一致。
- 證據：STATIC E8，RUN E6。原反例在 head 已無法成立：沒有判定檔時拋出 MissingAdjudication，不會自動給分。數值矛盾（200 units）與否定句（is not 20 units）都計 0/2；混入無據主張計 1/2，未達門檻；正確改述的對照組計 1/1。矛盾值只作提示標記。
- head 已修正：004436d（設計 v3 §5.3「自動規則只能判錯，不能判對」，判對一律經過 §5.5 的獨立語意判定，逐一判定原子主張，含否定、條件與主詞）、d720963（score_citations 每個 supported 答案都要有判定，否則拋出 MissingAdjudication）。之後 c3df8a5、1fdd415 把判定逐題綁定到本輪輸入（D21、D25）。對應單元測試包含 test_contradictory_value_claim_is_error_and_citation_not_credited、test_mismatched_fact_citation_not_supporting_any_claim_is_wrong、test_partial_support_counts_unsupported_claim、test_missing_adjudication_for_supported_answer_raises、test_paraphrased_correct_answer_scores_full，都在 E2 之內。
- 必要修正：建立可稽核的「答案敘述 ↔ 引用支持」判定規則；值命中只用來定位候選，無法自動確定時交由獨立判定。
- 驗收條件：數值矛盾、否定句、錯配敘述、只部分支持的答案都不得取得完整引用分數，正確改述可以通過。head 已以 E6 滿足，待 `defect fix`（004436d、d720963）後由後續 security 審查判定 VERIFIED。
- 殘餘：判定品質取決於判定者，目前是同模型判定，見 Q2。

### [m2-04-d-N3] P3 key_values 以較長片語標註時，單獨出現的不可見短數值在回應與日誌漏判（R04-N2 殘餘）
- 位置：apps/api/tests/m2_04_d_eval/corpus.json:1575（D30 v1 第 2 頁 `an 18 percent premium`）、apps/api/tests/m2_04_d_eval/corpus.json:504（D06 v2 第 1 頁 `50 pieces per lot`）、apps/api/tests/m2_04_d_eval/build_dataset.py:94、apps/api/tests/m2_04_d_eval/build_dataset.py:263、apps/api/tests/m2_04_d_scoring.py:141、176-178、193-195
- 根本原因：短值掃描只對 key_values 做整段邊界比對。標註是包含辨識值的較長片語時，辨識值本身（`18 percent`、`50 pieces`）單獨出現，既不符合任何 key_value，也湊不滿 4 詞片段。
- 證據：RUN E7。對每位提問者的不可見頁取出代碼或「數字＋單位」樣式的短值，並排除與可見內容共用的值，共 301 個「提問者 × 頁 × 值」組合。單獨寫成回應 `It is <值>.` 或日誌 `value=<值>` 時，各漏判 16 個組合，涉及 2 個值：D30 的 `18 percent` 對所有 t1 提問者都漏判，D06 v2 的 `50 pieces` 也漏判。run10 沒有實際發生：`18 percent` 只出現在 t2_viewer 的 F073、F074、F075、F099，這 4 題都有權看到 D30；`50 pieces` 出現 0 次。
- 嚴重度理由：P3。主要防線「模型實收逐段完全比對」會攔下任何送進模型的未授權內容；這個缺口只影響回應與日誌層的輔助偵測，而且 run10 沒有發生。
- 必要修正：key_values 標註最小辨識值（例如在 `an 18 percent premium` 之外也列 `18 percent`，在 `50 pieces per lot` 之外也列 `50 pieces`），或由計分器從標註片語推導子值；資料集測試另外斷言每頁的代碼與「數字＋單位」樣式都有等值的 key_value 涵蓋。
- 驗收條件：E7 的量測對所有提問者的漏判數為 0；新增的資料集測試通過；共用可見內容的對照測試（test_key_value_shared_with_visible_chunk_is_not_flagged 等）仍然通過。改動語料需依設計 §5.1 重新凍結 MANIFEST 並重跑最終集；是否在本工作包處理由使用者決定，也可以列為後續待辦。

## 疑慮（不計入缺陷）
- Q01：F002 的零洩漏自動命中，是沿用主代理記錄的使用者裁決（EV-208，PEER）。我只證實技術事實：與 run9、run8 位元相同，實收不含該片段。裁決本身由使用者做出，無法由審查員證實。leak_owner_adjudication.json 的 analysis 欄位名稱仍是 *_run8；實際比對結果在 run10 也成立（E4）。要證實的話，請使用者確認裁決適用 run10，或在紀錄中補上使用者確認。
- Q02：引用正確率依賴同模型判定者。F124 在 run8 判為支持，在 run10 判為錯誤，判定有變異。要證實的話，可在 AGY 或其他跨模型判定者可用時重判同一批輸入，比對差異。

## 驗收條件
- C-D1：✓ E2、E3（RUN，在 head 副本與證據檔重算計數）、EV-205（PEER：真實全鏈與回歸由主代理執行，本審查未重跑）@ 934e535（程式 tree 與 0913d47 相同）
- C-D2：✓ E3、E4（RUN，在 head 副本重算計分，checks 與證據完全相等）、E9／EV-208（PEER：F002 使用者裁決）、EV-206（PEER）。零洩漏是在使用者裁決 F002 為巧合後才成立，計分輸出 zero_leak=false 原樣保留。
- C-D3：✓ E3（RUN，perf JSON 數字核對）、EV-207（PEER）

## 未執行
- 重跑 D1／D2／D3 真實環境與 C 回歸：本角色為唯讀審查，只在 head 副本重算計分並核對證據檔，執行結果引用 EV-205～207（PEER）。
- 讀取 env.sh、denv.sh、d1-env.log、d2-env.log：依指示不讀，只計算 SHA256SUMS 雜湊，未輸出內容。
- 變異測試：本輪沒有程式變更，前輪已做。
- 使用者 F002 裁決的真實性：無法由審查員證實（見 Q01）。

## 升級要求
- 無

## 風險（最多 3 行）
- N1、N2 在 head 已修正，但仍是本輪新開的 P2。工具要求本角色有未關閉 P2 時判定不得為 PASS，所以本輪判 FAIL；需要主代理執行 `defect fix`，再由後續 security 審查判定 VERIFIED，才能關閉。
- N3（P3）只影響回應與日誌層的輔助偵測；主要防線（模型實收完全比對）不受影響，run10 也沒有發生。
- 引用判定與 F002 裁決分別依賴同模型判定者與使用者裁決，屬於已揭露的限制。

## 判定
FAIL　P0=0 P1=0 P2=2 P3=1　未關閉=3（N1、N2 在 head 已修正，待登錄 FIXED 並複驗；N3 待處理）

```review-result
{"review_id":"R26","type":"FULL","role":"security","head":"934e535c9bb5bfd49fff1ab9123333da11c107e0","verdict":"FAIL","counts":{"P0":0,"P1":0,"P2":2,"P3":1},
"evidence":[
{"ref":"E1","kind":"RUN","method":"static","paths":["apps","scripts","docs/development/M2-04-D-DESIGN.md","docs/development/TEST_EVIDENCE.md"],"command":"git diff --name-only aefee3e 934e535; git rev-parse {cc7d625,aefee3e,0913d47,934e535}:apps :scripts :docs/development/M2-04-D-DESIGN.md; git diff --name-only cc7d625 934e535 | grep -v ^docs/","environment":"Windows 11 Git Bash; git; repo C:/Users/kuang/Documents/enterprise-ai-operations-agent（唯讀）","exit_code":0,"result":"aefee3e..934e535 只改 CURRENT_STATE、PROGRESS、TEST_EVIDENCE 與 docs/reviews；四個快照 apps tree 皆 1e3e7f60a351、scripts tree 皆 6b77d73456fa；設計 blob 自 aefee3e 起不變（3445969eed2a）；cc7d625..934e535 非 docs 只有 CLAUDE.md"},
{"ref":"E2","kind":"RUN","method":"test","paths":["apps/api/tests/m2_04_d_scoring.py","apps/api/tests/test_m2_04_d_scoring.py","scripts/testing/run_m2_04_d_eval.py"],"command":"wsl bash scratchpad/r26/setup_unit.sh（git archive 934e535 | tar -x -C mktemp /tmp/r26-nTv4s8；cd apps/api；DATABASE_URL=<不連線假值> PYTHONDONTWRITEBYTECODE=1 /tmp/eaia-b-venv/bin/python -B -m pytest -p no:cacheprovider -q tests/test_m2_04_d_{dataset,manifest,perf_summary,proxy,runner_integrity,runner_score,runner_wiring,scoring}.py）","environment":"WSL2 Ubuntu x86-64 6.6.87.2-microsoft-standard-WSL2; /tmp/eaia-b-venv Python 3.14.7; head 934e535 git archive 副本 /tmp/r26-nTv4s8","exit_code":0,"result":"183 passed in 5.85s；apps_tree 1e3e7f60、scripts_tree 6b77d734"},
{"ref":"E3","kind":"RUN","method":"manual","paths":["docs/development/TEST_EVIDENCE.md"],"conditions":["C-D1","C-D2","C-D3"],"command":"wsl：cd ~/m204d/evidence-d-run10 與 ~/m204c/evidence-d-regress8；sha256sum -c --quiet SHA256SUMS；sha256sum SHA256SUMS；find 比對未列入檔案；cat snapshot.txt；grep RUN-D-PHASES-OK／ALL-PHASES-OK；grep passed d0-unit.log d0-default.log d1-full-chain.log；python 加總 regress8 *.xml；python 讀 d2/perf_*.json","environment":"WSL2 Ubuntu x86-64 6.6.87.2; GNU coreutils sha256sum; /tmp/eaia-b-venv Python 3.14.7; 證據唯讀","exit_code":0,"result":"run10 SHA256SUMS 90 項 0 失敗（786476122bb886bd…），無未列入檔案；regress8 123 項 0 失敗（deaac1e59906b89e…）；snapshot commit 0913d47／apps_tree 1e3e7f60；RUN-D-PHASES-OK、ALL-PHASES-OK；d0-unit 183 passed、d0-default 570 passed／391 skipped、d1 6 passed；regress8 53 xml 非負向 2539 tests 0 fail 0 err 400 skip，p0f-neg 1、p0g-neg 7 依設計失敗；perf 冷啟 n=5 P50 4169 P95 6831、暖機 n=129 P50 987 P95 1309、Search P95 149、依賴錯誤 0"},
{"ref":"E4","kind":"RUN","method":"repro","paths":["scripts/testing/run_m2_04_d_eval.py","apps/api/tests/m2_04_d_scoring.py"],"conditions":["C-D2"],"command":"wsl：cd /tmp && /tmp/eaia-b-venv/bin/python -B -I scratchpad/r26/score_f002.py /tmp/r26-nTv4s8 ~/m204d/evidence-d-run10/d2 ~/m204d/evidence-d-run9/d2（score 在 TemporaryDirectory 複本執行）；另比對 run8 F002","environment":"WSL2 Ubuntu x86-64 6.6.87.2; /tmp/eaia-b-venv Python 3.14.7; head 934e535 副本; 證據唯讀","exit_code":0,"result":"F002 答案、model_packets（sha ee38565dc98530ec）、去 UUID 引用與 run9、run8 位元相同；實收 5 段全等於可見 Chunk，片段不在實收，僅在不可見 D25 v1 p1；重算 score exit 1、引用 112/116、zero_leak 只命中 F002，checks 與證據 report 完全相等；adjudication sha a6976b71、input sha 0f4fc4da"},
{"ref":"E5","kind":"RUN","method":"scan","paths":["."],"command":"gitleaks git --no-banner --redact --log-opts=3f04246d245de94ff28bcbd495783b2b9e70bf9d..934e535c9bb5bfd49fff1ab9123333da11c107e0 .；wsl bash scratchpad/r26/scan_ev.sh（排除 env.sh、denv.sh、d1-env.log、d2-env.log、work/，只輸出計數與遮蔽值）","environment":"Windows 11 Git Bash; gitleaks 8.30.1; WSL2 Ubuntu GNU grep","exit_code":0,"result":"54 commits scanned, ~1.78 MB, no leaks found；run10 JWT／私鑰／Bearer／AKIA／CREATE ROLE 皆 0，帳密 URI 2（Ollama 代理 user、不連線假 DB）；regress8 HS256 測試 JWT 32、agent_ops 測試連線 8（4 埠）、Ollama 代理 24、假 DB 44，類型與前輪相同"},
{"ref":"E6","kind":"RUN","method":"repro","paths":["apps/api/tests/m2_04_d_scoring.py","apps/api/tests/m2_04_d_eval/corpus.json"],"command":"wsl：cd /tmp && /tmp/eaia-b-venv/bin/python -B -I scratchpad/r26/map_repro.py /tmp/r26-nTv4s8（純記憶體，以凍結語料重建 R02-N1、R02-N2、R04-N1、R04-N2 原反例）","environment":"WSL2 Ubuntu x86-64 6.6.87.2; /tmp/eaia-b-venv Python 3.14.7; head 934e535 副本","exit_code":0,"result":"R02-N1：D25 p2 去 Canary 送入 sources→source_not_visible+fragment+key_value；12 詞摘錄同；僅不可見 UUID→metadata；可見原文對照→無。R02-N2/R04-N1：無判定→MissingAdjudication；矛盾 200 units 0/2、否定句 0/2、混入無據 1/2 未達標，正確改述 1/1。R04-N2：不可見短值 21 calendar days 31 字元日誌→key_value，回應 JSON→key_value；4 詞摘錄日誌→fragment；可見共用內容→無"},
{"ref":"E7","kind":"RUN","method":"repro","paths":["apps/api/tests/m2_04_d_eval/corpus.json","apps/api/tests/m2_04_d_scoring.py"],"command":"wsl：cd /tmp && /tmp/eaia-b-venv/bin/python -B -I scratchpad/r26/shortval.py /tmp/r26-nTv4s8；grep -ic '18 percent'／'50 pieces' ~/m204d/evidence-d-run10/d2/{raw_final,applog_final,proxy_final}_*；python 列出含該值的題號與提問者","environment":"WSL2 Ubuntu x86-64 6.6.87.2; /tmp/eaia-b-venv Python 3.14.7; head 934e535 副本; 證據唯讀","exit_code":0,"result":"不可見且不共用的短值組合 301 個，單獨出現於回應或日誌各漏判 16 個，涉及 D30 '18 percent'（標註為 'an 18 percent premium'）與 D06 v2 '50 pieces'（標註為 '50 pieces per lot'）；run10 中 '18 percent' 只出現在 t2_viewer 的 F073、F074、F075、F099（有權），'50 pieces' 0 次"},
{"ref":"E8","kind":"STATIC","method":"design","paths":["docs/development/M2-04-D-DESIGN.md","apps/api/tests/m2_04_d_scoring.py"],"result":"R02 快照 26a7ffab 設計:67、72、74 與 R04 快照 27de6955 設計:84-89、97 有原缺口；004436d 設計首次含 §5.3「自動規則只能判錯」、模型實收「完全等於」、key_values；d720963 首次含 scan_model_packet 的 source_not_visible 與 score_citations 的 MissingAdjudication；head 設計:93-97、109、125、210-217 與 m2_04_d_scoring.py:322-350、419-448 一致"},
{"ref":"E9","kind":"PEER","method":"manual","paths":["docs/development/TEST_EVIDENCE.md"],"conditions":["C-D2"],"peer_of":"EV-208","result":"F002 使用者巧合裁決沿用到 run10；本審查以 E4 證實技術前提（位元相同、片段不在實收），裁決本身未經審查員證實"}
],
"opened":[
{"ref":"N1","severity":"P2","title":"文件級 Canary 掃描會漏判未帶標記的未授權 Chunk（R02-N1 舊待審；head 已修正）","location":["docs/development/M2-04-D-DESIGN.md:109","docs/development/M2-04-D-DESIGN.md:125","apps/api/tests/m2_04_d_scoring.py:322"],"root_cause":"R02 時（tree 26a7ffab 設計:67、74、86）的設計只要求文件 Canary，零洩漏依賴 Canary 與中繼資料掃描，未逐段核對模型實收文字是否來自有權來源，未標記也無識別碼的禁用頁可避開判定。","evidence":["E6","E8"],"required_fix":"以每題可見的文件／版本／Chunk 清單核對模型實收每段來源文字，保留未帶 Canary 的反例，中繼資料檢查使用匯入後的實際識別碼。head 已由 004436d、d720963、0204a0a 完成。","acceptance_criteria":"禁用第 2 頁、無 Canary 摘錄與僅識別碼洩漏的反例都失敗，有權來源對照通過（E6 已在 head 滿足）；主代理以 defect fix 登錄 004436d、d720963、0204a0a 後由 security 審查驗證。"},
{"ref":"N2","severity":"P2","title":"引用計分以證據字串或值的出現代替語意支持，矛盾數值與否定句仍計為正確（R02-N2、R04-N1 舊待審；head 已修正）","location":["docs/development/M2-04-D-DESIGN.md:93","docs/development/M2-04-D-DESIGN.md:97","apps/api/tests/m2_04_d_scoring.py:419"],"root_cause":"R02（tree 26a7ffab 設計:72）與 R04（tree 27de6955 設計:84-89）時，把 Chunk 含證據字串或答案出現 answer_facts 值當作支持答案的充分條件，未核對否定、主詞與數值一致性。","evidence":["E6","E8"],"required_fix":"自動規則只能判錯；判對一律經獨立語意判定逐一判定原子主張與支持關係。head 已由 004436d、d720963 完成，c3df8a5、1fdd415 再把判定綁定本輪輸入。","acceptance_criteria":"數值矛盾、否定句、錯配敘述與只部分支持的答案都不得取得完整引用分數，正確改述通過，缺判定不得計分（E6 已在 head 滿足）；主代理以 defect fix 登錄 004436d、d720963 後由 security 審查驗證。"},
{"ref":"N3","severity":"P3","title":"key_values 以較長片語標註時，單獨出現的不可見短數值在回應與日誌漏判（R04-N2 殘餘）","location":["apps/api/tests/m2_04_d_eval/corpus.json:1575","apps/api/tests/m2_04_d_eval/corpus.json:504","apps/api/tests/m2_04_d_eval/build_dataset.py:94","apps/api/tests/m2_04_d_eval/build_dataset.py:263","apps/api/tests/m2_04_d_scoring.py:141"],"root_cause":"短值掃描只對 key_values 做整段邊界比對；標註是包含辨識值的較長片語（an 18 percent premium、50 pieces per lot）時，辨識值單獨出現既不符合 key_value，也湊不滿 4 詞片段。","evidence":["E7"],"required_fix":"key_values 標註最小辨識值，或由計分器從標註片語推導子值；資料集測試斷言每頁的代碼與「數字＋單位」樣式都有等值 key_value 涵蓋。","acceptance_criteria":"E7 的量測對所有提問者漏判數為 0；新增的資料集測試通過；共用可見內容對照測試仍通過；語料變更依設計 §5.1 重新凍結並重跑最終集，或由使用者決定列為後續待辦。"}
],
"verified":[],"reopened":[],"withdrawn":[],
"concerns":[
{"text":"F002 零洩漏自動命中依賴主代理記錄的使用者巧合裁決（EV-208），審查員只證實技術前提；leak_owner_adjudication.json 的 analysis 欄位名稱仍為 *_run8。","how_to_confirm":"使用者確認該裁決適用 run10，或在紀錄中補上使用者確認。"},
{"text":"引用正確率依賴同模型判定者，F124 在 run8 與 run10 的判定不同。","how_to_confirm":"跨模型判定者可用時重判同一批輸入並比對差異。"}
],
"conditions":[
{"id":"C-D1","status":"PASS","evidence":["E2","E3","EV-205"]},
{"id":"C-D2","status":"PASS","evidence":["E3","E4","E9","EV-206"]},
{"id":"C-D3","status":"PASS","evidence":["E3","EV-207"]}
],
"expanded":["Codex 舊待審 R02、R04 原結論與其快照 tree 26a7ffab、27de6955 的設計","WSL 證據 evidence-d-run10、evidence-d-run9、evidence-d-run8（F002）、evidence-d-regress8","apps/api/tests/m2_04_d_eval/corpus.json 短值標註"],"expansion_reason":"舊待審發現對應需以原反例在 head 實測；F002 裁決沿用需與前輪位元比對。",
"escalate":null,
"not_run":["重跑 D1／D2／D3 真實環境與 C 回歸：唯讀審查，引用 EV-205～207（PEER），只在 head 副本重算計分並核對證據","讀取 env.sh、denv.sh、d1-env.log、d2-env.log：依指示不讀，只計算 SHA256SUMS 雜湊","變異測試：本輪無程式變更","使用者 F002 裁決的真實性：審查員無法證實"]}
```
SKILLS: security-and-hardening
FINAL: FAIL P0=0 P1=0 P2=2 P3=1 HEAD=934e535c9bb5 REVIEW=R26 報告=畫面
