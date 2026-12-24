export type Tenant = { id: string; name: string; role: string };
export type CurrentTenant = Tenant & { permissions: string[] };
export type User = { id: string; email: string };
type ApiErrorBody = { error?: { code?: string; message?: string } };

/** 統一保留 HTTP 狀態；0 代表連線失敗，供工作階段恢復流程區分。 */
export class ApiError extends Error {
  constructor(public readonly status: number, message: string) { super(message); }
}

/** 同來源 API 請求；非 GET 帶工作階段標頭，禁止快取並統一轉換錯誤。 */
async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.method && init.method !== 'GET') headers.set('X-Session-Request', '1');
  if (init.body) headers.set('Content-Type', 'application/json');
  let response: Response;
  try {
    response = await fetch(`/api/v1${path}`, { ...init, headers, cache: 'no-store' });
  } catch {
    throw new ApiError(0, '無法連線至 API，請稍後再試。');
  }
  if (!response.ok) {
    let body: ApiErrorBody = {};
    try { body = await response.json() as ApiErrorBody; } catch { /* 非 JSON 錯誤仍保留狀態碼 */ }
    throw new ApiError(response.status, body.error?.message || `API 回應錯誤（${response.status}）`);
  }
  if (response.status === 204) return undefined as T;
  return await response.json() as T;
}

/** 建立瀏覽器 Cookie 工作階段；不在前端保存 JWT。 */
export function login(email: string, password: string): Promise<void> {
  return request<void>('/auth/session', {
    method: 'POST', body: JSON.stringify({ email, password }),
  });
}

export const getMe = () => request<User>('/auth/me');
/** 依後端游標取完可存取租戶；清單本身不代表後續資源已授權。 */
export async function getTenants(): Promise<Tenant[]> {
  const items: Tenant[] = [];
  let cursor: string | null = null;
  do {
    const path: string = cursor ? `/tenants?cursor=${encodeURIComponent(cursor)}` : '/tenants';
    const page: { items: Tenant[]; next_cursor: string | null } = await request(path);
    items.push(...page.items);
    cursor = page.next_cursor;
  } while (cursor);
  return items;
}
/** 由後端重新核對指定租戶的成員資格及角色政策。 */
export const getCurrentTenant = (tenantId: string) =>
  request<CurrentTenant>('/tenants/current', { headers: { 'X-Tenant-ID': tenantId } });
/** 請求後端撤銷工作階段；呼叫端須依結果更新畫面。 */
export const logout = () => request<void>('/auth/logout', { method: 'POST' });

export type RunStatus = 'queued' | 'running' | 'completed' | 'failed' | 'cancelled';
export type Intent = 'knowledge' | 'stock_status' | 'sales_summary' | 'open_orders' | 'replenishment' | 'unsupported';
export type RunSummary = { run_id: string; status: RunStatus; created_at: string; message: string; intent: Intent | null };
/** 數量一律是十進位字串；前端只顯示，不轉成浮點數計算。 */
export type RunItem = {
  warehouse_code: string; sku: string; name: string; unit: string; warnings: string[];
  decision: 'replenish' | 'no_action' | 'insufficient_data' | 'policy_inconsistent' | null;
  order_count: number | null; lead_time_days: number | null; supplier_name: string | null;
} & Record<'on_hand' | 'reserved' | 'backordered' | 'available' | 'quantity' | 'average_daily_sales' | 'open_quantity'
  | 'inventory_position' | 'reorder_point' | 'raw_quantity' | 'suggested_quantity' | 'open_incoming' | 'sold_quantity'
  | 'safety_stock' | 'target_stock' | 'moq' | 'pack_size', string | null>;
export type Citation = { document_id: string; version_id: string; version: number; chunk_index: number;
  page_start: number; page_end: number; quote: string };
export type RunDetail = RunSummary & {
  warehouse_codes: string[]; period_days: number; cancel_requested: boolean; finished_at: string | null;
  explanation: string | null; explanation_source: 'model' | 'template' | 'knowledge' | null; as_of: string | null;
  items: RunItem[]; missing_skus: string[]; citations: Citation[]; evidence_status: 'supported' | 'insufficient' | null;
  language_mismatch: boolean; steps: { name: string; status: 'running' | 'completed' | 'failed'; duration_ms: number | null }[];
  error: { code: string; message: string; warehouse_code: string | null } | null;
};

const tenantHeader = (tenantId: string) => ({ 'X-Tenant-ID': tenantId });

/** 取完目前使用者在此租戶可查詢的倉庫代碼。 */
export async function getWarehouses(tenantId: string): Promise<string[]> {
  const items: string[] = [];
  let cursor: string | null = null;
  do {
    const path: string = `/tenants/current/warehouse-scopes${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`;
    const page: { items: string[]; next_cursor: string | null } = await request(path, { headers: tenantHeader(tenantId) });
    items.push(...page.items);
    cursor = page.next_cursor;
  } while (cursor);
  return items;
}
/** 送出問題；結果不明而重送時必須沿用同一個冪等鍵，避免重複執行。 */
export const createRun = (tenantId: string, key: string, body: string) =>
  request<{ run_id: string; status: RunStatus; created_at: string }>('/agent/runs', {
    method: 'POST', body, headers: { ...tenantHeader(tenantId), 'Idempotency-Key': key } });
export const getRun = (tenantId: string, runId: string) =>
  request<RunDetail>(`/agent/runs/${runId}`, { headers: tenantHeader(tenantId) });
export const listRuns = (tenantId: string) =>
  request<{ items: RunSummary[] }>('/agent/runs', { headers: tenantHeader(tenantId) });
export const cancelRun = (tenantId: string, runId: string) =>
  request<{ run_id: string; status: RunStatus }>(`/agent/runs/${runId}/cancel`, { method: 'POST', headers: tenantHeader(tenantId) });
