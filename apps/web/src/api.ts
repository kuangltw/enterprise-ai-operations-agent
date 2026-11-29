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
