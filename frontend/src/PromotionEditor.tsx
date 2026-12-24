import { useState } from "react"
import type { PromotionPreview, TaskSpec } from "./api"
import { promotionInstant, promotionMinute } from "./promotion-time"
import { minInterval, validInterval } from "./schedule"

const rates: Record<TaskSpec["mode"], Record<string, number>> = {
  detail: {節省:30, 一般:15, 積極:10, 限時搶票:5},
  calendar: {節省:360, 一般:180, 積極:120, 限時搶票:60},
}

// promotionInstant returns UTC. Compare all six fractional digits, even when
// two saved endpoints would round to the same JavaScript millisecond.
function utcKey(instant: string) {
  return instant.slice(0,-1).padEnd(26,"0")
}

export function usePromotion(spec: TaskSpec | undefined, mode: TaskSpec["mode"], normal: number) {
  const [original] = useState(spec?.promotion)
  const [draft, set] = useState(() => ({
    enabled:!!original, zone:original?.timezone ?? spec?.timezone ?? "Asia/Taipei",
    start:original ? promotionMinute(original.start_at, original.timezone) : "",
    end:original ? promotionMinute(original.end_at, original.timezone) : "",
    presetMode:mode, preset:original ? "自訂" : "", custom:original ? String(original.interval_minutes) : "",
  }))
  const {enabled, zone, start, end, presetMode} = draft
  // Keep a chosen cadence across mode changes, even when the same preset
  // name would map to a much shorter interval in the new mode.
  const keepMinutes = draft.preset && draft.preset !== "自訂" && presetMode !== mode
  const custom = keepMinutes ? String(rates[presetMode][draft.preset]) : draft.custom
  const preset = keepMinutes ? "自訂" : draft.preset || Object.keys(rates[mode]).find(name => rates[mode][name] < normal) || "限時搶票"
  const interval_minutes = preset === "自訂" ? Number(custom) : rates[mode][preset]
  const timezone = zone.trim()
  const start_at = enabled && promotionInstant(start, timezone, original?.start_at)
  const end_at = enabled && promotionInstant(end, timezone, original?.end_at)
  const window = start_at && end_at ? {start_at, end_at, timezone, interval_minutes} : null
  const error = !enabled ? "" :
    !validInterval(mode, interval_minutes) || interval_minutes > normal ? "促銷間隔須符合模式下限且不得超過一般間隔。" :
    !start || !end ? "請填寫促銷起訖時間。" :
    !window ? "請確認 IANA 時區，避開夏令時間切換時不存在或重複的時間。" :
    utcKey(window.start_at) >= utcKey(window.end_at) ? "促銷結束須晚於開始。" : ""
  return {draft, set, window, error, normal, mode, preset, custom, interval_minutes}
}

export function PromotionEditor({draft, set, error, normal, mode, preset, custom, interval_minutes}: ReturnType<typeof usePromotion>) {
  const {enabled, start, end, zone} = draft
  return <>
    <label><input type="checkbox" checked={enabled} onChange={e => set({
      ...draft, enabled:e.target.checked, ...(!draft.preset && {preset, presetMode:mode}),
    })}/>設定促銷時段</label>
    {enabled && <div className="fields">
      <label>促銷開始<input type="datetime-local" required value={start} onChange={e => set({...draft,start:e.target.value})}/></label>
      <label>促銷結束<input type="datetime-local" required value={end} onChange={e => set({...draft,end:e.target.value})}/></label>
      <label>促銷時區<input required value={zone} onChange={e => set({...draft,zone:e.target.value})}/></label>
      <label>促銷頻率<select value={preset} onChange={e => set({
        ...draft, presetMode:mode, preset:e.target.value,
        custom:e.target.value === "自訂" ? draft.custom || String(interval_minutes) : draft.custom,
      })}>
        {Object.entries(rates[mode]).map(([name, minutes]) =>
          <option key={name} value={name} disabled={minutes > normal}>{name} · {minutes} 分鐘</option>)}
        <option>自訂</option>
      </select></label>
      {preset === "自訂" && <label>自訂分鐘<input type="number" min={minInterval[mode]} max={normal}
        required value={custom} onChange={e => set({...draft,preset:"自訂",custom:e.target.value})}/></label>}
      <p className="col-span-full muted">起訖依促銷時區解讀，變更時區會改變實際時刻。結束時恢復一般間隔。取消勾選並儲存即可移除。促銷不會啟用排程或解除觀察期靜音。</p>
      {error && <p className="col-span-full warning" role="status">{error}</p>}
    </div>}
  </>
}

const states = {
  none:"未設定促銷", manual:"僅手動查價", disabled:"排程已停用", expired:"出發日已過期",
  scheduled:"尚未開始", active:"促銷中", ended:"促銷已結束", outside:"促銷時段已超出可查日期",
}

export function PromotionResult({data}: {data: PromotionPreview}) {
  const {window:w, overlap_count:count, general_remaining:general, daily_remaining:daily,
    additional_demand:auto, additional_notify_demand:notify, additional_manual_demand:manual} = data
  const {today_demand:base, today_manual_demand:manualToday, today_notify_demand:notifyToday} = data
  const generalNeed = base != null && manualToday != null ? base + manualToday : null
  const totalNeed = generalNeed != null && notifyToday != null ? generalNeed + notifyToday : null
  const zone = w?.timezone ?? "UTC"
  const format = new Intl.DateTimeFormat("zh-TW", {timeZone:zone, year:"numeric", month:"2-digit", day:"2-digit",
    hour:"2-digit", minute:"2-digit", second:"2-digit", hourCycle:"h23", timeZoneName:"shortOffset"})
  const time = (iso:string) => format.format(new Date(iso))
  return <section className="rule-preview" aria-label="促銷預覽" aria-live="polite">
    <strong>{states[data.status]} · {zone}</strong>
    <p>預覽時間 {time(data.at)}</p>
    {w && <p>{time(w.start_at)} 至 {time(w.end_at)}（不含結束） · 每 {w.interval_minutes} 分鐘</p>}
    <p>一般 {data.normal_interval_minutes} 分鐘 · 目前 {data.effective_interval_minutes} 分鐘</p>
    <p>下次查價 {data.next_run_at ? time(data.next_run_at) : "無排程"}。已排隊或執行中的工作仍用原設定。</p>
    <p>今日共享剩餘 {daily ?? "未知"} 筆 · 一般剩餘 {general ?? "未知"} 筆</p>
    <p>自動查價預計增加 {auto} 筆，通知補查另計 {notify} 筆，手動補查另計 {manual} 筆。</p>
    <p className="muted">以剩餘時段起點的可查日期，假設兩種頻率同時起跑，比較最多 24 小時。估算並非上限，短時段即使估算為零，也可能因排程提前多查一輪。實際仍受快取、停查與共享額度限制。</p>
    {count == null ? <p className="warning">無法確認時段重疊，請留意共享額度。</p> :
      count > 0 && <p className="warning">另有 {count} 個任務時段重疊，可能耗盡共享額度。</p>}
    {data.budget_applicable ? <>
      <p>從現在至今日額度重設，所有任務合計（含促銷）預估自動查價 {base ?? "未知"} 筆、手動補查 {manualToday ?? "未知"} 筆、通知補查 {notifyToday ?? "未知"} 筆。</p>
      {(totalNeed == null || general == null || daily == null) &&
        <p className="warning">今日需求或剩餘額度資訊不完整。</p>}
      {((general != null && generalNeed != null && generalNeed > general) ||
        (daily != null && totalNeed != null && totalNeed > daily)) &&
        <p className="warning">促銷可能超出今日剩餘額度。</p>}
    </> : <p className="muted">今日沒有適用的連線查價加速時段，不以今日餘額判斷其他日期的需求。</p>}
  </section>
}
