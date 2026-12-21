import { useCallback, useEffect, useState, type FormEvent } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Link, NavLink, Navigate, Route, Routes, useMatch } from "react-router-dom"
import { ArrowRight, LogOut, Send } from "lucide-react"
import { api, ApiError, type Health } from "./api"
import { useHealth } from "./useHealth"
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

const activities = {
  idle:"閒置", collecting:"收集票價", evaluating:"評估提醒",
  testing:"測試管道", delivering:"投遞通知", warning:"發送警告",
}
const reasons = {
  ledger:"帳本無法驗證", budget:"額度耗盡", in_flight:"明細請求進行中或上次未完成",
  restriction:"來源限制", cooldown:"冷卻中", state:"停查狀態異常", live_disabled:"明細查價未啟用",
}

function waiting(value: string | null, now: number) {
  if (!value) return "時間未知"
  const minutes = Math.floor((now - Date.parse(value)) / 60000)
  if (!(minutes >= 0)) return "請核對時鐘"
  return minutes < 1 ? "未滿 1 分鐘" : minutes < 60 ? minutes + " 分鐘" : Math.floor(minutes / 60) + " 小時"
}

export function WorkerReport({data,now}: {data: Health, now: number}) {
  const threshold = data.partial_warning_threshold
  const streak = data.max_partial_streak
  const offline = data.worker_status === "offline"
  return <>
    <strong>服務與排程</strong>
    <p className="row">最後心跳<span>{stamp(data.heartbeat_at,true)}</span></p>
    <p className="row">心跳期限<span>{data.heartbeat_timeout_seconds} 秒</span></p>
    {offline && <p className="warning">服務離線，設定與進度為最後回報。</p>}
    {data.activity && <p className="row">操作<span>{activities[data.activity]}</span></p>}
    {data.running_id && <p className="row">執行進度<span>{data.running_completed} / {data.running_planned}</span></p>}
    <p className="row">上次成功<span>{stamp(data.last_success_at,true)}</span></p>
    <p className="row">上次失敗<span>{stamp(data.last_failure_at,true)}</span></p>
    <p className="row">下次排程<span>{stamp(data.next_run_at,true)}</span></p>
    <strong>全站明細查價</strong>
    <p className="row">查價開關<span>{data.live_enabled == null ? "未知" : data.live_enabled ? "已啟用" : "未啟用"}</span></p>
    <p className="row">今日已用 / 上限<span>{data.daily_used ?? "—"} / {data.daily_limit}</span></p>
    <p className="row">一般查價可用額度<span>{data.general_remaining ?? "未知"}</span></p>
    <p className="row">補查保留額度<span>{data.notification_remaining ?? "未知"}（保留 {data.reserve_percent}%）</span></p>
    <p className="row">今日剩餘<span>{data.daily_remaining ?? "未知"}</span></p>
    <p className="row">預估每日需求<span>{data.daily_demand ?? "未知"}</span></p>
    {data.daily_demand != null && data.daily_demand > data.daily_limit && <p className="warning">預估需求超出每日上限</p>}
    {!!data.pause_reasons.length && <p className="warning">查價限制 · {data.pause_reasons.map(reason => reasons[reason]).join("、")}</p>}
    {data.cooldown_until && <p>冷卻至 {stamp(data.cooldown_until,true)}</p>}
    <strong>啟用中任務 · 各自最近一輪</strong>
    <p className="row">已完成 / 計畫<span>{data.latest_completed} / {data.latest_planned}</span></p>
    <p className="row">估計淨節省請求數（扣除補查）<span>{data.latest_cache_hits_estimate} 筆</span></p>
    <p className="row">部分完成告警<span>{threshold == null ? "未知" : threshold ? "連續 " + threshold + " 輪" : "已關閉"}</span></p>
    <p className={threshold && streak >= threshold ? "row warning" : "row"}>最長連續部分完成<span>{streak === 100 && "至少 "}{streak} 輪</span></p>
    <strong>佇列 · 最久等待時間</strong>
    {([
      ["待執行", data.queue_depth, data.oldest_queued_at],
      ["待評估", data.pending_evaluations, data.oldest_evaluation_at],
      ["待投遞", data.pending_deliveries, data.oldest_delivery_at],
    ] as const).map(([name,count,time]) => <p className="row" key={name}>
      {name}<span>{count} 筆{count > 0 && " · " + waiting(time,now)}</span>
    </p>)}
  </>
}

function BudgetEditor() {
  const client = useQueryClient()
  const query = useQuery({queryKey:["budget"], queryFn:api.budget})
  const mutation = useMutation({mutationFn:api.updateBudget, onSuccess:value => client.setQueryData(["budget"], value)})
  if (!query.data) return query.error ? <p className="warning">額度設定無法讀取，已停止新增查價。</p> : <p>額度設定讀取中…</p>
  const policy = query.data
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    mutation.mutate({version:policy.version, daily_limit:Number(form.get("daily_limit")), warning_percent:Number(form.get("warning_percent")), reserve_percent:Number(form.get("reserve_percent"))})
  }
  return <form onSubmit={submit} className="stack mt-2">
    <strong>共用每日請求額度</strong>
    <label>每日總額度<input name="daily_limit" type="number" min="1" max="100000" defaultValue={policy.daily_limit}/></label>
    <label>用量警告門檻（%）<input name="warning_percent" type="number" min="1" max="100" defaultValue={policy.warning_percent}/></label>
    <label>通知補查保留（%）<input name="reserve_percent" type="number" min="0" max="99" defaultValue={policy.reserve_percent}/></label>
    <button disabled={mutation.isPending}>儲存額度設定</button>
    {mutation.isSuccess && <p role="status">額度設定已更新。</p>}
    {mutation.error instanceof ApiError && mutation.error.status === 409 && <p role="alert">設定已被其他程序修改，請重新讀取。</p>}
    {mutation.error && !(mutation.error instanceof ApiError && mutation.error.status === 409) && <Feedback error={mutation.error}/>}
  </form>
}

function Worker() {
  const { data, error, stale, current, now } = useHealth()
  const label = error ? "連線異常" : stale ? "資料過期" : !data ? "…"
    : data.worker_status === "offline" ? "離線" : data.worker_status === "busy" ? "忙碌" : "閒置"
  return <details className="worker">
    <summary className={current && current.worker_status !== "offline" ? "online" : ""}>
      背景服務{label}
    </summary>
    <div className="info" tabIndex={0} role="region" aria-label="背景服務狀態">
      <Feedback error={error}/>
      {!error && stale && <p>資料已過期，等待更新。</p>}
      {current && <WorkerReport data={current} now={now}/>}
      {!error && <BudgetEditor/>}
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
