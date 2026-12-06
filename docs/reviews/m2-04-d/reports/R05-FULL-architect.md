<!-- em-review R05 codex-rollout terminal=eaia-d-arch3 turn=01a24887-d2bd-7b22-9fda-455fd104e9e3：以下為審查員原文，不得修改 -->
# R05 FULL · architect

實際讀取的技能：

- `C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/code-review-and-quality/SKILL.md`
- `C:/Users/kuang/.claude/plugins/cache/addy-agent-skills/agent-skills/0.6.19/skills/security-and-hardening/SKILL.md`
- `C:/Users/kuang/.claude/skills/engineering-mode/SKILL.md`（核對嚴重度及判定規則）

結論：**FAIL，新增 P2 一項。**

- 工作包：`m2-04-d`；審查員：Codex；執行環境設定為 `read-only`。未取得實際模型及推理等級的外部啟動證據。
- 快照：base `3f04246d245de94ff28bcbd495783b2b9e70bf9d` → head tree `543d0401c7c7f179a65523c4f33d2da011ae799a`。
- 範圍：完整差異，共一份新增設計文件、201 行。
- 範圍擴大：驗收矩陣、決策、I/O、安全契約、Parser、向量 Worker、Ask 及相關測試，核對方案能否落地。
- 獨立性：文件包含其他審查員的歷史判定，均未作為本次結論依據。
- 未修改檔案、啟動代理或執行 Git 寫入操作。

## 缺陷異動

VERIFIED：無。REOPENED：無。WITHDRAWN：無。任務未指定待驗缺陷。

## 新缺陷

### [N1] P2 固定抽查 20 個答案，額外引入最低作答數門檻

- **位置**：[M2-04-D-DESIGN.md:115](/C:/Users/kuang/Documents/enterprise-ai-operations-agent/docs/development/M2-04-D-DESIGN.md:115)；對照第 9、108 行。
- **根本原因**：獨立判定只涵蓋 `supported` 答案，卻無條件要求最終審查抽查「至少 20 個答案的判定」。方案同時明定作答率不阻斷，因此合法結果可能沒有足夠判定可抽查。
- **證據 E1（STATIC）**：100 題中，80 題可回答題的 Search 全部命中；Ask 僅 19 題回有正確引用的 `supported`，其餘正常拒答；10 題無答案全部正確拒答，權限題零洩漏。Recall@5、引用正確率、無答案拒答正確率皆可為 100%，引用分母亦非零，但只有 19 個判定，無法完成第 115 行要求。
- **證據 E2（RUN）**：Windows PowerShell 親自執行以下規則反例，結束碼 `0`；1、19 個答案時 `audit_possible=False`，20 個時為 `True`。這是設計規則驗證，並非產品測試結果。

```powershell
foreach ($supportedCount in @(1,19,20)) {
  [pscustomobject]@{
    recall_at_5 = 1.0
    citation_accuracy = 1.0
    no_answer_accuracy = 1.0
    unauthorized_leaks = 0
    supported_answers = $supportedCount
    audit_possible = ($supportedCount -ge 20)
  } | ConvertTo-Json -Compress
}
```

- **必要修正**：抽查數改為 `min(20, supported 答案數)`；不足 20 個時全數查核。全部拒答仍依既有「引用分母為零即未達標」處理。
- **驗收條件**：補上 0、1、19、20 個 `supported` 答案的邊界案例；1／19 個時能完成全部可用判定的稽核，不因抽樣數不足額外失敗。

## 疑慮（不計入缺陷）

**Q1：匯入流程須明確配置 Parser／Chunker 版本。**  
`VectorIndexWorker` 第 118–119 行預設為 `pypdf-1`／`chunker-1`；實際解析輸出為 `pypdf-7.1.0`／`page-char-v1`，Migration `0023` 第 466–470 行會核對版本一致。目前只有設計，尚不能證實實作者會沿用錯誤預設，因此不列缺陷。實作時應明確傳入版本，並以真實解析產物完成 Hybrid Build 驗證。

## 驗收條件

| 條件 | 狀態 | 依據 |
|---|---|---|
| C-D1 | 未驗證 | 本次為設計前置審查，未執行真實全鏈與回歸。 |
| C-D2 | 未驗證 | 尚無本快照的最終資料集執行結果；另有 N1。 |
| C-D3 | 未驗證 | 未執行冷啟、暖機或端到端延遲量測。 |

## 未執行

- 真實 API、PostgreSQL、MinIO、Qdrant、BGE-M3、Ollama、Migration 與 Worker 測試：本次範圍為設計審查，未以工作目錄中其他 session 的未提交內容代替指定快照。
- Mutation Test（變異測試）：差異沒有新增執行邏輯，且角色禁止寫入。
- 套件稽核與 Gitleaks：無依賴變更，未進行發布或提交。
- 實際執行 `git diff --check` 回傳 `1`，僅指出第 201 行檔尾多餘空白行；未列阻斷缺陷。

## 升級要求

無；已完成 FULL 範圍審查。

## 風險

- Docker Parser 與測試代行向量工作登錄的證據，不能擴張為正式部署或自動排程全鏈驗收。
- 本次未證明 C-D1～C-D3 通過。
- 模型／推理等級的啟動紀錄仍須由派工端核對。

## 判定

**FAIL　P0=0 P1=0 P2=1 P3=0　未關閉=1**

```review-result
{
  "review_id": "R05",
  "type": "FULL",
  "role": "architect",
  "head": "543d0401c7c7f179a65523c4f33d2da011ae799a",
  "verdict": "FAIL",
  "counts": {"P0": 0, "P1": 0, "P2": 1, "P3": 0},
  "evidence": [
    {
      "ref": "E1",
      "kind": "STATIC",
      "method": "design",
      "paths": ["docs/development/M2-04-D-DESIGN.md", "docs/development/M2-04-ACCEPTANCE.md"],
      "result": "設計第9、108行不阻斷作答率，第115行卻要求至少20個supported答案判定；19個合法答案即構成三項品質指標可全達標但無法完成稽核的反例。"
    },
    {
      "ref": "E2",
      "kind": "RUN",
      "method": "repro",
      "paths": ["docs/development/M2-04-D-DESIGN.md"],
      "environment": "Windows PowerShell；純記憶體規則反例，非WSL產品驗收",
      "command": "foreach ($supportedCount in @(1,19,20)) { [pscustomobject]@{ recall_at_5=1.0; citation_accuracy=1.0; no_answer_accuracy=1.0; unauthorized_leaks=0; supported_answers=$supportedCount; audit_possible=($supportedCount -ge 20) } | ConvertTo-Json -Compress }",
      "exit_code": 0,
      "result": "supported_answers為1、19時audit_possible=False；20時True。"
    }
  ],
  "opened": [
    {
      "ref": "N1",
      "severity": "P2",
      "title": "固定抽查20個答案，額外引入最低作答數門檻",
      "location": ["docs/development/M2-04-D-DESIGN.md:115"],
      "root_cause": "抽樣數未以上述supported答案判定的實際總數為上限，與作答率不阻斷的契約矛盾。",
      "evidence": ["E1", "E2"],
      "required_fix": "抽查min(20, supported答案數)，不足20個時全數查核；保留零引用分母失敗規則。",
      "acceptance_criteria": "涵蓋0、1、19、20個supported答案；1與19個時不因抽樣數不足額外失敗，0個仍依引用分母規則失敗。"
    }
  ],
  "verified": [],
  "reopened": [],
  "withdrawn": [],
  "concerns": [
    {
      "text": "Worker預設Parser／Chunker版本與真實PDF解析產物不同；尚無實作證明會錯用預設。",
      "how_to_confirm": "匯入流程明確配置pypdf-7.1.0與page-char-v1，並以真實解析產物完成Hybrid Build。"
    }
  ],
  "conditions": [
    {"id": "C-D1", "status": "UNVERIFIED", "evidence": []},
    {"id": "C-D2", "status": "UNVERIFIED", "evidence": []},
    {"id": "C-D3", "status": "UNVERIFIED", "evidence": []}
  ],
  "expanded": [
    "M2-04驗收矩陣、決策、I/O及安全契約",
    "Parser、向量Worker、Ask、Migration與相關測試"
  ],
  "expansion_reason": "核對驗收規則及真實匯入流程的既有實作前提。",
  "escalate": null,
  "not_run": [
    "真實服務整合、Migration、Worker回歸與品質效能量測：本次為設計前置審查。",
    "變異測試：沒有新增執行邏輯且角色禁止寫入。",
    "套件稽核與Gitleaks：無依賴變更，未發布或提交。",
    "實際模型與推理等級之外部啟動證據：未取得。"
  ]
}
```

SKILLS: code-review-and-quality,security-and-hardening,engineering-mode
FINAL: FAIL P0=0 P1=0 P2=1 P3=0 HEAD=543d0401c7c7 REVIEW=R05 報告=畫面

