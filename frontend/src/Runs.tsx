import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Link, useSearchParams } from "react-router-dom"
import { type Run, api } from "./api"
import { active, fareMode, runLabel, stamp } from "./format"
import { Feedback, Pager } from "./ui"

const errors: Record<string, string> = {
  budget: "請求額度受限", timeout: "執行逾時", rate_limited: "查詢受限，未記錄具體原因",
  provider: "來源無法使用", config: "請檢查日期與來源設定", internal: "服務發生錯誤",
}
const stopLabels: Record<string, string> = {
  access_page: "即時日曆收到存取驗證頁（HTTP 200），已停查。須確認存取權限並人工解除",
  http_401: "HTTP 401 驗證失敗，已停查。須確認存取權限並人工解除",
  http_403: "HTTP 403 拒絕存取，已停查。須確認存取權限並人工解除",
  http_429: "HTTP 429 查詢頻率受限",
  http_503: "HTTP 503 服務暫時無法使用",
  cooldown: "查詢冷卻中",
  detail_in_flight: "前次連線請求尚未確認結束，已停查。請檢查工作程序與狀態檔",
  blocked: "已停查，請檢查共用停查狀態",
}

function runReason(run: Run) {
  if (!run.error) return null
  if (run.snapshot.live_calendar && run.error === "provider") return "無法取得或確認易遊網日曆，請核對查詢條件、服務設定與停查狀態。若本輪 Worker 紀錄出現 access_page，代表網站回傳存取驗證頁，且停查狀態可能未成功寫入或已被其他停查取代；請先確認停查狀態與存取許可。"
  if (run.snapshot.live_calendar && run.error === "config") return "請核對連線查價開關及即時日曆日期，結束月最晚為台北當月往後第 13 個月"
  if (run.error === "provider" && run.snapshot.mode === "detail") return "查價來源或本機帳本無法使用"
  if (run.error === "rate_limited" && run.stop_detail && Object.hasOwn(stopLabels, run.stop_detail)) {
    const source = run.stop_origin === "response" && (run.stop_source === "Ct" || run.stop_source === "EzTravel") ? run.stop_source + " · " : ""
    const local = run.requests === 0 ? "未送出請求 · " : ""
    const origin = run.stop_origin === "response" ? "本次回應 · "
      : run.stop_origin === "local_guard" ? "本機保護 · " : "發生位置未記錄 · "
    if (run.stop_origin === "local_guard" && (run.stop_detail === "http_429" || run.stop_detail === "http_503")) {
      return origin + local + "HTTP " + run.stop_detail.slice(-3) + " 持續停查，請核對共用停查狀態及服務方要求"
    }
    if (run.stop_origin === "local_guard" && run.stop_detail === "access_page") {
      return origin + local + "先前即時日曆收到存取驗證頁（HTTP 200），持續停查。須確認存取權限並人工解除"
    }
    if (run.stop_detail === "access_page" && run.stop_origin !== "response") {
      return origin + local + "存取驗證頁（HTTP 200）停查，請核對共用停查狀態。須確認存取權限並人工解除"
    }
    return origin + local + source + stopLabels[run.stop_detail]
  }
  return Object.hasOwn(errors, run.error) ? errors[run.error] : "原因未記錄"
}

const triggers: Record<string, string> = { scheduled: "排程", manual: "手動", cli: "指令列" }

export function useRuns(taskId?: string, offset = 0) {
  return useQuery({
    queryKey: ["runs", taskId, offset],
    queryFn: () => api.runs(taskId, offset),
    refetchInterval: query => query.state.data?.some(active) ? 3000 : 15000,
  })
}

export function RunStatus({ run }: { run: Run }) {
  const reason = runReason(run)
  return <span className={run.error || ["interrupted", "partial", "failed", "config_error"].includes(run.status) ? "warning" : "accent"}>
    {runLabel(run)}{reason && (run.snapshot.mode === "detail" ? " · 本輪停止 · " : " · ") + reason}
    {run.snapshot.live_calendar && (run.status === "failed" || run.status === "partial") &&
      <small className="block">即時日曆只採用本輪可確認的網站參考價。未取得價格的日期不代表售罄，不會以本機匯入檔補價。</small>}
    {run.snapshot.mode === "calendar" && !run.snapshot.live_calendar && !run.error && run.requests === 0 && run.completed > 0 &&
      (run.status === "failed" || run.status === "partial") &&
      <small className="block">本輪只讀取本機日曆。進度表示已檢查的日期，並非取得票價的天數。請在任務頁「檢查日曆匯入狀態」，核對航線、日期、{run.snapshot.direct_only ? "僅限直飛" : "不限直飛"}與資料有效期。</small>}
    {run.snapshot.mode === "detail" && run.completed > 0 && (run.status === "failed" || run.status === "partial") &&
      <small className="block">各來源結果請見票價歷史 · {run.id.slice(0,8)}。請選對應出發日及全部來源核對輪次；舊設定或已移出目前範圍的資料可能無法顯示。</small>}
    {run.status === "scope_gap" && <small className="block">部分來源或日期沒有符合提醒範圍的報價，無法判定售罄。</small>}
    {run.error === "timeout" && run.completed < run.planned && run.snapshot.mode === "detail" &&
      <small className="block">尚有 {run.planned - run.completed} 筆未完成。同版本下輪依進度輪替。</small>}
  </span>
}

export function CancelRun({ run }: { run: Run }) {
  const client = useQueryClient()
  const cancel = useMutation({
    mutationFn: () => api.cancel(run.id),
    onSuccess: () => client.invalidateQueries({queryKey: ["runs"]}),
  })
  if (!active(run)) return null
  return <div>
    <button disabled={run.cancel_requested || cancel.isPending} onClick={() => cancel.mutate()}>
      {run.cancel_requested ? "取消中" : "取消執行"}
    </button>
    <Feedback error={cancel.error}/>
  </div>
}

function RunItem({ run }: { run: Run }) {
  const task = run.snapshot
  return <li className="run">
    <div className="space-y-1">
      <Link to={"/tasks/" + run.task_id}>{task.origin} → {task.destination}&emsp;{task.name}</Link>
      <p className="muted">{stamp(run.created_at, true)} · {triggers[run.trigger] ?? run.trigger}</p>
      <details>
        <summary>執行詳情</summary>
        <div className="muted mt-2">
          <p>任務 ID&emsp;{run.task_id}</p>
          <p>執行 ID&emsp;{run.id}</p>
          <p>開始&emsp;{stamp(run.started_at, true)}</p>
          <p>結束&emsp;{stamp(run.finished_at, true)}</p>
          <p>{fareMode(task)} · {task.sources.join("、")}</p>
          <Link to={"/runs?task=" + run.task_id}>此任務的紀錄</Link>
        </div>
      </details>
    </div>
    <RunStatus run={run}/>
    <div>進度 {run.completed} / {run.planned}<p className="muted">{run.requests} 筆請求</p></div>
    <CancelRun run={run}/>
  </li>
}

export default function Runs() {
  const [params, setParams] = useSearchParams()
  const taskId = params.get("task") || undefined
  const offset = Math.max(0, Number.parseInt(params.get("offset") || "0") || 0)
  const runs = useRuns(taskId, offset)
  return <section className="page">
    <div className="row mb-6">
      <h1>執行紀錄</h1>
      {taskId && <Link to="/runs">查看所有任務</Link>}
    </div>
    <Feedback error={runs.error} pending={runs.isPending}/>
    {runs.data?.length === 0 && <p className="empty">尚無執行紀錄</p>}
    <ul className="lined">{runs.data?.map(run => <RunItem key={run.id} run={run}/>)}</ul>
    <Pager offset={offset} count={runs.data?.length ?? 0} change={next => {
      params.set("offset", String(next))
      setParams(params)
      window.scrollTo(0, 0)
    }}/>
  </section>
}
