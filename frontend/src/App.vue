<script setup lang="ts">
/**
 * WorkFlowAgent 主工作台（Vue 3 Composition API）
 *
 * 界面结构参考 Reclaim.ai / Sunsama / Amie / Notion Calendar / Linear：
 * - 左栏「任务池」：Sunsama 极简行（勾选框 + 标题 + 优先级轻标 + 右对齐等宽时长），顶部内联「+ 添加任务」
 * - 中栏「今日时间轴」：单列日计划时间轴，自动插入浅灰空档留白，低饱和色块含分点项与单行 AI 排期说明
 * - 右栏「AI 排期引擎」：Reclaim 冲突三件套（Conflict Alert -> RECOMMENDATION 卡片 -> 一句话理由）+ Amie 内联审批 + Linear 轻活动时间线
 */
import { computed, onMounted, ref, watch } from 'vue'
import {
  api,
  type DailyReview,
  type HealthInfo,
  type PlanDraft,
  type PreferenceItem,
  type Priority,
  type ScheduleBlock,
  type TaskItem,
} from './api/client'

const todayStr = new Date().toISOString().slice(0, 10)
const selectedDate = ref(todayStr)
const health = ref<HealthInfo | null>(null)
const tasks = ref<TaskItem[]>([])
const schedule = ref<ScheduleBlock[]>([])
const preferences = ref<PreferenceItem[]>([])

// 左栏顶部内联「+ 添加任务」折叠表单
const showAddForm = ref(false)
const newTaskTitle = ref('')
const newTaskSubtasks = ref('')
const newTaskPriority = ref<Priority>('P1')
const newTaskMinutes = ref(60)

// 右栏 AI 排期面板
const userInput = ref('')
const planDays = ref(1)
const includeExistingTodos = ref(true)
const planning = ref(false)
const approving = ref(false)
const currentDraft = ref<PlanDraft | null>(null)
const errorMsg = ref('')
const infoMsg = ref('')

// 弹窗状态
const showPrefModal = ref(false)
const newPrefKey = ref('')
const newPrefContent = ref('')

const showReviewModal = ref(false)
const reviewing = ref(false)
const dailyReview = ref<DailyReview | null>(null)

const doneBlockCount = computed(() => schedule.value.filter((b) => b.status === 'done').length)
const pendingTaskCount = computed(() => tasks.value.filter((t) => t.status !== 'done').length)

/** 将草案中的时间块按 plan_date 分组并按日期/开始时间排序，便于多日计划清晰预览 */
const groupedDraftBlocks = computed(() => {
  if (!currentDraft.value?.proposed_blocks?.length) return []
  const fallbackDate = currentDraft.value.plan_date
  const map = new Map<string, typeof currentDraft.value.proposed_blocks>()
  for (const pb of currentDraft.value.proposed_blocks) {
    const d = pb.plan_date || fallbackDate
    if (!map.has(d)) map.set(d, [])
    map.get(d)!.push(pb)
  }
  return Array.from(map.entries())
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([date, blocks]) => ({
      date,
      blocks: [...blocks].sort((x, y) => x.start_time.localeCompare(y.start_time)),
    }))
})

/** 将分钟数格式化为 Sunsama 风格的等宽时长，例如 90 -> "1:30"，45 -> "0:45" */
function formatDuration(minutes: number): string {
  const safe = Math.max(0, Math.round(minutes))
  const h = Math.floor(safe / 60)
  const m = safe % 60
  return `${h}:${String(m).padStart(2, '0')}`
}

/** 将 HH:MM 转为当天分钟数，用于计算时间块时长与相邻空档 */
function toMinutes(hhmm: string): number {
  const [h, m] = hhmm.split(':').map(Number)
  return (h || 0) * 60 + (m || 0)
}

function blockDurationLabel(start: string, end: string): string {
  return formatDuration(toMinutes(end) - toMinutes(start))
}

/**
 * 中栏时间轴条目：在已排时间块之间自动插入 Reclaim 风格的“浅灰空档条”
 * 规则：相邻两块间隔 >= 15 分钟时显示一个安静的空档提示（若落在 12:00~13:30 标注午休/空档）
 */
type TimelineEntry =
  | { kind: 'block'; block: ScheduleBlock }
  | { kind: 'gap'; id: string; start: string; end: string; duration: string; label: string }

const timelineEntries = computed<TimelineEntry[]>(() => {
  const items: TimelineEntry[] = []
  const sorted = [...schedule.value].sort((a, b) => a.start_time.localeCompare(b.start_time))

  for (let i = 0; i < sorted.length; i++) {
    const cur = sorted[i]
    if (i > 0) {
      const prev = sorted[i - 1]
      const gapMins = toMinutes(cur.start_time) - toMinutes(prev.end_time)
      if (gapMins >= 15) {
        const isLunch = toMinutes(prev.end_time) >= 11 * 60 + 30 && toMinutes(cur.start_time) <= 14 * 60
        items.push({
          kind: 'gap',
          id: `gap-${prev.id}-${cur.id}`,
          start: prev.end_time,
          end: cur.start_time,
          duration: formatDuration(gapMins),
          label: isLunch ? '午休 / 自由空档' : '自由空档 · 可安排任务',
        })
      }
    }
    items.push({ kind: 'block', block: cur })
  }
  return items
})

/** 将 LangGraph 节点名映射为更易读的中文活动标签（Linear 活动流风格） */
function formatTraceNode(node: string): string {
  const map: Record<string, string> = {
    load_context: '加载上下文',
    analyze_and_plan: 'AI 拆解排期',
    validate_conflicts: '冲突护栏校验',
    reflect_replan: '冲突反思重排',
    self_healing_ok: '自愈通过',
    circuit_breaker: '熔断保护',
    human_approval_gate: '等待人工确认',
    commit_schedule: '日程落库',
  }
  return map[node] || node
}

/** 并行加载系统状态、任务池、当日日程和个人习惯记忆 */
async function loadAll() {
  try {
    const [h, t, s, p] = await Promise.all([
      api.health(),
      api.listTasks(),
      api.listSchedule(selectedDate.value),
      api.listPreferences(),
    ])
    health.value = h
    tasks.value = t
    schedule.value = s
    preferences.value = p
  } catch (err: any) {
    errorMsg.value = err?.message || '连接后端失败，请确认 FastAPI 服务已启动在 8000 端口'
  }
}

/** 日期切换时仅重新拉取对应日期的时间轴 */
watch(selectedDate, async (val) => {
  try {
    schedule.value = await api.listSchedule(val)
  } catch (err: any) {
    errorMsg.value = err?.message || '加载日程失败'
  }
})

/** 手动添加任务：支持将多行文本按行清洗为 subtasks 分点数组 */
async function handleAddTask() {
  const title = newTaskTitle.value.trim()
  if (!title) return
  errorMsg.value = ''
  const subtasks = newTaskSubtasks.value
    .split('\n')
    .map((line) => line.replace(/^[-*•\d.)、\s]+/, '').trim())
    .filter(Boolean)
  try {
    await api.createTask({
      title,
      subtasks,
      priority: newTaskPriority.value,
      estimated_minutes: Number(newTaskMinutes.value) || 60,
      due_date: selectedDate.value,
    })
    newTaskTitle.value = ''
    newTaskSubtasks.value = ''
    showAddForm.value = false
    tasks.value = await api.listTasks()
  } catch (err: any) {
    errorMsg.value = err?.message || '新增任务失败'
  }
}

async function toggleTaskDone(task: TaskItem) {
  const nextStatus = task.status === 'done' ? 'todo' : 'done'
  await api.updateTask(task.id, { status: nextStatus })
  // 双向联动：同步刷新任务池与当日时间轴
  const [t, s] = await Promise.all([api.listTasks(), api.listSchedule(selectedDate.value)])
  tasks.value = t
  schedule.value = s
}

async function handleDeleteTask(id: number) {
  await api.deleteTask(id)
  tasks.value = await api.listTasks()
}

async function toggleBlockDone(block: ScheduleBlock) {
  const next = block.status === 'done' ? 'planned' : 'done'
  await api.updateBlockStatus(block.id, next)
  // 双向联动：同步刷新任务池与当日时间轴
  const [t, s] = await Promise.all([api.listTasks(), api.listSchedule(selectedDate.value)])
  tasks.value = t
  schedule.value = s
}

async function handleDeleteBlock(id: number) {
  await api.deleteBlock(id)
  schedule.value = await api.listSchedule(selectedDate.value)
}

function fillExamplePrompt() {
  userInput.value =
    '今天有几件事需要安排：\n1. 排查一下客户端高并发场景下的内存泄漏日志（比较紧急，大概需要90分钟）\n2. 下午 15:00-16:00 有一个跨部门需求评审会\n3. 整理一份 SQL Server 慢查询索引优化文档（大约60分钟）\n4. 晚上抽 45 分钟刷两道 LangGraph + MCP 面试架构题'
}

/** 触发 LangGraph 规划流程（支持单日或多日跨度）：返回挂起态草案与节点执行轨迹（不会直接写库） */
async function handlePlan() {
  if (!userInput.value.trim()) return
  planning.value = true
  errorMsg.value = ''
  infoMsg.value = ''
  try {
    currentDraft.value = await api.planWork(
      userInput.value.trim(),
      selectedDate.value,
      includeExistingTodos.value,
      planDays.value
    )
  } catch (err: any) {
    errorMsg.value = err?.message || 'AI 规划失败'
  } finally {
    planning.value = false
  }
}

/** 提交人工审批结果（HITL）：批准后恢复挂起的 thread_id 并持久化至 SQLite */
async function handleApprove(approved: boolean) {
  if (!currentDraft.value) return
  approving.value = true
  errorMsg.value = ''
  try {
    const res = await api.approvePlan(currentDraft.value.thread_id, approved)
    currentDraft.value = res
    if (approved) {
      const rangeText =
        res.days && res.days > 1 && res.end_date
          ? `${res.plan_date} ~ ${res.end_date}（共 ${res.days} 天，切换顶部日期即可查看每天安排）`
          : res.plan_date
      infoMsg.value = `已批准并写入 ${res.proposed_blocks.length} 个时间块到 ${rangeText}`
      userInput.value = ''
      await loadAll()
    } else {
      infoMsg.value = '已驳回该草案，未写入数据库。可补充要求后重新生成。'
    }
  } catch (err: any) {
    errorMsg.value = err?.message || '审批操作失败'
  } finally {
    approving.value = false
  }
}

async function handleSavePreference() {
  if (!newPrefKey.value.trim() || !newPrefContent.value.trim()) return
  await api.savePreference(newPrefKey.value.trim(), newPrefContent.value.trim())
  newPrefKey.value = ''
  newPrefContent.value = ''
  preferences.value = await api.listPreferences()
}

async function handleDeletePreference(key: string) {
  await api.deletePreference(key)
  preferences.value = await api.listPreferences()
}

/** 调用晚间复盘 Agent，分析当日完成率并给出明日重排建议 */
async function handleDailyReview() {
  showReviewModal.value = true
  reviewing.value = true
  dailyReview.value = null
  errorMsg.value = ''
  try {
    dailyReview.value = await api.dailyReview(selectedDate.value)
  } catch (err: any) {
    errorMsg.value = err?.message || '生成复盘失败'
    showReviewModal.value = false
  } finally {
    reviewing.value = false
  }
}

onMounted(loadAll)
</script>

<template>
  <div class="app-shell">
    <!-- 顶部极简导航 -->
    <header class="topbar">
      <div class="brand">
        <div class="brand-mark">W</div>
        <h1>WorkFlowAgent<span class="brand-sub">AI 日计划与排期工作台</span></h1>
      </div>

      <div class="topbar-controls">
        <span v-if="health" class="status-dot-pill">
          <span class="status-dot" :class="{ warn: !health.api_configured }"></span>
          {{ health.api_configured ? health.model : '未配置 API Key' }}
        </span>
        <input v-model="selectedDate" type="date" class="date-input" />
        <button class="btn" @click="showPrefModal = true">习惯记忆 · {{ preferences.length }}</button>
        <button class="btn btn-primary" @click="handleDailyReview">晚间复盘</button>
      </div>
    </header>

    <!-- 全局反馈条 -->
    <div v-if="errorMsg" class="banner-wrap">
      <div class="alert alert-error">{{ errorMsg }}</div>
    </div>
    <div v-if="infoMsg" class="banner-wrap">
      <div class="alert alert-ok">{{ infoMsg }}</div>
    </div>

    <!-- 三栏主工作区 -->
    <main class="workspace">
      <!-- 1. 左栏：任务池（Sunsama 风格：无边框、4 要素、时长右对齐等宽） -->
      <section class="col col-tasks">
        <div class="col-header">
          <h2 class="col-title">任务池</h2>
          <span class="col-meta">{{ pendingTaskCount }} 待办 / {{ tasks.length }}</span>
        </div>

        <div class="col-body">
          <!-- 贴着列顶部的「+ 添加任务」入口 -->
          <button v-if="!showAddForm" class="add-task-trigger" @click="showAddForm = true">
            + 添加任务
          </button>

          <div v-else class="add-task-form">
            <input
              v-model="newTaskTitle"
              class="input"
              placeholder="输入任务标题，回车提交..."
              @keyup.enter="handleAddTask"
            />
            <textarea
              v-model="newTaskSubtasks"
              class="textarea"
              style="min-height: 54px"
              placeholder="可选：具体分点项（每行一条）"
            />
            <div class="add-task-row">
              <select v-model="newTaskPriority" class="select">
                <option value="P0">P0</option>
                <option value="P1">P1</option>
                <option value="P2">P2</option>
                <option value="P3">P3</option>
              </select>
              <input
                v-model.number="newTaskMinutes"
                type="number"
                min="15"
                step="15"
                class="input"
                style="width: 72px"
                title="预估分钟数"
              />
              <button class="btn btn-primary btn-sm" style="flex: 1" @click="handleAddTask">保存</button>
              <button class="btn btn-ghost btn-sm" @click="showAddForm = false">取消</button>
            </div>
          </div>

          <div v-if="tasks.length === 0" class="empty-state">
            任务池为空<br />点击上方「+ 添加任务」或直接让右侧 AI 拆解
          </div>

          <div class="task-list">
            <div v-for="t in tasks" :key="t.id" class="task-row" :class="{ done: t.status === 'done' }">
              <input
                type="checkbox"
                class="task-check"
                :checked="t.status === 'done'"
                @change="toggleTaskDone(t)"
              />
              <span class="task-row-title" @click="toggleTaskDone(t)">{{ t.title }}</span>
              <div class="task-row-right">
                <span class="prio-tag" :class="`prio-${t.priority}`">{{ t.priority }}</span>
                <span class="dur-mono" :title="`约 ${t.estimated_minutes} 分钟`">
                  {{ formatDuration(t.estimated_minutes) }}
                </span>
                <button class="btn btn-ghost btn-ghost-danger row-del" @click="handleDeleteTask(t.id)">×</button>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- 2. 中栏：今日时间轴（Notion Calendar + Reclaim 风格：浅灰空档 + 低饱和时间块） -->
      <section class="col">
        <div class="col-header">
          <h2 class="col-title">今日时间轴 · {{ selectedDate }}</h2>
          <span class="col-meta">{{ doneBlockCount }}/{{ schedule.length }} 完成</span>
        </div>

        <div class="col-body">
          <div v-if="timelineEntries.length === 0" class="empty-state">
            今日暂无已排时间块<br />在右侧输入工作内容，由 AI 生成不冲突的时间块方案
          </div>

          <div class="timeline-list">
            <template v-for="entry in timelineEntries" :key="entry.kind === 'gap' ? entry.id : `blk-${entry.block.id}`">
              <!-- 空档浅灰留白条 -->
              <div v-if="entry.kind === 'gap'" class="timeline-gap">
                <span>{{ entry.label }}</span>
                <span class="timeline-gap-time">{{ entry.start }}–{{ entry.end }} · {{ entry.duration }}</span>
              </div>

              <!-- 已排时间块 -->
              <div
                v-else
                class="timeline-block"
                :class="[`prio-border-${entry.block.priority}`, { done: entry.block.status === 'done' }]"
              >
                <div class="block-head">
                  <div class="block-head-left">
                    <span class="block-time">{{ entry.block.start_time }}–{{ entry.block.end_time }}</span>
                    <span class="prio-tag" :class="`prio-${entry.block.priority}`">{{ entry.block.priority }}</span>
                    <span class="block-title">{{ entry.block.title }}</span>
                  </div>
                  <div class="block-head-right">
                    <span class="dur-mono">{{ blockDurationLabel(entry.block.start_time, entry.block.end_time) }}</span>
                    <button class="btn btn-sm" @click="toggleBlockDone(entry.block)">
                      {{ entry.block.status === 'done' ? '恢复' : '完成' }}
                    </button>
                    <button
                      class="btn btn-ghost btn-ghost-danger row-del"
                      @click="handleDeleteBlock(entry.block.id)"
                    >
                      ×
                    </button>
                  </div>
                </div>

                <!-- 保留的具体任务分点项 -->
                <ul v-if="entry.block.subtasks && entry.block.subtasks.length" class="subtask-list">
                  <li v-for="(st, idx) in entry.block.subtasks" :key="idx">{{ st }}</li>
                </ul>

                <!-- Linear 风格单行 AI 排期理由 -->
                <div v-if="entry.block.rationale" class="ai-inline-note">
                  <span class="ai-inline-tag">AI 排期</span>
                  <span>{{ entry.block.rationale }}</span>
                </div>
              </div>
            </template>
          </div>
        </div>
      </section>

      <!-- 3. 右栏：AI 排期引擎（Reclaim 冲突三件套 + Amie 内联审批 + Linear 轻活动流） -->
      <section class="col">
        <div class="col-header">
          <h2 class="col-title">AI 排期引擎</h2>
          <button class="btn btn-ghost btn-sm" @click="fillExamplePrompt">填入示例</button>
        </div>

        <div class="col-body">
          <div class="ai-composer">
            <textarea
              v-model="userInput"
              class="textarea"
              placeholder="输入今天的工作内容、碎片待办或会议纪要，AI 会自动拆解任务、避开已有日程并生成时间块方案..."
            />
            <div class="ai-composer-footer">
              <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
                <select v-model.number="planDays" class="select" title="选择规划跨度天数">
                  <option :value="1">规划 1 天（仅当日）</option>
                  <option :value="3">规划 3 天</option>
                  <option :value="7">规划 7 天（周计划）</option>
                  <option :value="14">规划 14 天</option>
                </select>
                <label class="checkbox-label">
                  <input v-model="includeExistingTodos" type="checkbox" />
                  纳入未排期待办
                </label>
              </div>
              <button class="btn btn-primary" :disabled="planning || !userInput.trim()" @click="handlePlan">
                {{ planning ? '规划与冲突校验中...' : '生成排期草案' }}
              </button>
            </div>
          </div>

          <!-- Reclaim 冲突三件套 · 1：橙色 Conflict Alert（仅存在未消除冲突时展示） -->
          <div v-if="currentDraft?.conflicts_detected?.length" class="conflict-card">
            <div class="conflict-badge">Conflict Alert</div>
            <ul style="margin: 0; padding-left: 16px">
              <li v-for="(c, i) in currentDraft.conflicts_detected" :key="i">{{ c }}</li>
            </ul>
          </div>

          <!-- Reclaim 冲突三件套 · 2 & 3：紫色 RECOMMENDATION 卡片 + 一句话总结 + 内联审批动作 -->
          <div v-if="currentDraft" class="rec-card">
            <div class="rec-header">
              <span class="rec-kicker">AI Recommendation</span>
              <div style="display: flex; gap: 6px; align-items: center; flex-wrap: wrap">
                <span v-if="currentDraft.retry_count && currentDraft.retry_count > 0" class="status-chip">
                  自动纠偏 {{ currentDraft.retry_count }} 次
                </span>
                <span
                  class="status-chip"
                  :class="{
                    warn: currentDraft.status === 'waiting_approval',
                    done: currentDraft.status === 'committed',
                  }"
                >
                  {{
                    currentDraft.status === 'waiting_approval'
                      ? '待人工确认'
                      : currentDraft.status === 'committed'
                        ? '已写入日程'
                        : '已驳回'
                  }}
                </span>
              </div>
            </div>

            <div class="rec-summary">{{ currentDraft.analysis_summary }}</div>

            <!-- 建议时间块（多日规划时自动按日期分组展示，点击日期可跳转中栏查看） -->
            <div v-if="groupedDraftBlocks.length" class="section-kicker">
              <span>
                建议时间块
                <template v-if="currentDraft.days && currentDraft.days > 1 && currentDraft.end_date">
                  （{{ currentDraft.plan_date }} ~ {{ currentDraft.end_date }}）
                </template>
              </span>
              <span>{{ groupedDraftBlocks.length }} 天 / {{ currentDraft.proposed_blocks.length }} 段</span>
            </div>

            <div v-for="group in groupedDraftBlocks" :key="group.date" class="draft-list">
              <div
                v-if="groupedDraftBlocks.length > 1 || group.date !== selectedDate"
                class="section-kicker"
                style="margin-top: 4px"
              >
                <span style="font-family: var(--mono); color: var(--text-2)">{{ group.date }}</span>
                <button class="btn btn-ghost btn-sm" @click="selectedDate = group.date">查看该日 →</button>
              </div>
              <div v-for="(pb, i) in group.blocks" :key="`${group.date}-${i}`" class="draft-item">
                <div class="block-head">
                  <div class="block-head-left">
                    <span class="block-time">{{ pb.start_time }}–{{ pb.end_time }}</span>
                    <span class="prio-tag" :class="`prio-${pb.priority}`">{{ pb.priority }}</span>
                    <span class="block-title">{{ pb.task_title }}</span>
                  </div>
                  <span class="dur-mono">{{ blockDurationLabel(pb.start_time, pb.end_time) }}</span>
                </div>
                <ul v-if="pb.subtasks && pb.subtasks.length" class="subtask-list">
                  <li v-for="(st, sIdx) in pb.subtasks" :key="sIdx">{{ st }}</li>
                </ul>
                <div class="ai-inline-note">
                  <span class="ai-inline-tag">理由</span>
                  <span>{{ pb.rationale }}</span>
                </div>
              </div>
            </div>

            <!-- Amie 风格：确认动作内联在建议流下方 -->
            <div v-if="currentDraft.status === 'waiting_approval'" class="draft-actions">
              <button class="btn btn-ok" style="flex: 1" :disabled="approving" @click="handleApprove(true)">
                {{ approving ? '写入中...' : '批准并写入日程' }}
              </button>
              <button class="btn" :disabled="approving" @click="handleApprove(false)">驳回</button>
            </div>
          </div>

          <!-- Linear 风格轻活动时间线（替代原来的暗色终端框） -->
          <div v-if="currentDraft?.traces?.length">
            <div class="section-kicker">
              <span>Agent 执行记录</span>
              <span style="font-family: var(--mono)">{{ currentDraft.thread_id.slice(-8) }}</span>
            </div>
            <div class="activity-feed">
              <div v-for="(tr, idx) in currentDraft.traces" :key="idx" class="activity-row">
                <span
                  class="activity-dot"
                  :class="{
                    waiting: tr.status === 'waiting_approval',
                    ok: tr.node === 'commit_schedule' || tr.node === 'self_healing_ok',
                  }"
                ></span>
                <div>
                  <span class="activity-node">{{ formatTraceNode(tr.node) }}</span>
                  <span style="margin-left: 6px">{{ tr.summary }}</span>
                </div>
              </div>
            </div>
          </div>
        </div>
      </section>
    </main>

    <!-- 习惯记忆弹窗 -->
    <div v-if="showPrefModal" class="modal-mask" @click.self="showPrefModal = false">
      <div class="modal-card">
        <div class="modal-header">
          <h3>个人工作习惯记忆</h3>
          <button class="btn btn-sm" @click="showPrefModal = false">关闭</button>
        </div>
        <div style="display: flex; flex-direction: column; gap: 10px">
          <div v-for="p in preferences" :key="p.key" class="draft-item">
            <div class="block-head">
              <strong style="font-size: 13px">{{ p.key }}</strong>
              <button class="btn btn-ghost btn-ghost-danger btn-sm" @click="handleDeletePreference(p.key)">删除</button>
            </div>
            <div style="font-size: 13px; color: var(--text-2); margin-top: 4px">{{ p.content }}</div>
          </div>

          <div class="add-task-form">
            <input v-model="newPrefKey" class="input" placeholder="记忆标识（如 friday_review）" />
            <input v-model="newPrefContent" class="input" placeholder="习惯描述（如 周五下午16:00留1小时做周报）" />
            <button class="btn btn-primary" @click="handleSavePreference">保存习惯记忆</button>
          </div>
        </div>
      </div>
    </div>

    <!-- 晚间复盘弹窗 -->
    <div v-if="showReviewModal" class="modal-mask" @click.self="showReviewModal = false">
      <div class="modal-card">
        <div class="modal-header">
          <h3>晚间 AI 复盘 · {{ selectedDate }}</h3>
          <button class="btn btn-sm" @click="showReviewModal = false">关闭</button>
        </div>
        <div v-if="reviewing" class="empty-state">正在调用 Gemini 分析今日执行情况...</div>
        <div v-else-if="dailyReview" style="display: flex; flex-direction: column; gap: 12px; font-size: 13.5px">
          <div class="alert alert-ok">
            今日时间块完成率：<strong>{{ dailyReview.completion_rate }}%</strong>（{{ dailyReview.completed_count }} / {{ dailyReview.total_count }}）
          </div>
          <div>
            <div class="section-kicker">执行总结</div>
            <p style="margin: 4px 0; color: var(--text-2)">{{ dailyReview.summary }}</p>
          </div>
          <div>
            <div class="section-kicker">效率瓶颈</div>
            <ul class="subtask-list">
              <li v-for="(item, idx) in dailyReview.bottlenecks" :key="idx">{{ item }}</li>
            </ul>
          </div>
          <div>
            <div class="section-kicker">明日重排建议</div>
            <ul class="subtask-list">
              <li v-for="(item, idx) in dailyReview.tomorrow_suggestions" :key="idx">{{ item }}</li>
            </ul>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
