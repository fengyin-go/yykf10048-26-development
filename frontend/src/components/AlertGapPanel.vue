<template>
  <section class="gap-panel" data-testid="gap-panel">
    <header class="gap-head">
      <div>
        <h3>缺配额续办工作台</h3>
        <p class="gap-sub">
          告警规则因配额空态触发后，凭「缺配额处理回执」区分
          <b class="tag-not-found">找不到配额</b> 与 <b class="tag-exhausted">配额用尽</b>，
          管理员补建后回到原申请发放；发放绑定原远端调度者，值班员核验实际发放后才能结束事件。
        </p>
      </div>
      <div class="gap-head-actions">
        <button class="btn" data-testid="gap-refresh" type="button" :disabled="loading" @click="loadAll">
          {{ loading ? '刷新中…' : '刷新案件' }}
        </button>
        <button class="btn primary" data-testid="gap-run-scenario" type="button" :disabled="running" @click="runScenario">
          {{ running ? '演练中…' : '一键演练 T26/T27 全流程' }}
        </button>
      </div>
    </header>

    <div class="gap-overview" data-testid="gap-overview">
      <article class="gap-chip"><span>缺额事件</span><strong>{{ overview?.events_total ?? '—' }}</strong></article>
      <article class="gap-chip"><span>可处理告警</span><strong>{{ overview?.actionable_total ?? '—' }}</strong></article>
      <article class="gap-chip"><span>找不到配额</span><strong class="c-not-found">{{ overview?.reasons?.QUOTA_NOT_FOUND?.count ?? 0 }}</strong></article>
      <article class="gap-chip"><span>配额用尽</span><strong class="c-exhausted">{{ overview?.reasons?.QUOTA_EXHAUSTED?.count ?? 0 }}</strong></article>
      <article class="gap-chip"><span>正常恢复</span><strong class="c-normal">{{ overview?.verdicts?.NORMAL_RECOVERY?.count ?? 0 }}</strong></article>
      <article class="gap-chip"><span>仍待发放</span><strong class="c-pending">{{ overview?.verdicts?.PENDING_GRANT?.count ?? 0 }}</strong></article>
      <article class="gap-chip"><span>实际发放额度</span><strong>{{ overview?.granted_amount_total ?? 0 }}</strong></article>
    </div>

    <form class="gap-register" data-testid="gap-register" @submit.prevent="submitRegister">
      <label class="gap-field">
        <span>缺额事件编号</span>
        <input v-model="registerForm.event_no" data-testid="gap-input-event-no" placeholder="如 T26" required />
      </label>
      <label class="gap-field">
        <span>配额标识（留空同事件号）</span>
        <input v-model="registerForm.quota_key" data-testid="gap-input-quota-key" placeholder="如 T26 / T27" />
      </label>
      <label class="gap-field narrow">
        <span>申请额度</span>
        <input v-model="registerForm.demand" data-testid="gap-input-demand" type="number" min="1" />
      </label>
      <label class="gap-field">
        <span>值班员</span>
        <input v-model="registerForm.handled_by" data-testid="gap-input-operator" />
      </label>
      <button class="btn primary" data-testid="gap-register-submit" type="submit" :disabled="registering">
        {{ registering ? '登记中…' : '登记缺额事件并出具回执' }}
      </button>
    </form>

    <p v-if="message" class="gap-message" :class="message.ok ? 'ok' : 'error'" data-testid="gap-message" role="status">
      {{ message.text }}
    </p>

    <div class="gap-grid">
      <div class="gap-list-col">
        <h4>缺额事件 / 告警待办（{{ events.length }}）</h4>
        <div v-if="!events.length" class="gap-empty">暂无缺额事件，可在上方登记 T26（未定义配额）或 T27（余额 0）。</div>
        <article
          v-for="ev in events"
          :key="ev.event_no"
          class="gap-event-card"
          :class="{ selected: selectedNo === ev.event_no }"
          :data-testid="`gap-event-${ev.event_no}`"
        >
          <div class="gap-event-top">
            <button type="button" class="gap-event-title" :data-testid="`gap-select-${ev.event_no}`" @click="selectEvent(ev.event_no)">
              {{ ev.event_no }}
            </button>
            <span class="gap-status" :data-testid="`gap-status-${ev.event_no}`">{{ ev.status_label }}</span>
          </div>
          <div class="gap-badges">
            <span
              v-if="ev.reason_code"
              class="badge"
              :class="reasonBadgeClass(ev.reason_code)"
              :data-testid="`gap-reason-${ev.reason_code}`"
            >
              回执原因：{{ ev.reason_label }}
            </span>
            <span v-if="ev.alert_receipt_label" class="badge" :class="ev.alert_receipt_verdict === 'NORMAL_RECOVERY' ? 'badge-normal' : 'badge-pending'">
              告警回执：{{ ev.alert_receipt_label }}
            </span>
            <span v-if="ev.actionable" class="badge badge-action">可处理</span>
            <span v-else class="badge badge-done">已办结</span>
          </div>
          <dl class="gap-facts">
            <div><dt>配额标识</dt><dd>{{ ev.quota_key }}</dd></div>
            <div><dt>回执</dt><dd>{{ ev.receipt_no || '—' }}</dd></div>
            <div><dt>发放凭条</dt><dd>{{ ev.grant_no || '未发放' }}{{ ev.granted_amount ? `（实发 ${ev.granted_amount}）` : '' }}</dd></div>
            <div><dt>调度者</dt><dd>{{ ev.dispatcher_name ? `${ev.dispatcher_name}（${ev.dispatcher_id}）` : '—' }}</dd></div>
            <div><dt>原结案</dt><dd>{{ ev.closure_no || '—' }}</dd></div>
            <div><dt>值班核验</dt><dd>{{ ev.verified ? '已查到实际发放' : '未核验' }}</dd></div>
          </dl>
          <button class="btn ghost small" type="button" @click="selectEvent(ev.event_no)">打开办理面板</button>
        </article>
      </div>

      <div class="gap-detail-col">
        <template v-if="caseDetail">
          <h4>案件办理：{{ caseDetail.event.event_no }}</h4>

          <div class="gap-block" data-testid="gap-receipt-block">
            <h5>缺配额处理回执</h5>
            <template v-if="caseDetail.receipt">
              <p class="gap-receipt-line">
                回执号 <code>{{ caseDetail.receipt.receipt_no }}</code>
                原因码 <code :data-testid="`gap-receipt-code-${caseDetail.receipt.reason_code}`">{{ caseDetail.receipt.reason_code }}</code>
                <span class="badge" :class="reasonBadgeClass(caseDetail.receipt.reason_code)">{{ caseDetail.receipt.reason_label }}</span>
              </p>
              <p class="gap-reason-text" data-testid="gap-receipt-reason-text">{{ caseDetail.receipt.reason }}</p>
            </template>
            <p v-else class="gap-empty">该事件尚无回执。</p>
          </div>

          <div class="gap-block">
            <h5>告警待办回写</h5>
            <p class="gap-receipt-line">
              告警记录 #{{ caseDetail.event.alert_id ?? '—' }}：
              <span class="badge badge-action">{{ caseDetail.alert?.status ?? '—' }} / {{ todoStateLabel(caseDetail.alert?.todo_state as string) }}</span>
            </p>
            <p v-if="caseDetail.alert?.附注" class="gap-note">{{ String(caseDetail.alert.附注) }}</p>
          </div>

          <div class="gap-block">
            <h5>发放凭条 / 调度凭据</h5>
            <table v-if="caseDetail.grants.length" class="data-table gap-mini-table">
              <thead><tr><th>凭条号</th><th>额度(申请/实发)</th><th>绑定调度者</th><th>状态</th></tr></thead>
              <tbody>
                <tr v-for="g in caseDetail.grants" :key="g.grant_no" :data-testid="`gap-grant-${g.grant_no}`">
                  <td>{{ g.grant_no }}</td>
                  <td>{{ g.amount }} / <b>{{ g.granted_amount }}</b></td>
                  <td>{{ g.dispatcher_name }}（{{ g.dispatcher_id }}）</td>
                  <td>{{ g.status_label }}</td>
                </tr>
              </tbody>
            </table>
            <p v-else class="gap-empty">尚未发放额度。</p>
            <div v-if="caseDetail.closures.length" class="gap-closure-list">
              <p v-for="cl in caseDetail.closures" :key="cl.closure_no" class="gap-closure-line" :data-testid="`gap-closure-${cl.closure_no}`">
                <code>{{ cl.closure_no }}</code>（{{ cl.kind === 'case_close' ? '另一岗结案' : '值班员结束' }}）
                {{ cl.closed_by }} · {{ cl.created_at }} · {{ cl.reason }}
              </p>
              <button class="btn ghost small" data-testid="gap-query-closure" type="button" @click="queryOriginalClosure">
                断线重试：查原结案
              </button>
            </div>
          </div>

          <div class="gap-block" data-testid="gap-ops">
            <h5>续办动作（按办理顺序）</h5>
            <div v-for="op in OPS" :key="op.op" class="gap-op" :data-testid="`gap-op-row-${op.op}`">
              <div class="gap-op-head">
                <button
                  class="btn"
                  :class="{ primary: ['grant', 'claim-result', 'verify', 'end'].includes(op.op) }"
                  :data-testid="op.testid"
                  type="button"
                  :disabled="busyOp === op.op"
                  @click="runOp(op.op)"
                >
                  {{ busyOp === op.op ? '执行中…' : op.label }}
                </button>
              </div>
              <div class="gap-op-fields">
                <label v-for="field in op.fields" :key="field.key" class="gap-field inline">
                  <span>{{ field.label }}</span>
                  <input
                    v-if="field.type === 'checkbox'"
                    v-model="forms[op.op][field.key]"
                    type="checkbox"
                    :data-testid="`gap-field-${op.op}-${field.key}`"
                  />
                  <input
                    v-else
                    v-model="forms[op.op][field.key]"
                    :type="field.type === 'number' ? 'number' : 'text'"
                    :placeholder="field.placeholder"
                    :data-testid="`gap-field-${op.op}-${field.key}`"
                  />
                </label>
              </div>
            </div>
          </div>
        </template>
        <div v-else class="gap-empty detail-placeholder">从左侧选择一个缺额事件查看回执、凭条、结案并办理续办动作。</div>
      </div>
    </div>

    <div v-if="runLog.length" class="gap-log-wrap" data-testid="gap-run-log">
      <h5>一键演练日志</h5>
      <pre class="gap-log">{{ runLog.join('\n') }}</pre>
    </div>
  </section>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'

import { createEntry as createQuotaEntry, listEntries as listModuleEntries, runAction as runGenericAction } from '@/api/backend-service'
import { gapApi, type GapCase, type GapEventSummary, type GapOverview, type GapOutcome } from '@/api/gap'

type FieldConfig = {
  key: string
  label: string
  type?: 'text' | 'number' | 'checkbox'
  value?: string | boolean
  placeholder?: string
}
type OpConfig = {
  op: string
  label: string
  testid: string
  fields: FieldConfig[]
}

const OPS: OpConfig[] = [
  {
    op: 'handle', label: '① 办理缺配额回执', testid: 'gap-op-handle',
    fields: [{ key: 'handled_by', label: '值班员', value: '值班员-甲' }],
  },
  {
    op: 'replenish', label: '② 凭回执补建/补足配额', testid: 'gap-op-replenish',
    fields: [
      { key: 'quota_name', label: '配额名称(留空=事件号)', value: '', placeholder: 'T26' },
      { key: 'remaining', label: '剩余额度', type: 'number', value: '100' },
      { key: 'max_calls', label: '最大调用', type: 'number', value: '500' },
      { key: 'owner', label: '管理员', value: '管理员-乙' },
    ],
  },
  {
    op: 'grant', label: '③ 发放额度（生成调度凭据）', testid: 'gap-op-grant',
    fields: [
      { key: 'dispatcher_id', label: '远端调度者编号', value: 'D-REMOTE-01' },
      { key: 'dispatcher_name', label: '调度者名称', value: '远端调度者甲' },
      { key: 'amount', label: '发放额度', type: 'number', value: '30' },
    ],
  },
  {
    op: 'resend', label: '④ 重送原申请 / 断线重试', testid: 'gap-op-resend',
    fields: [
      { key: 'dispatcher_id', label: '请求调度者(改派会被拦截)', value: '', placeholder: '留空=原调度者' },
      { key: 'reason', label: '重送原因', value: '确认迟到/断线重试' },
      { key: 'operator', label: '操作岗位', value: '同岗值班员' },
    ],
  },
  {
    op: 'claim', label: '⑤ 登记远端实际领取凭据', testid: 'gap-op-claim',
    fields: [{ key: 'dispatcher_id', label: '领取调度者编号', value: 'D-REMOTE-01' }],
  },
  {
    op: 'claim-result', label: '⑥ 补交实际领取结果 → 告警回执', testid: 'gap-op-claim-result',
    fields: [
      { key: 'dispatcher_id', label: '原调度者编号', value: 'D-REMOTE-01' },
      { key: 'amount', label: '实际领取额度', type: 'number', value: '30' },
      { key: 'picked_up', label: '确认已领取', type: 'checkbox', value: true },
      { key: 'note', label: '补交说明', value: '断线恢复后补交实际领取结果' },
    ],
  },
  {
    op: 'close', label: '⑦ 另一岗结案（可同时重送）', testid: 'gap-op-close',
    fields: [
      { key: 'closed_by', label: '结案岗位', value: '另一岗-丙' },
      { key: 'reason', label: '结案原因', value: '发放凭条确认迟到' },
      { key: 'resend', label: '同时重送原申请', type: 'checkbox', value: true },
      { key: 'dispatcher_id', label: '重送调度者(可选,异于原主会拦截)', value: '' },
    ],
  },
  {
    op: 'verify', label: '⑧ 值班员核验实际发放', testid: 'gap-op-verify',
    fields: [{ key: 'operator', label: '值班员', value: '值班员-甲' }],
  },
  {
    op: 'recover', label: '⑨ 标记已恢复（须有实际发放）', testid: 'gap-op-recover',
    fields: [{ key: 'operator', label: '值班员', value: '值班员-甲' }],
  },
  {
    op: 'end', label: '⑩ 结束缺额事件（须先核验）', testid: 'gap-op-end',
    fields: [{ key: 'operator', label: '值班员', value: '值班员-甲' }],
  },
]

const NUMERIC_KEYS = new Set(['demand', 'remaining', 'max_calls', 'amount', 'claimed_amount'])

const overview = ref<GapOverview | null>(null)
const events = ref<GapEventSummary[]>([])
const selectedNo = ref<string | null>(null)
const caseDetail = ref<GapCase | null>(null)
const loading = ref(false)
const registering = ref(false)
const busyOp = ref<string | null>(null)
const running = ref(false)
const message = ref<{ ok: boolean; text: string } | null>(null)
const runLog = ref<string[]>([])

const registerForm = reactive({ event_no: 'T26', quota_key: '', demand: '50', handled_by: '值班员-甲' })

const forms = reactive<Record<string, Record<string, unknown>>>({})
for (const op of OPS) {
  forms[op.op] = Object.fromEntries(
    op.fields.map((field) => [field.key, field.type === 'checkbox' ? Boolean(field.value) : (field.value ?? '')]),
  )
}

const TODO_LABELS: Record<string, string> = {
  actionable: '可处理',
  quota_ready: '配额已补建',
  grant_sent: '凭条已送',
  claimed: '远端已领取',
  late_closed: '已结案待核验',
  normal_recovery: '正常恢复待结束',
  pending_grant: '仍待发放',
  recovered: '已恢复',
  closed: '已结束',
}

function todoStateLabel(state: string | undefined): string {
  return state ? (TODO_LABELS[state] ?? state) : '—'
}

function reasonBadgeClass(code: string | null | undefined): string {
  if (code === 'QUOTA_NOT_FOUND') return 'badge-not-found'
  if (code === 'QUOTA_EXHAUSTED') return 'badge-exhausted'
  return 'badge-other'
}

function showMessage(outcome: GapOutcome | { ok: boolean; message: string }) {
  message.value = { ok: outcome.ok, text: outcome.message }
}

async function loadAll() {
  loading.value = true
  try {
    const [ov, listing] = await Promise.all([gapApi.overview(), gapApi.listEvents()])
    overview.value = ov
    events.value = listing.items
    if (selectedNo.value) {
      try {
        caseDetail.value = await gapApi.getEvent(selectedNo.value)
      } catch {
        caseDetail.value = null
      }
    }
  } catch (error) {
    message.value = { ok: false, text: error instanceof Error ? error.message : '案件数据读取失败' }
  } finally {
    loading.value = false
  }
}

async function selectEvent(eventNo: string) {
  selectedNo.value = eventNo
  message.value = null
  try {
    caseDetail.value = await gapApi.getEvent(eventNo)
  } catch (error) {
    caseDetail.value = null
    message.value = { ok: false, text: error instanceof Error ? error.message : '案件详情读取失败' }
  }
}

async function submitRegister() {
  registering.value = true
  message.value = null
  try {
    const outcome = await gapApi.register({
      event_no: registerForm.event_no.trim(),
      quota_key: registerForm.quota_key.trim() || undefined,
      demand: registerForm.demand === '' ? 1 : Number(registerForm.demand),
      handled_by: registerForm.handled_by.trim(),
    })
    showMessage(outcome)
    await loadAll()
    if (outcome.ok) await selectEvent(registerForm.event_no.trim())
  } catch (error) {
    message.value = { ok: false, text: error instanceof Error ? error.message : '登记失败' }
  } finally {
    registering.value = false
  }
}

function buildBody(op: OpConfig): Record<string, unknown> {
  const source = forms[op.op]
  const body: Record<string, unknown> = {}
  for (const field of op.fields) {
    const raw = source[field.key]
    if (field.type === 'checkbox') {
      body[field.key] = Boolean(raw)
      continue
    }
    const text = String(raw ?? '').trim()
    if (text === '') continue
    body[field.key] = NUMERIC_KEYS.has(field.key) ? Number(text) : text
  }
  return body
}

async function runOp(opName: string) {
  const op = OPS.find((item) => item.op === opName)
  if (!op || !selectedNo.value) return
  const eventNo = selectedNo.value
  const body = buildBody(op)
  busyOp.value = opName
  message.value = null
  try {
    let outcome: GapOutcome
    switch (opName) {
      case 'handle':
        outcome = await gapApi.handle(eventNo, String(body.handled_by ?? '值班员'))
        break
      case 'replenish':
        outcome = await gapApi.replenish(eventNo, body)
        break
      case 'grant':
        outcome = await gapApi.grant(eventNo, body)
        break
      case 'resend':
        outcome = await gapApi.resend(eventNo, body)
        break
      case 'claim':
        outcome = await gapApi.claim(eventNo, body)
        break
      case 'claim-result':
        outcome = await gapApi.claimResult(eventNo, body)
        break
      case 'close':
        outcome = await gapApi.close(eventNo, body)
        break
      case 'verify':
        outcome = await gapApi.verify(eventNo, String(body.operator ?? '值班员'))
        break
      case 'recover':
        outcome = await gapApi.recover(eventNo, String(body.operator ?? '值班员'))
        break
      case 'end':
        outcome = await gapApi.end(eventNo, String(body.operator ?? '值班员'))
        break
      default:
        throw new Error(`未知动作 ${opName}`)
    }
    showMessage(outcome)
    if (outcome.case) caseDetail.value = outcome.case
    await loadAll()
    await selectEvent(eventNo)
  } catch (error) {
    message.value = { ok: false, text: error instanceof Error ? error.message : '动作执行失败' }
  } finally {
    busyOp.value = null
  }
}

async function queryOriginalClosure() {
  const closureNo = caseDetail.value?.closure?.closure_no
  if (!closureNo) {
    message.value = { ok: false, text: '该事件还没有另一岗的原结案记录' }
    return
  }
  try {
    const closure = await gapApi.getClosure(closureNo)
    message.value = {
      ok: true,
      text: `断线重试查到原结案 ${closure.closure_no}：${closure.closed_by} 于 ${closure.created_at} 结案（${closure.reason}），可凭此继续重送，无需重建案件。`,
    }
  } catch (error) {
    message.value = { ok: false, text: error instanceof Error ? error.message : '原结案查询失败' }
  }
}

async function runScenario() {
  running.value = true
  runLog.value = []
  const log = (line: string) => {
    runLog.value = [...runLog.value, line]
  }
  const step = async (name: string, fn: () => Promise<GapOutcome | { ok: boolean; message: string }>, expectOk = true) => {
    try {
      const outcome = await fn()
      const good = outcome.ok === expectOk
      log(`${good ? 'PASS' : 'CHECK'} ${name}：${outcome.message}`)
      return outcome
    } catch (error) {
      log(`FAIL ${name}：${error instanceof Error ? error.message : String(error)}`)
      return { ok: false, message: '请求异常' }
    }
  }
  try {
    // T27 预置余额 0 配额（已存在则跳过）
    const quotaList = await listModuleEntries('quota', {})
    if (!quotaList.items.some((row) => String(row['配额名称']) === 'T27')) {
      const created = await createQuotaEntry('quota', {
        配额名称: 'T27', 周期类型: '按月', 最大调用: '100', 剩余额度: '0', 负责人: '管理员',
      })
      if (created.ok && created.entry?.id) await runGenericAction('quota', Number(created.entry.id), '配额确认')
      log('PASS 预置 T27 余额 0 配额')
    } else {
      log('INFO T27 配额已存在，沿用当前配置')
    }

    await step('T26 登记→找不到配额', () => gapApi.register({ event_no: 'T26', demand: 50, handled_by: '值班员-甲' }))
    await step('T27 登记→配额用尽', () => gapApi.register({ event_no: 'T27', demand: 20, handled_by: '值班员-甲' }))
    await step('T26 重复登记合并', () => gapApi.register({ event_no: 'T26' }))
    await step('管理员补建 T26', () => gapApi.replenish('T26', { quota_name: 'T26', remaining: 120, max_calls: 500, owner: '管理员-乙' }))
    await step('T26 发放给原调度者 D1', () => gapApi.grant('T26', { dispatcher_id: 'D-REMOTE-01', dispatcher_name: '远端调度者甲', amount: 30 }))
    await step('另一岗结案并重送(改派 D2 应拦截)', () => gapApi.close('T26', {
      closed_by: '另一岗-丙', reason: '确认迟到', resend: true, dispatcher_id: 'D-REMOTE-02',
    }))
    await step('D1 实际领取凭据', () => gapApi.claim('T26', { dispatcher_id: 'D-REMOTE-01' }))
    await step('断线重送不得改派 D2', () => gapApi.resend('T26', { dispatcher_id: 'D-REMOTE-02' }))
    await step('T27 独立补建', () => gapApi.replenish('T27', { remaining: 80, owner: '管理员-乙' }))
    await step('T27 无实际发放禁止恢复(预期失败)', () => gapApi.recover('T27'), false)
    await step('T26 原调度者补交结果→正常恢复', () => gapApi.claimResult('T26', {
      dispatcher_id: 'D-REMOTE-01', amount: 30, picked_up: true,
    }))
    await step('T26 值班核验实际发放', () => gapApi.verify('T26', '值班员-甲'))
    await step('T26 标记已恢复', () => gapApi.recover('T26', '值班员-甲'))
    await step('T26 结束事件', () => gapApi.end('T26', '值班员-甲'))
    log('演练完成：T26 正常恢复并结案，T27 回执保持「仍待发放」且不可无发放恢复。')
    message.value = { ok: true, text: '一键演练完成，详见下方演练日志与案件卡片。' }
    await loadAll()
    await selectEvent('T26')
  } finally {
    running.value = false
  }
}

onMounted(loadAll)
</script>

<style scoped>
.gap-panel { margin-top: 16px; border-top: 2px solid var(--brand); padding-top: 14px; }
.gap-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; }
.gap-head h3 { margin: 0 0 4px; font-size: 17px; }
.gap-sub { margin: 0; color: var(--muted); font-size: 12.5px; max-width: 760px; line-height: 1.7; }
.gap-head-actions { display: flex; gap: 8px; }
.gap-overview { display: flex; flex-wrap: wrap; gap: 10px; margin: 12px 0; }
.gap-chip { background: #fff; border: 1px solid var(--border); border-radius: 8px; padding: 8px 12px; min-width: 104px; flex: 1; }
.gap-chip span { display: block; font-size: 12px; color: var(--muted); }
.gap-chip strong { font-size: 20px; }
.c-not-found { color: #b54708; }
.c-exhausted { color: #b42318; }
.c-normal { color: #15803d; }
.c-pending { color: #1d4ed8; }
.gap-register { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; background: #fff; border: 1px solid var(--border); border-radius: 8px; padding: 12px; margin-bottom: 10px; }
.gap-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
.gap-field.inline { flex-direction: row; align-items: center; gap: 6px; }
.gap-field input { border: 1px solid var(--border); border-radius: 6px; padding: 6px 8px; font-size: 13px; min-width: 150px; }
.gap-field.narrow input { min-width: 90px; }
.gap-message { border-radius: 6px; padding: 8px 12px; font-size: 13px; margin: 8px 0; white-space: pre-wrap; }
.gap-message.ok { background: #ecfdf3; color: #067647; border: 1px solid #abefc6; }
.gap-message.error { background: #fef3f2; color: #b42318; border: 1px solid #fecdca; }
.gap-grid { display: grid; grid-template-columns: minmax(320px, 5fr) minmax(420px, 7fr); gap: 14px; align-items: start; }
.gap-list-col h4, .gap-detail-col h4 { margin: 4px 0 8px; font-size: 14px; }
.gap-event-card { background: #fff; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; margin-bottom: 10px; }
.gap-event-card.selected { border-color: var(--brand); box-shadow: 0 0 0 1px var(--brand) inset; }
.gap-event-top { display: flex; justify-content: space-between; align-items: center; }
.gap-event-title { border: none; background: none; color: var(--brand); font-size: 15px; font-weight: 700; cursor: pointer; padding: 0; }
.gap-status { font-size: 12px; color: var(--muted); }
.gap-badges { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0; }
.badge { display: inline-block; border-radius: 999px; padding: 2px 10px; font-size: 12px; border: 1px solid transparent; }
.badge-not-found { background: #fffaeb; color: #b54708; border-color: #fedf89; }
.badge-exhausted { background: #fef3f2; color: #b42318; border-color: #fecdca; }
.badge-normal { background: #ecfdf3; color: #067647; border-color: #abefc6; }
.badge-pending { background: #eff8ff; color: #175cd3; border-color: #b2ddff; }
.badge-action { background: #eff6ff; color: #1d4ed8; border-color: #bfdbfe; }
.badge-done { background: #f2f4f7; color: #475467; border-color: #e4e7ec; }
.badge-other { background: #f2f4f7; color: #475467; }
.gap-facts { display: grid; grid-template-columns: 1fr 1fr; gap: 4px 12px; margin: 0 0 8px; }
.gap-facts div { display: flex; gap: 6px; font-size: 12px; }
.gap-facts dt { color: var(--muted); flex-shrink: 0; }
.gap-facts dd { margin: 0; word-break: break-all; }
.gap-empty { color: var(--muted); font-size: 13px; padding: 10px; background: #fff; border: 1px dashed var(--border); border-radius: 8px; }
.detail-placeholder { min-height: 200px; display: grid; place-items: center; text-align: center; }
.gap-block { background: #fff; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; margin-bottom: 10px; }
.gap-block h5 { margin: 0 0 8px; font-size: 13px; color: #101828; }
.gap-receipt-line { font-size: 13px; margin: 4px 0; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.gap-receipt-line code { background: #f2f4f7; border-radius: 4px; padding: 1px 6px; font-size: 12px; }
.gap-reason-text, .gap-note { font-size: 12.5px; line-height: 1.7; color: #344054; margin: 6px 0 0; }
.gap-mini-table { font-size: 12px; }
.gap-closure-list { margin-top: 8px; }
.gap-closure-line { font-size: 12px; color: #344054; margin: 4px 0; line-height: 1.6; }
.gap-closure-line code { background: #f2f4f7; border-radius: 4px; padding: 1px 6px; }
.gap-op { border-top: 1px dashed var(--border); padding: 8px 0; }
.gap-op-head { margin-bottom: 6px; }
.gap-op-fields { display: flex; flex-wrap: wrap; gap: 8px; }
.gap-op-fields .gap-field input { min-width: 120px; padding: 5px 8px; }
.btn.small { padding: 3px 10px; font-size: 12px; }
.gap-log-wrap { margin-top: 12px; }
.gap-log-wrap h5 { margin: 0 0 6px; font-size: 13px; }
.gap-log { background: #1e293b; color: #d1e7ff; border-radius: 8px; padding: 12px; font-size: 12px; line-height: 1.7; max-height: 320px; overflow: auto; white-space: pre-wrap; margin: 0; }
.tag-not-found { color: #b54708; }
.tag-exhausted { color: #b42318; }
@media (max-width: 1100px) { .gap-grid { grid-template-columns: 1fr; } }
</style>
