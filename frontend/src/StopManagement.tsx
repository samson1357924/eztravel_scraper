import { useEffect, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { ShieldAlert } from "lucide-react"
import { api, ApiError, type StopStatus } from "./api"
import { stamp } from "./format"
import { Feedback, Modal } from "./ui"

const titles = {
  blocked: "連線查價持續停查", cooldown: "連線查價冷卻中", clear: "目前沒有停查限制",
  in_flight: "連線請求保護中", unknown: "無法確認停查狀態",
}
const reasons = {
  access_page: "即時日曆收到存取驗證頁（HTTP 200）",
  http_401: "HTTP 401 驗證失敗", http_403: "HTTP 403 拒絕存取",
  http_429: "HTTP 429 查詢頻率受限", http_503: "HTTP 503 服務暫時無法使用",
  clock_unavailable: "無法驗證時間", retry_after_out_of_range: "等待期限超出範圍",
  detail_in_flight: "請求尚未確認結束",
}
function manualReason(reason: StopStatus["reason"]) {
  return reason === "http_401" || reason === "http_403" || reason === "access_page"
}
const results = {
  released: "已備份並解除停查", started: "操作結果待核對", busy: "查價或停查管理程序忙碌",
  unavailable: "未符合解除條件", changed: "狀態已變更", unconfirmed: "未確認許可",
  backup_failed: "備份失敗，未解除", uncertain: "寫入結果待核對",
}

export function remaining(until: string, now: number) {
  const seconds = Math.max(0, Math.ceil((Date.parse(until) - now) / 1000))
  return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map(n => String(n).padStart(2,"0")).join(":")
}

export function Restriction({status, now}: {status: StopStatus, now: number}) {
  const {kind, reason, source, issued, until} = status
  return <>
    <strong className="flex items-center gap-2"><ShieldAlert size={18}/>{titles[kind]}</strong>
    {reason && Object.hasOwn(reasons, reason) && <p>{reasons[reason]}{source && " · 查詢來源 " + source}</p>}
    {issued && <p>發生於 {stamp(issued,true)}</p>}
    {status.wait_verified && status.wait_source === "local" && <p>服務方未提供 Retry-After，採用本機預設等待 300 秒。</p>}
    {status.wait_verified && status.wait_source === "provider" && <p>已依服務方的 Retry-After 計算等待期限。</p>}
    {until && (kind !== "blocked" || status.wait_verified) && <p>等待至 {stamp(until,true)} · <b className="tabular-nums">
      {Date.parse(until) > now ? "剩餘 " + remaining(until,now) : "等待期已滿"}</b></p>}
    {kind === "cooldown" && <p>冷卻期間略過到期的明細與即時日曆排程。已排隊的工作可在期滿後立即執行。</p>}
    {reason === "access_page" && <p>明細與即時日曆已一起停查。本機匯入不受影響。</p>}
    {kind === "blocked" && <p>等待期滿仍會停查。請先確認服務方允許存取，再手動申請解除。系統會等待查價程序空閒。解除後，到期排程可能立即執行。</p>}
    {kind === "in_flight" && <p>請等待請求結束。若長時間未更新，請檢查工作程序與狀態檔。</p>}
    {(kind === "unknown" || (kind === "blocked" && (!status.wait_verified || !issued || !until || !manualReason(reason)))) &&
      <p>無法線上解除。請離線核對狀態檔和等待期限。</p>}
  </>
}

export default function StopManagement() {
  const client = useQueryClient()
  const query = useQuery({queryKey:["stop"], queryFn:api.stop, refetchInterval:15000})
  const [tick, setTick] = useState(Date.now)
  const [confirm, setConfirm] = useState<string>()
  const [allowed, setAllowed] = useState(false)
  const release = useMutation({
    mutationFn:api.releaseStop, retry:false, networkMode:"always",
    onSettled:() => {
      setConfirm(undefined)
      void Promise.all(["stop","health"].map(key => client.invalidateQueries({queryKey:[key]})))
    },
  })
  const status = query.data
  useEffect(() => {
    if (!status?.until) return
    const timer = setInterval(() => setTick(Date.now()),1000)
    return () => clearInterval(timer)
  },[status?.until])
  if (!status) return query.error ? <p role="alert">無法讀取停查狀態，請重新整理。</p> : null
  const now = Date.parse(status.now ?? "") + Math.max(0, tick - query.dataUpdatedAt)
  // Invalidation survives a failed or paused refresh until a successful status read.
  // Never offer the cached revision while the outcome of a release is uncertain.
  const refreshed = !client.getQueryState(["stop"])?.isInvalidated
  const ready = refreshed && !query.error && !(release.isSuccess && release.variables === status.revision) && status.kind === "blocked" && status.history_available && status.wait_verified && status.releasable &&
    status.issued && status.until && manualReason(status.reason) && status.revision
  if (status.history_available && status.kind === "clear" && !status.actions?.length && release.isIdle && !query.error) return null
  return <section aria-label="停查管理" className="stop-management">
    {query.error && <p role="alert">無法更新停查狀態，顯示的資料可能已過時。請重新整理後再操作。</p>}
    {(status.kind !== "clear" || !status.history_available) && <Restriction status={status} now={now}/>}
    {!status.history_available && <p role="alert">操作紀錄無法讀取，已停用解除功能。請離線檢查紀錄檔。</p>}
    {ready && <button onClick={() => {setAllowed(false);setConfirm(ready)}} disabled={release.isPending}>人工解除停查</button>}
    {confirm && <Modal compact title="確認解除停查" close={() => {if (!release.isPending) setConfirm(undefined)}}>
      <p>解除前會自動備份狀態並留下操作紀錄。解除後，到期排程可能立即執行。</p>
      <label className="flex gap-2 my-4"><input type="checkbox" checked={allowed} disabled={release.isPending}
        onChange={e => setAllowed(e.target.checked)}/>我已確認服務方允許存取</label>
      {release.isPending && <p role="status">正在等待查價程序空閒，請稍候。</p>}
      {!release.isPending && confirm !== ready && <p role="alert">限制已變更，請關閉後重新核對。</p>}
      <button className="danger" disabled={!allowed || confirm !== ready || release.isPending}
        onClick={() => release.mutate(confirm)}>備份並解除</button>
    </Modal>}
    {release.error instanceof ApiError && (release.error.status === 0 || release.error.status >= 500)
      ? <p role="alert">解除結果尚未確認，查價可能已恢復，到期排程可能已執行。請核對停查狀態與操作紀錄。</p>
      : <Feedback error={release.error}/>}
    {release.isSuccess && <p role="status">解除操作已完成，到期排程可能立即執行。請參考目前停查狀態。</p>}
    {!!status.actions?.length && <details><summary>停查操作紀錄 · 最近 {status.actions.length} 筆</summary>
      <ol>{status.actions.map(a => <li key={a.id}>{stamp(a.at,true)} · 管理員 · {a.reason && Object.hasOwn(reasons, a.reason) && reasons[a.reason] + " · "}{results[a.result]} · {a.id.slice(0,8)}</li>)}</ol>
    </details>}
  </section>
}
