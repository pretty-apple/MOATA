import { useState } from 'react'

export function useSearch(first = '') {
  const [search, setSearch] = useState({ query: first, turn: 0 })
  return { ...search, onSearch: (query: string) => setSearch(({ turn }) => ({ query, turn: turn + 1 })) }
}
