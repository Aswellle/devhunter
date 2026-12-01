import { useState, useMemo, useCallback, useEffect, useRef } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'
import { ChevronDown, ChevronRight, CheckCheck, Check, Star, Rss, Trash2, X, Layers, RefreshCw } from 'lucide-react'
import { clsx } from 'clsx'
import { itemsApi } from '../api/items'
import { queryKeys } from '../api/queryKeys'
import { tasksApi } from '../api/tasks'
import { threadsApi } from '../api/threads'
import { errorMessage } from '../api/client'
import { ItemsFilterBar } from '../components/items/ItemsFilterBar'
import { ItemTimeline } from '../components/items/ItemTimeline'
import { ThreadCard } from '../components/items/ThreadCard'
import { AggregateThreadDialog } from '../components/items/AggregateThreadDialog'
import { Spinner } from '../components/ui/Spinner'
import { Empty } from '../components/ui/Empty'
import { SkeletonList } from '../components/ui/Skeleton'
import { ConfirmDialog } from '../components/ui/ConfirmDialog'
import { Pagination } from '../components/ui/Pagination'
import { PullToRefresh } from '../components/ui/PullToRefresh'
import { toast } from 'react-hot-toast'
import type { Item, ThreadWithItems } from '../types'
import { usePageTitle } from '../hooks/usePageTitle'

type ViewMode = 'source' | 'thread'

interface Filters {
  search: string
  task_id: string
  starred: boolean | undefined
  is_read: boolean | undefined
  [key: string]: unknown
}

interface GroupedItems {
  task_id: string
  task_name: string
  items: Item[]
  unreadCount: number
  latestFetchedAt: string
}

export function ItemsPage() {
  usePageTitle('采集结果')
  const [searchParams, setSearchParams] = useSearchParams()

  const [filters, setFilters] = useState<Filters>({
    search: searchParams.get('search') || '',
    task_id: searchParams.get('task_id') || '',
    starred: searchParams.get('starred') === 'true' ? true : searchParams.get('starred') === 'false' ? false : undefined,
    is_read: searchParams.get('is_read') === 'true' ? true : searchParams.get('is_read') === 'false' ? false : undefined,
  })
  // 深链：/?thread=<id> 直接切到 Thread 视图并展开该 Thread（机会板证据回溯）。
  // 只在首挂载读取一次 URL——不进 effect 依赖，避免 16 号坑的跳页回弹
  const [deepLinkThreadId] = useState(
    () => new URLSearchParams(window.location.search).get('thread'),
  )
  const [viewMode, setViewMode] = useState<ViewMode>(
    () => (searchParams.get('view') as ViewMode) || (deepLinkThreadId ? 'thread' : 'source'),
  )
  // Thread 视图排序：state 为源，URL 为镜像（与 filters/viewMode 同一模式）
  const [threadSort, setThreadSort] = useState<'first_seen' | 'hotness'>(
    searchParams.get('sort') === 'hotness' ? 'hotness' : 'first_seen',
  )
  // 列表页码：URL 为源。筛选/视图/排序变化时由同步 effect 重建参数而归 1
  const page = Math.max(1, Number(searchParams.get('page')) || 1)
  const updatePage = useCallback((p: number) => {
    // 翻页后屏幕上换了内容，保留选择会让"删除"作用到看不见的行
    setSelectedIds(new Set())
    const params = new URLSearchParams(searchParams)
    if (p > 1) params.set('page', String(p))
    else params.delete('page')
    setSearchParams(params, { replace: true })
  }, [searchParams, setSearchParams])
  // 同步筛选/视图/排序到 URL。不直接依赖 setSearchParams——它的身份随
  // URL 变化，会让本 effect 在每次跳转（含分页点击）后重跑，重建参数时
  // 丢掉 page，分页立刻弹回第 1 页。routerRef 在每次渲染后同步最新值
  // （无依赖 effect），本 effect 只在真实状态变化时执行
  const routerRef = useRef({ setSearchParams, searchParams })
  // 深链定位：Thread 数据到达后滚到目标 Thread（最多等 3s，找不到就算了）
  useEffect(() => {
    if (!deepLinkThreadId) return
    let tries = 0
    const timer = window.setInterval(() => {
      tries += 1
      const el = document.getElementById(`thread-${deepLinkThreadId}`)
      if (el) {
        el.scrollIntoView({ block: 'center', behavior: 'smooth' })
        window.clearInterval(timer)
      } else if (tries > 10) {
        window.clearInterval(timer)
      }
    }, 300)
    return () => window.clearInterval(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    routerRef.current = { setSearchParams, searchParams }
  })
  const mountedRef = useRef(false)
  useEffect(() => {
    const { setSearchParams, searchParams } = routerRef.current
    // 合并式重建：在当前 URL 之上覆写本 effect 管理的键，未管理的键
    // （thread 等深链参数）自然保留。此前的"从空白重建 + 首挂载保留"
    // 写法依赖 effect 只挂载一次——StrictMode（main.tsx 启用）会让
    // effect 双挂载，mountedRef 的首挂载判定失效，thread 参数在第二次
    // 挂载时被抹掉，深链高亮永不触发（E2E 实测暴露）。
    const params = new URLSearchParams(searchParams)
    if (filters.search) params.set('search', filters.search)
    else params.delete('search')
    if (filters.task_id) params.set('task_id', filters.task_id)
    else params.delete('task_id')
    if (filters.starred !== undefined) params.set('starred', String(filters.starred))
    else params.delete('starred')
    if (filters.is_read !== undefined) params.set('is_read', String(filters.is_read))
    else params.delete('is_read')
    if (viewMode !== 'source') params.set('view', viewMode)
    else params.delete('view')
    if (threadSort !== 'first_seen') params.set('sort', threadSort)
    else params.delete('sort')
    // page 归属 updatePage；筛选/视图/排序变化时按既定语义归 1。
    // 首挂载保留深链携带的 page（StrictMode 双挂载会退化为归 1，
    // 仅 dev 差异，生产单挂载语义不变）
    if (!mountedRef.current) {
      mountedRef.current = true
      const deepLinkedPage = searchParams.get('page')
      if (deepLinkedPage && deepLinkedPage !== '1') params.set('page', deepLinkedPage)
    } else {
      params.delete('page')
    }
    setSearchParams(params, { replace: true })
  }, [filters, viewMode, threadSort])

  // Thread 列表不支持搜索/已读/收藏（只作用于条目接口）；切到 Thread 视图时
  // 一并清掉这三类失效筛选，避免"控件隐藏了但筛选还在暗中生效"的错觉
  const handleViewModeChange = useCallback((mode: ViewMode) => {
    setViewMode(mode)
    if (mode === 'thread') {
      setFilters((f) =>
        f.search || f.starred !== undefined || f.is_read !== undefined
          ? { ...f, search: '', starred: undefined, is_read: undefined }
          : f,
      )
    }
  }, [])

  const [collapsedGroups, setCollapsedGroups] = useState<Set<string>>(new Set())
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set())
  // U9: replaces window.confirm() for batch delete — a blocking native
  // dialog with no visual consistency with the rest of the app. Two-step
  // inline confirm: first click arms it, second click within the window
  // actually deletes; clicking elsewhere or 8s of inactivity disarms it.
  const [confirmingDelete, setConfirmingDelete] = useState(false)
  // 手动聚合：把勾选的多条内容收进一个新热点 Thread
  const [aggregateOpen, setAggregateOpen] = useState(false)

  // U9: 8s inactivity timer — disarms the confirm state so a half-finished
  // batch action can't linger. Reset on every state change via the effect's
  // dependency; cleared on unmount or when the user confirms/cancels.
  useEffect(() => {
    if (!confirmingDelete) return
    const id = setTimeout(() => setConfirmingDelete(false), 8000)
    return () => clearTimeout(id)
  }, [confirmingDelete])

  const qc = useQueryClient()
  // 查询与乐观更新必须共用同一个 key：列表 key 含 page，mutations 曾用
  // 不含 page 的 key 读写，getQueryData 永远拿到 undefined，回滚快照失效
  const listKey = queryKeys.items.grouped({ ...filters, page })

  // Fetch items
  const { data, isFetching, isError, refetch } = useQuery({
    queryKey: listKey,
    queryFn: () =>
      itemsApi.list({
        search: filters.search || undefined,
        task_id: filters.task_id || undefined,
        starred: filters.starred,
        is_read: filters.is_read,
        page,
        per_page: 100,
      }),
    // Keep the previous page's items while a filter change refetches —
    // without this, every filter tweak dropped data and flashed the
    // loading spinner before the new list arrived.
    placeholderData: (prev) => prev,
  })

  // Fetch tasks for filter bar
  const { data: tasksPage } = useQuery({
    queryKey: queryKeys.tasks.all,
    queryFn: () => tasksApi.list({ per_page: 100 }),
  })

  // Fetch counts for filter bar badges (independent of item list pagination)
  const { data: countsData } = useQuery({
    queryKey: queryKeys.items.counts(),
    queryFn: itemsApi.counts,
    staleTime: 30_000,
  })

  // Fetch Threads (only when in thread view)；排序由 threadSort state 决定
  const { data: threadsPage, isError: threadsError, refetch: refetchThreads } = useQuery({
    queryKey: queryKeys.threads.list({ task_id: filters.task_id, sort: threadSort, page }),
    queryFn: () =>
      threadsApi.list({
        task_id: filters.task_id || undefined,
        page,
        per_page: 50,
        sort: threadSort,
      }),
    enabled: viewMode === 'thread',
  })

  // 重新聚合 Thread：清空现有聚合后按当前算法重放全部条目。
  // 服务端改为后台执行（202），前端轮询状态端点直到完成再刷新缓存
  const [confirmRecompute, setConfirmRecompute] = useState(false)
  const [recomputeRunning, setRecomputeRunning] = useState(false)
  const recomputeMutation = useMutation({
    mutationFn: () => threadsApi.recompute(72),
    onSuccess: () => {
      toast.success('重新聚合已在后台开始，完成后列表自动刷新')
      setRecomputeRunning(true)
      setConfirmRecompute(false)
    },
    onError: (err) => {
      toast.error(errorMessage(err, '重新聚合失败，请稍后重试'))
      setConfirmRecompute(false)
    },
  })

  useEffect(() => {
    if (!recomputeRunning) return
    let cancelled = false
    const tick = async () => {
      try {
        const status = await threadsApi.recomputeStatus()
        if (cancelled) return
        if (!status.running) {
          setRecomputeRunning(false)
          if (status.error) {
            toast.error(`重新聚合失败：${status.error}`)
          } else if (status.result) {
            toast.success(`重新聚合完成：${status.result.items} 条内容 → ${status.result.threads} 个 Thread`)
          }
          qc.invalidateQueries({ queryKey: queryKeys.threads.all })
          qc.invalidateQueries({ queryKey: queryKeys.items.all })
        }
      } catch { /* 状态查询失败，下一轮再试 */ }
    }
    const timer = setInterval(tick, 2000)
    return () => { cancelled = true; clearInterval(timer) }
  }, [recomputeRunning, qc])
  const recomputeBusy = recomputeMutation.isPending || recomputeRunning

  // Compute category counts from dedicated counts API (stable across filter changes)
  const categoryCounts = useMemo<Record<string, { total: number; unread: number }>>(() => {
    return countsData?.by_task || {}
  }, [countsData])

  // Group items by task_id
  const groupedItems = useMemo<GroupedItems[]>(() => {
    if (!data?.items) return []
    if (filters.task_id) {
      const items = [...data.items].sort(
        (a, b) => new Date(b.fetched_at).getTime() - new Date(a.fetched_at).getTime()
      )
      return [{
        task_id: filters.task_id,
        task_name: items[0]?.task_name || tasksPage?.items.find(t => t.id === filters.task_id)?.name || 'Unknown',
        items,
        unreadCount: items.filter(i => !i.is_read).length,
        latestFetchedAt: items[0]?.fetched_at ?? '',
      }]
    }
    const groups = new Map<string, GroupedItems>()
    for (const item of data.items) {
      const key = item.task_id || 'unknown'
      if (!groups.has(key)) {
        groups.set(key, {
          task_id: key,
          task_name: item.task_name || 'Unknown Source',
          items: [],
          unreadCount: 0,
          latestFetchedAt: item.fetched_at,
        })
      }
      const group = groups.get(key)!
      group.items.push(item)
      if (!item.is_read) group.unreadCount++
      if (new Date(item.fetched_at) > new Date(group.latestFetchedAt)) {
        group.latestFetchedAt = item.fetched_at
      }
    }
    return Array.from(groups.values())
      .sort((a, b) =>
        new Date(b.latestFetchedAt).getTime() - new Date(a.latestFetchedAt).getTime()
      )
      .map(g => ({
        ...g,
        items: [...g.items].sort((a, b) =>
          new Date(b.fetched_at).getTime() - new Date(a.fetched_at).getTime()
        ),
      }))
  }, [data, filters.task_id, tasksPage])

  const toggleGroup = useCallback((taskId: string) => {
    setCollapsedGroups(prev => {
      const next = new Set(prev)
      if (next.has(taskId)) next.delete(taskId)
      else next.add(taskId)
      return next
    })
  }, [])

  const expandGroup = useCallback((taskId: string) => {
    setCollapsedGroups(prev => {
      const next = new Set(prev)
      next.delete(taskId)
      return next
    })
  }, [])

  const toggleSelect = useCallback((itemId: string) => {
    setSelectedIds(prev => {
      const next = new Set(prev)
      if (next.has(itemId)) next.delete(itemId)
      else next.add(itemId)
      return next
    })
  }, [])

  const selectAllInGroup = useCallback((group: GroupedItems) => {
    setSelectedIds(prev => {
      const next = new Set(prev)
      const allUnreadInGroup = group.items.filter(i => !i.is_read).map(i => i.id)
      const allSelected = allUnreadInGroup.every(id => prev.has(id))
      if (allSelected) {
        allUnreadInGroup.forEach(id => next.delete(id))
      } else {
        allUnreadInGroup.forEach(id => next.add(id))
      }
      return next
    })
  }, [])

  // F3: 乐观更新 + 回滚
  const batchStarMutation = useMutation({
    mutationFn: ({ ids, starred }: { ids: string[]; starred: boolean }) =>
      itemsApi.batchPatch(ids, { is_starred: starred }),
    onMutate: async ({ ids, starred }) => {
      // 取消正在进行的查询，避免覆盖乐观更新
      await qc.cancelQueries({ queryKey: queryKeys.items.all })
      // 保存当前状态用于回滚
      const previousData = qc.getQueryData(listKey)
      // 乐观更新：立即修改缓存
      qc.setQueryData(listKey, (old: unknown) => {
        if (!old || typeof old !== 'object' || !('items' in old)) return old
        const o = old as { items: Array<{ id: string; [key: string]: unknown }> }
        if (!Array.isArray(o.items)) return old
        const idSet = new Set(ids)
        return {
          ...o,
          items: o.items.map((item) =>
            idSet.has(item.id) ? { ...item, is_starred: starred } : item
          ),
        }
      })
      return { previousData }
    },
    onError: (_err, _vars, context) => {
      // 回滚到变更前的状态
      if (context?.previousData) {
        qc.setQueryData(listKey, context.previousData)
      }
      toast.error('操作失败', { duration: 5000 })
    },

    onSuccess: (result) => {
      toast.success(`${batchStarMutation.variables?.starred ? '已收藏' : '已取消收藏'} ${result.updated} 条`)
      setSelectedIds(new Set())
    },
    onSettled: () => {
      // 最终与服务端同步
      qc.invalidateQueries({ queryKey: queryKeys.items.all })
      qc.invalidateQueries({ queryKey: queryKeys.threads.all })
      qc.invalidateQueries({ queryKey: queryKeys.recommendations.all })
    },
  })

  // F3: 乐观更新 + 回滚
  const batchDeleteMutation = useMutation({
    mutationFn: (ids: string[]) => itemsApi.batchDelete(ids),
    onMutate: async (ids) => {
      await qc.cancelQueries({ queryKey: queryKeys.items.all })
      const previousData = qc.getQueryData(listKey)
      qc.setQueryData(listKey, (old: unknown) => {
        if (!old || typeof old !== 'object' || !('items' in old)) return old
        const o = old as { items: Array<Record<string, unknown>> }
        const idSet = new Set(ids)
        return { ...o, items: o.items.filter((item) => !idSet.has(item.id as string)) }
      })
      return { previousData }
    },
    onError: (_err, _vars, context) => {
      if (context?.previousData) {
        qc.setQueryData(listKey, context.previousData)
      }
      toast.error('删除失败', { duration: 5000 })
    },
    onSuccess: (result) => {
      toast.success(`已删除 ${result.deleted} 条`)
      setSelectedIds(new Set())
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: queryKeys.items.all })
      qc.invalidateQueries({ queryKey: queryKeys.threads.all })
      qc.invalidateQueries({ queryKey: queryKeys.recommendations.all })
    },
  })

  // F3: 乐观更新 + 回滚
  const batchMarkReadMutation = useMutation({
    mutationFn: (ids: string[]) => itemsApi.batchPatch(ids, { is_read: true }),
    onMutate: async (ids) => {
      await qc.cancelQueries({ queryKey: queryKeys.items.all })
      const previousData = qc.getQueryData(listKey)
      qc.setQueryData(listKey, (old: unknown) => {
        if (!old || typeof old !== 'object' || !('items' in old)) return old
        const o = old as { items: Array<Record<string, unknown>> }
        const idSet = new Set(ids)
        return {
          ...o,
          items: o.items.map((item) =>
            idSet.has(item.id as string) ? { ...item, is_read: true } : item
          ),
        }
      })
      return { previousData }
    },
    onError: (_err, _vars, context) => {
      if (context?.previousData) {
        qc.setQueryData(listKey, context.previousData)
      }
      toast.error('操作失败', { duration: 5000 })
    },
    onSuccess: (result) => {
      toast.success(`已标记 ${result.updated} 条为已读`)
      setSelectedIds(new Set())
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: queryKeys.items.all })
      qc.invalidateQueries({ queryKey: queryKeys.threads.all })
      qc.invalidateQueries({ queryKey: queryKeys.recommendations.all })
    },
  })

  const handleFilterChange = (partial: Partial<Filters>) => {
    // 筛选条件变化会整批换掉可见行，选择必须清空
    setSelectedIds(new Set())
    setFilters(f => {
      const next = { ...f, ...partial }
      if (partial.task_id && partial.task_id !== f.task_id) {
        expandGroup(partial.task_id)
      }
      if (partial.task_id === '' && f.task_id !== '') {
        setCollapsedGroups(new Set())
      }
      return next
    })
  }

  // U13: previously rebuilt on every render (including unrelated state
  // changes like filter/collapse toggles) since it ran directly in the
  // render body instead of behind useMemo. Declared before the callbacks
  // below so handleBatchMarkRead can read it without a use-before-define.
  const selectedUnreadIds = useMemo(
    () =>
      new Set(
        [...selectedIds].filter(id => {
          const item = data?.items.find(i => i.id === id)
          return item && !item.is_read
        })
      ),
    [selectedIds, data?.items]
  )
  const totalSelected = selectedIds.size
  const hasUnreadSelected = selectedUnreadIds.size > 0

  const handleBatchStar = () => {
    const selected = Array.from(selectedIds)
    const firstSelected = data?.items.find(i => selectedIds.has(i.id))
    const newStarred = !firstSelected?.is_starred
    batchStarMutation.mutate({ ids: selected, starred: newStarred })
  }

  const handleBatchMarkRead = () => {
    batchMarkReadMutation.mutate(Array.from(selectedUnreadIds))
  }

  // 手动聚合：标题默认取选中条目的最长标题（后端同样兜底）
  const aggregateMutation = useMutation({
    mutationFn: (title: string) =>
      threadsApi.aggregate({
        item_ids: Array.from(selectedIds),
        title: title || undefined,
      }),
    onSuccess: (thread) => {
      toast.success(`已聚合为热点「${thread.title}」`)
      setAggregateOpen(false)
      setSelectedIds(new Set())
      qc.invalidateQueries({ queryKey: queryKeys.threads.all })
      qc.invalidateQueries({ queryKey: queryKeys.items.all })
      // 聚合结果属于热点视图：直接切过去让用户看到产出
      updatePage(1)
      handleViewModeChange('thread')
    },
    onError: (e: unknown) => toast.error(errorMessage(e, '聚合失败')),
  })
  const selectedItemsForAggregate = (data?.items ?? []).filter((item) =>
    selectedIds.has(item.id),
  )
  const aggregateDefaultTitle = selectedItemsForAggregate.reduce(
    (longest, item) => (item.title.length > longest.length ? item.title : longest),
    '',
  )

  // 移动端下拉刷新：两个视图的查询都重取（未启用的查询 refetch 立即返回）
  const handlePullRefresh = () => Promise.allSettled([refetch(), refetchThreads()])

  // 是否所有任务都是条目型（决定线程视图空态的解释文案）
  const allTasks = tasksPage?.items ?? []
  const hasOnlyCatalogTasks =
    allTasks.length > 0 && allTasks.every((t) => t.content_kind === 'catalog')

  return (
    <PullToRefresh onRefresh={handlePullRefresh}>
    <div className="max-w-4xl mx-auto px-4 sm:px-6 py-6">

      {/* Page header */}
      <div className="mb-5">
        <div className="flex items-center justify-between">
          <div>
            <h1 className="text-xl font-bold text-gray-900">采集结果</h1>
            <p className="text-sm text-gray-500 mt-0.5">
              {viewMode === 'source'
                ? (data
                    ? filters.task_id
                      ? `共 ${data.total} 条记录`
                      : `共 ${groupedItems.length} 个数据源，${data.total} 条记录`
                    : '加载中...')
                : (threadsPage
                    ? `共 ${threadsPage.total} 个热点 Thread`
                    : '加载中...')}
            </p>
          </div>

          {/* View mode toggle */}
          <div className="flex items-center gap-1 p-1 bg-gray-100 rounded-lg shrink-0">
            <button
              onClick={() => handleViewModeChange('source')}
              aria-pressed={viewMode === 'source'}
              className={clsx(
                'flex items-center gap-1.5 px-3 py-1.5 rounded-md text-sm font-medium transition-colors whitespace-nowrap',
                viewMode === 'source'
                  ? 'bg-white text-gray-900 shadow-sm'
                  : 'text-gray-500 hover:text-gray-700'
              )}
            >
              <Rss className="h-4 w-4" />
              数据源
            </button>
            <button
              onClick={() => handleViewModeChange('thread')}
              aria-pressed={viewMode === 'thread'}
              className={clsx(
                'flex items-center gap-1.5 px-3 py-1.5 rounded-md text-sm font-medium transition-colors whitespace-nowrap',
                viewMode === 'thread'
                  ? 'bg-white text-gray-900 shadow-sm'
                  : 'text-gray-500 hover:text-gray-700'
              )}
            >
              <Layers className="h-4 w-4" />
              热点聚合
            </button>
          </div>
        </div>
      </div>

      {/* Filter bar */}
      <div className="mb-4">
        <ItemsFilterBar
          filters={filters}
          onChange={handleFilterChange}
          tasks={tasksPage?.items ?? []}
          categoryCounts={categoryCounts}
          totalCount={countsData?.total ?? data?.total}
          showItemFilters={viewMode === 'source'}
        />
      </div>

      {/* Content */}
      {viewMode === 'thread' ? (
        /* ── Thread View ── */
        <>
          {/* 聚合工具行 */}
          <div className="flex items-center justify-between gap-2 mb-3">
            <p className="text-xs text-gray-500 hidden sm:block">
              讨论同一事件的内容会自动聚合；聚类算法更新后可在此重新计算
            </p>
            <div className="flex items-center gap-2 ml-auto">
              {/* 排序切换 */}
              <div className="flex items-center gap-0.5 p-0.5 bg-gray-100 rounded-md" role="group" aria-label="排序方式">
                <button
                  type="button"
                  onClick={() => setThreadSort('first_seen')}
                  aria-pressed={threadSort === 'first_seen'}
                  className={clsx(
                    'px-2 py-1 rounded text-xs font-medium transition-colors',
                    threadSort === 'first_seen' ? 'bg-white text-gray-900 shadow-sm' : 'text-gray-500 hover:text-gray-700',
                  )}
                >
                  最新
                </button>
                <button
                  type="button"
                  onClick={() => setThreadSort('hotness')}
                  aria-pressed={threadSort === 'hotness'}
                  className={clsx(
                    'px-2 py-1 rounded text-xs font-medium transition-colors',
                    threadSort === 'hotness' ? 'bg-white text-gray-900 shadow-sm' : 'text-gray-500 hover:text-gray-700',
                  )}
                >
                  最热
                </button>
              </div>
              <button
                type="button"
                onClick={() => setConfirmRecompute(true)}
                disabled={recomputeBusy}
                aria-busy={recomputeBusy}
                className="btn-ghost text-xs py-1.5 px-2.5 inline-flex items-center gap-1.5 disabled:opacity-60"
              >
                <RefreshCw
                  className={clsx('h-3.5 w-3.5', recomputeBusy && 'animate-spin')}
                  aria-hidden="true"
                />
                {recomputeBusy ? '聚合中…' : '重新聚合'}
              </button>
            </div>
          </div>

          {confirmRecompute && (
            <ConfirmDialog
              title="重新聚合全部 Thread？"
              message="将删除现有的聚合结果，并按当前算法对全部采集内容重新计算。原始条目不受影响。内容较多时可能需要一点时间。"
              confirmText="开始重建"
              variant="default"
              onConfirm={() => recomputeMutation.mutate()}
              onCancel={() => setConfirmRecompute(false)}
            />
          )}

          {isFetching && !threadsPage ? (
          <div className="flex justify-center py-12">
            <Spinner />
          </div>
        ) : threadsError ? (
          // 请求失败不能伪装成"暂无数据"（与 U3 原则一致），给出重试入口
          <Empty
            title="加载失败"
            description="热点聚合加载出错，请检查网络连接后重试"
            action={
              <button onClick={() => refetchThreads()} className="btn-primary">
                重试
              </button>
            }
          />
        ) : threadsPage?.items && threadsPage.items.length > 0 ? (
          <div className="space-y-3">
            {(threadsPage.items as ThreadWithItems[]).map((thread) => (
              <ThreadCard
                key={thread.id}
                thread={thread as ThreadWithItems}
                defaultExpanded={thread.id === deepLinkThreadId}
              />
            ))}
            {/* Thread 视图分页（固定 per_page=50） */}
            <Pagination page={page} total={threadsPage.total} perPage={50} onChange={updatePage} />
          </div>
        ) : hasOnlyCatalogTasks ? (
          // 全部数据源都是榜单类时给出业务解释，而不是误导性的"采集更多"
          <Empty
            title="暂无热点聚合"
            description="热点，就是多个网站在讨论同一件事。GitHub Trending 这类榜单来源抓的是独立条目，没有讨论可聚合；接入 HN、V2EX 这类讨论型来源后，这里会自动出现热点。"
          />
        ) : (
          <Empty
            title="暂无热点聚合"
            description="采集更多内容后，系统会自动将讨论同一事件的内容聚合为 Thread"
          />
        )
          }
        </>
      ) : (
        /* ── Source View (original) ── */
        // U1: guard the initial fetch — without `isFetching && !data`, a
        // first-time user sees the "no items yet, go create a task" empty
        // state flash before data has even arrived, which reads as if the
        // app already checked and found nothing.
        // U3: surface isError with a retry action instead of silently
        // rendering the same empty state as "no data" on a failed request.
        isFetching && !data ? (
          <div className="max-w-4xl mx-auto px-4 sm:px-6">
            <SkeletonList count={5} />
          </div>
        ) : isError ? (
          <Empty
            title="加载失败"
            description="采集结果加载出错，请检查网络连接后重试"
            action={
              <button onClick={() => refetch()} className="btn-primary">
                重试
              </button>
            }
          />
        ) : groupedItems.length === 0 ? (
          <Empty
            title="暂无采集结果"
            description={
              filters.search || filters.task_id || filters.starred !== undefined || filters.is_read !== undefined
                ? '当前筛选条件无匹配结果'
                : '前往「任务管理」创建采集任务，系统将自动抓取数据'
            }
            action={
              filters.search || filters.task_id || filters.starred !== undefined || filters.is_read !== undefined ? (
                <button
                  onClick={() => setFilters({ search: '', task_id: '', starred: undefined, is_read: undefined })}
                  className="btn-ghost"
                >
                  清除筛选
                </button>
              ) : undefined
            }
          />
        ) : (
          <>
            <div className="space-y-3">
              {groupedItems.map(group => {
                const isCollapsed = collapsedGroups.has(group.task_id)
                const someSelected = group.items.filter(i => !i.is_read).some(i => selectedIds.has(i.id))

                return (
                  <div key={group.task_id} className="card overflow-hidden">
                    {/* Group header */}
                    <button
                      onClick={() => toggleGroup(group.task_id)}
                      className={clsx(
                        'w-full flex items-center gap-3 px-4 py-3 text-left transition-colors',
                        'hover:bg-gray-50',
                        isCollapsed && 'bg-gray-50/50'
                      )}
                    >
                      <span className="text-gray-500">
                        {isCollapsed
                          ? <ChevronRight className="h-5 w-5" />
                          : <ChevronDown className="h-5 w-5" />
                        }
                      </span>
                      <Rss className="h-4 w-4 text-primary-500 shrink-0" />
                      <div className="flex-1 min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="font-medium text-gray-900 truncate">
                            {group.task_name}
                          </span>
                          {group.unreadCount > 0 && (
                            <span className="badge badge-primary">
                              {group.unreadCount} 未读
                            </span>
                          )}
                        </div>
                        <div className="text-xs text-gray-500 mt-0.5">
                          {group.items.length} 条内容
                          {filters.search && (
                            <span className="ml-1">（搜索: "{filters.search}"）</span>
                          )}
                        </div>
                      </div>
                      {!isCollapsed && group.unreadCount > 0 && (
                        // span (not button) to avoid invalid nested-button HTML inside the
                        // group header <button>. role="button" + keyboard handler keeps it
                        // accessible; stopPropagation so the header's toggle doesn't fire.
                        <span
                          role="button"
                          tabIndex={0}
                          onClick={(e) => {
                            e.stopPropagation()
                            selectAllInGroup(group)
                          }}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter' || e.key === ' ') {
                              e.preventDefault()
                              e.stopPropagation()
                              selectAllInGroup(group)
                            }
                          }}
                          className={clsx(
                            'p-1.5 rounded transition-colors shrink-0 cursor-pointer',
                            someSelected
                              ? 'text-primary-600 bg-primary-50 hover:bg-primary-100'
                              : 'text-gray-500 hover:text-primary-600 hover:bg-gray-100'
                          )}
                          title="全选未读"
                        >
                          <CheckCheck className="h-4 w-4" />
                        </span>
                      )}
                    </button>

                    {!isCollapsed && (
                      <div className="border-t border-gray-100">
                        {someSelected && (
                          <div className="px-4 py-2 bg-primary-50 border-b border-primary-100 flex items-center gap-2 text-xs text-primary-700">
                            <span>已选择 {group.items.filter(i => !i.is_read && selectedIds.has(i.id)).length} 条</span>
                            <button
                              onClick={() => setSelectedIds(prev => {
                                const next = new Set(prev)
                                group.items.forEach(i => next.delete(i.id))
                                return next
                              })}
                              className="underline hover:no-underline"
                            >
                              清除
                            </button>
                          </div>
                        )}
                        <ItemTimeline
                          items={group.items}
                          selectedIds={selectedIds}
                          onToggleSelect={toggleSelect}
                        />
                      </div>
                    )}
                  </div>
                )
              })}
            </div>

            {/* 数据源视图分页：固定 per_page=100 时第 101 条起必须可达 */}
            <Pagination page={page} total={data?.total ?? 0} perPage={100} onChange={updatePage} />

            {/* Batch actions bar */}
            {totalSelected > 0 && (
              <div className="sticky bottom-4 z-30 flex justify-center pt-4">
                <div className="flex items-center gap-3 px-4 py-3 bg-gray-900 text-white rounded-xl shadow-2xl">
                  <span className="text-sm font-medium" aria-live="polite">
                    已选择 <b>{totalSelected}</b> 条
                  </span>
                  <div className="w-px h-5 bg-gray-700" />
                  {hasUnreadSelected && (
                    <>
                      <button
                        onClick={handleBatchMarkRead}
                        disabled={batchMarkReadMutation.isPending}
                        className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium bg-blue-900 hover:bg-blue-800 text-blue-200 transition-colors disabled:opacity-50"
                      >
                        <Check className="h-4 w-4" />
                        标记已读
                      </button>
                      <div className="w-px h-5 bg-gray-700" />
                    </>
                  )}

                  <button
                    onClick={() => setAggregateOpen(true)}
                    disabled={totalSelected < 2 || aggregateMutation.isPending}
                    title={
                      totalSelected < 2
                        ? '至少选择两条内容才能聚合为热点'
                        : '把选中的内容聚合为一个热点 Thread'
                    }
                    className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium bg-emerald-900 hover:bg-emerald-800 text-emerald-200 transition-colors disabled:opacity-40"
                  >
                    <Layers className="h-4 w-4" />
                    聚合为热点
                  </button>
                  <div className="w-px h-5 bg-gray-700" />

                  <button
                    onClick={handleBatchStar}
                    disabled={batchStarMutation.isPending}
                    className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium bg-gray-800 hover:bg-gray-700 transition-colors disabled:opacity-50"
                  >
                    <Star className="h-4 w-4" />
                    {data?.items.find(i => selectedIds.has(i.id))?.is_starred ? '取消收藏' : '收藏'}
                  </button>
                  {confirmingDelete ? (

                    <button
                      onClick={() => {
                        setConfirmingDelete(false)
                        batchDeleteMutation.mutate(Array.from(selectedIds))
                      }}
                      onBlur={() => setConfirmingDelete(false)}
                      autoFocus
                      disabled={batchDeleteMutation.isPending}
                      className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium bg-red-600 hover:bg-red-500 text-white transition-colors disabled:opacity-50"
                    >
                      <Trash2 className="h-4 w-4" />
                      确认删除 {totalSelected} 条
                    </button>
                  ) : (
                    <button
                      onClick={() => setConfirmingDelete(true)}
                      className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium bg-gray-800 hover:bg-gray-700 text-red-300 transition-colors"
                    >
                      <Trash2 className="h-4 w-4" />
                      删除
                    </button>
                  )}
                  <button
                    onClick={() => {
                      setConfirmingDelete(false)
                      setSelectedIds(new Set())
                    }}
                    aria-label="取消选择"
                    className="p-1.5 rounded-lg text-gray-500 hover:text-white hover:bg-gray-800 transition-colors"
                  >
                    <X className="h-4 w-4" />
                  </button>
                </div>
              </div>
            )}
          </>
        )
      )}

      {aggregateOpen && (
        <AggregateThreadDialog
          itemCount={selectedIds.size}
          defaultTitle={aggregateDefaultTitle}
          pending={aggregateMutation.isPending}
          error={
            aggregateMutation.error
              ? errorMessage(aggregateMutation.error, '聚合失败')
              : null
          }
          onCancel={() => setAggregateOpen(false)}
          onSubmit={(title) => aggregateMutation.mutate(title)}
        />
      )}
    </div>
    </PullToRefresh>
  )
}
