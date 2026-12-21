import { useMemo, useEffect, useRef, useState } from "react"
import { loadCatalog } from "./catalog-loader"
import { checkedBaggage, fareGroups, fareOptions, farePage, type FareFilters, type FareSort, type FareGroup } from "./fare-groups"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { api, ApiError, type FareScope, type OfferComparison, type Price, type Task } from "./api"
import type { components } from "./schema"
import { money, stamp } from "./format"
import { Feedback } from "./ui"

type Models = components["schemas"]
export function Flight({flight}: {flight: Price["flight"]}) {
  if (!flight) return <small className="block muted">無單段航班摘要</small>
  return <small className="block wrap-anywhere">
    <b>{flight.airline ? "航空公司 " + flight.airline : "航空公司未知"} · {flight.flight_number ? "班號 " + flight.flight_number : "班號未提供"}</b>
    <span className="block">起飛 {flight.departure?.replace("T"," ") ?? "未知"}</span>
    <span className="block">抵達 {flight.arrival?.replace("T"," ") ?? "未知"}</span>
    <span className="muted">起降機場未知</span>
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

function FareConditions({offer}: {offer: Offer | Models["QuoteOffer"]}) {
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

export function Itinerary({offer}: {offer: Offer}) {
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

function FareTerms({offer}: {offer:Offer | Models["QuoteOffer"]}) {
  const checked = checkedBaggage(offer)
  const baggage = checked === "unknown" ? "託運未知"
    : checked === "no" ? "不含免費託運"
    : offer.baggage_kg ? "託運 " + offer.baggage_kg + " kg" : "含託運，重量未知"
  const refund = offer.refundable == null ? "退票條件未知" : offer.refundable ? "可退票" : "不可退票"
  const change = offer.change_tag === "不可改票" ? offer.change_tag
    : offer.change_tag ? "改票費 " + offer.change_tag
    : offer.change_fee_minor != null && offer.change_currency
    ? "改票費 " + offer.change_currency + " " + money(offer.change_fee_minor) + " 起" : "改票費未知"
  return <div className="fare-terms">
    <p>{baggage}{offer.baggage_evidence && " · " + baggageSources[offer.baggage_evidence]}</p>
    <p>{refund}{offer.refund_tag && " · 退票費 " + offer.refund_tag}</p>
    <p>{change}</p>
    <p>{offer.overseas === true ? "海外供應商" : "供應商未知"} · {offer.tax_included == null ? "含稅狀態未知" : offer.tax_included ? "含稅" : "未含稅"}</p>
    <p className="muted">{offer.condition_status ? conditionMessages[offer.condition_status] : "尚未補查或舊紀錄狀態未知"}</p>
  </div>
}

export function FareSummary({offer}: {offer:Models["RankedOffer"]}) {
  return <>
    <Itinerary offer={offer}/>
    <FareTerms offer={offer}/>
  </>
}

export function Conditions({offer}: {offer:Offer | Models["QuoteOffer"]}) {
  const minutes = offer.ticketing_minutes
  const duration = minutes && minutes % 60 === 0 ? minutes / 60 + " 小時" : minutes + " 分鐘"
  return <>
    {"observed_at" in offer ? <FareSummary offer={offer}/> : <FareTerms offer={offer}/>}
    {offer.penalties_status && <small className="muted">退改補查 · {!("observed_at" in offer) && offer.penalties_status === "unavailable" ? "供應商無詳細規定" : penaltySources[offer.penalties_status]}</small>}
    <FareConditions offer={offer}/>
    <p>{minutes ? "付款後 " + duration + "出票" : "出票時間未知"}</p>
    <details className="fare-source">
      <summary>來源與查價資訊</summary>
      <p>來源 · {offer.source ?? "來源未知"}</p>
      {"observed_at" in offer && <p>查價 <time dateTime={offer.observed_at} title={offer.observed_at}>{stamp(offer.observed_at,true)}</time></p>}
      {offer.baggage_code != null && <small className="muted">清單代碼 {offer.baggage_code} 不代表重量或權益</small>}
    </details>
  </>
}

const association = {
  verified:"同輪展開已核對", missing:"未返回", changed:"價格或關聯變更", ambiguous:"無法唯一核對",
  unavailable:"無法取得", new:"展開新增", unknown_source:"來源不明",
}
const states = {
  queued:"排隊中", running:"展開中", complete:"展開完成", partial:"部分失敗", unavailable:"無法展開，配對可能已過期或撤銷", failed:"展開失敗",
}
const coverage = {
  full:"完整", partial:"部分", truncated:"已截斷", summary_only:"僅摘要", pruned:"已清理", missing:"缺漏",
}
type Props = { task:Task, run:string, day:string, scope?:FareScope, reliable:boolean }
type Target = Pick<Models["ExpansionRequest"], "source" | "ordinal">
type Job = Models["Job"]

function ResultRow({row}: {row:Models["Candidate"] | Models["Quote"]}) {
  return <li>
    <b>TWD {money(row.offer.price_minor)}</b> · {association[row.status]}
    <Conditions offer={row.offer}/>
  </li>
}

function pending(job:Job | null | undefined) {
  return job?.status === "queued" || job?.status === "running"
}

function Expand({task,run,day,target}:Props & {target:Target}) {
  const client = useQueryClient()
  const prefix = [task.id,task.version,run,day]
  const params = (page:number) => ({version:task.version,run_id:run,departure_date:day,...target,page})
  const [page,setPage] = useState(0)
  const checking = useRef<AbortController | null>(null)
  useEffect(() => () => checking.current?.abort(), [])
  const submit = useMutation({
    mutationFn:async (index:number) => {
      const {signal} = checking.current = new AbortController()
      const saved = await api.expansion(task.id,params(index),signal)
      signal.throwIfAborted()
      return saved ?? api.requestExpansion(task.id,params(index))
    },
    retry:false,
  })
  const expand = (index:number) => {
    setPage(index)
    submit.mutate(index)
  }
  const submissionRejected = submit.error instanceof ApiError && [409,429].includes(submit.error.status)
  const rejected = page === submit.variables && submissionRejected
  const lookup = useQuery({
    queryKey:["expansion",...prefix,target,page,submit.submittedAt],
    enabled:!submit.isIdle && !submit.isPending && !rejected,
    gcTime:0,
    retry:false,
    queryFn:({signal}) => api.expansion(task.id,params(page),signal),
    refetchInterval:q => !q.state.error && pending(q.state.data) ? 2000 : false,
  })
  const {source,ordinal} = target
  const job = lookup.data
  const terminal = page === submit.variables && !pending(job) && lookup.isSuccess
  const invalidated = useRef(0)
  useEffect(() => {
    if (!terminal || invalidated.current === submit.submittedAt) return
    invalidated.current = submit.submittedAt
    const scope = [task.id,task.version,run,day]
    void client.invalidateQueries({queryKey:["offers",...scope]})
    void client.invalidateQueries({queryKey:["prices",task.id,day]})
    void client.invalidateQueries({
      queryKey:["expansion",...scope],
      predicate:q => {
        const other = q.queryKey[5] as Target
        return other.source !== source || other.ordinal !== ordinal
      },
    })
  }, [client,task.id,task.version,run,day,terminal,submit.submittedAt,source,ordinal])
  if (submit.isIdle) return <button onClick={() => expand(0)}>展開航班報價</button>
  const previous = page > 0 && <button onClick={() => setPage(page-1)}>上一頁報價</button>
  if (rejected) return <div role="alert">
    {submit.error instanceof ApiError && submit.error.status === 429 ? "展開佇列已滿，請稍候再試。" : "請確認任務版本、補查設定、清單完整性與配對是否已過期。"}
    <button onClick={() => expand(page)}>重試展開</button>{previous}
  </div>
  if (submit.isPending || lookup.isFetching && !lookup.data) return <p role="status">正在確認展開狀態…</p>

  if (lookup.isSuccess && job === null) return <div role="alert">
    查無本頁展開工作，重試可能使用一般額度。
    <button onClick={() => expand(page)}>重試展開</button>{previous}
  </div>
  if (lookup.error || !job) return <div role="alert">展開結果未知，請確認任務版本及工作是否已過期。
    <button onClick={() => void lookup.refetch()}>重查展開狀態</button>{previous}
  </div>
  const result = job.result
  const nextRejected = submissionRejected && page+1 === submit.variables

  return <section aria-label="展開報價">
    <p role="status">{states[job.status]}{!pending(job) && (job.requests == null ? " · 請求數未知" : " · 本頁請求 " + job.requests + " 筆")}</p>
    {result && <>
      <h4>同航程清單候選</h4>
      <ul>{result.candidates.map((row,i) => <ResultRow key={i} row={row}/>)}</ul>
      <h4>展開報價 · 第 {page+1} 頁 · 共 {result.total} 筆</h4>
      <ul>{result.quotes.map((row,i) => <ResultRow key={i} row={row}/>)}</ul>
    </>}
    {!pending(job) && previous}
    {result?.has_more && (nextRejected
      ? <button onClick={() => expand(page+1)}>重試展開</button>
      : page < (submit.variables ?? 0)
      ? <button onClick={() => setPage(page+1)}>下一頁報價</button>
      : <button disabled={lookup.isFetching} onClick={() => expand(page+1)}>更多價格</button>)}
  </section>
}

type Catalog = Models["FareCatalogPage"]
type BrowserProps = Props & {data:Catalog, eligible:boolean}
const pageSize = 10
const groupCoverage = {full:"完整來源", mixed:"完整與部分來源", candidate:"僅部分來源"}

function Pager({page,pages,setPage,label}:{
  page:number, pages:number, setPage:(page:number)=>void, label:string
}) {
  if (pages <= 1) return null
  return <div className="flex flex-wrap items-center gap-2">
    <button disabled={page === 1} onClick={() => setPage(page-1)}>上一頁{label}</button>
    <span role="status">第 {page} / {pages} 頁</span>
    <button disabled={page === pages} onClick={() => setPage(page+1)}>下一頁{label}</button>
  </div>
}

function Journey({group,...props}:BrowserProps & {group:FareGroup}) {
  const [open,setOpen] = useState(false)
  const [page,setPage] = useState(1)
  const {spec} = props.task
  const current = spec.connecting_only ? "connecting" : spec.direct_only ? "direct" : "all"
  const count = group.offers.length-1
  function candidate(offer:Models["CatalogOffer"], lowest=false) {
    const source = props.data.sources.find(s => s.source === offer.source)!
    return <div key={offer.source+offer.ordinal}>
      <b className="accent">{lowest ? "組內最低候選" : "候選"} · TWD {money(offer.price_minor)}</b>
      <span> · {source.truncated ? coverage.truncated : coverage[source.status]}</span>
      <Conditions offer={offer}/>
      {props.eligible && offer.itinerary && offer.kind !== "unknown" && (current==="all" || current===offer.kind) &&
        <Expand {...props} target={{source:offer.source,ordinal:offer.ordinal}}/>}
    </div>
  }
  const start = 1+(page-1)*pageSize
  return <li>
    <p>{group.offers.length} 筆符合 · {groupCoverage[group.coverage]}</p>
    {candidate(group.representative,true)}
    {count > 0 && <button aria-expanded={open} onClick={() => setOpen(!open)}>
      {open ? "收合" : "查看"}其他方案（{count} 筆）
    </button>}
    {open && <>
      <Pager label="方案" page={page} pages={Math.ceil(count/pageSize)} setPage={setPage}/>
      <ul aria-label="其他方案">{group.offers.slice(start,start+pageSize).map(o =>
        <li key={o.source+o.ordinal}>{candidate(o)}</li>)}</ul>
    </>}
  </li>
}

function Explorer(props:BrowserProps) {
  const {offers,sources} = props.data
  const [filters,setFilters] = useState<FareFilters>({})
  const [sort,setSort] = useState<FareSort>("price-asc")
  const [page,setPage] = useState(1)
  const options = useMemo(() => fareOptions(offers),[offers])
  const groups = useMemo(() => fareGroups(offers,sources,filters,sort),[offers,sources,filters,sort])
  const {items,pages} = farePage(groups,page,pageSize)
  const total = groups.reduce((sum,g) => sum+g.offers.length,0)
  function filter(label:string,key:keyof FareFilters,values:string[] | Record<string,string>) {
    const entries = Array.isArray(values) ? values.map(v => [v,v]) : Object.entries(values)
    return <label>{label}
      <select value={filters[key] ?? ""} onChange={e => {
        setFilters({...filters,[key]:e.target.value})
        setPage(1)
      }}>
        <option value="">全部</option>
        {entries.map(([v,name]) => <option key={v} value={v}>{name}</option>)}
      </select>
    </label>
  }
  return <>
    <div className="fare-filters">
      <label>排序
        <select value={sort} onChange={e => {
          setSort(e.target.value as FareSort)
          setPage(1)
        }}>
          <option value="price-asc">價格低到高</option>
          <option value="price-desc">價格高到低</option>
          <option value="departure-asc">起飛早到晚</option>
          <option value="departure-desc">起飛晚到早</option>
          <option value="arrival-asc">抵達早到晚</option>
          <option value="arrival-desc">抵達晚到早</option>
        </select>
      </label>
      {filter("航程","kind",{direct:"直飛",connecting:"轉機",stopover:"經停",unknown:"未知"})}
      {filter("出發機場","origin",options.origins)}
      {filter("抵達機場","destination",options.destinations)}
      {filter("航空公司","airline",options.airlines)}
      {filter("來源","source",sources.map(s => s.source))}
      {filter("託運行李","baggage",{yes:"含託運",no:"不含免費託運",unknown:"託運未知"})}
      <button onClick={() => {
        setFilters({})
        setSort("price-asc")
        setPage(1)
      }}>重設篩選</button>
    </div>
    <p className="muted">依當地時間排序，航空公司可符合任一航段。航程資料不足時分開列出。</p>
    <p role="status">{total ? <>共 {total} 筆 · {groups.length} 組航程</> : "沒有符合條件的候選"}</p>
    <Pager label="候選" page={page} pages={pages} setPage={setPage}/>
    <ul aria-label="清單候選" key={JSON.stringify([filters,sort])}>
      {items.map(group => <Journey key={group.key} group={group} {...props}/>)}
    </ul>
  </>
}

function CatalogPanel(props:Props) {
  const {task,run,day,scope,reliable} = props
  const {spec} = task
  const catalog = useQuery({
    queryKey:["catalog",task.id,task.version,run,day,scope],
    queryFn:({signal}) => loadCatalog(task.id,run,day,task.version,signal),
    retry:false,
    gcTime:0,
    staleTime:Infinity,
    refetchOnWindowFocus:false,
    refetchOnReconnect:false,
  })
  const data = catalog.error ? undefined : catalog.data
  const current = spec.connecting_only ? "connecting" : spec.direct_only ? "direct" : "all"
  const policy = spec.enrichment ?? (spec.enrich_conditions ? "always" : "never")
  const fullCoverage = spec.sources.every(source => data?.sources.some(s => s.source === source && s.status === "full" && !s.truncated))
  const eligible = reliable && policy !== "never" && (!scope || current === scope) && fullCoverage
  return <>
    <Feedback pending={catalog.isPending} error={catalog.error}/>
    {catalog.error && <button onClick={() => void catalog.refetch()}>重新讀取清單</button>}
    {data && <>
      <p>全部航程 · 已保存 {data.total} 筆 · {fullCoverage ? "完整涵蓋" : "涵蓋不完整"}</p>
      <details className="fare-source">
        <summary>清單來源</summary>
        <p>{data.sources.map(s => s.source+" · "+(s.truncated ? coverage.truncated : coverage[s.status])).join(" ｜ ")}</p>
      </details>
      <p className="muted">瀏覽已保存方案不會查價或補查。清單與展開報價不會更新歷史低價或通知。</p>
      <p>{eligible ? "按下展開才會連外，首次每航程最多 1 次報價查詢，每頁最多 3 次退改查詢，使用一般額度。排隊上限 10 分鐘，配對有效 15 分鐘。" : "僅供查閱。展開需啟用補查、選擇目前提醒範圍並具備完整且可靠的清單。"}</p>
      <Explorer key={catalog.dataUpdatedAt} {...props} data={data} eligible={eligible}/>
    </>}
  </>
}

export function FareExpansion(props:Props) {
  const [open,setOpen] = useState(false)
  return <div className="fare-catalog">
    <button aria-expanded={open} onClick={() => setOpen(!open)}>{open ? "收合清單候選" : "查看清單候選"}</button>
    {open && <CatalogPanel {...props}/>}
  </div>
}
