import { PromotionEditor, PromotionResult, usePromotion } from "./PromotionEditor"
import { NotificationSimulation } from "./NotificationSimulation"
import { useEffect, useId, useRef, useState } from "react"
import { useInfiniteQuery, useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { useNavigate } from "react-router-dom"
import { api, ApiError, type Task, type TaskListItem, type TaskSpec } from "./api"
import { parseFareLink } from "./fare-import"
import { baselineLabels, stamp } from "./format"
import { localMinute, observationEstimate, expired, schedulePreview, minInterval, maxInterval, validInterval, validJitterBounds } from "./schedule"
import { Modal, Feedback } from "./ui"
import { DetailEstimate, LiveCalendarEstimate } from "./DetailEstimate"
import { useHealth } from "./useHealth"

type Props = { task?: Task, close: () => void }

export function ScopeHistoryTime({ firstAt, total }: { firstAt: string | null, total: number }) {
  return <>{total === 0 ? "尚無紀錄" : firstAt ? stamp(firstAt, true) + " 起" : "觀測時間不明"}</>
}

function LiveCalendarNotice() {
  return <p className="warning">每次執行會連線易遊網，每個雙月視窗一筆請求。與明細共用額度及停查限制，查詢失敗不會改讀匯入檔。同一任務會沿用相同航線與範圍的日曆歷史，若要分開比價請複製為新任務。</p>
}

function EnableEstimate({task}: {task: Task}) {
  const {current, now} = useHealth(task.id)
  const enabledSpec = {...task.spec, enabled:true}
  const preview = useQuery({
    queryKey:["enable-promotion", task.id, task.version, task.next_run_at],
    queryFn:() => api.previewPromotion(enabledSpec, task),
    enabled:!!task.spec.promotion,
    retry:false,
    gcTime:0,
  })
  return <>
    {task.spec.live_calendar ? <>
      <LiveCalendarNotice/>
      <LiveCalendarEstimate spec={enabledSpec} health={current} now={new Date(now)} previous={task.spec} previousVersion={task.version}/>
    </> :
      <DetailEstimate spec={enabledSpec} health={current} now={new Date(now)} previous={task.spec} previousVersion={task.version}/>}
    {task.spec.promotion && (preview.error ? <p role="alert">無法確認啟用後的促銷需求，請先核對共享額度。</p> :
      preview.data ? <PromotionResult data={preview.data}/> : <p role="status">正在估算促銷需求…</p>)}
  </>
}

export function TaskAction({ task, close, remove = false, done, blocked }: Required<Props> & {
  remove?: boolean, done?: () => void, blocked?: string,
}) {
  const navigate = useNavigate()
  const client = useQueryClient()
  const enabled = task.spec.enabled
  const cannotEnable = !remove && !enabled && expired(task.spec)
  const action = remove ? "刪除" : enabled ? "停用" : "啟用"
  const mutation = useMutation({
    mutationFn: async () => {
      if (remove) await api.deleteTask(task.id, task.version)
      else await api.updateTask(task.id, { ...task.spec, enabled: !enabled }, task.version)
    },
    onSuccess: async () => {
      if (remove) {
        await Promise.all([["tasks", "list"], ["tasks", task.id]].map(queryKey => client.cancelQueries({queryKey})))
        client.setQueriesData<TaskListItem[]>({queryKey: ["tasks","list"]}, list => list?.filter(item => item.id !== task.id))
        // Keep the detail observer settled until navigation unmounts it.
        // Removing an observed query would refetch the deleted task.
        client.setQueryData(["tasks",task.id], null)
      }
      void client.invalidateQueries({queryKey:["health"]})
      void client.invalidateQueries({queryKey: remove ? ["tasks","list"] : ["tasks"]})
    },
  })
  return <Modal title={action + "任務"} compact close={close}>
    <p>確定要{action}「{task.spec.name}」嗎？</p>
    <p className="muted mt-2">{remove
      ? "請先取消或完成執行。刪除後無法復原任務，歷史紀錄仍會保留，排隊或重試中的通知仍可能送出。"
      : enabled ? "停止後續排程，已排隊或執行中的工作仍會繼續，待送通知仍可能送出。"
        : schedulePreview({...task.spec, enabled:true},task)}</p>
    {!remove && !enabled && !cannotEnable && (task.spec.mode === "detail" || task.spec.live_calendar) && <EnableEstimate task={task}/>}
    {blocked ? <p role="alert">{blocked}</p> : <Feedback error={mutation.error}/>}
    <div className="actions">
      <button onClick={close}>返回</button>
      <button className={remove || enabled ? "danger" : "primary"} disabled={mutation.isPending || cannotEnable || !!blocked}
        onClick={() => mutation.mutate(undefined, { onSuccess: () => {
          if (remove) navigate("/", {replace:true})
          close()
          done?.()
        } })}>確認{action}</button>
    </div>
  </Modal>
}

type Enrichment = NonNullable<TaskSpec["enrichment"]>
type RuleOptions = NonNullable<TaskSpec["rules"]>

function Rules({ spec, task, best, custom, observe, calendar, scope }: {
  spec?: TaskSpec, task?: Task, best:boolean, custom:boolean, observe:boolean, calendar:boolean, scope:keyof typeof scopeNames,
}) {
  const options = spec?.rules
  const legacyBest = best && !custom
  // Keep inactive values in the draft. Disabled fieldsets exclude them from FormData.
  const [triggers,setTriggers] = useState({
    baseline: options?.baseline ?? "previous", logic: options?.mode ?? "or",
    target: spec?.target_price_minor ? String(spec.target_price_minor / 100) : "",
    drop: spec?.min_drop_minor ? String(spec.min_drop_minor / 100) : "",
    percent: String(spec?.relative_drop_pct ?? ""), rearm: String(spec?.rearm_pct ?? ""),
    cooldown: String(spec?.cooldown_minutes ?? 0), summaryTime: options?.summary_time ?? "00:00",
    lowDrop: options?.low_drop_minor ? String(options.low_drop_minor / 100) : "",
    history: !!spec?.history_low, first: !!spec?.notify_first, lowest: !!spec?.range_lowest,
    summary: !!spec?.daily_summary, dedupe: options?.dedupe ?? true,
  })
  const [invalid, setInvalid] = useState<Record<string, boolean>>({})
  const { history:low, summary:daily, dedupe, first, logic, baseline, summaryTime } = triggers
  // Browser validity uses the same min/max/step constraints that gate submission.
  const valid = (name: "target" | "drop" | "percent" | "lowDrop" | "rearm" | "cooldown" | "summaryTime") =>
    invalid[name] ? "" : triggers[name]
  const target = valid("target"), drop = valid("drop"), percent = valid("percent")
  const lowDrop = valid("lowDrop"), rearm = valid("rearm"), cooldown = valid("cooldown")
  const invalidActive = !legacyBest && (
    invalid.target || invalid.drop || invalid.percent || invalid.cooldown ||
    (custom && low && invalid.lowDrop) || ((!custom || dedupe) && invalid.rearm) ||
    (custom && daily && invalid.summaryTime)
  )
  const reliesOnNotified = custom && triggers.baseline === "notified" && (drop || percent) &&
    (triggers.logic === "and" || !(target || triggers.history || (!best && triggers.lowest)))
  const needsNotification = reliesOnNotified && (triggers.logic === "and" || !triggers.first)
  const minimum = custom ? lowDrop : drop
  const reference = custom ? baselineLabels[baseline] : "近 7 天內上次有效查價"
  const combinedDrop = !custom && drop && percent
  const conditions = [
    custom && first && "首次有價",
    target && `目標價 ≤ ${target} 元`,
    low && ("歷史新低" + (minimum ? `（至少降 ${minimum} 元）` : "")),
    drop && (custom || !low || percent) && `較${reference}降價至少 ${drop} 元` +
      (combinedDrop ? `且降幅至少 ${percent}%` : ""),
    percent && !combinedDrop && `較${reference}降幅至少 ${percent}%`,
    !best && triggers.lowest && "區間最低",
  ].filter(Boolean)
  const conflict = custom && logic === "and" && first && (low || drop || percent)
  return <>
    <fieldset className="fields" onChange={event => {
      const input = event.target
      if ((input instanceof HTMLInputElement || input instanceof HTMLSelectElement) && Object.hasOwn(triggers,input.name)) {
        const value = input instanceof HTMLInputElement && input.type === "checkbox" ? input.checked : input.value
        setTriggers(previous => ({...previous, [input.name]:value}))
        setInvalid(previous => ({...previous, [input.name]: !input.validity.valid}))
      }
    }}>
      <legend className="sr-only">通知條件</legend>
      <fieldset disabled={legacyBest} style={{display:legacyBest ? "none" : "contents"}}>
      <label>目標價（元）<input name="target" type="number" min="0.01" max="21474836.47" step="0.01"
        defaultValue={spec?.target_price_minor ? spec.target_price_minor / 100 : ""} placeholder="選填"/></label>
      <label>{custom ? "降價金額（元）" : "最低降價（元）"}<input name="drop" type="number" min="0.01" max="21474836.47" step="0.01"
        defaultValue={spec?.min_drop_minor ? spec.min_drop_minor / 100 : ""} placeholder="選填"/></label>
      <label>降幅（%）<input name="percent" type="number" min="1" max="100" defaultValue={spec?.relative_drop_pct ?? ""} placeholder="選填"/></label>
      <label>回升後再提醒（%）<input name="rearm" disabled={custom && !dedupe} type="number" min="1" max="100" defaultValue={spec?.rearm_pct ?? ""} placeholder="選填"/></label>
      <label>冷卻時間（分鐘）<input required name="cooldown" type="number" min="0" max="525600" defaultValue={spec?.cooldown_minutes ?? 0}/></label>
      </fieldset>
      <fieldset disabled={legacyBest} className="checks col-span-full" style={{display:legacyBest ? "none" : undefined}}>
        <label><input type="checkbox" name="history" defaultChecked={low}/>歷史新低</label>
        <label hidden={best}><input type="checkbox" disabled={best} name="lowest" defaultChecked={spec?.range_lowest}/>區間最低</label>
        <label><input type="checkbox" name="summary" defaultChecked={daily}/>每日摘要</label>
        <label><input type="checkbox" name="first" defaultChecked={spec?.notify_first}/>{custom ? "首次有價" : "首次符合也通知"}</label>
      </fieldset>
      {!legacyBest && <p className="muted col-span-full">冷卻限制同一序列的即時提醒，不會暫停查價。{custom && !dedupe && "關閉同價去重時不能設定回升後再提醒。"}{!custom && "最低降價套用於歷史新低。若另填降幅，相對降價須同時滿足金額與百分比。未勾選歷史新低且只填金額時，與近 7 天內上次有效價比較。"}</p>}
      <fieldset disabled={!custom} style={{display:custom ? "contents" : "none"}}>
        <label>即時條件組合<select name="logic" defaultValue={options?.mode ?? "or"}>
          <option value="or">任一符合（OR）</option><option value="and">全部符合（AND）</option>
        </select></label>
        <label>降價基準<select name="baseline" defaultValue={options?.baseline ?? "previous"}>
          {Object.entries(baselineLabels).map(([value,text]) => <option key={value} value={value}>{text}</option>)}
        </select></label>
        <label>新低至少降價（元）<input name="lowDrop" type="number" min="0.01" max="21474836.47" step="0.01"
          disabled={!low} placeholder="留白即嚴格新低" defaultValue={options?.low_drop_minor ? options.low_drop_minor / 100 : ""}/></label>
        <label>摘要時間（任務時區）<input name="summaryTime" type="time" required disabled={!daily}
          defaultValue={options?.summary_time ?? "00:00"}/></label>
        <label><input name="dedupe" type="checkbox" defaultChecked={dedupe}/>同價去重</label>
        <p className="muted col-span-full">首次有價是即時條件之一。歷史新低固定比較歷史最低價，降價金額與降幅才使用所選基準。缺少基準的條件不成立。上次通知價採已建立的即時通知，含投遞失敗。每日摘要在指定時間後首個符合資格的完整輪次另行判定。</p>
        {!low && !!lowDrop && <p className="warning">儲存時會移除新低最低降價金額。</p>}
        {!daily && summaryTime !== "00:00" && <p className="warning">儲存時會將摘要時間重設為 00:00。</p>}
        {!dedupe && !!rearm && <p className="warning">儲存時會移除回升後再提醒的設定。</p>}
      </fieldset>
    </fieldset>
    <div className="rule-preview">
      {invalidActive && <p role="status" className="warning">部分條件無效，請修正後儲存。</p>}
      <strong>目前條件 · {best ? "跨來源最低價" : "依來源與出發日分開比較"}</strong>
      {legacyBest ? <p>首次有價與其後嚴格創歷史新低時提醒。可勾選「自訂通知規則」設定其他條件。</p> : <>
        <p>{conditions.length ? (custom && logic === "and" ? "全部符合（AND）" : "任一符合（OR）") + " · " + conditions.join("、") : "未設定即時提醒"}</p>
        {target && !custom && <p>高於上次即時通知價時，即使符合目標價也不會觸發目標提醒。</p>}
        {target && !best && !calendar && scope === "all" && <p>同來源、航線與出發日若有已確認的舊版明細通知價，明細票價須低於該價才觸發目標提醒。</p>}
        {!custom && <p>{first ? "首筆有價也可觸發已啟用的目標價、區間最低或每日摘要。" : "首筆有價只建立基準。"}</p>}
        <p>冷卻 {cooldown || "待填"} 分鐘 · {custom && !dedupe ? "不去重" : "同價去重" + (rearm ? `，回升 ${rearm}% 後跌回可再提醒` : "")}</p>
        {daily && <p>每日摘要 {custom ? valid("summaryTime") || "待填" : "00:00"} 起，依任務時區另行判定。</p>}
      </>}
      {best && observe && <p>觀察期間暫停一般提醒，僅允許嚴格例外。</p>}
    </div>
    {conflict && <p className="warning" role="status">首次有價無歷史可比較，請取消首次有價或改用任一符合。</p>}
    {best && <p className="muted">區間最低僅限分來源比較，跨來源時不儲存此條件。</p>}
      {custom && triggers.baseline === "observation_mean" && <p role="status" className="warning">
        {best && observe ? "若觀察期為零天或期內沒有完整有效樣本，降價條件會一直缺少平均價基準。" :
          "使用觀察期平均價須啟用跨來源最低價和觀察期，或請改選降價基準。"}
      </p>}
      {reliesOnNotified && !needsNotification && ((best && observe) || !!task) && <p role="status" className="warning">
        若首次有價已在觀察期內靜音，或已有票價紀錄卻沒有即時通知，後續降價仍缺少上次通知價。可改用上次有效查價，或另加目標價或歷史新低。
      </p>}
      {needsNotification && <p className="warning" role="status">
        {task ? "若此比價序列尚無即時通知，" : "新任務沒有上次通知價，"}這組條件無法建立第一筆即時通知。每日摘要也無法提供基準。請改用上次有效查價，或使用任一符合（OR）搭配首次有價或目標價。{best && observe && "觀察期可能使首次有價靜音，建議搭配目標價或歷史新低。"}
      </p>}
  </>
}

const scopeNames = { all:"全部", direct:"直飛", connecting:"轉機" }

// Detail-only settings dropped by the calendar payload, listed in the switch warning.
export function inactiveDetailScopes(state: {
  best: boolean, sources: TaskSpec["sources"], retry: boolean,
  enrichment: Enrichment, notifyBaggage: boolean, retain: boolean, connecting: boolean,
}): string[] {
  return [
    state.best && "跨來源最低價提醒、觀察期及配對",
    state.sources.includes("Ct") && "Ct 來源",
    state.retry && "明細逾時重試",
    state.enrichment !== "never" && "補查購票條件",
    state.notifyBaggage && "查詢託運行李額度",
    state.retain && "同時保留轉機票價紀錄",
    state.connecting && "僅限轉機範圍",
  ].filter((value): value is string => !!value)
}

const filterReasons = {
  active: "正在排隊或執行，暫時無法調整直飛與跨來源最低價設定。",
  history: "已有執行紀錄或比價基準，請複製為新任務再調整直飛或跨來源最低價設定。",
  paired: "已配對回程，請先解除配對或複製為新任務。",
}

export default function TaskEditor({ task, initialSpec, copySource, copyStale, close, blocked }: Props & {
  initialSpec?: TaskSpec, copySource?: Task, copyStale?: boolean, blocked?: string,
}) {
  const formId = useId()
  const formRef = useRef<HTMLFormElement>(null)
  const historySource = task ?? copySource
  const [revision, setRevision] = useState(0)
  function invalidateDraft() {
    setRevision(value => value + 1)
    check.reset()
  }
  const spec = task?.spec ?? initialSpec
  const lock = task?.flight_filter_lock
  const [link, setLink] = useState("")
  const parsed = parseFareLink(link)
  const [name, setName] = useState(spec?.name ?? "")
  const [from, setFrom] = useState(spec?.origin ?? "")
  const [to, setTo] = useState(spec?.destination ?? "")
  const [custom,setCustom] = useState(!!spec?.rules)
  const [calendar, setCalendar] = useState(spec?.mode !== "detail")
  const [liveDraft, setLiveDraft] = useState(spec?.live_calendar ?? false)
  const liveCalendar = calendar && liveDraft
  const [hasDetailDraft, setHasDetailDraft] = useState(spec?.mode === "detail")
  const [bestDraft, setBest] = useState(spec?.best_fare ?? false)
  const best = !calendar && bestDraft
  const [observe, setObserve] = useState(spec?.observe ?? false)
  const [until, setUntil] = useState(localMinute(spec?.observe_until))
  const [pair, setPair] = useState(spec?.pair_with ?? "")
  const [created] = useState(() => task ? new Date(task.created_at) : new Date())
  const [remove, setRemove] = useState(false)
  const [message, setMessage] = useState("")
  const [retry, setRetry] = useState(spec?.retry_timeouts ?? false)
  const [enrichment, setEnrichment] = useState<Enrichment>(
    spec ? spec.enrichment ?? (spec.enrich_conditions ? "always" : "never") : "notify"
  )
  const [notifyBaggage, setNotifyBaggage] = useState(spec?.notify_baggage ?? false)
  const [directOnly, setDirectOnly] = useState(spec?.direct_only ?? false)
  const [retain, setRetain] = useState(spec?.retain_connecting ?? false)
  const [connecting, setConnecting] = useState(spec?.connecting_only ?? false)
  const scope = connecting ? "connecting" : directOnly ? "direct" : "all"
  const checkScope = task?.spec.mode === "detail" && (lock === "history" || (!lock && task.spec.observe))
  const summary = useQuery({
    queryKey:["fare-scopes", task?.id, task?.version],
    enabled:checkScope,
    queryFn:() => api.fareScopes(task!.id, task!.version),
    refetchInterval:false, refetchOnWindowFocus:false, refetchOnMount:"always",
  })
  const info = checkScope && !summary.error ? summary.data : undefined
  const canSwitch = (!lock || info?.retained_history) && (!checkScope || (info && !info.pending))
  const scopeChanged = !!task && (directOnly !== task.spec.direct_only || connecting !== task.spec.connecting_only)
  const canStop = !scopeChanged && !connecting && !!task?.spec.retain_connecting && !!info && !info.pending
  const [sources, setSources] = useState<TaskSpec["sources"]>(spec?.sources ?? ["Ct", "EzTravel"])
  const [rollingDraft, setRolling] = useState(!spec?.start_date)
  const [days, setDays] = useState(spec?.rolling_days ?? 7)
  const [start, setStart] = useState(spec?.start_date ?? "")
  const [endDraft, setEnd] = useState(spec?.end_date ?? "")
  // A temporary switch to best fare must not overwrite a range or a rolling draft.
  const rolling = !best && rollingDraft
  const end = best ? start : endDraft
  const frozenSeries = !!task?.spec.best_fare
  const lockSources = !!task && (task.custom_source_lock || (!!lock && (custom || !!task.spec.rules)))
  const inactiveDetails = inactiveDetailScopes({
    best: bestDraft, sources, retry, enrichment, notifyBaggage, retain, connecting,
  })
  const modeLock = lock && frozenSeries ? filterReasons[lock] + " 如需改用日曆，請複製為新任務。"
    : lockSources && task.spec.sources.includes("Ct") ? "目前來源已鎖定，請複製為新任務再切換日曆。"
    : lock === "history" && task?.spec.retain_connecting
      ? "已有歷史紀錄，請先關閉「同時保留轉機票價紀錄」並儲存，再重新編輯切換日曆。"
    : retain ? "請先關閉「同時保留轉機票價紀錄」才能切換日曆。"
    : null
  function switchMode(toCalendar: boolean) {
    if (modeLock) return
    if (toCalendar && best && !window.confirm(
      "日曆僅提供網站參考價。儲存後會停用跨來源最低價提醒、觀察期及去回程配對，請重新核對日期與通知條件。確定切換嗎？"
    )) return
    if (!toCalendar) setHasDetailDraft(true)
    setCalendar(toCalendar)
    setMessage("")
  }
  const selectedSources: TaskSpec["sources"] = calendar ? ["EzTravel"] : sources
  const sourceChanged = lockSources && (selectedSources.length !== task.spec.sources.length ||
    task.spec.sources.some(source => !selectedSources.includes(source)))
  const staleFilters = task && (sourceChanged || (lock && best !== task.spec.best_fare) ||
    (scopeChanged && ((lock && !retain) || !canSwitch)) ||
    (retain !== task.spec.retain_connecting && !canSwitch && !canStop))
  const [timezone, setTimezone] = useState(spec?.timezone ?? "Asia/Taipei")
  const [enabled, setEnabled] = useState(spec?.enabled ?? true)
  const [interval, setIntervalMinutes] = useState(spec?.interval_minutes ?? 60)
  const [scheduleJitter, setScheduleJitter] = useState(spec?.schedule_jitter_enabled ?? false)
  const [jitterRatio, setJitterRatio] = useState(spec?.schedule_jitter_ratio ?? 0.025)
  const [jitterCap, setJitterCap] = useState(spec?.schedule_jitter_max_seconds ?? 120)
  const [requestJitter, setRequestJitter] = useState(spec?.request_jitter_enabled ?? false)
  const [requestMin, setRequestMin] = useState(spec?.request_delay_min_seconds ?? 1)
  const [requestMax, setRequestMax] = useState(spec?.request_delay_max_seconds ?? 1.5)
  const estimate = observationEstimate(start, timezone.trim(), created)
  const options = useInfiniteQuery({
    queryKey:["tasks","outbound"], enabled:best,
    initialPageParam:0, queryFn:({pageParam}) => api.tasks(pageParam),
    getNextPageParam:(last, pages) => last.length === 50 ? pages.length * 50 : undefined,
  })
  const outbound = options.data?.pages.flat().filter(({id,spec:o}) =>
    id !== task?.id && o.best_fare && o.direct_only === directOnly && o.connecting_only === connecting && !o.pair_with &&
    o.origin === to.trim().toUpperCase() && o.destination === from.trim().toUpperCase() &&
    o.timezone === timezone.trim() && o.start_date && o.start_date <= start
  ) ?? []
  const missingPair = best && !!pair && !outbound.some(o => o.id === pair)
  const changedPairedFilter = missingPair && pair === task?.spec.pair_with && scopeChanged
  const {current: health, now} = useHealth(task?.id)
  const mode = calendar ? "calendar" : "detail"
  const intervalOK = validInterval(mode, interval)
  const jitterOK = validJitterBounds(jitterRatio, jitterCap, requestMin, requestMax)
  const limit = calendar ? 366 : 62
  const length = rolling ? days : 1 + (Date.parse(end) - Date.parse(start)) / 86400000
  const valid = Number.isInteger(length) && length >= 1 && length <= limit && (calendar || sources.length > 0)
  const promotion = usePromotion(spec, mode, interval)
  const showPromotion = promotion.draft.enabled || !!task?.spec.promotion
  const scheduleKey = JSON.stringify([task?.id, task?.version, task?.next_run_at])
  const check = useMutation({
    mutationFn: ({data}: {data:TaskSpec, key:string}) => api.previewPromotion(data, task),
  })
  const {reset: resetPreview, variables: previewRequest} = check
  useEffect(() => {
    if (previewRequest && (blocked || previewRequest.key !== scheduleKey)) resetPreview()
  }, [blocked, scheduleKey, previewRequest, resetPreview])
  const preview = !showPromotion && valid && intervalOK
    ? schedulePreview({timezone:timezone.trim(), enabled, interval_minutes:interval, end_date:rolling ? null : end}, task)
    : null
  const navigate = useNavigate()
  const client = useQueryClient()
  const save = useMutation({
    mutationFn: (data: TaskSpec) => task
      ? api.updateTask(task.id, data, task.version, task.next_run_at)
      : api.createTask(data),
    onError: async (error, submitted) => {
      if (task && error instanceof ApiError && error.status === 409) {
        try {
          const key = ["tasks", task.id]
          const before = client.getQueryState(key)
          const latest = await api.task(task.id)
          // A newer poll (including a failed one) supersedes this recovery.
          if (!before || client.getQueryState(key) !== before) return
          client.setQueryData(key, latest)
          if (latest.version !== task.version) {
            setMessage("任務設定已變更，請重新整理後再編輯。")
          } else if (latest.next_run_at !== task.next_run_at) {
            setMessage("排程已變更，請確認更新後的預覽，再次儲存。")
          } else if ((latest.flight_filter_lock === "history" || (!latest.flight_filter_lock && task.spec.observe)) && (
            submitted.retain_connecting !== task.spec.retain_connecting ||
            submitted.connecting_only !== task.spec.connecting_only ||
            ((submitted.retain_connecting || task.spec.observe) && submitted.direct_only !== task.spec.direct_only)
          )) {
            void summary.refetch()
            setMessage("切換範圍時請保留原航線、日期、來源與時區，先解除不相容的配對並等候通知和報表處理完成。")
          } else if (latest.flight_filter_lock &&
            (submitted.direct_only !== task.spec.direct_only || submitted.best_fare !== task.spec.best_fare)) {
            setMessage(filterReasons[latest.flight_filter_lock])
          } else {
            setMessage("無法儲存，請確認任務設定與配對條件。")
          }
        } catch {
          setMessage("無法取得最新排程，請稍後再試。")
        }
      }
    },
    onSuccess: async result => {
      if (!task) client.setQueryData(["tasks", result.id], result)
      void client.invalidateQueries({queryKey:["health"]})
      await client.invalidateQueries({queryKey: ["tasks"]})
    },
  })

  function applyLink() {
    if (!parsed) return
    const {origin, destination, day, direct} = parsed
    invalidateDraft()
    setPair("")
    setFrom(origin)
    setTo(destination)
    setName(origin + " → " + destination + " " + day)
    setHasDetailDraft(true)
    setCalendar(false)
    setSources(["Ct","EzTravel"])
    setConnecting(false)
    setRetain(false)
    setDirectOnly(direct)
    setBest(true)
    setRolling(false)
    setStart(day)
    setEnd(day)
    setLink("")
    setMessage("")
  }

  function restoreFilters() {
    invalidateDraft()
    if (!task) return
    setConnecting(task.spec.connecting_only)
    setRetain(task.spec.retain_connecting)
    setDirectOnly(task.spec.direct_only)
    if (sourceChanged) {
      setSources(task.spec.sources)
    }
    setBest(task.spec.best_fare)
    setCalendar(task.spec.mode === "calendar")
    setMessage("")
    save.reset()
  }

  const cannotSave = !!promotion.error || (!calendar && enrichment === "manual" && notifyBaggage) || !intervalOK || !jitterOK || !!blocked || staleFilters || changedPairedFilter || save.isPending || !!link
  function readDraft(element: HTMLFormElement) {
    if (cannotSave) return
    const form = new FormData(element)
    const field = (key: string) => String(form.get(key) ?? "").trim()
    const amount = (key: string) => Math.round(Number(field(key)) * 100) || null
    const origin = field("origin").toUpperCase()
    const destination = field("destination").toUpperCase()
    if (origin === destination) return setMessage("請輸入不同的出發地與目的地。")
    if (!field("name")) return setMessage("請填寫任務名稱。")
    if (!calendar && !sources.length) return setMessage("請選擇至少一個來源。")
    if (!valid) return setMessage("請確認日期先後，區間最多 " + limit + " 天。")
    try {
      new Intl.DateTimeFormat("zh-TW", {timeZone: field("timezone")})
    } catch {
      return setMessage("請輸入有效時區，例如 Asia/Taipei。")
    }
    setMessage("")
    let expiry = null
    if (best && observe && until) {
      const date = new Date(until)
      if (!Number.isFinite(date.getTime()) || localMinute(date.toISOString()) !== until || date.getFullYear() > 9999)
        return setMessage("請確認觀察到期時間。")
      expiry = until === localMinute(spec?.observe_until) ? spec?.observe_until : date.toISOString()
    }
    const options: RuleOptions | null = custom ? {
      mode: field("logic") as RuleOptions["mode"],
      baseline: field("baseline") as RuleOptions["baseline"],
      dedupe: form.has("dedupe"),
      low_drop_minor: amount("lowDrop"),
      summary_time: field("summaryTime") || "00:00",
      observation_min_samples: Number(field("sampleCount")) || 8,
      observation_drop_pct: Number(field("exceptionDrop")) || 20,
      observation_target_minor: amount("exceptionCap"),
    } : null
    if (options?.mode === "and" && form.has("first") && (form.has("history") || amount("drop") || field("percent")))
      return setMessage("首次有價無歷史可比較，請取消首次有價或改用任一符合。")
    if (options?.baseline === "observation_mean" && !(best && observe))
      return setMessage("使用觀察期平均價須啟用跨來源最低價和觀察期，或請改選降價基準。")
    if (requestMin > requestMax) return setMessage("請求延遲下限不可大於上限。")
    const data: TaskSpec = {
      ...(showPromotion && {promotion:promotion.window}),
      ...(custom || spec?.rules ? {rules: options} : {}),
      observe:best && observe, observe_until:expiry ?? null, pair_with:best && pair || null,
      name: field("name"), origin, destination, timezone: field("timezone"),
      mode, sources: selectedSources, live_calendar: liveCalendar,
      retain_connecting: !calendar && retain,
      connecting_only: !calendar && connecting,
      retry_timeouts: !calendar && retry,
      notify_baggage: !calendar && notifyBaggage,
      telegram_offer_count: calendar ? (spec?.telegram_offer_count ?? 3) : Number(field("telegramOfferCount")),
      enrich_conditions: !calendar && enrichment === "always",
      ...(!calendar && {enrichment}),
      start_date: rolling ? null : start, end_date: rolling ? null : end, rolling_days: rolling ? days : null,
      enabled, interval_minutes: interval, best_fare: best, direct_only: directOnly,
      schedule_jitter_enabled:scheduleJitter, schedule_jitter_ratio:jitterRatio,
      schedule_jitter_max_seconds:jitterCap, request_jitter_enabled:requestJitter,
      request_delay_min_seconds:requestMin, request_delay_max_seconds:requestMax,
      target_price_minor: amount("target"), min_drop_minor: amount("drop"),
      relative_drop_pct: Number(field("percent")) || null, rearm_pct: Number(field("rearm")) || null,
      alert_ttl_minutes: Number(field("ttl")),
      cooldown_minutes: Number(field("cooldown")), history_low: (best && !custom) || form.has("history"),
      range_lowest: form.has("lowest"), daily_summary: form.has("summary"), notify_first: (best && !custom) || form.has("first"),
    }
    return data
  }

  function submit(element: HTMLFormElement, previewOnly = false) {
    const data = readDraft(element)
    if (!data) return
    check.reset()
    if (previewOnly) return check.mutate({data,key:scheduleKey})
    save.mutate(data, {
      // Per-call callbacks only run if this editor is still mounted.
      onSuccess: result => {
        navigate("/tasks/" + result.id)
        close()
      },
    })
  }

  return <Modal title={task ? "編輯任務" : initialSpec ? "複製為新任務" : "新增任務"} close={close}>
    {initialSpec && <p>排程預設停用，請重新確認觀察期與配對。建立後會獨立累計歷史與提醒，原任務不受影響。</p>}
    {!task && <div className="fields">
      <label className="col-span-full">易遊網單程網址（選填）
        <input autoComplete="off" spellCheck={false} value={link} placeholder="貼上網址，在本機預覽"
          onChange={e => { invalidateDraft(); setLink(e.target.value) }}/>
      </label>
      {link && <div className="col-span-full">
        {parsed ? <>
          <p role="status">{parsed.origin} → {parsed.destination} · {parsed.day} · 任務條件為成人 1 人、不限艙等 · {parsed.direct ? "僅直飛" : "不限直飛"}</p>
          <button type="button" onClick={applyLink}>套用至表單</button>
        </> : <p role="alert">請貼上含日期及直飛條件的易遊網單程網址，限一位成人、不限艙等、機場與航空公司。</p>}
        <button type="button" onClick={() => setLink("")}>清除網址</button>
      </div>}
    </div>}
    <form className="task-editor" id={formId} ref={formRef} onSubmit={event => { event.preventDefault(); submit(event.currentTarget) }} onChange={() => { invalidateDraft(); if (message && !save.error) setMessage("") }}>
      <h3>查價範圍與比較方式</h3>
      <div className="fields">
        <label className="col-span-full">任務名稱<input name="name" required maxLength={200} value={name} onChange={e => setName(e.target.value)}/></label>
        <label>出發地<input name="origin" required className="uppercase" pattern="[A-Za-z]{3,4}" title="3 至 4 個英文字母" maxLength={4} readOnly={frozenSeries} value={from} onChange={e => setFrom(e.target.value)} placeholder="TPE"/></label>
        <label>目的地<input name="destination" required className="uppercase" pattern="[A-Za-z]{3,4}" title="3 至 4 個英文字母" maxLength={4} readOnly={frozenSeries} value={to} onChange={e => setTo(e.target.value)} placeholder="KIX"/></label>
        <label>查詢模式<select disabled={!!modeLock} value={calendar ? "calendar" : "detail"} onChange={e => switchMode(e.target.value === "calendar")}>
          <option value="detail">明細票價</option><option value="calendar">日曆參考價</option>
        </select></label>
        {modeLock && <p className="muted">{modeLock}</p>}
        {calendar ? <div>
          <label>日曆資料來源<select value={liveCalendar ? "live" : "offline"} onChange={e => setLiveDraft(e.target.value === "live")}>
            <option value="offline">本機匯入</option>
            <option value="live">即時查詢易遊網</option>
          </select></label>
          {!liveCalendar && <p className="muted">切換日曆來源會沿用這個任務的歷史比較基準。若要分開比較，請複製任務。</p>}
          {liveCalendar ? <>
            <LiveCalendarNotice/>
            {health?.live_enabled === false && !(valid && intervalOK) &&
              <p className="warning">背景服務未啟用連線查價，請先核對服務設定。</p>}
          </> : <p className="muted">只讀本機日曆。即使按「立即執行」也不會連線。</p>}
          <p className="muted">網站日曆不提供來源選擇，無法確認每筆價格都已比對 Ct 和 EzTravel。可在通知條件勾選「歷史新低」。</p>
          {hasDetailDraft && inactiveDetails.length > 0 && <p className="warning" role="status">
            儲存日曆任務會停用{inactiveDetails.join("、")}。儲存前切回明細可還原設定。
          </p>}
        </div> : <fieldset><legend>票價來源</legend>
          <div className="checks">
            {(["Ct", "EzTravel"] as const).map(source => <label key={source}>
              <input type="checkbox" disabled={frozenSeries || lockSources} checked={sources.includes(source)}
                onChange={e => setSources(e.target.checked ? [...sources, source] : sources.filter(v => v !== source))}/>{source}
            </label>)}
          </div>
          {lockSources && <p className="muted">變更自訂規則的票價來源請複製為新任務。</p>}
          <p className="muted">Ct 和 EzTravel 是查價來源代碼。抽樣中 Ct 報價有「由海外供應商提供」標示，仍須逐筆核對。未標示時供應商身分未知。</p>
        </fieldset>}
        <div className="col-span-full">
          <label><input type="checkbox" checked={directOnly} disabled={!!lock || retain || !canSwitch}
            onChange={e => setDirectOnly(e.target.checked)}/>僅限直飛</label>
          {calendar && <>
            {liveCalendar
              ? <p className="muted">{directOnly ? "查詢時指定僅限直飛，無法逐段驗證。" : "不限直飛或轉機。"}以城市查詢，不指定機場。日曆顯示未驗證的每位成人參考價。</p>
              : <p className="muted">{directOnly ? "只讀取標示為直飛的日曆，缺少資料時不會改用不限票價。" : "不限直飛或轉機。勾選後需另外匯入直飛日曆。"}</p>}
            {lock && <p className="muted">{filterReasons[lock]}</p>}
          </>}
        </div>
        {!calendar && <div className="col-span-full">
          <label><input type="checkbox" checked={retain}
            disabled={(!canSwitch && !canStop) || connecting || (!!lock && scopeChanged)}
            onChange={e => setRetain(e.target.checked)}/>同時保留轉機票價紀錄</label>
          <p className="muted">開啟後每個來源改查不限直飛清單，分開保存全部、直飛與轉機票價。一般查詢次數不增加，回應與紀錄會變大。不限清單可能缺少直飛方案，證據不足時會標示不完整。</p>
          {(retain || directOnly) && [from.toUpperCase(),to.toUpperCase()].includes("TPE") && <p className="muted">台北城市搜尋涵蓋桃園（TPE）與松山（TSA），請核對各航段實際機場。</p>}
          {retain && <label>通知範圍<select value={scope} disabled={!canSwitch} onChange={e => {
            setDirectOnly(e.target.value === "direct")
            setConnecting(e.target.value === "connecting")
          }}>
            <option value="direct">直飛</option><option value="all">全部</option><option value="connecting">轉機</option>
          </select></label>}
          {retain && <p className="muted">{directOnly ? "只提醒直飛，轉機降價不通知。" : connecting ? "只提醒轉機。若要停止額外保存，請先改為直飛或全部並儲存。" : "全部航程都參與提醒，包含轉機及經停。"}</p>}
          {task && checkScope && <>
            <Feedback pending={summary.isPending} error={summary.error}/>
            {(info?.pending || summary.error) && <button type="button" disabled={summary.isFetching}
              onClick={() => void summary.refetch()}>重新檢查範圍</button>}
            {info?.report_pending ? <p className="warning">觀察期結束報表待送或重試中，暫時無法切換範圍。請確認任務和 Telegram 已啟用，待報表處理完再重新檢查。</p>
              : info?.pending && <p className="warning">仍有待評估或待送通知，暫時無法切換範圍。</p>}
            {lock === "history" && info && (info.retained_history || task.spec.retain_connecting) && <>
              <p>歷史涵蓋（含快取，觀測時間依瀏覽器時區）</p>
              <p>出發日 {info.start_date} 至 {info.end_date}（任務時區 {task.spec.timezone}）</p>
              {info.scopes.map(row => <p key={row.scope}>{scopeNames[row.scope]} · <ScopeHistoryTime firstAt={row.first_at} total={row.total}/> · 完整 {row.complete}/{row.total} · 可比有價 {row.comparable} 筆</p>)}
              <p className="muted">按所選範圍沿用各日期與來源的可比歷史，缺少基準時從下一次有效票價開始。跨來源最低價需同輪涵蓋全部來源。更改範圍請勿同時變更航線、日期、來源或時區。</p>
              <p className="muted">關閉額外保存只停止新增其他範圍，保留既有紀錄。跨來源最低價設定仍須複製為新任務才能變更。</p>
              {!info.retained_history && <p className="warning">尚未保存其他範圍。現在關閉後須複製任務才能重新開啟。</p>}
            </>}
          </>}
          {task && !staleFilters && (!checkScope || ((lock || info) && !info?.pending)) && (lock !== "history" || (!info?.retained_history && !task.spec.retain_connecting)) && <p className="muted">{lock ? filterReasons[lock] : "尚無歷史，可調整直飛與跨來源最低價設定。"}</p>}
          {best && pair && canSwitch && (changedPairedFilter
            ? <p role="alert">直飛條件與原配對不同，請改選相同通知範圍的去程或選擇「不配對」。</p>
            : <p className="muted">去回程的通知範圍須相同。如需變更，請一併改選去程或選擇「不配對」。</p>)}
          {directOnly && !retain && <p className="muted">若任一航程無法確認是否直飛，該來源當天的報價都不採用。</p>}
        </div>}
        {!calendar && <div className="col-span-full">
          <label><input type="checkbox" checked={best} disabled={!!lock} onChange={e => setBest(e.target.checked)}/>跨來源最低價提醒</label>
          {best && <p className="muted">限固定單日。所有所選來源查詢完整後，{custom ? "依自訂通知規則判斷。" : "首次有價與其後嚴格創新低才通知。"}儲存後航線、日期、來源與時區固定。</p>}
          {best && !custom && (!spec?.best_fare || spec.rules) && <p className="muted">儲存時只保留開始日期，改用首次有價與歷史新低，清除其他條件與冷卻時間。</p>}
          {!best && spec?.best_fare && <p className="muted">儲存後改為分來源提醒，會解除觀察期與去回程配對。{frozenSeries && "如需變更航線、日期、來源或時區，請先儲存再編輯。" }</p>}
        </div>}
        <label>日期區間<select disabled={best || frozenSeries} value={rolling ? "rolling" : "fixed"} onChange={e => setRolling(e.target.value === "rolling")}>
          <option value="rolling">從今天起滾動</option><option value="fixed">固定日期</option>
        </select></label>
        {rolling ? <label>天數<input type="number" min={1} max={limit} required defaultValue={days} onChange={e => setDays(Number(e.target.value))}/></label>
          : <>
            <label>開始日期<input type="date" required readOnly={frozenSeries} value={start} onChange={e => setStart(e.target.value)}/></label>
            <label>結束日期<input type="date" required readOnly={best || frozenSeries} min={start} value={end} onChange={e => setEnd(e.target.value)}/></label>
          </>}
        <label>時區<input required name="timezone" readOnly={frozenSeries} value={timezone} onChange={e => setTimezone(e.target.value)}/></label>
      </div>
      <h3>觸發條件</h3>
      <label><input type="checkbox" checked={custom} onChange={e => setCustom(e.target.checked)}/>自訂通知規則</label>
      {custom && <p className="muted">未設定即時條件時仍記錄票價，並依設定發送每日摘要。取消自訂後儲存，將恢復傳統規則。</p>}
      {!custom && spec?.rules && <p className="warning">儲存後移除自訂基準、組合、同價去重設定與摘要時間，恢復傳統觸發方式。</p>}
      {custom && spec?.rules && !(best && observe) && (spec.rules.observation_target_minor ||
        spec.rules.observation_min_samples !== 8 || spec.rules.observation_drop_pct !== 20) &&
        <p className="warning">未啟用觀察期，儲存時會移除自訂觀察期例外。</p>}
      <Rules spec={spec} task={task} best={best} custom={custom} observe={observe} calendar={calendar} scope={scope}/>
      <h3>購票條件</h3>
      {calendar && <p className="muted">日曆參考價不支援購票條件補查。請切換至明細票價。</p>}
      <div className="fields">
        {!calendar && <div className="col-span-full">
          <label>補查購票條件<select value={enrichment} onChange={e => setEnrichment(e.target.value as Enrichment)}>
            <option value="notify">僅通知時補查</option>
            <option value="manual">僅手動補查</option>
            <option value="always">每輪補查</option>
            <option value="never">不補查</option>
          </select></label>
          <p className="muted">{{
            notify: "票價通知符合投遞條件時才補查，未觸發時只查清單。",
            manual: "僅在票價歷史手動要求時補查。請趁報價仍有效時操作。",
            always: "每輪查價時補查，即使未觸發通知也會使用額度。",
            never: notifyBaggage ? "僅在符合投遞條件時補查行李額度，不補查退改規定。" : "只顯示清單已有資訊，不另行查詢行李與退改規定。",
          }[enrichment]}</p>
          <label><input type="checkbox" checked={notifyBaggage} disabled={enrichment === "manual" && !notifyBaggage} onChange={e => setNotifyBaggage(e.target.checked)}/>查詢託運行李額度</label>
          <p className="muted">通知符合投遞條件時查詢額度，不影響票價提醒。僅手動補查不能搭配此選項。通知時或每輪補查會沿用已有結果。請先取消勾選或改選其他補查方式。</p>
          {enrichment === "manual" && notifyBaggage && <p role="alert">請取消勾選查詢託運行李額度，或改選其他補查方式。</p>}
          {enrichment !== "never" && <p className="muted">補查所選範圍最低三筆的行李與退改規定。每輪每個出發日最多增加 6 筆請求，各來源共用此上限和每日額度。快取命中或 Worker 重啟後可能無法配對。</p>}
        </div>}
      </div>
      <div hidden={calendar}>
        <label>Telegram 比較方案數
          <input name="telegramOfferCount" type="number" min={1} max={10} step={1} required disabled={calendar}
            defaultValue={spec?.telegram_offer_count ?? 3} aria-describedby="telegram-offer-help"/>
        </label>
        <p id="telegram-offer-help" className="muted">請輸入 1 至 10 的整數，預設為 3。只列出通知範圍內已有且排名已確認的方案，不會額外查價。超過 3 筆須啟用 EZTRAVEL_FARE_CATALOG=1 且具備完整、無歧義、未截斷的本機方案目錄，否則自動退回 3 筆；日曆模式會忽略此設定（切換為日曆模式後儲存將沿用原任務值，新任務為 3）。訊息過長時會減少列出的方案，保留每筆完整內容。</p>
      </div>
      <h3>頻率與額度</h3>
      <div className="fields">
        {!calendar && <div className="col-span-full">
          <label><input type="checkbox" checked={retry} onChange={e => setRetry(e.target.checked)}/>明細逾時重試</label>
          <p className="muted">僅限航班清單連線或讀取逾時。等候至少 2 秒後，整輪最多重試 1 次，另計 1 筆請求。剩餘時間或額度不足時略過重試。</p>
        </div>}
        <label>間隔（分鐘）<input required type="number" min={minInterval[mode]} max={maxInterval}
          aria-invalid={!intervalOK} aria-describedby="interval-help" defaultValue={interval} onChange={e => setIntervalMinutes(Number(e.target.value))}/></label>
        <div className="col-span-full">
          <label><input type="checkbox" checked={scheduleJitter} onChange={e => setScheduleJitter(e.target.checked)}/>排程時間隨機偏移</label>
          <p className="muted">每輪以原訂時間為基準，在設定範圍內雙向偏移；介面顯示可能的時間窗口。</p>
          <label>偏移比例（0～0.25）<input type="number" min={0} max={0.25} step="any" required aria-invalid={!jitterOK} value={Number.isFinite(jitterRatio) ? jitterRatio : ""} onChange={e => setJitterRatio(e.target.valueAsNumber)}/></label>
          <label>偏移上限（秒）<input type="number" min={0} max={3600} step="any" required aria-invalid={!jitterOK} value={Number.isFinite(jitterCap) ? jitterCap : ""} onChange={e => setJitterCap(e.target.valueAsNumber)}/></label>
          <label><input type="checkbox" checked={requestJitter} onChange={e => setRequestJitter(e.target.checked)}/>請求延遲隨機化</label>
          <p className="muted">啟用後每次請求在所選範圍等待，仍遵守限流與最低間隔。</p>
          <label>請求延遲下限（秒）<input type="number" min={1} max={60} step="any" required aria-invalid={!jitterOK} value={Number.isFinite(requestMin) ? requestMin : ""} onChange={e => setRequestMin(e.target.valueAsNumber)}/></label>
          <label>請求延遲上限（秒）<input type="number" min={requestMin || 1} max={60} step="any" required aria-invalid={!jitterOK} value={Number.isFinite(requestMax) ? requestMax : ""} onChange={e => setRequestMax(e.target.valueAsNumber)}/></label>
          {!jitterOK && <p className="col-span-full warning" role="alert">請確認偏移比例、上限與請求延遲範圍；關閉隨機化時仍需填寫有效範圍。</p>}
        </div>
        {!task && <label><input type="checkbox" name="enabled" checked={enabled} onChange={e => setEnabled(e.target.checked)}/>啟用排程</label>}
        <div className="muted col-span-full">
          <p id="interval-help" className={intervalOK ? "" : "warning"} aria-live="polite">
            {calendar ? "日曆" : "明細"}間隔至少 {minInterval[mode]} 分鐘，請輸入不超過 {maxInterval} 的整數。
          </p>
          {preview && <p aria-live="polite">排程預覽 · {preview}
            {task && preview !== "請確認任務時區。" && "已排隊或執行中的工作仍用原設定。"}
          </p>}
          最多 {limit} 天。{liveCalendar ? <>
            結束月最晚為台北當月往後第 13 個月。實際可查日期依易遊網回應而定。
            {valid && intervalOK && <LiveCalendarEstimate health={health} now={new Date(now)} previous={task?.spec} previousVersion={task?.version} spec={{
              interval_minutes:interval, timezone:timezone.trim(), enabled,
              rolling_days:rolling ? days : null, start_date:rolling ? null : start, end_date:rolling ? null : end,
            }}/>}
          </> : calendar ? "請先用管理指令 import-calendar 匯入獲准的雙月日曆。排程只讀本機檔案，不會自動下載或補查明細。" : valid && intervalOK &&
            <DetailEstimate health={health} now={new Date(now)} previous={task?.spec} previousVersion={task?.version} spec={{
              interval_minutes:interval, timezone:timezone.trim(), enabled, sources, retry_timeouts:retry,
              enrichment, enrich_conditions:enrichment === "always", notify_baggage:notifyBaggage,
              rolling_days:rolling ? days : null, start_date:rolling ? null : start, end_date:rolling ? null : end,
            }}/>}
        </div>
      </div>
      <h3>促銷查價</h3>
      <PromotionEditor {...promotion}/>
      {showPromotion && <div>
        <button type="button" disabled={cannotSave || check.isPending} onClick={event => {
          const form = event.currentTarget.form
          if (form?.reportValidity()) submit(form, true)
        }}>預覽促銷</button>
        {!blocked && previewRequest?.key === scheduleKey && <>
          <Feedback pending={check.isPending} error={check.error}/>
          {check.data && <PromotionResult data={check.data}/>}
        </>}
      </div>}
      <h3>通知時效與觀察期</h3>
      <label>票價通知時效（分鐘）<input required name="ttl" type="number" min="1" max="10080"
        aria-describedby="ttl-help" defaultValue={spec ? spec.alert_ttl_minutes ?? 1440 : 60}/></label>
      <p id="ttl-help" className="muted">請輸入 1 至 10080 的整數。從原始觀測時間起算，快取不重新計時。{calendar && !liveCalendar && "日曆匯入資料可顯示七日，但須在通知期限內執行查詢才能收到提醒。"}達到期限或超出任務時區的出發日即停止投遞。此設定不改變查價間隔、通知冷卻或已排隊的通知。</p>
      {!best && <p className="muted">開啟明細票價的跨來源最低價提醒後，可設定一次性觀察期與去回程配對。</p>}
      <fieldset className="fields" hidden={!best} disabled={!best}>
        <legend>票價觀察與配對</legend>
        <label className="col-span-full"><input type="checkbox" checked={observe} onChange={e => setObserve(e.target.checked)}/>啟用一次性觀察期</label>
        {observe && <>
          <label className="col-span-full">觀察到期時間（瀏覽器時間，留白自動計算）
            <input type="datetime-local" value={until} onChange={e => setUntil(e.target.value)}/>
          </label>
          <div className="col-span-full muted">
            {!until && <p>從建立任務至起飛的天數取 10% 四捨五入，最多 7 天，0 天即正常提醒。
              {estimate !== null && "按出發日期粗估 " + estimate + " 天，取得班表後依首筆起飛時間校正。"}</p>}
            {task && <p>事後啟用不會重新起算。自動或指定期限若已過，將直接恢復一般提醒，並可能立即收到到期報表。</p>}
            <p>期間暫停一般提醒。{custom ? "只有創新低且符合觀察期嚴格例外時，才分別判斷即時條件及已啟用的每日摘要。" : "累積至少 8 筆有效樣本後，僅在創新低且比先前中位數低至少 20% 時通知。"}期滿由 Telegram 傳送票價分布與樣本數。</p>
          </div>
        </>}
        <fieldset disabled={!(custom && observe)} style={{display:(custom && observe) ? "contents" : "none"}}>
          <legend className="sr-only">觀察期嚴格例外</legend>
          <label>觀察期最少樣本<input name="sampleCount" type="number" min={2} max={2147483647} required defaultValue={spec?.rules?.observation_min_samples ?? 8}/></label>
          <label>低於中位數至少（%）<input name="exceptionDrop" type="number" min={1} max={100} required defaultValue={spec?.rules?.observation_drop_pct ?? 20}/></label>
          <label>觀察期例外上限（元）<input name="exceptionCap" type="number" min="0.01" max="21474836.47" step="0.01"
            defaultValue={spec?.rules?.observation_target_minor ? spec.rules.observation_target_minor / 100 : ""} placeholder="選填"/></label>
        </fieldset>
        <label className="col-span-full">配對去程任務
          <select value={pair} onChange={e => setPair(e.target.value)}>
            <option value="">不配對</option>
            {missingPair && <option value={pair}>目前配對（尚未載入或條件不符）</option>}
            {outbound.map(({id,spec:o}) => <option key={id} value={id}>{o.name} · {o.start_date}{expired(o) && "（已過期）"}{!o.enabled && "（已停用）"}</option>)}
          </select>
        </label>
        {missingPair && !changedPairedFilter && options.isSuccess && !options.hasNextPage &&
          <p className="col-span-full" role="alert">目前配對已失效，無法發送每日摘要。請改選去程或選擇「不配對」。仍可返回任務頁停用排程。</p>}
        {options.hasNextPage && <button type="button" disabled={options.isFetching} onClick={() => void options.fetchNextPage()}>載入更多去程</button>}
        <Feedback pending={options.isPending} error={options.error}/>
        <p className="muted col-span-full">在回程選擇反向、同時區、相同通知範圍的去程。兩段均啟用且觀察期結束後，每日 20:00（任務時區）由 Telegram 彙整。</p>
      </fieldset>
      {staleFilters ? <>
        <p role="alert">{info?.pending ? "請等候待送通知或報表完成。" : lock ? filterReasons[lock] : "目前無法確認通知範圍。"}還原後可保留其他修改。</p>
        <button type="button" disabled={save.isPending} onClick={restoreFilters}>還原直飛與最低價設定</button>
      </>
        : blocked || message ? <p role="alert">{blocked || message}</p> : <Feedback error={save.error}/>}
    </form>
    {historySource && <NotificationSimulation source={historySource} revision={revision}
      disabled={!!cannotSave} stale={!!copyStale} read={() => {
        const form = formRef.current
        if (form?.reportValidity()) return readDraft(form)
      }}/>}
    <div className="actions">
        {task && <button type="button" className="plain warning mr-auto" disabled={save.isPending || !!blocked} onClick={() => setRemove(true)}>刪除任務</button>}
        <button type="button" onClick={close}>取消</button>
        <button form={formId} className="primary" disabled={cannotSave}>{task ? "儲存變更" : "建立任務"}</button>
    </div>
    {remove && task && <TaskAction task={task} blocked={blocked} remove close={() => setRemove(false)} done={close}/>}
  </Modal>
}
