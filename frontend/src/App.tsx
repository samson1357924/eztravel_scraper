import { useCallback, useEffect, useState, type FormEvent } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Link, NavLink, Navigate, Route, Routes, useMatch } from "react-router-dom"
import { ArrowRight, LogOut, Send } from "lucide-react"
import { api, ApiError } from "./api"
import { stamp } from "./format"
import { Feedback } from "./ui"
import Dashboard from "./Dashboard"
import Runs from "./Runs"
import Notifications from "./Notifications"

function Brand() {
  return <span className="brand"><Send aria-hidden/>航目</span>
}

function Login({ expired }: { expired: boolean }) {
  const client = useQueryClient()
  const login = useMutation({
    mutationFn: async (form: HTMLFormElement) => {
      await api.login(new FormData(form).get("password") as string)
    },
    onSuccess: () => client.setQueryData(["session"], true),
  })

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    login.mutate(event.currentTarget)
  }

  return <main className="login">
    <form onSubmit={submit}>
      <Brand/>
      <h1>登入監控工作台</h1>
      {expired && <p role="alert">登入已過期，未儲存的變更已遺失，請重新登入。</p>}
      <label>管理密碼<input required type="password" name="password" autoComplete="current-password"/></label>
      {login.error instanceof ApiError && login.error.status === 401
        ? <p role="alert">密碼有誤，請再試一次。</p>
        : <Feedback error={login.error}/>}
      <button className="primary w-full" disabled={login.isPending}>登入<ArrowRight/></button>
    </form>
  </main>
}

function Worker() {
  const { data, error } = useQuery({ queryKey: ["health"], queryFn: api.health })
  const [now, setNow] = useState(Date.now())
  useEffect(() => { const timer = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(timer) }, [])
  const heartbeat = data?.heartbeat_at
  const age = heartbeat ? now - Date.parse(heartbeat) : NaN
  const online = !error && age >= 0 && age < 90_000
  return <details className="worker">
    <summary className={online ? "online" : ""}>
      背景服務{error ? "連線異常" : !data ? "…" : online ? "運作中" : "未回報"}
    </summary>
    <div className="info">
      <Feedback error={error}/>
      {data && <>
        <p className="row">最後回報<span>{stamp(heartbeat)}</span></p>
        <p className="row">上次成功<span>{stamp(data.last_success_at)}</span></p>
        <p className="row">上次失敗<span>{stamp(data.last_failure_at)}</span></p>
        <p className="row">下次排程<span>{stamp(data.next_run_at)}</span></p>
        <p className="row">佇列<span>{data.queue_depth} 筆</span></p>
        <p className="row">今日請求<span>{data.daily_used ?? "—"} / {data.daily_limit}</span></p>
        {data.detail_in_flight && <p>可能有明細請求進行中</p>}
        {data.blocked && <p className="warning">已暫停對外查詢</p>}
        {data.cooldown_until && <p>冷卻至 {stamp(data.cooldown_until)}</p>}
      </>}
    </div>
  </details>
}

function Workspace({ signOut }: { signOut: () => void }) {
  const logout = useMutation({mutationFn: api.logout, onSuccess: current => { if (current) signOut() }})
  const task = useMatch("/tasks/:id")
  return <>
    <a className="skip-link" href="#main-content">跳至主要內容</a>
    <header className="masthead">
      <div className="frame">
        <Link to="/"><Brand/></Link>
        <nav aria-label="主選單">
          <NavLink to="/" className={({ isActive }) => isActive || task ? "active" : ""}>監控總覽</NavLink>
          <NavLink to="/runs">執行紀錄</NavLink>
          <NavLink to="/notifications">通知設定</NavLink>
        </nav>
        <div className="flex items-center gap-4 ml-auto">
          <Worker/>
          <button className="plain" onClick={() => logout.mutate()} disabled={logout.isPending} aria-label="登出">
            <LogOut/><span className="hidden sm:inline">登出</span>
          </button>
        </div>
      </div>
    </header>
    <main id="main-content" className="frame" tabIndex={-1}>
      <Feedback error={logout.error}/>
      <Routes>
        <Route index element={<Dashboard/>}/>
        <Route path="/tasks/:id" element={<Dashboard/>}/>
        <Route path="/runs" element={<Runs/>}/>
        <Route path="/notifications" element={<Notifications/>}/>
        <Route path="*" element={<Navigate to="/" replace/>}/>
      </Routes>
    </main>
  </>
}

export default function App() {
  const client = useQueryClient()
  const [expired, setExpired] = useState(false)
  const session = useQuery({
    queryKey: ["session"],
    queryFn: async () => {
      try {
        await api.session()
        return true
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) return false
        throw error
      }
    },
    refetchInterval: false,
    staleTime: Infinity,
  })

  const signOut = useCallback(() => {
    client.setQueryData(["session"], false)
    client.removeQueries({predicate: query => query.queryKey[0] !== "session"})
    client.getMutationCache().clear()
  }, [client])

  useEffect(() => {
    const expire = () => { setExpired(true); signOut() }
    window.addEventListener("session-expired", expire)
    return () => window.removeEventListener("session-expired", expire)
  }, [signOut])

  if (session.isPending || session.error) return <main className="login">
    <div className="space-y-4">
      <Feedback pending={session.isPending} error={session.error}/>
      {session.error && <button onClick={() => session.refetch()}>重新連線</button>}
    </div>
  </main>
  return session.data ? <Workspace signOut={() => { setExpired(false); signOut() }}/> : <Login expired={expired}/>
}
