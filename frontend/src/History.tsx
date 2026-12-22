import { Conditions, FareExpansion, FareSummary, Flight, Itinerary } from "./FareExpansion"
import { type ReactNode, useEffect, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { ArrowUpRight } from "lucide-react"
import { api, ApiError, type CalendarRow, type FareScope, type OfferComparison, type Price, type Task } from "./api"
import { money, stamp, status, taskToday } from "./format"
import { booking, currentComparison, hasObservation, isStale } from "./prices-data"
import { Feedback, Pager } from "./ui"

const reasons: Record<string, string> = {
  connect_timeout: "連線逾時", read_timeout: "讀取逾時", network_error: "網路錯誤",
  http_error: "HTTP 錯誤", invalid_response: "格式或驗證失敗",
}

const parseLabels: Record<string, string> = {
  json: "無法解析 JSON", body: "回應並非 JSON 物件", head: "head 欄位缺漏或格式異常",
  code: "head.code 缺漏或未表示成功", data: "data 欄位缺漏或格式異常",
  routings: "航程清單 routings 缺漏或格式異常",
}

const coverageLabels: Record<string,string> = {
  endpoint:"起訖地不符", city_airport:"城市與機場關係不明", airport_change:"換機場轉機",
  time:"時間矛盾或缺漏", segments:"航段證據不足或衝突", price:"票價異常", currency:"幣別異常",
  truncated:"清單可能分頁或截斷", empty:"空清單", scope_gap:"此範圍缺價",
}

function Coverage({row}: {row: Price}) {
  const counts = row.diagnostic?.coverage
  if (!counts && row.diagnostic?.parse_issue && Object.hasOwn(parseLabels,row.diagnostic.parse_issue)) return null
  if (!counts) return row.diagnostic?.reason === "invalid_response" || (!row.complete && row.status === "price")
    ? <small className="block muted">航程驗證細項未知</small> : null
  const names = {all:"全部",direct:"直飛",connecting:"轉機"}
  return <details className="coverage">
    <summary>各範圍驗證明細</summary>
    {Object.entries(names).map(([key,name]) => {
      const item = counts[key]
      if (!item) return <p key={key}>{name} · 未知</p>
      const issues = Object.entries(item.issues)
      const gap = item.issues.scope_gap && issues.every(([code]) => code === "scope_gap" || code === "empty")
      return <div key={key}>
        <b>{name} · {gap ? "缺價" : issues.length ? "不完整" : "完整"}</b>
        <p>受影響航程 {item.affected_routes}/{item.routes} · 報價 {item.affected_offers}/{item.offers}</p>
        {issues.map(([code,count]) => <p key={code} className="warning">
          {Object.hasOwn(coverageLabels,code) ? coverageLabels[code] : "未知原因"} × {count}
        </p>)}
      </div>
    })}
    <small>各範圍分開統計。缺價不代表售罄，無法分類的航程可能同時影響多個範圍。</small>
  </details>
}

function preciseTime(value?: string | null) {
  if (!value || !Number.isFinite(Date.parse(value))) return null
  return stamp(value, true) + ":" + String(new Date(value).getSeconds()).padStart(2, "0")
}

export function Diagnostic({row}: {row: Price}) {
  if (row.mode !== "detail") return <>—</>
  const info = row.diagnostic
  const code = info?.reason
  const needsReason = row.status === "error" || (!row.complete && row.status !== "missing" && row.status !== "scope_gap")
  const reason = code && Object.hasOwn(reasons,code) ? reasons[code] : "原因未記錄"
  if (!info) return <>{needsReason ? reason : "—"}</>
  const http = info.http_status
  const ms = info.duration_ms
  const expiry = preciseTime(info.cache_expires_at)
  return <>
    {(needsReason || code) && <span className="block warning">{reason}</span>}
    {code === "invalid_response" && row.status === "price" && !row.complete &&
      <small className="block">已取得票價，資料未通過完整性驗證</small>}
    {info.parse_issue && Object.hasOwn(parseLabels, info.parse_issue) &&
      <small className="block warning">{parseLabels[info.parse_issue]}</small>}
    <Coverage row={row}/>
    {info.cached && <span className="block">快取命中 · 原始時間 {preciseTime(row.observed_at) ?? "未知"}</span>}
    {info.retry_count === 1 && <span className="block">{info.cached ? "原查詢重試 1 次" : "本輪重試 1 次"}</span>}
    <small className="block muted">{[
      http != null && Number.isInteger(http) && http >= 100 && http <= 599 && "HTTP " + http,
      ms != null && Number.isSafeInteger(ms) && ms >= 0 && "耗時 " + ms + " ms",
    ].filter(Boolean).join(" · ")}</small>
    {(needsReason || code || info.cached || !row.complete) && expiry && <small className="block muted">本輪讀取所用快取到期 <time dateTime={info.cache_expires_at ?? undefined}>{expiry}</time>，重新查詢仍受停查、冷卻與額度限制。</small>}
  </>
}

type Offer = OfferComparison["offers"][number]
function OfferList({offers,candidate=false}: {offers:Offer[],candidate?:boolean}) {
  const List = candidate ? "ul" : "ol"
  return <List className="fare-cards" aria-label={candidate ? "候選報價" : "票價方案"}>
    {offers.map((offer,index) => {
      return <li key={index}>
        <strong>{candidate ? "候選" : "#" + (index+1)} · TWD {money(offer.price_minor)}</strong>
        <Conditions offer={offer}/>
      </li>
    })}
  </List>
}

const sourceLabels = {
  complete:"完整", incomplete:"報價不完整", scope_gap:"航程缺價", unavailable:"未取得有效回應",
  no_details:"未保存方案明細", unknown:"狀態未知",
}

export function OfferCards({comparison}: {comparison: OfferComparison}) {
  const missing = comparison.sources.filter(source => !comparison.received_sources.includes(source))
  return <>
    {comparison.complete
      ? <p>完整涵蓋 · {comparison.sources.length} 個來源</p>
      : <p className="warning">{comparison.covered_sources.length ? "部分涵蓋" : "無完整涵蓋來源"} · 來源資料不完整，無法確認全來源最低價。</p>}
    <details className="fare-source">
      <summary>來源涵蓋與診斷</summary>
      {!!missing.length && <p>缺少 {missing.join("、")}</p>}
      <p>收到回應 · {comparison.received_sources.join("、") || "無"} ｜ 完整涵蓋 · {comparison.covered_sources.join("、") || "無"}</p>
      <p className="muted mb-2">{comparison.sources.map(source =>
        source + " · " + (sourceLabels[comparison.source_status?.[source]] ?? "狀態未知")
      ).join(" ｜ ")}</p>
    </details>
    {!!comparison.offers.length && <OfferList offers={comparison.offers}/>}
    {!!comparison.candidates.length && <>
      <h4 className="mt-4">候選報價</h4>
      <p className="warning mb-2">來源驗證未完整通過，僅供查閱。以下報價不列入排名、低價基準或通知。</p>
      <OfferList offers={comparison.candidates} candidate/>
    </>}
    {!comparison.offers.length && !comparison.candidates.length &&
      <p className="muted">無可用方案明細。舊紀錄、售罄或缺漏的報價無法還原。</p>}
  </>
}

const jobLabels = {
  queued:"排隊中", running:"補查中", complete:"補查完成", partial:"部分完成", unavailable:"無法補查", failed:"補查失敗",
}

function ManualConditions({task, run, day, processed}: {task:Task, run:string, day:string, processed:boolean}) {
  const client = useQueryClient()
  const args = [task.id, run, day, task.version] as const
  const queryKey = ["enrichment", ...args]
  const lookup = useQuery({
    queryKey,
    queryFn:({signal}) => api.enrichment(...args,signal),
    refetchInterval:query => {
      const state = query.state.data?.status
      return !query.state.error && (state === "queued" || state === "running") ? 2000 : false
    },
  })
  const request = useMutation({
    mutationFn:() => api.requestEnrichment(...args),
    retry:false,
    onSettled:() => client.invalidateQueries({queryKey}),
  })
  const job = lookup.data
  const terminal = job && job.status !== "queued" && job.status !== "running"
  useEffect(() => {
    if (terminal) {
      void client.invalidateQueries({queryKey:["expansion",task.id,task.version,run,day]})
      void client.invalidateQueries({queryKey:["offers",task.id,task.version,run,day]})
      void client.invalidateQueries({queryKey:["prices",task.id,day]})
    }
  }, [client, task.id, task.version, run, day, terminal])
  if (lookup.error) return <div><Feedback error={lookup.error}/>
    <button onClick={() => void lookup.refetch()}>重查補查狀態</button></div>
  if (job) return <p role="status" className="mb-2">{jobLabels[job.status]}{terminal && <> · {job.requests == null ? "請求數未知" : "請求 " + job.requests + " 筆"}</>}
    {job.status === "unavailable" && "。本輪可能已過期、命中快取或無法配對，不會重新查價。"}</p>
  if (processed || lookup.isPending) return null
  return <div className="mb-2">
    <p className="muted">僅能補查目前版本、同輪仍有效的方案，最多增加 6 筆請求。不會另發通知。建議先選最需要的日期，排隊滿 10 分鐘或配對超過 15 分鐘就無法補查。</p>
    <button disabled={request.isPending || lookup.isFetching} onClick={() => request.mutate()}>手動補查前三筆</button>
    {request.error instanceof ApiError && (request.error.status === 409 || request.error.status === 429)
      ? <p role="alert">{request.error.status === 429 ? "補查佇列已滿，請稍候再試。" : "請確認本輪仍有效、任務版本未變且查價時已選手動補查。"}</p>
      : <Feedback error={request.error} pending={request.isPending}/>}
  </div>
}

function CompareRuns({task,day,data,revision,scope,source,since}: {
  scope?:FareScope, task:Task, day:string, data:Price[], revision:string, source:string, since?:string
}) {
  const [selected,setSelected] = useState("")
  const runs = new Map<string,Price>()
  for (const row of data) if (!runs.has(row.run_id)) runs.set(row.run_id,row)
  const available = [...runs].filter(([,row]) => row.offer_comparison_available !== false)
  const run = available.some(([id]) => id === selected) ? selected : available[0]?.[0] ?? ""
  const result = useQuery({
    queryKey:["offers",task.id,task.version,run,day,revision],
    enabled: !!run,
    queryFn:() => api.offers(task.id,run,day,task.version,scope),
  })
  const selectedDataRows = data.filter(row => row.run_id === run)
  const needsAllSources = !!run && !!source && task.spec.sources.length > 1
  const allHistory = useQuery({
    queryKey:["prices",task.id,day,"",0,revision,false,since],
    enabled:needsAllSources,
    queryFn:() => api.prices(task.id,day,day,"",0,task.version,since,scope),
  })
  const page0Rows = (allHistory.error ? undefined : allHistory.data)?.filter(row => row.run_id === run) ?? []
  const missingFromPage0 = needsAllSources
    && !allHistory.isPending
    && !allHistory.error
    && allHistory.data?.length === 50
    && !task.spec.sources.every(s => page0Rows.some(row => row.source === s))
  const extraRunRows = useQuery({
    queryKey:["run-catalog-rows",task.id,task.version,run,day,scope,revision,since],
    enabled:missingFromPage0,
    queryFn:async () => {
      const matched = [...page0Rows]
      for (let pageOffset = 50; pageOffset < 500; pageOffset += 50) {
        const page = await api.prices(task.id,day,day,"",pageOffset,task.version,since,scope)
        for (const row of page) if (row.run_id === run && !matched.some(item => item.id === row.id)) matched.push(row)
        if (task.spec.sources.every(s => matched.some(row => row.source === s)) || page.length < 50) break
      }
      return matched
    },
  })
  const companionRows = missingFromPage0
    ? (!extraRunRows.error && extraRunRows.data?.length ? extraRunRows.data : page0Rows)
    : page0Rows
  const runRows = needsAllSources
    ? (companionRows.length ? companionRows : selectedDataRows)
    : selectedDataRows
  const allSourcesPresent = !needsAllSources || (
    !allHistory.isPending &&
    !allHistory.error &&
    (!missingFromPage0 || (!extraRunRows.isPending && !extraRunRows.error)) &&
    task.spec.sources.every(s => companionRows.some(row => row.source === s))
  )
  const comparison = result.data
  return <section className="mt-4">
    <div className="row flex-wrap gap-2">
      <h3>同輪方案比較</h3>
      {!!available.length && <select aria-label="比較輪次" value={run} onChange={event => setSelected(event.target.value)}>
        {available.map(([id,row]) => <option key={id} value={id}>{stamp(row.observed_at,true)} · {id.slice(0,8)}</option>)}
      </select>}
    </div>
    {!available.length && <p className="warning">歷史輪次的來源或直飛設定與目前任務不同，請等待新的查價結果。</p>}
    <p className="muted my-2">本頁所選輪次 · {scope ? {all:"全部",direct:"僅直飛",connecting:"轉機"}[scope] + " · " : task.spec.direct_only && "僅直飛 · "}完整來源合併排名，最多三筆。票價與條件請至訂票頁核對。</p>
    {!!run && <Feedback error={result.error} pending={result.isPending}/>}
    {result.error && <button onClick={() => void result.refetch()}>重新載入方案</button>}
    {!result.error && comparison?.complete && comparison.offers.length > 0 && task.spec.enrichment === "manual"
      && (!scope || scope === (task.spec.connecting_only ? "connecting" : task.spec.direct_only ? "direct" : "all"))
      && <ManualConditions key={[task.id,task.version,run,day].join()} task={task} run={run} day={day}
        processed={comparison.offers.some(offer => !!offer.condition_status)}/>}
    {!result.error && comparison && <OfferCards comparison={comparison}/>}
    {runRows.some(row => row.catalog_status === "summary_only") &&
      <p className="muted">部分或全部來源僅保存前三筆摘要，無法列出這些來源的其他方案。</p>}
    {runRows.some(row => row.catalog_status === "available") &&
      <FareExpansion key={[task.id,task.version,run,day,scope].join()} task={task} run={run} day={day} scope={scope}
        reliable={allSourcesPresent && !result.error && !!comparison?.complete && !runRows.some(row => row.diagnostic?.cached)}/>}
  </section>
}

export function Trend({rows,sources,aggregate=false,candidates=false}: {
  rows:Price[], sources:string[], aggregate?:boolean, candidates?:boolean
}) {
  const priced = rows.filter(row => sources.includes(row.source) && row.price_minor !== null && (row.comparison_eligible || candidates))
  if (!priced.length || (!aggregate && priced.length < 2)) return null
  const values = priced.map(row => BigInt(row.price_minor!))
  const low = values.reduce((a,b) => a < b ? a : b)
  const high = values.reduce((a,b) => a > b ? a : b)
  const first = priced[priced.length-1].observed_at
  const last = priced[0].observed_at
  const duration = Date.parse(last)-Date.parse(first)
  if (!(duration >= 0)) return null

  return <figure className="trend">
    <figcaption>{aggregate ? "全期高低點" : candidates ? "本頁走勢（含不可比較票價）" : "本頁可比較票價走勢"}
      <details open>
        <summary>圖表來源</summary>
        {sources.map(source => <span className={"key " + source} key={source}>{source}</span>)}
      </details>
    </figcaption>
    <div className="graph">
      <div className="scale">{high === low ? money(low) : <><span>{money(high)}</span><span>{money(low)}</span></>}</div>
      <svg viewBox="0 0 600 110" role="img" aria-label="票價走勢，詳細資料見下表">
        {sources.map(source => {
          const series = rows.filter(row => row.source === source).reverse()
          let previous = ""
          const lines: ReactNode[] = []
          const ineligible: ReactNode[] = []
          const eligible: ReactNode[] = []
          for (const row of series) {
            if (row.price_minor == null) {
              previous = ""
              continue
            }
            const x = duration === 0 ? 300 : 6 + (Date.parse(row.observed_at)-Date.parse(first)) / duration * 588
            const y = high === low ? 55 : 102 - Number(BigInt(row.price_minor)-low)/Number(high-low)*94
            const point = x + "," + y
            const title = `${money(row.price_minor)}${row.comparison_eligible ? "" : " · 不可比較"} · ${stamp(row.observed_at,true)} (${row.observed_at}) · ${source}`
            if (row.comparison_eligible) {
              if (!aggregate && previous) {
                lines.push(<path key={"line-" + row.id} d={"M" + previous + "L" + point} strokeWidth="2" fill="none"/>)
              }
              previous = point
              eligible.push(<circle key={row.id} cx={x} cy={y} r={3} opacity={1}><title>{title}</title></circle>)
            } else if (candidates) {
              ineligible.push(<circle key={row.id} cx={x} cy={y} r={5} opacity={0.5}><title>{title}</title></circle>)
            }
          }
          return <g key={source} className={source}>{lines}{ineligible}{eligible}</g>
        })}
      </svg>
      <div className="row flex-wrap col-start-2"><span>{stamp(first,true)}</span>{duration > 0 && <span>{stamp(last,true)}</span>}</div>
    </div>
  </figure>
}

interface Props {
  task:Task
  day:string
  rows:CalendarRow[]
  source:string
  revision:string
  scope?:FareScope
  defaultRange?:string
  defaultSince?:string
}

export default function History({task,day,rows,source,revision,scope,defaultRange="",defaultSince}: Props) {
  const [offset,setOffset] = useState(0)
  const [range,setRange] = useState(defaultRange)
  const [since,setSince] = useState<string | undefined>(defaultSince)
  const [candidates,setCandidates] = useState(false)
  const aggregate = range === "trend"
  const client = useQueryClient()
  const {spec,id} = task
  const history = useQuery({
    queryKey:["prices",id,day,source,offset,revision,aggregate,since],
    queryFn:() => aggregate ? api.priceTrend(id,day,source,task.version,scope)
      : api.prices(id,day,day,source,offset,task.version,since,scope),
  })
  const today = taskToday(spec.timezone)
  const sources = source ? [source] : spec.sources
  const rawRows = history.error ? undefined : history.data
  const data = rawRows?.filter(row => sources.includes(row.source))
  return <section className="section">
    <div className="row">
      <h2>票價歷史</h2>
      <a className="flex items-center gap-1" href={booking(spec.origin,spec.destination,day,scope ? scope === "direct" : spec.direct_only)}
        rel="noopener noreferrer" target="_blank">前往訂票<ArrowUpRight/></a>
    </div>
    {(spec.retain_connecting || spec.direct_only) && [spec.origin,spec.destination].includes("TPE") && <p className="muted mt-2">台北城市搜尋涵蓋桃園（TPE）與松山（TSA），請核對各航段實際機場。</p>}
    {scope === "connecting" && <p className="muted">訂票頁也會列出直飛，請核對轉機航段。</p>}
    <p className="muted mt-2">{day} 出發 · TWD · 任務時區 {spec.timezone} · 畫面時間 {Intl.DateTimeFormat().resolvedOptions().timeZone}</p>
    <div className="flex flex-wrap gap-x-6 mt-2">
      {rows.map(row => {
        const comparison = currentComparison(row,spec.interval_minutes,today)
        const matched = data?.find(item =>
          item.id === row.id &&
          item.run_id === row.run_id &&
          item.source === row.source &&
          item.departure_date === row.departure_date &&
          item.observed_at === row.observed_at
        )
        return <div key={row.id} className="min-w-0">
          <p><strong>{comparison ?? "目前無可比較票價"}</strong></p>
          <span>歷史最低&emsp;{money(row.low_minor)} · {hasObservation(row)
            ? <>最新觀測 {stamp(row.observed_at,true)}{isStale(row,spec.interval_minutes) && <strong className="warning">（已過期或時間異常）</strong>}</>
            : "本輪缺漏"}</span>
          {comparison && row.mode === "detail" && (matched?.summary_offer?.itinerary
            ? <Itinerary offer={matched.summary_offer}/>
            : <Flight flight={row.flight} airportLabel="此摘要未提供機場"/>)}
          <details className="muted"><summary>查價來源</summary>{row.source}</details>
        </div>
      })}
      {rows.length === 0 && <p className="muted">目前無可比較票價</p>}
    </div>
    <div className="flex flex-wrap items-center gap-4 mt-4">
      <select aria-label="歷史觀測範圍" value={range} onChange={event => {
        const next = event.target.value
        setRange(next)
        setOffset(0)
        setSince(Number(next) ? new Date(Date.now() - Number(next)*86400000).toISOString() : undefined)
      }}>
        <option value="">全部原始紀錄（分頁）</option>
        {[7,30,90].map(days => <option key={days} value={days}>近 {days} 天（分頁）</option>)}
        <option value="trend">全期高低點</option>
      </select>
      {!aggregate && <label><input type="checkbox" checked={candidates} onChange={event => setCandidates(event.target.checked)}/>圖表包含不可比較票價</label>}
    </div>
    {aggregate ? <p className="muted mt-2">僅列可比較票價。最近有資料的月份起回溯 120 個 UTC 月份，每月各來源取最低與最高價，更早資料合併取高低點。</p>
      : <p className="muted mt-2">{since && `自 ${stamp(since,true)} 起。`}表格保留各輪次紀錄。可比較代表可建立歷史基準，不保證票價仍有效。</p>}
    <Feedback pending={history.isPending} error={history.error}/>
    {history.error && <button onClick={async () => {
        if (history.error instanceof ApiError && history.error.status === 409) await client.invalidateQueries({queryKey:["tasks",id], exact:true})
        await history.refetch()
      }}>重新載入票價歷史</button>}
    {data?.length === 0 && <p className="empty">{aggregate ? "尚無可比較票價" : "此範圍尚無票價紀錄"}</p>}
    {!!data?.length && <>
      {spec.mode === "detail" && <CompareRuns scope={scope} key={[revision,range,offset].join()} task={task} day={day} revision={revision} data={data} source={source} since={aggregate ? undefined : since}/>}
      <Trend rows={data} sources={sources} aggregate={aggregate} candidates={candidates && !aggregate}/>
      <div className="overflow-x-auto">
      <table aria-label="票價歷史" className="detail-history">
        <thead><tr><th>資料時間</th><th>{spec.mode === "detail" ? "票價與航程" : "票價"}</th><th>完整性與資格</th><th>{spec.mode === "detail" ? "來源與診斷" : "來源與輪次"}</th></tr></thead>
        <tbody>{data.map(row => {
          const validSoldOut = row.status === "sold_out" && row.complete && ["succeeded", "partial", "empty"].includes(row.run_status)
          return <tr key={row.id}>
            <td>{row.status === "missing" ? "—" : <time dateTime={row.observed_at} title={row.observed_at}>{stamp(row.observed_at,true)}</time>}</td>
            <td className="history-fare">
              {row.price_minor == null ? status[row.status] : <>
                <strong>{money(row.price_minor)}</strong>
                {!row.comparison_eligible && <span className="warning"> · 候選價</span>}
                {row.mode === "detail" && (row.summary_offer
                  ? <FareSummary offer={row.summary_offer} deferDetails={aggregate}/>
                  : <><Flight flight={row.flight}/><small className="block muted">行李與退改條件未知</small></>)}
              </>}
            </td>
            <td className={row.comparison_eligible || validSoldOut ? "" : "warning"}>
              {row.complete ? "完整" : row.status === "missing" ? "缺漏" : "不完整"}
              <small className="block">{row.comparison_eligible ? "可比較" : "不可比較"}</small>
              {!row.verified && row.price_minor !== null && <small className="block">未驗證</small>}
              {row.catalog_status === "pruned" && <small className="block warning">清單已清理</small>}
              {row.catalog_status === "summary_only" && <small className="block muted">僅有票價摘要</small>}
            </td>
            <td className="diagnostic">
              <details>
                <summary>來源與輪次 · {status[row.run_status]}</summary>
                {row.source}
                {spec.mode === "detail" && <small className="block muted wrap-anywhere" title={row.run_id}>{row.run_id.slice(0,8)}</small>}
              </details>
              {spec.mode === "detail" && <Diagnostic row={row}/>}
            </td>
          </tr>
        })}</tbody>
      </table>
      </div>
    </>}
    {!aggregate && !history.error && <Pager offset={offset} count={history.data?.length ?? 0} change={setOffset}/>}
  </section>
}
