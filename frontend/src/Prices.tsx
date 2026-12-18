import { useState } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { ChevronLeft, ChevronRight } from "lucide-react"
import { api, ApiError, type CalendarRow, type Run, type Task } from "./api"
import { money, stamp, taskToday } from "./format"
import { calendarView, dayInfo, groupDays, hasCoverageGap, monthDays, monthStart, shiftMonth } from "./prices-data"
import { Feedback } from "./ui"
import History from "./History"

interface MonthProps {
  month: string
  start: string
  end: string
  days: Map<string, CalendarRow[]>
  low?: CalendarRow["price_minor"]
  today: string | null
  count: number
  selected: string
  choose: (day: string) => void
}

function Month({month,start,end,days,low,today,count,selected,choose}: MonthProps) {
  return <section className="month">
    <h3>{month.slice(0,4)} 年 {Number(month.slice(5,7))} 月</h3>
    <div className="week">
      {Array.from("日一二三四五六", name => <span key={name}>{name}</span>)}
      {Array.from({length: new Date(month).getUTCDay()}, (_,i) => <div key={i}/>)}
      {monthDays(month).map(day => {
        const { amount, label } = dayInfo(days.get(day) ?? [], count)
        const lowest = today && day >= today && amount != null && amount === low
        const inRange = day >= start && day <= end
        return <button key={day} className={lowest ? "day low" : "day"} disabled={!inRange}
          aria-label={day + " " + label + (lowest ? " 區間最低" : "")}
          aria-pressed={selected === day} onClick={() => choose(day)}>
          <span>{Number(day.slice(-2))}</span>
          {inRange && <strong className="max-w-full wrap-anywhere">{label}</strong>}
        </button>
      })}
    </div>
  </section>
}

export default function Prices({task,start,end,latest}: {task:Task,start:string,end:string,latest?:Run}) {
  const [source,setSource] = useState("")
  const [selected,setSelected] = useState("")
  const [month,setMonth] = useState(monthStart(start))
  const previous = shiftMonth(month,-1)
  const next = shiftMonth(month,1)
  const client = useQueryClient()
  const {id,spec} = task
  const revision = [task.version,latest?.id,latest?.finished_at].join()
  const calendar = useQuery({
    queryKey:["calendar",id,start,end,revision],
    queryFn:() => api.calendar(id,start,end,task.version),
  })
  const rows = (calendar.error ? undefined : calendar.data)?.filter(row => !source || row.source === source) ?? []
  const today = taskToday(spec.timezone)
  const view = calendarView(rows, spec.interval_minutes, today)
  const {days, updated, stale, low} = view
  const day = selected || start
  const count = source ? 1 : spec.sources.length
  const coverageGap = rows.length > 0 && hasCoverageGap(groupDays(rows), start, end, count)
  const props = {start,end,days,low:low?.price_minor,today,count,selected:day,choose:setSelected}

  return <>
    <section className="calendar">
      <div className="row flex-wrap gap-3">
        <h2>票價日曆</h2>
        <div className="flex gap-2 items-center">
          <select aria-label="票價來源" value={source} onChange={e => setSource(e.target.value)}>
            <option value="">全部來源</option>
            {spec.sources.map(item => <option key={item}>{item}</option>)}
          </select>
          <button className="icon" aria-label="上個月" disabled={!previous || previous < monthStart(start)}
            onClick={() => previous && setMonth(previous)}><ChevronLeft/></button>
          <button className="icon" aria-label="下個月" disabled={!next || next >= monthStart(end)}
            onClick={() => next && setMonth(next)}><ChevronRight/></button>
        </div>
      </div>
      <div className="calendar-info">
        <span>{start} 至 {end} · {spec.timezone} · TWD</span>
        {low ? <button className="plain whitespace-normal wrap-anywhere" onClick={() => {
          setMonth(monthStart(low.departure_date))
          setSelected(low.departure_date)
        }}>已取得完整紀錄中的最低價&emsp;{low.departure_date.slice(5)}&emsp;{money(low.price_minor)}</button>
          : !calendar.isPending && !calendar.error && <span>{rows.length ? (coverageGap ? "尚無完整票價" : "目前無符合條件的票價") : "尚無票價紀錄"}</span>}
      </div>
      <Feedback pending={calendar.isPending} error={calendar.error}/>
      {calendar.error && <button onClick={async () => {
        if (calendar.error instanceof ApiError && calendar.error.status === 409) await client.invalidateQueries({queryKey:["tasks",id], exact:true})
        await calendar.refetch()
      }}>重新載入票價日曆</button>}
      {!calendar.error && <div className="months">
        <Month {...props} month={month}/>
        {next && <Month {...props} month={next}/>}
      </div>}
      {!calendar.error && <div className="notes">
        <span>{spec.mode === "calendar" && "日曆僅供參考，可能與明細不同。"}票價以訂票頁為準。各日期與來源可能來自不同執行，請查看個別觀測時間。{view.rows.some(row => !row.verified && row.price_minor != null) && "含未驗證票價。"}</span>
        <span>觀測時間依瀏覽器時區（{Intl.DateTimeFormat().resolvedOptions().timeZone}）顯示。{updated && <>最新觀測 {stamp(updated,true)}</>}</span>
      </div>}
      {!spec.enabled && <p className="warning">排程已停用，票價不會自動更新。</p>}
      {!today && <p className="warning">無法判定任務當地日期，暫不計算區間最低價。</p>}
      {today && start < today && <p className="muted">已過出發日的紀錄僅供回顧，不計入區間最低價。</p>}
      {stale > 0 && <p className="warning">{stale} 筆資料過期或時間異常，已排除於區間最低價。{spec.mode === "calendar" ? "日曆有效期為七天。" : `明細超過排程間隔（${spec.interval_minutes} 分鐘）即視為過期。`}</p>}
      {!calendar.error && calendar.data && coverageGap &&
        <p className="warning">* 部分日期或來源資料缺漏，最低價只採用有效且完整的來源紀錄。</p>}
    </section>
    {!calendar.error && <History key={day+source} task={task} day={day} rows={rows.filter(row => row.departure_date === day)} source={source} revision={revision}/>}
  </>
}
