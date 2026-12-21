import { useState } from "react"
import { useQuery } from "@tanstack/react-query"
import { ChartNoAxesCombined, ChevronDown, ChevronUp } from "lucide-react"
import { api, ApiError, type Reliability, type Task } from "./api"
import { Feedback } from "./ui"

const scopeNames = { all:"全部航程", direct:"直飛", connecting:"轉機" }
const day = 86_400_000
const zone = Intl.DateTimeFormat().resolvedOptions().timeZone
type Source = Reliability["sources"][number]

function recent(days: number) {
  const end = Math.floor(Date.now() / 1000) * 1000
  return { start: end - days * day, end }
}

function local(ms: number) {
  const date = new Date(ms)
  return new Date(ms - date.getTimezoneOffset() * 60000).toISOString().slice(0,19)
}

function appliedTime(value: string) {
  const ms = Date.parse(value)
  const offset = -new Date(ms).getTimezoneOffset()
  const two = (n: number) => String(n).padStart(2, "0")
  return local(ms).replace("T", " ") + " UTC" + (offset < 0 ? "-" : "+") +
    two(Math.floor(Math.abs(offset) / 60)) + ":" + two(Math.abs(offset) % 60)
}

function percentage({ rate, numerator, denominator }: Source["first_success"]) {
  return rate == null ? "資料不足" : Number((rate * 100).toFixed(2)) + "% (" + numerator + "/" + denominator + ")"
}

function SourceCard({ row }: { row: Source }) {
  return <section aria-label={row.source} className="source-card">
    <h3 className="row">{row.source}<small>實站樣本 {row.fresh} 筆</small></h3>
    <dl>
      <div><dt>首次成功率</dt><dd>{percentage(row.first_success)}</dd></div>
      <div><dt>最終成功率</dt><dd>{percentage(row.final_success)}</dd></div>
      <div><dt>有觀測紀錄的重試恢復率</dt><dd>{percentage(row.retry_recovery)}</dd></div>
      <div><dt>首次逾時率</dt><dd>{percentage(row.first_timeout)}</dd></div>
      <div><dt>首次逾時類型未知</dt><dd>{row.first_timeout_unknown_type} 筆</dd></div>
      <div><dt>最終連線逾時率</dt><dd>{percentage(row.connect_timeout)}</dd></div>
      <div><dt>最終讀取逾時率</dt><dd>{percentage(row.read_timeout)}</dd></div>
      <div><dt>最終平均耗時</dt><dd>{row.average_duration_ms == null
        ? "資料不足" : Number(row.average_duration_ms.toFixed(1)) + " ms · " + row.duration_samples + " 筆"}</dd></div>
    </dl>
    <p>觀測 {row.observations} · 快取命中 {row.cached} · 無法辨識 {row.unknown}</p>
    <p>可確認嘗試 {row.attempts} 次，含重試 {row.retry_recovery.denominator} 次</p>
    <p>實站有效票價 {row.price} · 合法無票 {row.sold_out} · 航程缺價 {row.scope_gaps} · 資料不完整 {row.incomplete} · 查詢錯誤 {row.errors}</p>
  </section>
}

function Report({ data }: { data: Reliability }) {
  const r = data.runs
  return <>
    <p>已套用時段 {appliedTime(data.start)} 至 {appliedTime(data.end)}</p>
    {data.scopes.length > 0 && <p>輪次通知範圍 · {data.scopes.map(scope => scopeNames[scope]).join("、")}</p>}
    {data.scopes.length > 1 && <p className="warning">此時段混合不同通知範圍。各範圍的報價涵蓋可能不同，建議選取相同範圍再比較成功率。</p>}
    <p>明細共 {r.total} 輪 · 進行中或排隊 {r.active} · 取消 {r.cancelled} · 額度不足 {r.budget} · 來源停查 {r.rate_limited} · 整輪逾時 {r.timeout} · 其他中止 {r.other_stops}
      {r.unknown > 0 && " · 另有 " + r.unknown + " 輪資料不明"}</p>
    <p className="muted">出發日與來源只篩選觀測，不影響整輪統計。</p>
    <div className="source-cards">
      {data.sources.map(row => <SourceCard key={row.source} row={row}/>)}
    </div>
    <p className="muted">每輪、每出發日、每來源各算一筆。只計已記錄的明細查價，排除快取與無法辨識的觀測。完整票價和合法無票都算成功。航程缺價不計入該次成功率，重試前的逾時仍計入首次失敗。恢復率以有觀測紀錄的重試為分母。已送出但在寫入觀測前中止的重試不計入，可能高估恢復率。</p>
    <p className="muted">逾時率只計可判定樣本。重試代表首次逾時，首次類型與耗時未保存。平均耗時只計有紀錄的最後一次 list 嘗試，不含等待或補查。</p>
  </>
}

function Filters({ task }: { task: Task }) {
  const [range,setRange] = useState(() => recent(1))
  const [fields,setFields] = useState({ departure_date: "", source: "", scope: "", retry_timeouts: "" })
  const [appliedFields,setAppliedFields] = useState(fields)
  const [revision,setRevision] = useState(0)
  const [editing,setEditing] = useState(false)
  const [invalid,setInvalid] = useState(false)
  const params = { ...appliedFields, version: task.version, start: new Date(range.start).toISOString(), end: new Date(range.end).toISOString() }
  const result = useQuery({
    queryKey: ["reliability", task.id, params], queryFn: () => api.reliability(task.id, params),
    enabled: !editing, refetchInterval: false, refetchOnWindowFocus: false, refetchOnReconnect: false,
    gcTime: 0, staleTime: 0,
  })
  function validRange({ start, end }: typeof range) {
    const span = end - start
    return span > 0 && span <= 31 * day &&
      new Date(start).getUTCFullYear() >= 1 && new Date(end).getUTCFullYear() <= 9999 &&
      new Date(start).getFullYear() >= 1 && new Date(end).getFullYear() <= 9999
  }
  function apply(next: typeof range) {
    if (!validRange(next)) {
      setInvalid(true)
      setEditing(true)
      return false
    }
    if (!editing && range.start === next.start && range.end === next.end) void result.refetch()
    setInvalid(false)
    setEditing(false)
    setRange(next)
    // Reset both edited inputs even when a preset resolves to the same second.
    setRevision(previous => previous + 1)
    return true
  }
  function preset(days: number) {
    setFields(appliedFields)
    apply(recent(days))
  }
  function shift(direction: number) {
    const offset = (range.end - range.start) * direction
    return { start: range.start + offset, end: range.end + offset }
  }
  const previous = shift(-1)
  const next = shift(1)

  return <section aria-label="查價可靠性統計" className="reliability">
    <p>依入隊時間統計 · {zone} · 含起點，不含終點 · 最多 31 天</p>
    <p className="muted">包含此任務歷次設定，可能涵蓋不同航線。</p>
    <div className="flex flex-wrap gap-2 my-3">
      <button onClick={() => preset(1)}>最近 24 小時</button>
      <button onClick={() => preset(7)}>最近 7 天</button>
      <button disabled={editing || !validRange(previous)} onClick={() => apply(previous)}>前一段</button>
      <button disabled={editing || !validRange(next)} onClick={() => apply(next)}>後一段</button>
    </div>
    <form onChange={() => { setEditing(true); setInvalid(false) }} onSubmit={event => {
      event.preventDefault()
      const inputs = new FormData(event.currentTarget)
      function time(key: "start" | "end") {
        const text = String(inputs.get(key))
        const normalized = text.length === 16 ? text + ":00" : text
        // Preserve the selected instant across a repeated hour. Reject skipped local times.
        if (normalized === local(range[key])) return range[key]
        const ms = Date.parse(text)
        return Number.isFinite(ms) && local(ms) === normalized ? ms : NaN
      }
      if (apply({ start: time("start"), end: time("end") })) setAppliedFields(fields)
    }}>
      <label>起始時間<input key={revision} name="start" required type="datetime-local" step="1" defaultValue={local(range.start)}/></label>
      <label>結束時間<input key={revision} name="end" required type="datetime-local" step="1" defaultValue={local(range.end)}/></label>
      <label>出發日<input type="date" value={fields.departure_date} onChange={e => setFields({...fields,departure_date:e.target.value})}/></label>
      <label>查價來源<select value={fields.source} onChange={e => setFields({...fields,source:e.target.value})}>
        <option value="">全部來源</option><option>Ct</option><option>EzTravel</option>
      </select></label>
      <label>執行時通知範圍<select value={fields.scope} onChange={e => setFields({...fields,scope:e.target.value})}>
        <option value="">不限範圍</option>
        {Object.entries(scopeNames).map(([key,label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>
      <label>執行時重試<select value={fields.retry_timeouts} onChange={e => setFields({...fields,retry_timeouts:e.target.value})}>
        <option value="">全部設定</option><option value="true">開啟</option><option value="false">關閉</option>
      </select></label>
      <button className="primary">套用篩選</button>
    </form>
    {editing ? invalid ? <p role="alert">請確認起訖時間有效，結束晚於起始，且範圍不超過 31 天。</p>
      : <p role="status">套用篩選後顯示統計。</p>
      : result.error instanceof ApiError && result.error.status === 422
        ? <p role="alert">請確認日期與時間，或縮短統計區間後重試。</p>
        : result.isFetching || result.error ? <Feedback error={result.error} pending={result.isFetching}/>
          : result.data && <Report data={result.data}/>}
  </section>
}

export default function ReliabilityPanel({ task }: { task: Task }) {
  const [open,setOpen] = useState(false)
  return <>
    <button aria-expanded={open} onClick={() => setOpen(!open)}>
      <ChartNoAxesCombined aria-hidden/>查價可靠性{open ? <ChevronUp aria-hidden/> : <ChevronDown aria-hidden/>}
    </button>
    {open && <Filters task={task}/>}
  </>
}
