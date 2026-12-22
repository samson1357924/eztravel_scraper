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

function Flight({flight}: {flight: Price["flight"]}) {
  if (!flight) return <small className="block muted">無單段航班摘要</small>
  const airline = flight.airline && !flight.flight_number?.startsWith(flight.airline) ? flight.airline : null
  return <small className="block wrap-anywhere">
    {[airline, flight.flight_number || "班號未提供"].filter(Boolean).join(" ")}
     · 起飛 {flight.departure?.replace("T"," ") ?? "未知"}
     · 抵達 {flight.arrival?.replace("T"," ") ?? "未知"}
  </small>
}

type Offer = OfferComparison["offers"][number]
type Rule = NonNullable<Offer["penalties"]>[number]
const passenger = {adult:"成人", child:"兒童", infant:"嬰兒"}
const action = {change:"改票", refund:"退票"}

function penaltyText(rule: Rule) {
  if (rule.kind === "service") {
    const scope = rule.service_for ? action[rule.service_for] : "用途未知的"
    return scope + "服務費 " + (rule.fee ?? "費用未知")
  }
  const label = action[rule.kind]
  if (rule.allowed === false) {
    return (rule.restriction ?? "不可" + label) + (rule.fee ? " · " + rule.fee : "")
  }
  if (rule.allowed == null) return label + "許可未知 · " + (rule.fee ?? "費用未知")
  return rule.fee ? label + " " + rule.fee : "可" + label + " · 費用未知"
}

function FareConditions({offer}: {offer: Offer}) {
  if (!offer.baggage?.length && !offer.penalties?.length) return null
  return <details className="fare-conditions">
    <summary>行李與退改明細</summary>
    {!offer.baggage?.length && <p className="muted">行李明細未知</p>}
    {offer.baggage?.map((bag,i) => <div key={i}>
      <p className="muted">航段 {bag.segment} · {passenger[bag.passenger]}{bag.sequence != null && " · 序號 " + bag.sequence}</p>
      <p>託運 {bag.check_in ?? "未知"} · 手提 {bag.carry_on ?? "未知"} · 個人物品 {bag.personal ?? "未知"}</p>
      {bag.combined_kg != null && <p>手提與個人物品合計上限 {bag.combined_kg} kg</p>}
    </div>)}
    {!offer.penalties?.length && <p className="muted">退改明細未知</p>}
    {offer.penalties?.map((rule,i) => <div key={i}>
      <p className="muted">{rule.usage ?? "使用狀態未知"}{rule.kind !== "service" &&
        <> · {rule.passenger ? passenger[rule.passenger] : "旅客未知"} · {rule.period ?? "時段未知"}</>}</p>
      <p>{penaltyText(rule)}</p>
    </div>)}
  </details>
}

function Itinerary({offer}: {offer: Offer}) {
  const itinerary = offer.itinerary
  if (!itinerary) return <Flight flight={offer.flight}/>
  const labels = {direct:"直飛", connecting:"轉機", stopover:"經停", unknown:"航程未知"}
  const location = (city:string, airport:string) => city === airport ? airport : city + "（" + airport + "）"
  return <div className="fare-itinerary">
    <p>{labels[itinerary.kind]} · 各地當地時間</p>
    <ol aria-label="航段明細">
      {itinerary.legs.map((leg,index) => <li key={index}>
        {leg.transfer_minutes != null && <p className="accent">{leg.departure_airport} 轉機等待 {leg.transfer_minutes} 分鐘</p>}
        <b>航段 {index+1} · {leg.airline ?? "航空公司未知"} · {leg.flight_number ?? "班號未提供"}</b>
        <p>起飛 {location(leg.departure_city,leg.departure_airport)} · {leg.departure.replace("T"," ")}</p>
        <p>抵達 {location(leg.arrival_city,leg.arrival_airport)} · {leg.arrival.replace("T"," ")}</p>
        {leg.stop_count > 0 && <p>經停 {leg.stop_count} 次</p>}
      </li>)}
    </ol>
  </div>
}

const conditionMessages = {
  matched:"已核對購票條件", unavailable:"未取得可核對的補充條件", skipped:"因快取、驗證或限制跳過",
  unmatched:"無法配對相同報價", failed:"補查失敗", partial:"僅取得部分條件", conflict:"行李證據衝突",
}
const baggageSources = { detail:"航段明細", tag:"供應商摘要", conflict:"證據衝突", unavailable:"無明確資料" }
const penaltySources = { provided:"已取得", unavailable:"未取得更多資料", skipped:"已跳過", failed:"補查失敗" }

function OfferList({offers,candidate=false}: {offers:Offer[],candidate?:boolean}) {
  const List = candidate ? "ul" : "ol"
  return <List className="fare-cards" aria-label={candidate ? "候選報價" : "票價方案"}>
    {offers.map((offer,index) => {
      const minutes = offer.ticketing_minutes
      const duration = minutes && minutes % 60 === 0 ? minutes / 60 + " 小時" : minutes + " 分鐘"
      const baggage = offer.baggage_evidence === "conflict" || offer.condition_status === "conflict" ? "託運未知"
        : offer.baggage_kg != null ? "託運 " + offer.baggage_kg + " kg"
        : offer.checked_baggage == null ? "託運未知" : offer.checked_baggage ? "含託運，重量未知" : "不含免費託運"
      const refund = offer.refundable == null ? "退票條件未知" : offer.refundable ? "可退票" : "不可退票"
      const change = offer.change_tag === "不可改票" ? offer.change_tag
        : offer.change_tag ? "改票費 " + offer.change_tag
        : offer.change_fee_minor != null && offer.change_currency
        ? "改票費 " + offer.change_currency + " " + money(offer.change_fee_minor) + " 起" : "改票費未知"
      return <li key={index}>
        <strong>{candidate ? "候選" : "#" + (index+1)} · TWD {money(offer.price_minor)}</strong>
        <p>{offer.source} · {offer.overseas ? "海外供應商" : "供應商未知"}</p>
        <p>{offer.tax_included == null ? "含稅狀態未知" : offer.tax_included ? "含稅" : "未含稅"}</p>
        <Itinerary offer={offer}/>
        <p className="mt-2">{offer.condition_status ? conditionMessages[offer.condition_status] : "尚未補查或舊紀錄狀態未知"}</p>
        <p>{baggage}{offer.baggage_evidence && " · " + baggageSources[offer.baggage_evidence]}</p>
        {offer.baggage_code != null && <small className="muted">清單代碼 {offer.baggage_code} 不代表重量或權益</small>}
        <p>{refund}{offer.refund_tag && " · 退票費 " + offer.refund_tag}</p>
        <p>{change}</p>
        {offer.penalties_status && <small className="muted">退改補查 · {penaltySources[offer.penalties_status]}</small>}
        <FareConditions offer={offer}/>
        <p>{minutes ? "付款後 " + duration + "出票" : "出票時間未知"}</p>
        <small className="muted">查價 <time dateTime={offer.observed_at} title={offer.observed_at}>{stamp(offer.observed_at,true)}</time></small>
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
    {!comparison.complete && <>
      <p className="warning">來源資料不完整{missing.length ? "（缺少 " + missing.join("、") + "）" : ""}，無法確認全來源最低價。</p>
      <p>收到回應 · {comparison.received_sources.join("、") || "無"} ｜ 完整涵蓋 · {comparison.covered_sources.join("、") || "無"}</p>
      <p className="muted mb-2">{comparison.sources.map(source =>
        source + " · " + (sourceLabels[comparison.source_status[source]] ?? "狀態未知")
      ).join(" ｜ ")}</p>
    </>}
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
      void client.invalidateQueries({queryKey:["offers",task.id,task.version,run,day]})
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

function CompareRuns({task,day,data,revision,scope}: {scope?:FareScope, task:Task, day:string, data:Price[], revision:string}) {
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
      {sources.map(source => <span className={"key " + source} key={source}>{source}</span>)}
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
            const title = `${source} · ${stamp(row.observed_at,true)} (${row.observed_at}) · ${money(row.price_minor)}${row.comparison_eligible ? "" : " · 不可比較"}`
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
  const data = (history.error ? undefined : history.data)?.filter(row => sources.includes(row.source))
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
        return <div key={row.id}>
          <span>{row.source} 歷史最低&emsp;{money(row.low_minor)} · {hasObservation(row)
            ? <>最新觀測 {stamp(row.observed_at,true)}{isStale(row,spec.interval_minutes) && <strong className="warning">（已過期或時間異常）</strong>}</>
            : "本輪缺漏"}</span>
          <p>{comparison ?? "目前無可比較票價"}</p>
          {comparison && row.mode === "detail" && <Flight flight={row.flight}/>}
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
      {spec.mode === "detail" && <CompareRuns scope={scope} key={[revision,range,offset].join()} task={task} day={day} revision={revision} data={data}/>}
      <Trend rows={data} sources={sources} aggregate={aggregate} candidates={candidates && !aggregate}/>
      <div className="overflow-x-auto">
      <table aria-label="票價歷史" className={spec.mode === "detail" ? "detail-history" : undefined}>
        <thead><tr><th>資料時間</th><th>來源與輪次</th><th>完整性與資格</th><th>票價</th>{spec.mode === "detail" && <th>查詢診斷</th>}</tr></thead>
        <tbody>{data.map(row => {
          const validSoldOut = row.status === "sold_out" && row.complete && ["succeeded", "partial", "empty"].includes(row.run_status)
          return <tr key={row.id}>
            <td>{row.status === "missing" ? "—" : <time dateTime={row.observed_at} title={row.observed_at}>{stamp(row.observed_at,true)}</time>}</td>
            <td>{row.source}<small className="block">{status[row.run_status]}</small>
              {row.catalog_status === "pruned" && <small className="block warning">清單已清理</small>}
              {row.catalog_status === "summary_only" && <small className="block muted">僅有票價摘要</small>}
              {spec.mode === "detail" && <small className="block muted wrap-anywhere" title={row.run_id}>{row.run_id.slice(0,8)}</small>}</td>
            <td className={row.comparison_eligible || validSoldOut ? "" : "warning"}>{row.complete ? "完整" : "不完整"}
              <small className="block">{row.comparison_eligible ? "可比較" : "不可比較"}</small>
              {!row.verified && row.price_minor !== null && <small className="block">未驗證</small>}</td>
            <td>{row.price_minor == null ? status[row.status] : money(row.price_minor)}
              {row.mode === "detail" && row.price_minor != null && <Flight flight={row.flight}/>}</td>
            {spec.mode === "detail" && <td className="diagnostic"><Diagnostic row={row}/></td>}
          </tr>
        })}</tbody>
      </table>
      </div>
    </>}
    {!aggregate && !history.error && <Pager offset={offset} count={history.data?.length ?? 0} change={setOffset}/>}
  </section>
}
