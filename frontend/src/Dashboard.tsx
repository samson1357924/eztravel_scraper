import { useEffect, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Link, useParams } from "react-router-dom"
import { ArrowRight, Copy, Pencil, Play, Plus } from "lucide-react"
import { api, ApiError, StaleSessionError, type CalendarStatus, type Run, type Task, type TaskListItem, type TaskSpec } from "./api"
import { active, addDays, fareMode, firstDay, intervalLabel, rules, runLabel, stamp, status } from "./format"
import { expired, scheduleLabel } from "./schedule"
import { Feedback, Pager } from "./ui"
import TaskEditor, { TaskAction } from "./TaskEditor"
import { CancelRun, RunStatus, useRuns } from "./Runs"
import Prices from "./Prices"
import ReliabilityPanel from "./ReliabilityPanel"
import { Events } from "./Notifications"

function TaskList({ tasks, selected }: { tasks: TaskListItem[], selected?: string }) {
  const { data: current } = useRuns(selected)
  return <ul className="task-list">
    {tasks.map(({ id, spec, next_run_at, latest_status }) => {
      const run = id === selected ? current?.[0] : undefined
      const label = run ? runLabel(run) : latest_status && status[latest_status]
      return <li key={id}>
        <Link to={"/tasks/" + id} aria-current={id === selected ? "page" : undefined}>
          <div className="row">
            <strong>{spec.origin} → {spec.destination}</strong>
            <small>{label || "尚未執行"}</small>
          </div>
          <p className="truncate">{spec.live_calendar && "即時日曆 · "}{spec.direct_only ? "僅直飛 · " : spec.connecting_only && "僅轉機 · "}{spec.name}</p>
          <p className="muted">{scheduleLabel({spec,next_run_at})}</p>
        </Link>
      </li>
    })}
  </ul>
}

export function PreviousRun({ run, version }: { run: Run, version: number }) {
  if (run.task_version === version) return null
  return <p className="warning">以下為舊版本 {run.task_version} 的執行：{run.snapshot.origin} → {run.snapshot.destination} · {fareMode(run.snapshot)} · {run.snapshot.sources.join("、")}{active(run) && "；請等待或取消後再執行目前版本。"}</p>
}

export function ImportSummary({ data }: { data: CalendarStatus }) {
  return <div className="mt-2 space-y-1">
    <p>{data.source} · 本機讀取 {data.http_requests} 次 HTTP 請求，原始資料取得成本未知。</p>
    <p className="muted">檢查時間 {stamp(data.checked_at,true)} · 此版本上次成功讀取（含部分成功）{stamp(data.last_success_at,true)} · 瀏覽器時間</p>
    {data.total_days ? <p>有價或售罄 {data.fresh_days} / {data.total_days} 天 · 過期 {data.stale_days} 天</p>
      : <p>出發日期已過，請編輯任務。</p>}
    {data.windows.map(item => {
      const expired = Date.parse(item.valid_until) <= Date.parse(data.checked_at)
      return <p key={item.first_month} className={expired ? "warning" : undefined}>
        {item.first_month.slice(0,7)} 起雙月 · 觀測 {stamp(item.observed_at,true)} · 有效至 {stamp(item.valid_until,true)}{expired && "（已過期）"}
      </p>
    })}
    {!!data.skipped_files && <p className="warning">略過 {data.skipped_files} 份無法使用的匯出檔。</p>}
    {!!data.missing_dates.length && <details>
      <summary>待匯入 {data.missing_dates.length} 天（含過期）</summary>
      <p className="muted">{data.missing_dates.join("、")}</p>
    </details>}
  </div>
}

export function CalendarCheck({ task }: { task: Task }) {
  const client = useQueryClient()
  const check = useMutation({
    mutationFn: () => api.calendarStatus(task.id, task.version),
    onError: error => {
      if (error instanceof ApiError && error.status === 409) {
        void client.invalidateQueries({ queryKey: ["tasks", task.id], exact: true })
      }
    },
  })
  return <section className="mt-4" aria-label="日曆匯入狀態">
    <button onClick={() => check.mutate()} disabled={check.isPending}>檢查日曆匯入狀態</button>
    <p className="muted mt-2">僅檢查本機檔案。匯入新檔後請重新檢查，執行任務才會更新下方票價。</p>
    <Feedback pending={check.isPending} error={check.error}/>
    {check.data && <ImportSummary data={check.data}/>}
  </section>
}

export function liveEditorTask(editor: Task, task: Task): Task {
  return task.version === editor.version
    ? { ...editor, next_run_at: task.next_run_at, flight_filter_lock: task.flight_filter_lock,
      custom_source_lock: task.custom_source_lock }
    : editor
}

export function copyTaskSpec(spec: TaskSpec): TaskSpec {
  return {
    ...spec, sources: [...spec.sources],
    enabled: false, observe: false, observe_until: null, pair_with: null,
  }
}

function Detail({ task, unavailable }: { task: Task, unavailable: boolean }) {
  const { id, spec } = task
  const [editor, setEditor] = useState<Task>()
  const [copy, setCopy] = useState<Task>()
  const [toggle, setToggle] = useState<Task>()
  const runs = useRuns(id)
  const latest = runs.error ? undefined : runs.data?.[0]
  const client = useQueryClient()
  const enqueue = useMutation({
    mutationFn: () => api.enqueue(id, task.version),
    onSuccess: () => Promise.all([
      client.invalidateQueries({queryKey: ["runs"]}),
      client.invalidateQueries({queryKey: ["tasks", id], exact:true}),
    ]),
  })
  const ended = expired(spec)
  const start = firstDay(spec)
  const end = spec.end_date ?? (start && addDays(start, (spec.rolling_days ?? 1) - 1))

  // Keep the dialog at a stable position even when the stale detail is hidden.
  const snapshot = editor ?? toggle
  const blocked = unavailable ? "暫時無法取得最新任務，連線恢復後才能操作。"
    : snapshot && snapshot.version !== task.version ? "任務設定已變更，請保留修改內容並重新開啟編輯器。" : undefined
  return <>
    {editor && <TaskEditor task={liveEditorTask(editor, task)} blocked={blocked} close={() => setEditor(undefined)}/>}
    {copy && <TaskEditor initialSpec={copy.spec} copySource={copy} copyStale={copy.version !== task.version} blocked={blocked} close={() => setCopy(undefined)}/>}
    {!unavailable && <article>
    <div className="row title">
      <h1>{spec.origin} <ArrowRight aria-hidden/> {spec.destination}</h1>
      <div className="task-actions">
        <button onClick={() => setEditor(task)}><Pencil/>編輯任務</button>
        <button onClick={() => setCopy({...task, spec:copyTaskSpec(spec)})}><Copy/>複製為新任務</button>
        {latest && active(latest) ? <CancelRun run={latest}/> :
          <button className="primary" disabled={ended || enqueue.isPending || runs.isPending || !!runs.error} onClick={() => enqueue.mutate()}>
            <Play/>立即執行
          </button>}
      </div>
    </div>
    <p className="task-name">{spec.name}</p>
    <p className="muted">{fareMode(spec)}{spec.direct_only ? " · 僅直飛" : spec.connecting_only && " · 僅轉機"}{spec.retain_connecting && " · 保留轉機紀錄"} · {spec.sources.join("、")} · {rules(spec)}</p>
    <div className="schedule">
      <div>
        {spec.enabled && !ended && <>{intervalLabel(spec.interval_minutes)}&emsp;</>}
        {scheduleLabel(task)}
        <button className="plain" disabled={ended && !spec.enabled} onClick={() => setToggle(task)}>{spec.enabled ? "停用" : "啟用"}</button>
      </div>
      <div>
        {latest ? <>
          <PreviousRun run={latest} version={task.version}/>
          <RunStatus run={latest}/>&emsp;{stamp(latest.finished_at ?? latest.created_at)}
          {active(latest) && <>&emsp;進度 {latest.completed} / {latest.planned}</>}&emsp;{latest.requests} 筆請求
        </> : runs.isPending ? "載入執行紀錄中…" : runs.error ? "無法取得執行紀錄" : "尚無執行紀錄"}
        <Link to={"/runs?task=" + id}>查看紀錄</Link>
      </div>
    </div>
    {ended && <p className="muted">歷史紀錄仍可查閱。請編輯出發日期{spec.enabled ? "以恢復排程" : "後再啟用排程"}。</p>}
    <Feedback error={runs.error || enqueue.error}/>
    {runs.error && <button onClick={() => runs.refetch()}>重新載入執行紀錄</button>}
    {spec.mode === "calendar" && (spec.live_calendar
      ? <p className="muted">連線易遊網查詢未驗證的日曆參考價。每個雙月視窗一筆請求，不會回退至本機匯入檔。</p>
      : <CalendarCheck key={task.version} task={task}/>)}
    {spec.mode === "detail" && <ReliabilityPanel key={task.version} task={task}/>}
    {!start ? <p role="alert">瀏覽器無法辨識時區「{spec.timezone}」，無法顯示票價。請編輯任務並選用支援的時區。</p>
      : !end ? <p role="alert">日期超出支援範圍，請編輯任務並縮短查詢天數。</p>
        : <Prices key={[id,task.version,start].join()} task={task} start={start} end={end} latest={latest}/>}
    <Events taskId={id} compact/>
    </article>}
    {toggle && <TaskAction task={toggle} blocked={blocked} close={() => setToggle(undefined)}/>}
  </>
}

export default function Dashboard() {
  const [, setNow] = useState(Date.now())
  useEffect(() => { const timer = setInterval(() => setNow(Date.now()), 60000); return () => clearInterval(timer) }, [])
  const {id} = useParams()
  const [adding, setAdding] = useState(false)
  const [offset, setOffset] = useState(0)
  const tasks = useQuery({queryKey:["tasks","list",offset], queryFn:() => api.tasks(offset)})
  const selected = id || tasks.data?.[0]?.id
  const current = useQuery<Task | null>({
    queryKey:["tasks", selected], queryFn:() => api.task(selected!), enabled:!!selected,
  })

  const transient = current.error && !(current.error instanceof StaleSessionError) &&
    (!(current.error instanceof ApiError) || current.error.status >= 500 || [408, 429].includes(current.error.status))
  const add = <button aria-label="新增任務" className="primary" onClick={() => setAdding(true)}><Plus/>新增任務</button>
  return <>
  {!selected && !offset ? <section className="welcome">
    <Feedback pending={tasks.isPending} error={tasks.error}/>
    {tasks.data && <>
      <h1>尚無監控任務</h1>
      <p className="muted">新增航線與出發日期，開始追蹤票價。</p>
      {add}
    </>}
  </section> : <div className="dashboard">
    <aside aria-label="監控任務">
      <div className="row mb-3">
        <h2>監控任務</h2>{add}
      </div>
      <Feedback error={tasks.error} pending={tasks.isPending}/>
      <TaskList tasks={tasks.data ?? []} selected={selected}/>
      <Pager offset={offset} count={tasks.data?.length ?? 0} change={setOffset}/>
    </aside>
    <div>
      <Feedback error={current.error} pending={!!selected && current.isPending}/>
      {current.error && <Link to="/">回到監控總覽</Link>}
      {current.data && (!current.error || transient) && <Detail key={current.data.id} task={current.data} unavailable={!!current.error}/>}
    </div>
  </div>}
  {adding && <TaskEditor close={() => setAdding(false)}/>}
  </>
}
