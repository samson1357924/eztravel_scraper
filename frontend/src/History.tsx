import { useState } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { ArrowUpRight } from "lucide-react"
import { api, ApiError, type CalendarRow, type Price, type Task } from "./api"
import { money, stamp, status } from "./format"
import { booking } from "./prices-data"
import { Feedback, Pager } from "./ui"

function Trend({rows,sources}: {rows:Price[],sources:string[]}) {
  const priced = rows.filter(row => row.complete && row.price_minor !== null)
  if (!sources.some(source => priced.filter(row => row.source === source).length > 1)) return null
  const values = priced.map(row => row.price_minor!)
  const [low,high] = [Math.min(...values),Math.max(...values)]
  const first = rows[rows.length-1].observed_at
  const last = rows[0].observed_at
  const duration = Date.parse(last)-Date.parse(first)
  if (!duration) return null

  return <figure className="trend">
    <figcaption>本頁完整票價走勢
      {sources.map(source => <span className={"key " + source} key={source}>{source}</span>)}
    </figcaption>
    <div className="graph">
      <div className="scale">{high === low ? money(low) : <><span>{money(high)}</span><span>{money(low)}</span></>}</div>
      <svg viewBox="0 0 600 110" role="img" aria-label="票價走勢，詳細資料見下表">
        {sources.map(source => {
          const series = rows.filter(row => row.source === source).reverse()
          let previous = ""
          return <g key={source} className={source}>
            {series.map(row => {
              if (!row.complete || row.price_minor == null) {
                previous = ""
                return null
              }
              const x = 6 + (Date.parse(row.observed_at)-Date.parse(first)) / duration * 588
              const y = high === low ? 55 : 102 - (row.price_minor-low)/(high-low)*94
              const point = x + "," + y
              const line = previous && <path d={"M" + previous + "L" + point} strokeWidth="2" fill="none"/>
              previous = point
              return <g key={row.id}>{line}<circle cx={x} cy={y} r="3">
                <title>{source} · {stamp(row.observed_at)} · {money(row.price_minor)}</title>
              </circle></g>
            })}
          </g>
        })}
      </svg>
      <div className="row col-start-2"><span>{stamp(first)}</span><span>{stamp(last)}</span></div>
    </div>
  </figure>
}

interface Props {
  task:Task
  day:string
  rows:CalendarRow[]
  source:string
  revision:string
}

export default function History({task,day,rows,source,revision}: Props) {
  const [offset,setOffset] = useState(0)
  const client = useQueryClient()
  const {spec,id} = task
  const history = useQuery({
    queryKey:["prices",id,day,source,offset,revision],
    queryFn:() => api.prices(id,day,day,source,offset,task.version),
  })
  const sources = source ? [source] : spec.sources
  const data = (history.error ? undefined : history.data)?.filter(row => sources.includes(row.source))
  return <section className="section">
    <div className="row">
      <h2>票價歷史</h2>
      <a className="flex items-center gap-1" href={booking(spec.origin,spec.destination,day)}
        rel="noopener noreferrer" target="_blank">前往訂票<ArrowUpRight/></a>
    </div>
    <p className="muted mt-2">{day} 出發 · TWD</p>
    <div className="flex flex-wrap gap-x-6 mt-2">
      {rows.map(row => <span key={row.id}>{row.source} 歷史最低&emsp;{money(row.low_minor)} · 最新觀測 {stamp(row.observed_at, true)}</span>)}
    </div>
    <Feedback pending={history.isPending} error={history.error}/>
    {history.error && <button onClick={async () => {
        if (history.error instanceof ApiError && history.error.status === 409) await client.invalidateQueries({queryKey:["tasks",id], exact:true})
        await history.refetch()
      }}>重新載入票價歷史</button>}
    {data?.length === 0 && <p className="empty">此日期尚無票價紀錄</p>}
    {!!data?.length && <>
      <Trend rows={data} sources={sources}/>
      <table aria-label="票價歷史">
        <thead><tr><th>資料時間</th><th>來源</th><th>完整性</th><th>票價</th></tr></thead>
        <tbody>{data.map(row => <tr key={row.id}>
          <td>{stamp(row.observed_at,true)}</td><td>{row.source}</td>
          <td className={row.complete ? "" : "warning"}>{row.complete ? "完整" : "不完整"}
            {!row.verified && row.price_minor !== null && <small className="block">未驗證</small>}</td>
          <td>{row.price_minor == null ? status[row.status] : money(row.price_minor)}</td>
        </tr>)}</tbody>
      </table>
    </>}
    {!history.error && <Pager offset={offset} count={history.data?.length ?? 0} change={setOffset}/>}
  </section>
}
