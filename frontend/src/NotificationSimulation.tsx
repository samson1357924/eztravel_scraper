import { useState } from "react"
import { useMutation } from "@tanstack/react-query"
import { api, ApiError, type Simulation, type Task, type TaskSpec } from "./api"
import { money, stamp } from "./format"
import { localMinute } from "./schedule"

const labels: Record<string, string> = {
  first:"首次有價", history_low:"歷史新低", target:"達目標價", range_lowest:"本輪區間最低",
  min_drop_minor:"達降價金額", relative_drop_pct:"達降價比例", relative_drop:"達降價門檻",
  rearm:"回升後再跌", summary:"每日摘要", first_muted:"首次有價不提醒",
  and_incomplete:"未符合全部條件", missing_baseline:"缺少比價基準", no_match:"未符合即時條件",
  expired:"已過通知期限或出發日", observation:"觀察期內未符合例外條件", cooldown:"冷卻中",
  duplicate:"重複提醒", uncertain:"先前投遞結果不明", replay:"重複或較舊的觀測",
  stale:"報價已失效", cancelled:"輪次已取消", invalid:"歷史紀錄無效", failed:"輪次未成功",
  disabled:"本輪未啟用提醒", unavailable:"本輪無可用報價", not_winner:"非跨來源最低價",
  incomplete:"比價資料不完整", incomplete_coverage:"查價範圍不完整", cached:"快取報價",
  sold_out:"已售完", missing:"缺少票價", pre_range:"觀測早於區間起點", uncollected:"未採集此範圍",
}

function describe(codes: string[]) {
  return codes.map(code => labels[code] ?? code).join("、") || "—"
}

const pageSize = 10

function Results({data}: {data: Simulation}) {
  const [page, setPage] = useState(0)
  const pages = Math.ceil(data.rows.length / pageSize)
  const safePage = Math.min(page, Math.max(0, pages - 1))
  const start = safePage * pageSize
  return <div className="simulation-results">
    <p role="status"><strong>模擬命中 {data.hit_count} 筆</strong> · 重播 {data.run_count} 輪 · {data.rows.length} 筆結果</p>
    {data.truncated && <p role="alert">已截斷，僅計入已重播的部分。請縮短區間或縮小查價範圍後重試。</p>}
    {!data.rows.length && !data.truncated && <p>此區間沒有可重播的歷史資料。請調整時間，未採集的票價無法推算。</p>}
    {!!data.rows.length && <>
      <p className="muted">每筆有提醒理由的結果計一次。即時提醒受到抑制時，每日摘要仍可能命中。金額為新台幣，時間為輪次完成時間。</p>
      {pages > 1 && <div className="checks">
        <button type="button" disabled={!safePage} onClick={() => setPage(safePage - 1)}>上一頁</button>
        <span aria-live="polite">第 {safePage+1} / {pages} 頁</span>
        <button type="button" disabled={safePage+1 >= pages} onClick={() => setPage(safePage + 1)}>下一頁</button>
      </div>}
      <ol start={start+1}>
        {data.rows.slice(start, start+pageSize).map((row, index) =>
          <li key={start+index}>
            <div className="checks">
              <strong className={row.reasons.length ? "simulation-hit" : "muted"}>{row.reasons.length ? "命中" : "未命中"}</strong>
              <time dateTime={row.finished_at}>{stamp(row.finished_at, true)}</time>
              <span>{row.source ?? "—"} · {row.departure_date ? row.departure_date + " 出發" : "整輪"}</span>
            </div>
            <p>票價 {money(row.price_minor)} · 比價基準 {money(row.baseline_minor)}</p>
            <p>符合規則 {describe(row.hits)}</p>
            <p>提醒理由 {describe(row.reasons)}</p>
            {!!row.suppressed.length && <p className="warning">抑制原因 {describe(row.suppressed)}</p>}
          </li>)}
      </ol>
    </>}
  </div>
}

type Draft = {
  source: Pick<Task, "id" | "version">
  read: () => TaskSpec | void
  disabled: boolean
}

function failure(error: Error) {
  if (error instanceof ApiError) {
    if (error.status === 409) return "任務設定已變更，請保留修改內容並重新開啟編輯器。"
    if (error.status === 404) return "找不到原任務，無法讀取歷史。"
    if (error.code === "simulation_busy") return "已有模擬執行中，請稍後再試。"
    return error.message
  }
  return "無法完成模擬，請確認連線後重試。"
}

function replayTime(value: string) {
  const time = new Date(value)
  if (!Number.isFinite(time.getTime()) || time.getFullYear() > 9999) return
  if (localMinute(time.toISOString()) !== value) return
  const earlier = new Date(time.getTime() - 3600000)
  const later = new Date(time.getTime() + 3600000)
  if (localMinute(earlier.toISOString()) === value || localMinute(later.toISOString()) === value) return
  return time.toISOString()
}

// Remount the mutation observer when the draft changes. Late responses belong
// to the previous observer, even if a user changes a field back to its old value.
function Replay({source, read, disabled, start, end}: Draft & {start:string, end:string}) {
  const simulation = useMutation({
    mutationFn: (draft: TaskSpec) => api.simulateNotifications(source, draft, start, end),
    retry:false,
    gcTime:0,
  })
  return <>
    <button type="button" disabled={disabled || simulation.isPending} onClick={() => {
      const draft = read()
      if (draft) simulation.mutate(draft)
    }}>模擬通知</button>
    {simulation.isPending && <p role="status">正在重播本機歷史…</p>}
    {simulation.error && <p role="alert">{failure(simulation.error)}</p>}
    {simulation.data && <Results data={simulation.data}/>}
  </>
}

export function NotificationSimulation({revision, stale, ...draft}: Draft & {revision:number, stale:boolean}) {
  const [end, setEnd] = useState(() => localMinute(new Date().toISOString()))
  const [start, setStart] = useState(() => localMinute(new Date(Date.now() - 30 * 86400000).toISOString()))
  const from = replayTime(start)
  const to = replayTime(end)
  const duration = from && to ? Date.parse(to) - Date.parse(from) : 0
  const valid = duration > 0 && duration <= 366 * 86400000
  return <section className="task-editor simulation" aria-label="通知模擬">
    <h3>通知模擬</h3>
    <p>依上方草稿的比較方式、來源與航程範圍重播原任務歷史。設定鎖定時，可用「複製為新任務」試算，不必啟用排程。</p>
    <p className="muted">只讀本機資料，使用虛擬管道，不補查、不儲存、不實際投遞。從起點重新累計基準與自動觀察期，指定到期時間維持不變。</p>
    <p className="muted">瀏覽器時間，含開始、不含結束。最多 366 天、100 輪、1,500 筆價格、500 筆結果。</p>
    <div className="fields">
      <label>模擬開始時間<input type="datetime-local" value={start} onChange={e => setStart(e.target.value)}/></label>
      <label>模擬結束時間<input type="datetime-local" value={end} onChange={e => setEnd(e.target.value)}/></label>
    </div>
    {stale && <p role="alert">原任務設定已變更，請重新複製後再模擬。</p>}
    {!valid && <p role="alert">請填寫有效的瀏覽器時間，結束須晚於開始且區間不得超過 366 天。</p>}
    <Replay {...draft} key={JSON.stringify([draft.source.id, draft.source.version, revision, draft.disabled, stale, start, end])}
      disabled={draft.disabled || stale || !valid} start={from ?? ""} end={to ?? ""}/>
  </section>
}
