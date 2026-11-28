# 當前交接摘要

更新：2026-11-28。開發分支：`dev/m2-02-wip`；功能證據基準為 `7fc82d0`，其後的效率政策及測試工具修改不代表功能已驗收。恢復時先核對 HEAD、工作樹及 PROGRESS.md 的更新，若本摘要過時先修正。

## 狀態及阻礙

- 2026-11-28：MinIO 閘門與父程序死亡防護已提交 `0dd4120`；Worker 隔離組態及逾時 Session 所有權修復已提交 `6fd7e74`。原始 ADR 不要求特定持久 intent 狀態機；部署與成熟監督方案的適用範圍見 [Compose 整合計畫](M2-02-COMPOSE-INTEGRATION.md)。上述進展不解除 Parser 啟動監督 P1 或正式入口封鎖。

- M1 有條件驗收通過；M2-02 尚未通過，P1 與合併限制維持。
- 受控 Broker／Launcher 隔離測試已記錄 7 項通過，但新增 Supervisor 僅為 inert 容器測試工具，未接入正式路徑。
- Docker 建立請求不回覆、晚到建立、daemon 失聯、MinIO 啟動資料閘門及正式 Worker 領用仍須核對完整驗收。
- `run_job()` 維持停用；禁止正式 Cleaner DELETE、發布版本及進入 M3。
- 原始授權 ADR 的硬截止、強制終止及可確認回收要求維持；不可把清理未知當成功。
- 已驗證隔離 E2E runner 的 `-k`、零匹配及預設完整模式。正式 Broker 的 MinIO Launcher 已接入無憑證子程序、READY 後重驗與一次性交付。真實撤權案例證明零下載連線，且清理後取消租約。父子程序均以資料放行前的原硬截止為上限，仍定期向資料庫重驗。下一步處理正式 Parser 的啟動請求所有權及晚到／未知回收，再整合 Worker。

## 下一個工作包

1. 依 ADR 及既有審查證據，確認正式監督機制的可行設計，區分 CLI 無回覆、daemon 未終結請求及 daemon 失聯。必要時提出替代資源控制機制；安全契約降級須使用者核准。
2. 在核准的安全邊界內整合持久建立意圖、監督及 MinIO／Parser 資料放行；以受影響測試驗證，不擴充無關原型。
3. 在隔離環境整合正式 Worker 入口及寫回；完成原定完整回歸及獨立審查後才考慮解除封鎖。

參閱 [TEST_EVIDENCE.md](TEST_EVIDENCE.md)、[PROGRESS.md](PROGRESS.md) 與 [授權 ADR](../architecture/ADR-M2-02-INDEX-AUTHORIZATION.md)。任何新證據、風險或相依變更均須更新摘要，不得沿用失效的結果。
