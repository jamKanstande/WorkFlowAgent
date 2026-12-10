/**
 * 后端 API 客户端封装
 * 所有 /api 请求在开发模式下由 vite.config.ts 自动代理至 http://127.0.0.1:8000
 */

export type Priority = 'P0' | 'P1' | 'P2' | 'P3'
export type TaskStatus = 'todo' | 'in_progress' | 'done'

export interface HealthInfo {
  status: string
  model: string
  api_configured: boolean
  workday: string
}

export interface TaskItem {
  id: number
  title: string
  description: string
  subtasks: string[]
  priority: Priority
  status: TaskStatus
  estimated_minutes: number
  due_date?: string | null
  tags: string[]
  created_at: string
  updated_at: string
}

export interface ScheduleBlock {
  id: number
  task_id?: number | null
  title: string
  plan_date: string
  start_time: string
  end_time: string
  priority: Priority
  rationale: string
  subtasks: string[]
  status: 'planned' | 'done' | 'cancelled'
}

export interface PreferenceItem {
  key: string
  content: string
  updated_at?: string
}

export interface ProposedTask {
  title: string
  description: string
  subtasks: string[]
  priority: Priority
  estimated_minutes: number
  tags: string[]
}

export interface ProposedBlock {
  task_title: string
  /** 该时间块所属日期 YYYY-MM-DD（多日规划时用于按日期分组展示与落库） */
  plan_date?: string
  start_time: string
  end_time: string
  priority: Priority
  rationale: string
  subtasks: string[]
}

export interface TraceStep {
  node: string
  summary: string
  status: 'done' | 'waiting_approval' | 'error'
}

export interface PlanDraft {
  thread_id: string
  plan_date: string
  end_date?: string
  days?: number
  status: 'waiting_approval' | 'committed' | 'rejected'
  analysis_summary: string
  proposed_tasks: ProposedTask[]
  proposed_blocks: ProposedBlock[]
  conflicts_detected: string[]
  /** 本次规划触发冲突自动反思重排的次数 */
  retry_count?: number
  traces: TraceStep[]
}

export interface DailyReview {
  plan_date: string
  completion_rate: number
  completed_count: number
  total_count: number
  summary: string
  bottlenecks: string[]
  tomorrow_suggestions: string[]
}

/** 统一 fetch 封装：自动附加 JSON 头并解析 FastAPI 返回的 detail 错误信息 */
async function request<T>(url: string, options?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  })
  if (!res.ok) {
    let detail = `请求失败 (${res.status})`
    try {
      const data = await res.json()
      if (data?.detail) detail = data.detail
    } catch {
      // ignore json parse error
    }
    throw new Error(detail)
  }
  return res.json() as Promise<T>
}

export const api = {
  /** 系统健康状态与模型配置检查 */
  health: () => request<HealthInfo>('/api/health'),

  /** 任务池 CRUD */
  listTasks: () => request<TaskItem[]>('/api/tasks'),
  createTask: (payload: {
    title: string
    priority: Priority
    estimated_minutes: number
    description?: string
    subtasks?: string[]
    due_date?: string
  }) => request<TaskItem>('/api/tasks', { method: 'POST', body: JSON.stringify(payload) }),
  updateTask: (id: number, payload: Partial<TaskItem>) =>
    request<TaskItem>(`/api/tasks/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteTask: (id: number) => request<{ deleted: boolean }>(`/api/tasks/${id}`, { method: 'DELETE' }),

  /** 当日时间块 CRUD */
  listSchedule: (planDate: string) =>
    request<ScheduleBlock[]>(`/api/schedule?plan_date=${encodeURIComponent(planDate)}`),
  updateBlockStatus: (id: number, status: 'planned' | 'done' | 'cancelled') =>
    request<ScheduleBlock>(`/api/schedule/${id}?status=${status}`, { method: 'PATCH' }),
  deleteBlock: (id: number) => request<{ deleted: boolean }>(`/api/schedule/${id}`, { method: 'DELETE' }),

  /** 个人工作习惯记忆 CRUD */
  listPreferences: () => request<PreferenceItem[]>('/api/preferences'),
  savePreference: (key: string, content: string) =>
    request<PreferenceItem>('/api/preferences', { method: 'POST', body: JSON.stringify({ key, content }) }),
  deletePreference: (key: string) =>
    request<{ deleted: boolean }>(`/api/preferences/${encodeURIComponent(key)}`, { method: 'DELETE' }),

  /** LangGraph 规划引擎：生成草案（支持 1~14 天跨度并挂起） / 人工审批恢复 / 晚间复盘 */
  planWork: (user_input: string, plan_date: string, include_existing_todos = true, days = 1) =>
    request<PlanDraft>('/api/agent/plan', {
      method: 'POST',
      body: JSON.stringify({ user_input, plan_date, include_existing_todos, days }),
    }),
  approvePlan: (thread_id: string, approved: boolean, feedback = '') =>
    request<PlanDraft>('/api/agent/approve', {
      method: 'POST',
      body: JSON.stringify({ thread_id, approved, feedback }),
    }),
  dailyReview: (plan_date: string) =>
    request<DailyReview>('/api/agent/review', {
      method: 'POST',
      body: JSON.stringify({ plan_date }),
    }),
}
