/**
 * api/client.ts — errorMessage 的错误文案映射回归。
 *
 * 契约：axios 错误（响应体 error.message）优先；普通 Error.message 次之；
 * 无 message 的对象/undefined 回退到调用方给的固定文案。
 */
import { describe, expect, it } from 'vitest'
import { errorMessage } from './client'

describe('errorMessage', () => {
  it('拦截器归一化后的 ApiError（{message}）直接透传', () => {
    // 响应拦截器把 AxiosError 归一化成 { message, code, ... }，
    // 调用方拿到的不是 axios 错误，不能再读 e.response.data.error.message
    const apiError = { message: '任务数量已达上限', code: 'TASK_LIMIT_EXCEEDED' }
    expect(errorMessage(apiError, '兜底文案')).toBe('任务数量已达上限')
  })

  it('普通 Error 透传 message', () => {
    expect(errorMessage(new Error('network'), '兜底文案')).toBe('network')
  })

  it('无 message 的对象回退固定文案', () => {
    expect(errorMessage({}, '兜底文案')).toBe('兜底文案')
    expect(errorMessage(undefined, '兜底文案')).toBe('兜底文案')
    expect(errorMessage('纯字符串', '兜底文案')).toBe('兜底文案')
  })

  it('空 message 字符串视为缺失并回退', () => {
    expect(errorMessage(new Error(''), '兜底文案')).toBe('兜底文案')
  })
})
