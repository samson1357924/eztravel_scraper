import { useEffect, useState } from "react"
import { useQuery } from "@tanstack/react-query"
import { api } from "./api"

const MAX_AGE = 45_000

export function useHealth(taskId?: string) {
  const query = useQuery({ queryKey: ["health", taskId], queryFn: () => api.health(taskId) })
  const [now, setNow] = useState(Date.now())
  useEffect(() => {
    setNow(Date.now())
    const timer = setInterval(() => setNow(Date.now()), 5000)
    return () => clearInterval(timer)
  }, [])
  const stale = !!query.data && now - query.dataUpdatedAt > MAX_AGE
  return { ...query, stale, current: !query.error && !stale ? query.data : undefined, now }
}
