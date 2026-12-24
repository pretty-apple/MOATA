import { useCallback, useEffect, useState } from 'react'
import { ApiError, request } from './client.ts'

type Result<T> = { path: string; data?: T; error?: string }

export function useFetch<T>(path: string) {
  const [result, setResult] = useState<Result<T>>()
  const [tries, setTries] = useState(0)

  useEffect(() => {
    let current = true
    request<T>('GET', path).then(
      (data) => current && setResult({ path, data }),
      (e) => current && setResult({ path, error: e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.' }),
    )
    return () => {
      current = false
    }
  }, [path, tries])

  const retry = useCallback(() => {
    setResult(undefined)
    setTries((n) => n + 1)
  }, [])
  const reload = useCallback(() => setTries((n) => n + 1), [])
  const { data, error } = result?.path === path ? result : {}
  return { data, error, retry, reload, last: result?.data }
}
