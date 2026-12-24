# ADR 0002：使用 LangGraph 編排 Agent

- 日期：2026-11-12
- 狀態：Accepted（2026-12-25 採用；M3 實作中）

## 背景

Agent Workflow（代理程式工作流程）需要明確狀態、Checkpoint（檢查點）、人工核准暫停與故障恢復。

## 決策

以一個受控的 LangGraph Orchestrator（代理程式編排器）為主。Graph State（圖形流程狀態）負責流程進度；PostgreSQL 採購與核准資料表另行負責交易授權及狀態。外部 ERP Tool 使用 C# + ASP.NET Core API。

M3 全部為唯讀且沒有人工暫停，中斷後從頭重跑，因此不使用 Checkpointer；人工核准所需的檢查點留待 M4。背景工作由 Worker 直接從 PostgreSQL 領取，不使用 Celery，以免「資料庫已存、佇列沒送出」。細節見 [M3 規格](../development/M3-DESIGN.md)。

## 替代方案

- 自由協作的 Multi-Agent（多代理程式）：決策不確定性較高，較難測試交易。
- 完全自行實作 State Machine（狀態機）：可行，但需要額外建置流程持久化與恢復邏輯。

## 影響

Checkpoint／Resume（恢復）能支援觀測與流程延續，但無法保證跨系統原子交易。Interrupt（中斷）重入時，副作用必須具備冪等性。
