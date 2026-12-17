import { useEffect, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Link, useParams } from "react-router-dom"
import { ArrowRight, Pencil, Play, Plus } from "lucide-react"
import { api, type Run, type Task, type TaskListItem } from "./api"
import { active, addDays, firstDay, intervalLabel, rules, runLabel, stamp, status } from "./format"
import { Feedback, Pager } from "./ui"
import TaskEditor, { TaskAction } from "./TaskEditor"
import { CancelRun, RunStatus, useRuns } from "./Runs"
import Prices from "./Prices"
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
            <small>{label || (spec.enabled ? "排程啟用" : "已停用")}</small>
          </div>
          <p className="truncate">{spec.name}</p>
          <p className="muted">{next_run_at ? "下次 " + stamp(next_run_at) : "排程暫停"}</p>
        </Link>
      </li>
    })}
  </ul>
}

export function PreviousRun({ run, version }: { run: Run, version: number }) {
  if (run.task_version === version) return null
  return <p className="warning">以下為舊版本 {run.task_version} 的執行：{run.snapshot.origin} → {run.snapshot.destination} · {run.snapshot.mode === "calendar" ? "日曆參考價" : "明細票價"} · {run.snapshot.sources.join("、")}{active(run) && "；請等待或取消後再執行目前版本。"}</p>
}

function Detail({ task }: { task: Task }) {
  const { id, spec } = task
  const [editor, setEditor] = useState<Task>()
  const [toggle, setToggle] = useState<Task>()
  const runs = useRuns(id)
  const latest = runs.error ? undefined : runs.data?.[0]
  const client = useQueryClient()
  const enqueue = useMutation({
    mutationFn: () => api.enqueue(id, task.version),
    onSuccess: () => client.invalidateQueries({queryKey: ["runs"]}),
  })
  const [, setNow] = useState(Date.now())
  useEffect(() => { const timer = setInterval(() => setNow(Date.now()), 60000); return () => clearInterval(timer) }, [])
  const start = firstDay(spec)
  const end = spec.end_date ?? (start && addDays(start, (spec.rolling_days ?? 1) - 1))

  return <article>
    <div className="row title">
      <h1>{spec.origin} <ArrowRight aria-hidden/> {spec.destination}</h1>
      <div className="flex gap-2">
        <button onClick={() => setEditor(task)}><Pencil/>編輯任務</button>
        {latest && active(latest) ? <CancelRun run={latest}/> :
          <button className="primary" disabled={enqueue.isPending || runs.isPending || !!runs.error} onClick={() => enqueue.mutate()}>
            <Play/>立即執行
          </button>}
      </div>
    </div>
    <p className="task-name">{spec.name}</p>
    <p className="muted">{spec.mode === "calendar" ? "日曆參考價" : "明細票價"} · {spec.sources.join("、")} · {rules(spec)}</p>
    <div className="schedule">
      <div>
        {spec.enabled ? <>{intervalLabel(spec.interval_minutes)}&emsp;下次 {stamp(task.next_run_at)}</> : "排程已停用"}
        <button className="plain" onClick={() => setToggle(task)}>{spec.enabled ? "停用" : "啟用"}</button>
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
    <Feedback error={runs.error || enqueue.error}/>
    {runs.error && <button onClick={() => runs.refetch()}>重新載入執行紀錄</button>}
    {!start ? <p role="alert">瀏覽器無法辨識時區「{spec.timezone}」，無法顯示票價。請編輯任務並選用支援的時區。</p>
      : !end ? <p role="alert">日期超出支援範圍，請編輯任務並縮短查詢天數。</p>
        : <Prices key={[id,task.version,start].join()} task={task} start={start} end={end} latest={latest}/>}
    <Events taskId={id} compact/>
    {editor && <TaskEditor task={editor} close={() => setEditor(undefined)}/>}
    {toggle && <TaskAction task={toggle} close={() => setToggle(undefined)}/>}
  </article>
}

export default function Dashboard() {
  const {id} = useParams()
  const [adding, setAdding] = useState(false)
  const [offset, setOffset] = useState(0)
  const tasks = useQuery({queryKey:["tasks","list",offset], queryFn:() => api.tasks(offset)})
  const selected = id || tasks.data?.[0]?.id
  const current = useQuery({
    queryKey:["tasks", selected], queryFn:() => api.task(selected!), enabled:!!selected,
  })

  const add = <button aria-label="新增任務" className="primary" onClick={() => setAdding(true)}><Plus/>新增任務</button>
  if (!selected && !offset) return <section className="welcome">
    <Feedback pending={tasks.isPending} error={tasks.error}/>
    {tasks.data && <>
      <h1>尚無監控任務</h1>
      <p className="muted">新增航線與出發日期，開始追蹤票價。</p>
      {add}
    </>}
    {adding && <TaskEditor close={() => setAdding(false)}/>}
  </section>

  return <div className="dashboard">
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
      {current.data && !current.error && <Detail key={current.data.id} task={current.data}/>}
    </div>
    {adding && <TaskEditor close={() => setAdding(false)}/>}
  </div>
}
