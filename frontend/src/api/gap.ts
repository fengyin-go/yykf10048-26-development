/** 告警规则「缺配额续办」场景接口封装，对应后端 /api/gap 路由。 */
import { request } from './client'

export type ReasonCode = 'QUOTA_NOT_FOUND' | 'QUOTA_EXHAUSTED' | 'QUOTA_AVAILABLE' | string
export type VerdictCode = 'NORMAL_RECOVERY' | 'PENDING_GRANT' | string

export type GapEventSummary = {
  event_no: string
  quota_key: string
  status: string
  status_label: string
  actionable: boolean
  verified: boolean
  recovery_verdict: VerdictCode | null
  recovery_verdict_label: string | null
  reason_code: ReasonCode | null
  reason: string | null
  reason_label: string | null
  receipt_no: string | null
  alert_id: number | null
  alert_status: string | null
  grant_no: string | null
  granted_amount: number
  dispatcher_id: string | null
  dispatcher_name: string | null
  grant_status: string | null
  closure_no: string | null
  alert_receipt_verdict: VerdictCode | null
  alert_receipt_label: string | null
  created_at: string | null
  updated_at: string | null
}

export type GapReceipt = {
  receipt_no: string
  event_no: string
  reason_code: ReasonCode
  reason: string
  reason_label: string
  quota_key: string
  quota_id: number | null
  quota_name: string | null
  balance_snapshot: string | null
  demand: number
  handled_by: string | null
  state: string
  created_at: string | null
}

export type GapGrant = {
  grant_no: string
  event_no: string
  receipt_no: string | null
  quota_name: string | null
  amount: number
  granted_amount: number
  dispatcher_id: string | null
  dispatcher_name: string | null
  status: 'ISSUED' | 'CLAIMED' | 'CONFIRMED' | string
  status_label: string
  issued_at: string | null
  claimed_at: string | null
  confirmed_at: string | null
  claim_result: Record<string, unknown> | null
}

export type GapClosure = {
  closure_no: string
  event_no: string
  grant_no: string | null
  kind: 'case_close' | 'event_end' | string
  closed_by: string | null
  reason: string | null
  resend: boolean
  status: string
  created_at: string | null
}

export type GapAlertReceipt = {
  receipt_no: string
  event_no: string
  verdict_code: VerdictCode
  verdict_label: string
  message: string
}

export type GapCase = {
  event: GapEventSummary & { payload?: Record<string, unknown> }
  receipt: GapReceipt | null
  receipts: GapReceipt[]
  alert: (Record<string, unknown> & { id: number; status: string; pending: boolean }) | null
  grants: GapGrant[]
  grant: GapGrant | null
  resends: Array<Record<string, unknown>>
  closures: GapClosure[]
  closure: GapClosure | null
  alert_receipt: GapAlertReceipt
}

export type GapOutcome = {
  ok: boolean
  message: string
  duplicate?: boolean
  rebound_blocked?: boolean
  verified?: boolean
  recovered?: boolean
  normal_recovery?: boolean
  verdict?: { code: VerdictCode; label: string }
  case?: GapCase
  event?: GapCase['event']
  receipt?: GapReceipt
  alert?: GapCase['alert']
  grant?: GapGrant
  closure?: GapClosure
  resend?: Record<string, unknown> | null
}

export type GapOverview = {
  events_total: number
  actionable_total: number
  reasons: Record<string, { code: string; label: string; count: number }>
  verdicts: Record<string, { code: string; label: string; count: number }>
  grants_total: number
  granted_amount_total: number
  case_closures_total: number
}

async function readJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await request(path, init)
  const text = await response.text()
  const data = text ? (JSON.parse(text) as T) : ({} as T)
  if (!response.ok) {
    const detail = (data as { detail?: string })?.detail ?? `接口返回 ${response.status}`
    throw new Error(detail)
  }
  return data
}

function post<T>(path: string, body: unknown = {}): Promise<T> {
  return readJson<T>(path, { method: 'POST', body: JSON.stringify(body) })
}

export const gapApi = {
  overview: () => readJson<GapOverview>('/api/gap/overview'),
  listEvents: () => readJson<{ items: GapEventSummary[]; total: number }>('/api/gap/events'),
  getEvent: (eventNo: string) =>
    readJson<GapCase>(`/api/gap/events/${encodeURIComponent(eventNo)}`),
  getClosure: (closureNo: string) =>
    readJson<GapClosure>(`/api/gap/closures/${encodeURIComponent(closureNo)}`),
  register: (body: {
    event_no: string
    quota_key?: string
    demand?: number | string
    handled_by?: string
    values?: Record<string, unknown>
  }) => post<GapOutcome>('/api/gap/events', body),
  handle: (eventNo: string, handledBy?: string) =>
    post<GapOutcome>(`/api/gap/events/${encodeURIComponent(eventNo)}/handle`, { handled_by: handledBy }),
  replenish: (eventNo: string, body: Record<string, unknown>) =>
    post<GapOutcome>(`/api/gap/events/${encodeURIComponent(eventNo)}/replenish`, body),
  grant: (eventNo: string, body: Record<string, unknown>) =>
    post<GapOutcome>(`/api/gap/events/${encodeURIComponent(eventNo)}/grant`, body),
  resend: (eventNo: string, body: Record<string, unknown>) =>
    post<GapOutcome>(`/api/gap/events/${encodeURIComponent(eventNo)}/resend`, body),
  claim: (eventNo: string, body: Record<string, unknown>) =>
    post<GapOutcome>(`/api/gap/events/${encodeURIComponent(eventNo)}/claim`, body),
  claimResult: (eventNo: string, body: Record<string, unknown>) =>
    post<GapOutcome>(`/api/gap/events/${encodeURIComponent(eventNo)}/claim-result`, body),
  close: (eventNo: string, body: Record<string, unknown>) =>
    post<GapOutcome>(`/api/gap/events/${encodeURIComponent(eventNo)}/close`, body),
  verify: (eventNo: string, operator?: string) =>
    post<GapOutcome>(`/api/gap/events/${encodeURIComponent(eventNo)}/verify`, { operator }),
  recover: (eventNo: string, operator?: string) =>
    post<GapOutcome>(`/api/gap/events/${encodeURIComponent(eventNo)}/recover`, { operator }),
  end: (eventNo: string, operator?: string) =>
    post<GapOutcome>(`/api/gap/events/${encodeURIComponent(eventNo)}/end`, { operator }),
}
