import { useCallback, useEffect, useRef, useState } from 'react'

export type StreamStatus = 'idle' | 'connecting' | 'running' | 'done' | 'failed' | 'error' | 'waiting'

// ── 步骤定义 ─────────────────────────────────────────────
export type StepId = 'init' | 'fetch' | 'parse' | 'filter' | 'dedup' | 'save'
export type StepStatus = 'pending' | 'active' | 'done' | 'skipped' | 'error'

export interface StepState {
  id: StepId
  label: string
  status: StepStatus
  detail: string
  startedAt: number | null
  durationMs: number | null
}

// ── 原始事件 ─────────────────────────────────────────────
export interface StreamEvent {
  id: string
  // 服务端全局递增序号（SSE id: 帧或 payload.seq）：断线续传游标与去重主键
  seq?: number
  type: string
  message: string
  data?: Record<string, unknown>
  timestamp?: string
}

// ── 条目预览 ─────────────────────────────────────────────
export interface ItemPreview {
  title: string
  url: string
  summary?: string
}

// ── 事件类型 → 步骤映射 ─────────────────────────────────
const EVENT_TO_STEP: Record<string, { step: StepId; activate?: boolean; done?: boolean; skip?: boolean; error?: boolean }> = {
  step_init:       { step: 'init',   done: true  },
  fetch_connecting:{ step: 'fetch',  activate: true },
  fetch_done:      { step: 'fetch',  done: true  },
  fetch_error:     { step: 'fetch',  error: true },
  fetch_retry:     { step: 'fetch',  activate: true },
  parse_start:     { step: 'parse',  activate: true },
  parse_done:      { step: 'parse',  done: true  },
  parse_error:     { step: 'parse',  error: true },
  filter_start:    { step: 'filter', activate: true },
  filter_done:     { step: 'filter', done: true  },
  filter_skip:     { step: 'filter', skip: true  },
  dedup_start:     { step: 'dedup',  activate: true },
  dedup_done:      { step: 'dedup',  done: true  },
  save_start:      { step: 'save',   activate: true },
  save_done:       { step: 'save',   done: true  },
  save_skip:       { step: 'save',   skip: true  },
}

const INITIAL_STEPS: StepState[] = [
  { id: 'init',  label: '加载配置',  status: 'pending', detail: '', startedAt: null, durationMs: null },
  { id: 'fetch', label: '网络抓取',  status: 'pending', detail: '', startedAt: null, durationMs: null },
  { id: 'parse', label: '解析内容',  status: 'pending', detail: '', startedAt: null, durationMs: null },
  { id: 'filter',label: '关键词过滤',status: 'pending', detail: '', startedAt: null, durationMs: null },
  { id: 'dedup', label: '去重',      status: 'pending', detail: '', startedAt: null, durationMs: null },
  { id: 'save',  label: '写入数据库',status: 'pending', detail: '', startedAt: null, durationMs: null },
]

function cloneSteps(steps: StepState[]): StepState[] {
  return steps.map((s) => ({ ...s }))
}

// E2: 指数退避 — 1s → 2s → 4s → 8s → 16s → 30s max
function backoffDelay(attempt: number): number {
  return Math.min(1000 * Math.pow(2, attempt), 30_000)
}

// 事件日志滑动窗口上限：防长任务内存无限增长；写满后丢弃最旧的事件
const MAX_EVENTS = 500

function pushEvent(prev: StreamEvent[], evt: StreamEvent): StreamEvent[] {
  return prev.length >= MAX_EVENTS ? [...prev.slice(-(MAX_EVENTS - 1)), evt] : [...prev, evt]
}

// 无活动的卡住警告阈值（毫秒），文案直接引用同一常量避免两处数字漂移
const STUCK_TIMEOUT_MS = 25_000

/**
 * 事件时间 → 服务器端 epoch 毫秒。步骤耗时以此为唯一真相：
 * performance.now() 只能测到"事件到达本机"的间隔——SSE 在一次快速执行
 * 结束后把全部事件一口气送达（断线重放更是整批到达），客户端测出的
 * 步骤耗时全是网络突发延迟（表现为一排 0ms），与真实抓取流程无关。
 * 服务端时间戳（毫秒精度）在实时与重放两条路径下是同一份数据。
 */
function serverEventMs(evt: StreamEvent): number {
  if (evt.timestamp) {
    const parsed = Date.parse(evt.timestamp)
    if (!Number.isNaN(parsed)) return parsed
  }
  return Date.now()
}

// E1: 安全提取 hint 字段（避免 any）
function extractHint(data: Record<string, unknown> | undefined): string | undefined {
  if (data && typeof data === "object" && "hint" in data) {
    const hint = data.hint
    return typeof hint === "string" ? hint : undefined
  }
  return undefined
}

// 持久化事件的服务端 id 是 uuid；connected/stuck-warning 等客户端合成帧
// 不参与去重（跨重连的 connected 帧是正常路径，不能当成重复丢弃）
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

// 已见事件 uuid 滑动集合上限：防御旧服务端无 seq 的重复推送
const SEEN_IDS_CAP = 800

// ── Hook ─────────────────────────────────────────────────
export function useTaskEventStream({ taskId, active }: { taskId: string | null; active: boolean }) {
  const [events, setEvents]         = useState<StreamEvent[]>([])
  const [steps, setSteps]           = useState<StepState[]>(cloneSteps(INITIAL_STEPS))
  const [status, setStatus]         = useState<StreamStatus>('idle')
  const [preview, setPreview]       = useState<ItemPreview[]>([])
  const [finalData, setFinalData]   = useState<Record<string, unknown> | null>(null)

  const abortRef   = useRef<AbortController | null>(null)
  const bottomRef  = useRef<HTMLDivElement | null>(null)
  const stepsRef   = useRef<StepState[]>(cloneSteps(INITIAL_STEPS))
  const retryCount = useRef(0)
  const retryTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const lastEventIdRef = useRef<string>("")
  // 断线恢复协议：已应用的最大 seq（重放与实时两侧共用一份水位线，
  // 重复帧直接丢弃，状态机不重复应用）+ 已见 uuid 集合兜底
  const lastSeqRef   = useRef<number>(0)
  const seenIdsRef   = useRef<Set<string>>(new Set())

  const reset = useCallback(() => {
    abortRef.current?.abort()
    clearTimeout(retryTimer.current ?? undefined)
    const fresh = cloneSteps(INITIAL_STEPS)
    stepsRef.current = fresh
    setSteps(fresh)
    setEvents([])
    setPreview([])
    setFinalData(null)
    setStatus('idle')
    retryCount.current = 0
    lastEventIdRef.current = ""
    lastSeqRef.current = 0
    seenIdsRef.current = new Set()
  }, [])

  // 幂等闸门：水位线以下的 seq（补发与实时重叠窗口）与已见 uuid
  // 一律跳过——重放/实时重复到达时日志不重复、步骤状态不倒退
  const isDuplicateEvent = useCallback((evt: StreamEvent): boolean => {
    if (evt.seq != null) {
      if (evt.seq <= lastSeqRef.current) return true
      lastSeqRef.current = evt.seq
    }
    if (evt.id && UUID_RE.test(evt.id)) {
      if (seenIdsRef.current.has(evt.id)) return true
      if (seenIdsRef.current.size >= SEEN_IDS_CAP) seenIdsRef.current.clear()
      seenIdsRef.current.add(evt.id)
    }
    return false
  }, [])

  const applyEvent = useCallback((evt: StreamEvent) => {
    const mapping = EVENT_TO_STEP[evt.type]
    if (!mapping) return

    const eventMs = serverEventMs(evt)
    const next   = cloneSteps(stepsRef.current)
    const target = next.find((s) => s.id === mapping.step)
    if (!target) return

    if (mapping.activate && target.status === 'pending') {
      target.status    = 'active'
      target.startedAt = eventMs
      target.detail    = evt.message
    } else if (mapping.done) {
      if (target.status === 'active' && target.startedAt != null) {
        // 同一事件时间戳既是开始也是结束参照——耗时 = 服务端相邻边界差
        target.durationMs = Math.max(0, eventMs - target.startedAt)
      }
      target.status = 'done'
      target.detail = evt.message
    } else if (mapping.skip) {
      target.status = 'skipped'
      target.detail = evt.message
    } else if (mapping.error) {
      target.status = 'error'
      target.detail = evt.message
    }

    stepsRef.current = next
    setSteps(next)
  }, [])

  // failure 事件到达时把当前进行中的步骤标红，避免流水线停在"进行中"
  const markActiveStepFailed = useCallback((detail: string) => {
    const next = cloneSteps(stepsRef.current).map((s) =>
      s.status === 'active' ? { ...s, status: 'error' as StepStatus, detail } : s)
    stepsRef.current = next
    setSteps(next)
  }, [])

  useEffect(() => {
    if (!taskId || !active) return

    abortRef.current?.abort()
    clearTimeout(retryTimer.current ?? undefined)
    const controller = new AbortController()
    abortRef.current = controller

    const fresh = cloneSteps(INITIAL_STEPS)
    stepsRef.current = fresh
    setSteps(fresh)
    setEvents([])
    setPreview([])
    setFinalData(null)
    setStatus('waiting')
    retryCount.current = 0
    lastEventIdRef.current = ""
    lastSeqRef.current = 0
    seenIdsRef.current = new Set()

    const stuckTimerId = setTimeout(() => {
      if (controller.signal.aborted) return
      setEvents((prev) => [...prev, {
        id: 'stuck-warning',
        type: 'warning',
        message: `⚠️ 超过 ${STUCK_TIMEOUT_MS / 1000} 秒无活动，执行可能卡住。请检查任务状态是否为 active，或重启服务。`,
      }])
    }, STUCK_TIMEOUT_MS)

    ;(async () => {
      const MAX_RETRIES = 5

      // 统一的退避重试等待：await 返回后由调用方 continue 下一轮循环。
      // 等待同时监听 abort——卸载/重置时立即唤醒，否则悬挂的 await 会
      // 让 while(true) 永远走不到顶部的中止检查（每次关/开面板泄漏一个
      // 僵尸闭包）。
      const retryWait = async (message: string): Promise<void> => {
        retryCount.current++
        const delay = backoffDelay(retryCount.current - 1)
        setStatus('connecting')
        setEvents((prev) => pushEvent(prev, {
          id: `retry-${retryCount.current}`,
          type: 'warning',
          message,
        }))
        await new Promise<void>((resolve) => {
          const timer = setTimeout(resolve, delay)
          retryTimer.current = timer
          controller.signal.addEventListener('abort', () => {
            clearTimeout(timer)
            resolve()
          }, { once: true })
        })
      }
      const canRetry = () => retryCount.current < MAX_RETRIES && !controller.signal.aborted

      while (true) {
        if (controller.signal.aborted) break

        try {
          const headers: Record<string, string> = {}
          if (lastEventIdRef.current) {
            headers["Last-Event-ID"] = lastEventIdRef.current
          }

          const res = await fetch(`/api/tasks/${taskId}/events`, {
            credentials: 'include',
            signal: controller.signal,
            headers,
          })

          if (!res.ok || !res.body) {
            if (res.status === 401) {
              // 裸 fetch 不经过 axios 拦截器：会话过期走统一登出链路
              clearTimeout(stuckTimerId)
              localStorage.removeItem('devhunter_auth')
              window.dispatchEvent(new Event('devhunter:auth-expired'))
              return
            }
            // 瞬时 5xx / 代理错误与网络中断同等待遇：退避重试而非终态
            if (canRetry()) {
              await retryWait(`⚠️ 连接失败（HTTP ${res.status}），${(backoffDelay(retryCount.current) / 1000).toFixed(0)}s 后自动重试`)
              continue
            }
            clearTimeout(stuckTimerId)
            setStatus('error')
            return
          }

          clearTimeout(stuckTimerId)
          setStatus('running')
          retryCount.current = 0

          const reader  = res.body.getReader()
          const decoder = new TextDecoder()
          let   buffer  = ''
          // 原生 SSE id: 行（seq 游标）与其 data: 帧逐帧关联
          let   pendingSseId: string | null = null

          const processEvent = (evt: StreamEvent): 'terminal' | null => {
            if (isDuplicateEvent(evt)) return null

            // 断线续传游标优先用全局递增 seq（同毫秒事件 uuid 无法排序）
            const cursor = evt.seq != null ? String(evt.seq) : evt.id
            if (cursor && cursor !== 'connected' && cursor !== 'timeout') {
              lastEventIdRef.current = cursor
            }

            applyEvent(evt)

            if (evt.type === 'items_preview' && Array.isArray(evt.data?.items)) {
              setPreview(evt.data.items as ItemPreview[])
            }

            // 终态事件同样要进日志：否则失败原因只存在于 finalData，
            // 原始日志里看不到任何线索（本次报障的直接现象）
            if (evt.type !== 'connected') {
              setEvents((prev) => pushEvent(prev, evt))
            }

            if (['success', 'failure', 'warning'].includes(evt.type)) {
              setFinalData(evt.data ?? null)
              // failure 必须落到 failed，之前在 done 上，UI 会显示"已完成"
              setStatus(evt.type === 'failure' ? 'failed' : 'done')
              if (evt.type === 'failure') markActiveStepFailed(evt.message)
              clearTimeout(stuckTimerId)
              return 'terminal'
            }

            if (evt.type === 'diagnostic') {
              const hint = extractHint(evt.data)
              if (hint === 'worker_not_started') {
                setEvents((prev) => pushEvent(prev, {
                  id: 'diagnostic-warn',
                  type: 'warning',
                  message: '⚠️ Worker 尚未响应，任务可能卡在队列中，或 APScheduler 未正确加载该任务。请检查任务状态是否为 active。',
                }))
              }
            }
            return null
          }

          while (true) {
            const { done, value: chunk } = await reader.read()
            if (done) {
              // 处理缓冲区中剩余的不完整数据
              if (buffer.trim().startsWith('data: ')) {
                try {
                  const evt: StreamEvent = JSON.parse(buffer.trim().slice(6))
                  processEvent(evt)
                } catch { /* ignore parse error */ }
              }
              clearTimeout(stuckTimerId)
              break
            }

            buffer += decoder.decode(chunk, { stream: true })
            const lines = buffer.split('\n')
            buffer = lines.pop() ?? ''


            for (const line of lines) {
              if (line.startsWith('id: ')) {
                pendingSseId = line.slice(4).trim()
                continue
              }
              if (!line.startsWith('data: ')) continue
              try {
                const raw: StreamEvent = JSON.parse(line.slice(6))
                const sseSeq = pendingSseId != null && /^\d+$/.test(pendingSseId)
                  ? Number(pendingSseId)
                  : undefined
                pendingSseId = null
                const evt: StreamEvent = { ...raw, seq: raw.seq ?? sseSeq }

                if (processEvent(evt) === 'terminal') return

              } catch { /* ignore parse error */ }
            }
          }

          // 走到这里说明流被服务端干净关闭（reader done）但未收到终态事件
          // （success/failure/warning 会直接 return）——多为服务端重启或代理断开。
          // 视同连接中断走重试，而不是永久停在"等待 Worker 响应"的误导提示上。
          if (canRetry()) {
            const delay = backoffDelay(retryCount.current)
            await retryWait(`⚠️ 连接被服务端关闭，${(delay / 1000).toFixed(0)}s 后自动重连`)
            continue
          }

          clearTimeout(stuckTimerId)
          setStatus('error')
          setEvents((prev) => pushEvent(prev, {
            id: 'final-error',
            type: 'warning',
            message: `⚠️ 连接多次被关闭，已重试 ${MAX_RETRIES} 次。请手动刷新页面重试。`,
          }))
          return

        } catch (err: unknown) {
          if ((err as Error).name === 'AbortError') {
            clearTimeout(stuckTimerId)
            return
          }
          if (canRetry()) {
            const delay = backoffDelay(retryCount.current)
            await retryWait(`⚠️ 连接中断，${(delay / 1000).toFixed(0)}s 后自动重试`)
            continue
          }
          clearTimeout(stuckTimerId)
          setStatus('error')
          setEvents((prev) => pushEvent(prev, {
            id: 'final-error',
            type: 'warning',
            message: `⚠️ 连接失败，已重试 ${MAX_RETRIES} 次。请手动刷新页面重试。`,
          }))
          return
        }
      }
    })()

    return () => {
      controller.abort()
      clearTimeout(stuckTimerId)
      clearTimeout(retryTimer.current ?? undefined)
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskId, active])

  // 自动滚动改由消费方实现：是否跟随取决于用户在滚动容器里的位置，
  // hook 拿不到该容器——强制滚底会拽回正在上翻看历史的用户

  return { events, steps, status, preview, finalData, reset, bottomRef }
}
