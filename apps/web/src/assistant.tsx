import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  ApiError, cancelRun, createRun, getRun, getWarehouses, listRuns,
  type Intent, type RunDetail, type RunItem, type RunStatus, type RunSummary,
} from './api';

const POLL_MS = 2000;
const SLOW_QUEUE_MS = 120_000;
const MAX_WAREHOUSES = 20;
const MAX_MESSAGE = 1000;
const finished = (status: RunStatus) => ['completed', 'failed', 'cancelled'].includes(status);

const statusText: Record<RunStatus, string> = {
  queued: '排隊中', running: '處理中', completed: '已完成', failed: '失敗', cancelled: '已取消',
};
const stepText: Record<string, string> = {
  authorize: '正在確認權限', classify: '正在判斷問題', knowledge: '正在查詢知識庫', query_erp: '正在查詢 ERP',
  analyze: '正在計算', explain: '正在整理說明', unsupported: '正在整理說明',
};
const decisionText = { replenish: '需要補貨', no_action: '不需補貨', insufficient_data: '資料不足', policy_inconsistent: '補貨設定需檢查' };
const warningText: Record<string, string> = { sales_may_be_understated: '目前缺貨，銷量可能被低估' };

type Column = [title: string, value: (item: RunItem) => string, numeric?: boolean];

/** 去掉小數尾端的零；API 固定回傳三位小數，因此不會誤刪整數的零。以字串處理，避免浮點誤差。 */
const quantity = (value: string | null) => value === null ? '—' : value.replace(/\.?0+$/, '');
const productColumns: Column[] = [['倉庫', item => item.warehouse_code], ['商品', item => `${item.sku} ${item.name}`]];
const columns: Partial<Record<Intent, Column[]>> = {
  stock_status: [...productColumns, ['現有', item => quantity(item.on_hand), true], ['已保留', item => quantity(item.reserved), true],
    ['可用', item => quantity(item.available), true], ['欠交', item => quantity(item.backordered), true], ['單位', item => item.unit]],
  sales_summary: [...productColumns, ['銷售量', item => quantity(item.quantity), true],
    ['平均每日', item => quantity(item.average_daily_sales), true], ['單位', item => item.unit]],
  open_orders: [...productColumns, ['未到貨', item => quantity(item.open_quantity), true],
    ['採購單數', item => String(item.order_count ?? '—'), true], ['單位', item => item.unit]],
  replenishment: [...productColumns, ['結果', item => item.decision ? decisionText[item.decision] : '—'],
    ['庫存部位', item => quantity(item.inventory_position), true], ['補貨點', item => quantity(item.reorder_point), true],
    ['建議量', item => quantity(item.suggested_quantity), true], ['單位', item => item.unit], ['提醒', item => item.warnings.map(code => warningText[code] ?? code).join('、') || '—']],
};
const basisColumns: Column[] = [['倉庫', item => item.warehouse_code], ['商品', item => item.sku],
  ['現有', item => quantity(item.on_hand), true], ['已保留', item => quantity(item.reserved), true],
  ['欠交', item => quantity(item.backordered), true], ['未到貨', item => quantity(item.open_incoming), true],
  ['期間銷量', item => quantity(item.sold_quantity), true], ['平均每日', item => quantity(item.average_daily_sales), true],
  ['交期（天）', item => String(item.lead_time_days ?? '—'), true], ['安全庫存', item => quantity(item.safety_stock), true],
  ['目標庫存', item => quantity(item.target_stock), true], ['最低訂購', item => quantity(item.moq), true],
  ['包裝數', item => quantity(item.pack_size), true], ['供應商', item => item.supplier_name ?? '—']];

/** 可鍵盤捲動的表格；所有內容以純文字呈現，不解析 ERP 或模型提供的 HTML。 */
function DataTable({ caption, items, columns: shown }: { caption: string; items: RunItem[]; columns: Column[] }) {
  return <div className="table-scroll" role="region" aria-label={caption} tabIndex={0}><table>
    <caption>{caption}</caption>
    <thead><tr>{shown.map(([title, , numeric]) => <th key={title} scope="col" className={numeric ? 'number' : undefined}>{title}</th>)}</tr></thead>
    <tbody>{items.map(item => <tr key={`${item.warehouse_code}/${item.sku}`}>
      {shown.map(([title, value, numeric]) => <td key={title} className={numeric ? 'number' : undefined}>{value(item)}</td>)}
    </tr>)}</tbody>
  </table></div>;
}

function Result({ run }: { run: RunDetail }) {
  const shown = run.intent ? columns[run.intent] : undefined;
  return <div className="result">
    <p className="explanation">{run.explanation}</p>
    {run.explanation_source === 'model' && <p className="muted">摘要由 AI 產生，數字以下方表格為準。</p>}
    {run.explanation_source === 'knowledge' && run.evidence_status === 'supported' &&
      <p className="muted">答案由 AI 依下列來源產生，請以原文件為準。</p>}
    {run.language_mismatch && <p className="notice">這次的回答可能不是正體中文，您可以換個方式再問一次。</p>}
    {run.missing_skus.length > 0 && <p className="notice">查無這些商品的資料：{run.missing_skus.join('、')}</p>}
    {shown && run.items.length > 0 && <DataTable caption="查詢結果" items={run.items} columns={shown} />}
    {run.intent === 'replenishment' && run.items.length > 0 && <details><summary>計算依據</summary>
      <p>庫存部位＝現有＋未到貨－已保留－欠交；補貨點＝平均每日銷量×交期＋安全庫存。庫存部位低於或等於補貨點時，補到目標庫存，並符合最低訂購量與包裝倍數。</p>
      <DataTable caption="計算依據" items={run.items} columns={basisColumns} /></details>}
    {run.as_of && <details><summary>資料時間與範圍</summary>
      <p>資料時間：{new Date(run.as_of).toLocaleString('zh-TW', { hour12: false })}</p>
      <p>倉庫：{run.warehouse_codes.join('、')}；銷售期間：{run.period_days} 天</p></details>}
    {run.citations.length > 0 && <details open><summary>引用來源</summary><ol>{run.citations.map(citation =>
      <li key={`${citation.version_id}/${citation.chunk_index}`}>第 {citation.version} 版，第 {citation.page_start}
        {citation.page_end !== citation.page_start && `～${citation.page_end}`} 頁<blockquote>{citation.quote}</blockquote></li>)}</ol></details>}
  </div>;
}

/** 營運助理：送出問題、定時查詢進度並顯示結果。切換租戶時由上層以 key 重建，舊的查詢隨之停止。 */
export function Assistant({ tenantId, onError }: { tenantId: string; onError: (cause: unknown) => void }) {
  const [warehouses, setWarehouses] = useState<string[] | null>(null);
  const [chosen, setChosen] = useState<string[]>([]);
  const [period, setPeriod] = useState(30);
  const [message, setMessage] = useState('');
  const [history, setHistory] = useState<RunSummary[]>([]);
  const [runId, setRunId] = useState<string | null>(null);
  const [run, setRun] = useState<RunDetail | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [notice, setNotice] = useState('');
  const [pollNotice, setPollNotice] = useState('');
  const [reload, setReload] = useState(0);
  // 保留結果不明的請求，使用者以相同內容重送時沿用同一個冪等鍵。
  const pending = useRef<{ body: string; key: string } | null>(null);
  const mounted = useRef(true);
  const shownRun = useRef<string | null>(null);
  shownRun.current = runId;
  const reportError = useRef(onError);
  reportError.current = onError;

  /** 401 交由上層結束工作階段；其餘錯誤顯示在助理區塊內。 */
  const handleError = useCallback((cause: unknown, show: (text: string) => void = setNotice) => {
    if (!mounted.current) return;
    if (cause instanceof ApiError && cause.status === 401) reportError.current(cause);
    else show(cause instanceof Error ? cause.message : '發生未預期錯誤。');
  }, []);
  const refreshHistory = useCallback(() => listRuns(tenantId).then(
    page => { if (mounted.current) setHistory(page.items); }, handleError), [tenantId, handleError]);

  useEffect(() => {
    mounted.current = true;
    getWarehouses(tenantId).then(codes => {
      if (!mounted.current) return;
      setWarehouses(codes);
      setChosen(codes.length <= MAX_WAREHOUSES ? codes : []);
    }).catch(handleError);
    void refreshHistory();
    return () => { mounted.current = false; };
  }, [tenantId, handleError, refreshHistory, reload]);

  // 每 2 秒查詢一次；結束、換一筆或離開畫面時停止。暫時性錯誤只提示並繼續查詢。
  useEffect(() => {
    if (!runId) return;
    let active = true;
    let timer: number | undefined;
    async function poll() {
      try {
        const current = await getRun(tenantId, runId!);
        if (!active) return;
        setRun(current); setPollNotice('');
        if (finished(current.status)) { setCancelling(false); void refreshHistory(); return; }
      } catch (cause) {
        if (!active) return;
        if (cause instanceof ApiError && cause.status === 404) {
          setRun(null); setRunId(null); setNotice('無法讀取這筆結果；權限或引用文件可能已變更。');
          return;
        }
        handleError(cause, setPollNotice);
        if (cause instanceof ApiError && cause.status === 401) return;
      }
      timer = window.setTimeout(poll, POLL_MS);
    }
    void poll();
    return () => { active = false; window.clearTimeout(timer); };
  }, [runId, tenantId, handleError, refreshHistory]);

  function open(id: string) {
    if (id === runId) return;
    setRun(null); setNotice(''); setPollNotice(''); setCancelling(false); setRunId(id);
  }

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const body = JSON.stringify({
      message: message.trim(), context: { period_days: period, ...(chosen.length ? { warehouse_codes: chosen } : {}) },
    });
    if (pending.current?.body !== body) pending.current = { body, key: crypto.randomUUID() };
    setSubmitting(true); setNotice('');
    try {
      const accepted = await createRun(tenantId, pending.current.key, body);
      pending.current = null;
      if (!mounted.current) return;
      open(accepted.run_id);
      setMessage('');
      void refreshHistory();
    } catch (cause) {
      // 只有連線失敗與伺服器錯誤的結果不明；其餘代表未建立，可換新的鍵。
      if (cause instanceof ApiError && cause.status !== 0 && cause.status < 500) pending.current = null;
      handleError(cause);
    } finally { if (mounted.current) setSubmitting(false); }
  }

  async function cancel() {
    if (!runId) return;
    setCancelling(true); setNotice('');
    try {
      // 結果由定時查詢更新；在這裡直接寫入，可能蓋掉使用者剛切換到的另一筆。
      await cancelRun(tenantId, runId);
    } catch (cause) {
      // 已切換到另一筆時，這個錯誤與畫面上的提問無關；登入失效仍須處理。
      const shown = shownRun.current === runId;
      if (shown) setCancelling(false);
      if (shown || (cause instanceof ApiError && cause.status === 401)) handleError(cause);
    }
  }

  function askAgain(previous: RunDetail) {
    setMessage(previous.message);
    setPeriod(previous.period_days);
    setChosen(previous.warehouse_codes.filter(code => warehouses?.includes(code)));
    document.getElementById('assistant-message')?.focus();
  }

  const current = run?.steps.filter(step => step.status === 'running').at(-1);
  const progress = !runId ? '' : !run ? '讀取中…'
    : finished(run.status) ? `狀態：${statusText[run.status]}`
      : cancelling || run.cancel_requested ? '正在取消…'
        : run.status === 'queued' ? (Date.now() - Date.parse(run.created_at) > SLOW_QUEUE_MS
          ? '排隊時間較長，處理服務可能忙碌或尚未啟動；可以繼續等候或取消。' : '排隊中…') : `處理中：${stepText[current?.name ?? ''] ?? '正在準備'}…`;
  const tooMany = chosen.length > MAX_WAREHOUSES;
  const noneChosen = !!warehouses?.length && !chosen.length;

  return <section className="panel assistant" aria-labelledby="assistant-title">
    <h2 id="assistant-title">營運助理</h2>
    <p className="muted">可詢問庫存、銷售、未到貨採購、補貨建議與 SOP。僅供分析，不會建立採購單。</p>
    {warehouses === null ? <>{notice ? <button type="button" onClick={() => { setNotice(''); setReload(value => value + 1); }}>重新載入</button>
      : <p role="status">正在載入可查詢的倉庫…</p>}</> : <form onSubmit={submit}>
      {warehouses.length === 0 ? <p className="notice">您沒有任何倉庫的查詢權限，目前只能詢問 SOP。</p>
        : <fieldset><legend>倉庫</legend>{warehouses.map(code => <label key={code} className="check">
          <input type="checkbox" checked={chosen.includes(code)}
            onChange={event => setChosen(event.target.checked ? [...chosen, code] : chosen.filter(item => item !== code))} />{code}
        </label>)}</fieldset>}
      {noneChosen && <p className="notice">請至少選擇一個倉庫。</p>}
      {tooMany && <p className="notice">一次最多選擇 {MAX_WAREHOUSES} 個倉庫。</p>}
      <label htmlFor="assistant-period">銷售期間</label>
      <select id="assistant-period" value={period} onChange={event => setPeriod(Number(event.target.value))}>
        {[7, 14, 30, 60, 90].concat([7, 14, 30, 60, 90].includes(period) ? [] : [period]).map(days =>
          <option key={days} value={days}>{days} 天</option>)}
      </select>
      <label htmlFor="assistant-message">問題</label>
      <textarea id="assistant-message" rows={3} maxLength={MAX_MESSAGE} required value={message}
        placeholder="例如：哪些商品需要補貨？" onChange={event => setMessage(event.target.value)} />
      <button type="submit" disabled={submitting || !message.trim() || noneChosen || tooMany}>{submitting ? '送出中…' : '送出'}</button>
    </form>}

    {(notice || pollNotice) && <p className="error" role="alert">{notice || pollNotice}</p>}
    <p role="status" className="progress">{progress}</p>
    {run && <article aria-label="目前的提問">
      <p className="question">{run.message}</p>
      {!finished(run.status) && <button type="button" className="secondary" disabled={cancelling || run.cancel_requested}
        onClick={() => void cancel()}>取消</button>}
      {run.status === 'completed' && <Result run={run} />}
      {run.error && <p className="notice">{run.error.warehouse_code && `倉庫 ${run.error.warehouse_code}：`}{run.error.message}</p>}
      {(run.status === 'failed' || run.status === 'cancelled') &&
        <button type="button" className="secondary" onClick={() => askAgain(run)}>帶入問題再試一次</button>}
    </article>}

    <h3>最近的提問</h3>
    {history.length === 0 ? <p className="muted">還沒有提問紀錄。</p> : <ul className="history">{history.map(item =>
      <li key={item.run_id}><button type="button" className="link" aria-current={item.run_id === runId || undefined}
        onClick={() => open(item.run_id)}>{item.message}</button>
        <small>{statusText[item.status]}・{new Date(item.created_at).toLocaleString('zh-TW', { hour12: false })}</small></li>)}</ul>}
  </section>;
}
