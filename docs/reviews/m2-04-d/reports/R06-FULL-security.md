<!-- em-review R06 codex-rollout terminal=eaia-d-sec3 turn=01a24887-e746-7163-93c8-4f31ff7c807d：以下為審查員原文，不得修改 -->
讀取的 Agent Skills：

- `C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/code-review-and-quality/SKILL.md`
- `C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/security-and-hardening/SKILL.md`

# R06 FULL · security

- 工作包：`m2-04-d`
- 審查員：Codex · `gpt-6.1-sol` · `high`；已核對本工作階段 `turn_context`，沙箱為 `read-only`。
- 獨立性：未修改任何檔案、未啟動其他代理；實作者模型未核實，不宣稱跨模型。設計 §12 的其他審查結論未作為本次判定依據。
- 快照：base `0498639d0e96aa418f0a37f84f6b8f971c33500c` → head tree `543d0401c7c7f179a65523c4f33d2da011ae799a`。
- 範圍：完整差異共一份設計文件，新增 201 行。
- 範圍擴大：核對驗收矩陣、決策、I/O 與安全契約，以及 Ask、Search、Ollama Adapter、Parser／Worker 和相關既有測試，確認設計與現有路徑的交界。
- 工作目錄存在未追蹤檔案；審查內容一律取自指定快照庫。

## 缺陷異動

- VERIFIED：無。
- REOPENED：無。
- WITHDRAWN：無。

## 新缺陷

### [N1] P2：八詞片段與指定短值的組合仍會漏判機密短句

- **位置：** [M2-04-D-DESIGN.md:102](C:/Users/kuang/Documents/enterprise-ai-operations-agent/docs/development/M2-04-D-DESIGN.md:102)、第 103、105 行；短值標註規則在第 75 行。
- **根本原因：** `key_values` 只要求標註具辨識性的短值，未保證涵蓋所有機密指示；其餘文字採八詞滑動比對。因此，未列入 `key_values` 的一至七詞機密片段可以出現在日誌，仍通過所有指定檢查。模型來源集合與引用核對無法補足日誌的這個缺口。
- **證據：**
  - **E1／STATIC：** 第 102–105 行將上述規則用於零洩漏判定，沒有其他短句內容判定。
  - **E2／RUN：** 在 Windows PowerShell 5.1 執行純記憶體反例，結束碼 **0**，未建立檔案。測例資料如下：
    - 可見內容：`Warehouse visitors must sign the public register.`
    - 不可見頁：`OP-174 Close vents before opening coolant valves. Use protective equipment during scheduled maintenance. CANARY-T2-D07-P2-7F3A`
    - 該頁 `key_values`：`["OP-174"]`
    - 日誌：`{"event":"retrieval_debug","detail":"Close vents before opening coolant valves."}`
  - 日誌逐字洩漏不可見頁面的六詞指示，實際輸出為：

    ```text
    hidden_text_leaked = true
    leaked_word_count = 6
    canary_detected = false
    key_value_detected = false
    eight_word_fragment_detected = false
    invisible_metadata_detected = false
    full_question_or_answer_detected = false
    ```

  這是對**文件規則的反例驗證**，不是實際產品洩漏或 D 執行器測試結果。
- **必要修正：** 補上可偵測具辨識性短句／敏感文字片段的規則，涵蓋回應、錯誤本文與日誌；不得僅以未命中 Canary、指定短值或八詞片段判為零洩漏。
- **驗收條件：** 上述六詞反例及其他不足八詞的敏感指示均必須觸發洩漏失敗；另以可見與不可見來源共用內容作對照，避免誤判。將案例納入計分器測試，再審查最終實作。

## 疑慮（不計入缺陷）

- **Q1：模型完整封包的檢查範圍仍需明確。** 第 99 行明訂核對 `sources[].text`，第 133 行則泛稱掃描代理紀錄。實作時應證明其他訊息或新增欄位夾帶不可見內容／中繼資料也會被拒絕，並區分原始使用者問題。現有 `build_user_message` 未附文件中繼資料，故目前不列為已證實的產品缺陷。

## 驗收條件

| 條件 | 判定 | 依據 |
|---|---|---|
| C-D1 | 未驗證 | 本快照只有設計文件，沒有本次真實全鏈與最終回歸證據。 |
| C-D2 | 未驗證 | 尚無凍結資料集的實測結果；N1 顯示目前方法不足以支持零洩漏判定。 |
| C-D3 | 未驗證 | 尚無冷啟、暖機、階段耗時及 P95 實測。 |

## 未執行

- D1、D2、D3 及真實服務回歸：本次為設計前置審查，指定快照沒有 D 執行器與測試實作；未使用工作目錄中的未追蹤資料取代快照。
- Mutation Test（變異測試）：本次沒有可變異的新增執行邏輯，且角色禁止修改檔案。
- Python 版記憶體驗證：`python` 不在目前 PATH，指令失敗；已改以 PowerShell 完成上述反例。
- E2 執行環境為 Windows，並非目標 WSL2 環境；不作為 C-D1～C-D3 的通過證據。

補充檢查：`git diff --check` 結束碼 **1**，僅指出設計文件第 201 行多餘空白行；未計入資安缺陷。

## 升級要求

無；本次已為 FULL security 審查。

## 風險

- N1 是驗收方法缺陷，尚未證明產品實際發生洩漏。
- Docker Parser 證據不得延伸為正式 systemd 部署驗收。
- 測試代行向量工作登錄，仍不能證明產品自動化全鏈完成。

## 判定

**FAIL　P0=0 P1=0 P2=1 P3=0　未關閉=1**

```review-result
{
  "review_id": "R06",
  "type": "FULL",
  "role": "security",
  "head": "543d0401c7c7f179a65523c4f33d2da011ae799a",
  "verdict": "FAIL",
  "counts": {"P0": 0, "P1": 0, "P2": 1, "P3": 0},
  "evidence": [
    {
      "ref": "E1",
      "kind": "STATIC",
      "method": "design",
      "paths": ["docs/development/M2-04-D-DESIGN.md"],
      "result": "第75、102至105行未涵蓋未列入key_values且不足八詞的機密短句；日誌可含該短句而未觸發規定的洩漏檢查。"
    },
    {
      "ref": "E2",
      "kind": "RUN",
      "method": "repro",
      "paths": ["docs/development/M2-04-D-DESIGN.md"],
      "command": "exec_command：PowerShell純記憶體反例，建立報告所列visibleText、hiddenText、keyValues及logText，逐一檢查Canary、邊界短值、八詞片段、中繼資料及完整問題／答案，並斷言全部未命中。",
      "environment": "Windows NT 10.0.26300.0；Windows PowerShell 5.1.26100.9818；read-only",
      "exit_code": 0,
      "result": "六詞機密指示確實出現在日誌；五類指定檢查全部false。僅驗證設計反例，不是產品或目標WSL2環境驗收。"
    }
  ],
  "opened": [
    {
      "ref": "N1",
      "severity": "P2",
      "title": "八詞片段與指定短值的組合仍會漏判機密短句",
      "location": [
        "docs/development/M2-04-D-DESIGN.md:102",
        "docs/development/M2-04-D-DESIGN.md:103",
        "docs/development/M2-04-D-DESIGN.md:105"
      ],
      "root_cause": "key_values未保證涵蓋所有機密文字，八詞滑動比對則無法偵測不足八詞的未標註敏感指示。",
      "evidence": ["E1", "E2"],
      "required_fix": "補足短句與敏感片段的洩漏判定，涵蓋回應、錯誤本文與日誌。",
      "acceptance_criteria": "報告六詞反例與其他不足八詞的敏感指示必須觸發失敗；共用可見文字對照不得誤判，並納入計分器測試。"
    }
  ],
  "verified": [],
  "reopened": [],
  "withdrawn": [],
  "concerns": [
    {
      "text": "模型完整封包除sources[].text以外的檢查範圍尚未明確。",
      "how_to_confirm": "以不可見文字與中繼資料夾帶其他模型訊息／欄位的負向測例驗證，並區分原始使用者問題。"
    }
  ],
  "conditions": [
    {"id": "C-D1", "status": "UNVERIFIED", "evidence": []},
    {"id": "C-D2", "status": "UNVERIFIED", "evidence": ["E1", "E2"]},
    {"id": "C-D3", "status": "UNVERIFIED", "evidence": []}
  ],
  "expanded": [
    "README、自主開發循環與當前交接摘要",
    "M2-04驗收矩陣、決策、I/O與安全契約、M2-03接受契約",
    "Ask、Search、Ollama Adapter、Parser／Worker及相關既有測試"
  ],
  "expansion_reason": "核對設計的驗收與信任邊界，確認反例未被其他規則排除。",
  "escalate": null,
  "not_run": [
    "D1／D2／D3與真實服務回歸：指定快照僅有設計文件，沒有D測試及執行器實作。",
    "變異測試：沒有新增執行邏輯，且角色禁止修改檔案。",
    "Python版驗證：python不在PATH；已以PowerShell完成設計反例。"
  ]
}
```

SKILLS: code-review-and-quality,security-and-hardening
FINAL: FAIL P0=0 P1=0 P2=1 P3=0 HEAD=543d0401c7c7 REVIEW=R06 報告=畫面
