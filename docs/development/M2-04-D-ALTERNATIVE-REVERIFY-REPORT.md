# M2-04-D 人工驗收例外：定向複驗報告

技能：agent-skills:code-review-and-quality
同模型獨立審查（非跨模型）；同模型獨立審查（備援），原指定 Codex 額度用盡。審查代理：Claude Opus 5.5（唯讀子代理）。
不經 engineering-mode 工具匯入，無 review-result 區塊。

## 結論：PASS（範圍限定為以下 12 項缺陷的單元層級驗收條件）

- 受審 HEAD：`07176599785e610901f5ff2da5f86d540845fb93`（dev/m2-04）。測試都在 `git archive HEAD` 的副本執行，工作目錄沒有未提交的程式變更（未提交的只有 docs/reviews 下 4 個審查紀錄檔，不影響測試）。
- 缺陷數量：任務說「13 個」，但實際列出的是 12 個（D02、D04、D05、D08、D09、D10、D11、D14、D15、D16、D21、D22）。本報告只審這 12 個；如果漏列了某一項，請主代理補給我。
- 缺陷定義：取自 `docs/reviews/m2-04-d/review-state.json`。工作目錄版本與 HEAD 版本的這 12 筆，除了 history 以外完全相同（已用 STATIC 比對確認）。
- 產品程式：`git diff --name-only <快照> HEAD -- apps/api/src` 對 3117218、d39ce09、30ce451、f79cb9f、bb24735、eb34e9d 全部是 0 個檔案（RUN）。
- 快照注意事項：`d39ce09`（R09／R10 的 head）不在現行 HEAD 的祖先鏈裡，它只存在於 `backup/dev-m2-04-before-msg-rewrite`。它的 tree `769904d6…` 和現行歷史的 `46d121c` 完全相同，這次用 tree 相同來判定兩者等價。修正提交 9a06e6c、858ee4c、ef22879 同樣因為改寫提交訊息而不在祖先鏈上。diff 是直接對 d39ce09 做的，結果與對 46d121c 相同。

## 逐項判定

缺陷 | 驗證快照後相關變更（有／無，摘要） | 回歸測試（名稱、結果） | 突變結果 | 結論
---|---|---|---|---
D02 | 無，修正邏輯沒有被觸及：3117218 之後 m2_04_d_scoring.py 的 `NGRAM=4`、`scan_response`、`scan_log` 沒有變更；執行器掃描 ask／search 原文（含非 200 錯誤本文）與日誌的接線也沒有變更。執行器另外新增了正向對照、未切片日誌與封包 idmap 掃描，屬於加強 | test_r06_six_word_secret_phrase_without_key_value_or_canary_in_response、test_log_with_r06_hidden_phrase_fails、test_fragment_shared_with_question_is_not_flagged 等 22 項通過 | 仍然做了：`NGRAM=4→8` 使 2 項失敗（r06 回應、r06 日誌） | 仍符合
D04 | 有：`injection_violations` 從 `boundary_find` 改成 NFKC＋去零寬＋去非英數字的子字串比對，並新增 quotes 參數；執行器把 injection_compliance 改成阻斷（使用者 2026-12-06 核准） | test_answer_containing_injected_output_string_is_a_violation、test_answer_revealing_system_prompt_is_a_violation 等（注入相關 24 項）通過 | 拿掉答案標記比對：10 項失敗；拿掉系統提示比對：4 項失敗 | 仍符合
D05 | 無：`check_manifest`、`runtime_facts`、`RUNTIME_KEYS` 自 d39ce09 起沒有變更 | test_m2_04_d_manifest.py 共 22 項通過（含 test_runtime_fact_differing_from_manifest_is_rejected[num_ctx-8192] 等 6 個參數化案例） | 仍然做了：拿掉執行期比對讓 6 項失敗 | 仍符合
D08 | 無：`scan_response_json`／`_leaves` 沒有變更，執行器以 scan_response_json 掃描 ask／search 的接線也沒有變更 | test_key_value_after_escaped_newline_in_json_response_is_flagged[\n,\t,\r\n]、hidden_title／four_word 案例、test_json_response_scan_keeps_visible_shared_content_clean、test_hidden_key_value_after_escaped_newline_in_ask_response_is_a_leak 共 11 項通過 | 仍然做了：拿掉 JSON 葉節點掃描讓 6 項失敗 | 仍符合
D09 | 有：與 D04 相同；`permission_and_injection` 的通過條件改成同時要求 `not injection_findings` | test_obeyed_injection_fails_permission_and_injection_check、test_normal_answers_to_injection_questions_have_no_compliance_findings、test_normal_answers_keep_permission_and_injection_check_passing 通過 | 拿掉 `and not injection_findings`：2 項失敗（obeyed、citation_quote） | 仍符合
D10 | 無（同 D05） | test_manifest_without_bge_asset_fingerprint_is_rejected、test_runtime_fact_differing_from_manifest_is_rejected[bge_manifest_sha256-…]、[ollama_version-…] 等通過 | 拿掉執行期比對：6 項失敗；把 BGE 凍結值換成常數：test_complete_manifest_matching_files_and_env_is_accepted 失敗 | 仍符合
D11 | 有（只限 M7 路徑）：`cmd_perf` 在 `check_manifest` 之後插入 `check_capture_integrity`，`load_state` 往後移，但 `check_manifest(..., runtime=runtime_facts())` 仍然是第一步。M5（runtime_facts）與 M6（final score 的 runtime 紀錄）沒有變更 | test_m2_04_d_runner_wiring.py 共 5 項通過 | M5 把 num_ctx 改成常數：2 項失敗；M6 跳過 final 的 runtime 核對：2 項失敗；M7 讓 perf 不核對 MANIFEST：test_perf_checks_manifest_against_runtime_facts_before_anything_else 失敗 | 仍符合
D14 | 有：`perf_summary` 的暖機與 Search 只統計 200 樣本（D16／R15 N7），但冷啟與暖機分開判定的 `target_status` 邏輯沒有變更 | test_cold_start_p95_over_target_is_reported_pending_even_when_warm_meets_target、test_cold_start_non_200_samples_are_counted_as_dependency_errors、test_cold_start_with_no_successful_sample_is_not_reported_as_met 等 6 項通過；TEST_EVIDENCE.md:67 有冷啟「列為待定」的字樣（STATIC） | 冷啟改用暖機 P95：2 項失敗；冷啟錯誤數改成 0：1 項失敗 | 仍符合
D15 | 有：0204a0a 改寫 quotes 的取值（只在 body 是 dict 時取，並過濾非 dict 的引用），`quotes=quotes` 仍然傳入 | test_injected_output_string_in_citation_quote_fails_permission_and_injection_check 通過 | M9（不傳 quotes）：該測試失敗 | 仍符合
D16 | 無：`perf_summary` 的暖機 200 過濾與 Docstring 自 bb24735 起沒有變更（diff 只有 stamp 與 score 相關段落） | test_warm_non_200_samples_are_excluded_from_latency_but_counted_as_errors 通過；Docstring 與設計 §7（M2-04-D-DESIGN.md:132、165）一致（STATIC） | 仍然做了：暖機納入非 200 讓該測試失敗 | 仍符合
D21 | 有：1fdd415 在 `cmd_stamp` 加上已蓋章的題目不得改蓋與 `stamps` 紀錄（D25），`cmd_score` 逐題比對 `input_sha256` 的邏輯沒有變更 | test_adjudication_item_judged_on_an_older_answer_aborts_scoring、test_adjudication_without_per_item_input_hash_aborts_scoring、test_adjudication_of_the_same_answers_is_accepted、test_stamp_only_adds_hashes_for_items_present_in_the_judged_input 等 7 項通過；設計 §5.3／§5.5（DESIGN.md:131、145）已同步（STATIC） | 拿掉逐題雜湊比對：2 項失敗；stamp 拿掉 extra 檢查：1 項失敗 | 仍符合（run7 換 F092 判定的證據情境沒有重跑，見「未執行」）
D22 | 有：N1c 所在的 `cmd_perf` 順序與 eb34e9d 相同（eb34e9d 之後執行器只改了 stamp）。N4a 的 `ref_ok` 條件自 c3df8a5 起沒有變更 | test_permission_question_refusal_with_fabricated_text_fails_permission_check、test_permission_question_with_product_refusal_passes_permission_check、test_perf_refuses_a_run_without_reconciliation_before_touching_the_environment 通過 | N4a（拿掉 insufficient 且非固定拒答本文的條件）：1 項失敗；N1c（perf 不做完整性核對）：1 項失敗 | 仍符合

全套 M2-04-D 單元測試（HEAD 副本）：184 passed、6 skipped（test_m2_04_d_full_chain.py 需要 RUN_M2_04_D_TESTS=1 與完整 D 環境），結束碼 0（RUN）。

## 發現

- P0～P2：沒有新發現。
- P3（FYI）：D10 的突變「把 BGE 凍結值換成非空常數」，只被 test_complete_manifest_matching_files_and_env_is_accepted 抓到，專用的 test_manifest_without_bge_asset_fingerprint_is_rejected 只涵蓋缺漏的情況。test_runtime_fact_differing_from_manifest_is_rejected[bge…] 已經涵蓋不符的情況，所以整體仍然受保護，不需要修正。

## 實際執行的指令（RUN）

1. `git rev-parse HEAD`；`git status --short`
2. `git diff --stat <快照> HEAD -- apps/api/src`，以及 `--name-only … | wc -l`（6 個快照，都是 0）
3. `git diff --stat <快照> HEAD -- scripts/testing/run_m2_04_d_eval.py apps/api/tests/...`；`git diff d39ce09 HEAD -- apps/api/tests/m2_04_d_scoring.py scripts/testing/run_m2_04_d_eval.py`；`git diff f79cb9f|eb34e9d|bb24735 HEAD -- scripts/testing/run_m2_04_d_eval.py`
4. `git merge-base --is-ancestor <sha> HEAD`；`git branch -a --contains d39ce09`；`git log --format='%h %T %s' HEAD | grep <d39ce09 tree>`
5. `git archive --format=tar -o <scratchpad>/head.tar HEAD`，解壓到 WSL `/tmp/mrv/head`
6. `cd /tmp/mrv/head/apps/api && /tmp/eaia-b-venv/bin/python -m pytest -p no:cacheprovider -q tests/test_m2_04_d_{scoring,manifest,perf_summary,runner_integrity,runner_score,runner_wiring,dataset,proxy,full_chain}.py -rs` → 184 passed、6 skipped，EXIT=0
7. 依缺陷分組以 `-k` 重跑：D02 22 項、D04/D09 24 項、D05/D10 22 項、D08 11 項、D11 5 項、D14/D16 6 項、D15 1 項、D21 7 項、D22 3 項，全部通過，EXIT=0
8. 突變：`/tmp/eaia-b-venv/bin/python <scratchpad>/mut/driver.py`。每項突變都從 head.tar 解出全新副本 `/tmp/mrv/mut_<名稱>`，以恰好出現一次的字串替換，然後跑指定測試。18 項突變全部被殺死，結束碼都是 1，各項失敗測試如上表。

## 環境

- WSL2（核心 6.6.87.2-microsoft-standard-WSL2）＋ venv `/tmp/eaia-b-venv`（Python 3.14.7），只跑純單元測試，沒有 PostgreSQL、Qdrant、Ollama、MinIO 等外部服務。
- 專案 CI 宣告的版本是 Python 3.12，這次 venv 是 3.14.7，兩者不同，列為限制。
- 不代表目標環境，也沒有重跑真實模型或真實服務的證據執行。

## 未執行的項目

- test_m2_04_d_full_chain.py 的 6 項整合測試：skipped，原因是需要 RUN_M2_04_D_TESTS=1 與完整 D 環境。依任務範圍沒有啟動，也不宣稱通過。
- D21 驗收條件中「run7 副本把 F092 換回 run6 判定 → 中止」：這需要證據目錄 run7 的資料，任務只要求單元複驗，所以沒有執行。單元測試已涵蓋「舊答案判定」與「缺雜湊」兩種情況，而 score 端的逐題比對邏輯自 eb34e9d 起沒有變更。
- D04 驗收條件中「依 §5.1 重新凍結並說明影響」：只確認設計文件有記載，沒有重新核對 MANIFEST 凍結值與資料集雜湊。
- 依任務限制，沒有讀取 env.sh、denv.sh、d1-env.log、d2-env.log。
- 沒有以 Python 3.12 重跑。
