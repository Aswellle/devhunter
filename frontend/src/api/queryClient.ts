/**
 * 全局 QueryClient 单例。
 *
 * 放在独立模块而不是 App.tsx：登出/会话过期时 authStore 需要清空缓存，
 * 从 App 反向 import 会形成循环依赖（App → AppLayout → authStore → App）。
 */
import { QueryClient } from '@tanstack/react-query'

import { defaultMutationOptions } from '../hooks/useOptimisticMutation'

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      staleTime: 30_000,
    },
    // 接入全局 mutation 默认值：网络错误重试 1 次、4xx 不重试
    mutations: defaultMutationOptions.mutations,
  },
})
