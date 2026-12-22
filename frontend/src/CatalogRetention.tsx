import { useState } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { api, ApiError } from "./api"
import type { components } from "./schema"

type Models = components["schemas"]

function bytes(value: number) {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"]
  let i = 0
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024
    i++
  }
  return value.toLocaleString("zh-TW", {maximumFractionDigits: 2}) + " " + units[i]
}

function Capacity({data:c}: {data: Models["CatalogCapacity"]}) {
  return <div className="grid gap-4 md:grid-cols-2">
    <section className="calendar space-y-2">
      <h2>清單明細 · 邏輯用量</h2>
      <p className="text-2xl font-semibold">{bytes(c.active_bytes)}</p>
      <p>{c.active_catalogs} 份清單 · {c.active_offers} 筆報價</p>
      <p>已清理 {c.pruned_catalogs} 份 · 僅有摘要 {c.summary_only_observations} 筆</p>
      <p className="muted">{c.growth_basis_days == null ? "尚無足夠資料預估成長" :
        <>依現存資料約 {c.growth_basis_days.toFixed(1)} 天估算，日均增加 {bytes(c.growth_bytes_per_day)}，30 天後約 {bytes(c.forecast_30d_bytes)}。</>}</p>
    </section>
    <section className="calendar space-y-2">
      <h2>可用磁碟空間</h2>
      <p className="text-2xl font-semibold">{bytes(c.free_bytes)}</p>
      <p>資料庫 {bytes(c.db_bytes)} · WAL {bytes(c.wal_bytes)}</p>
      <p className="muted">邏輯用量只計算清單明細。清理後，資料庫可重用空間，磁碟上的檔案不一定會縮小。</p>
    </section>
  </div>
}

const RETENTION_BLOCKED_MESSAGE =
  "偵測到異常或無法核對的資料庫資料，已停止清理。請勿重試，並檢查資料庫完整性與已驗證的備份。"

export function normalizeDaysInput(value: string) {
  if (value === "") return ""
  if (!/^\d+$/.test(value)) return null
  const parsed = Number(value)
  return parsed >= 1 && parsed <= 3650 ? String(parsed) : null
}

export function formatUtcCutoff(cutoff: string) {
  return cutoff.replace("T", " ").replace(/(?:Z|\+00:00)$/, "") + " UTC"
}

export function retentionErrorMessage(error: unknown, action: "save" | "preview" | "prune") {
  if (
    error instanceof ApiError &&
    error.status === 503 &&
    error.code === "catalog_retention_blocked"
  ) {
    return RETENTION_BLOCKED_MESSAGE
  }
  if (error instanceof ApiError && error.status === 503 && error.code === "catalog_retention_busy") {
    return "資料庫忙碌。若正在清理，本批可能已部分完成。請稍後重新讀取設定、核對已清理的清單並重新預覽。"
  }
  if (error instanceof ApiError && error.status === 503 && error.code === "catalog_retention_storage") {
    return "儲存裝置異常，操作可能只完成一部分。請暫停清理，檢查磁碟空間、讀寫權限及備份，再核對已清理的清單。"
  }
  if (error instanceof ApiError && error.status === 503) {
    return "無法確認服務異常原因或操作結果。請暫停清理，檢查伺服器狀態與備份。"
  }
  if (error instanceof ApiError && error.status === 409) {
    return "設定或清單已變更，請重新讀取後再操作。"
  }
  return action === "preview"
    ? "無法預覽清理，請重新讀取。"
    : "無法確認操作結果，請重新讀取並核對設定與用量。"
}

export default function CatalogRetention() {
  const client = useQueryClient()
  const queryKey = ["catalog-retention"]
  const query = useQuery({
    queryKey, queryFn: api.retention, gcTime: 0, staleTime: Infinity,
    refetchInterval: false, refetchOnWindowFocus: false, refetchOnReconnect: false, retry: false,
  })
  const [draft,setDraft] = useState<string>()
  const [busy,setBusy] = useState(false)
  const [error,setError] = useState("")
  const [message,setMessage] = useState("")
  const [preview,setPreview] = useState<Models["CatalogPreview"]>()
  const [confirmed,setConfirmed] = useState(false)
  const data = query.data
  const saved = String(data?.policy.days ?? "")
  const value = draft ?? saved
  const normalized = normalizeDaysInput(value)
  const valid = normalized !== null
  const unchanged = normalized === saved
  const pending = busy || query.isFetching

  function reset() {
    setPreview(undefined)
    setConfirmed(false)
    setMessage("")
  }

  async function perform(action: "save" | "preview" | "prune") {
    if (!data || pending || error || query.error) return
    setBusy(true)
    reset()
    try {
      if (action === "save") {
        if (normalized === null) return
        const policy = await api.updateRetention({days:normalized === "" ? null : Number(normalized), version:data.policy.version})
        client.setQueryData(queryKey,{...data,policy})
        setDraft(undefined)
        setMessage("已儲存保留設定。")
      } else if (action === "preview") {
        const result = await api.previewRetention()
        if (result.version !== data.policy.version || result.days !== data.policy.days) throw new ApiError(409,"")
        setPreview(result)
      } else if (confirmed && preview?.cutoff && preview.batch_catalogs > 0) {
        const {version,cutoff,batch_token} = preview
        const result = await api.pruneCatalogs({version,cutoff,batch_token,confirm:true})
        const partial = result.pruned_catalogs < preview.batch_catalogs
        setMessage(`${partial ? "本批僅部分完成。" : ""}已清理 ${result.pruned_catalogs} 份清單、${result.pruned_offers} 筆報價（${bytes(result.pruned_bytes)}）。繼續前請重新預覽。`)
        await query.refetch()
      }
    } catch (e) {
      setError(retentionErrorMessage(e, action))
    } finally {
      if (action === "prune") void client.invalidateQueries({queryKey:["prices"]})
      setBusy(false)
    }
  }

  return <div className="space-y-5 max-w-5xl mx-auto">
    <div className="row title">
      <h1>清單容量</h1>
      <button disabled={pending} onClick={() => {
        reset()
        setDraft(undefined)
        setError("")
        void query.refetch()
      }}>重新讀取</button>
    </div>
    <p role="status">{pending ? "處理中…" : message}</p>
    {(error || query.error) && <p role="alert" className="warning">{error || retentionErrorMessage(query.error, "preview")}</p>}
    {data && !query.error && <>
      <Capacity data={data.capacity}/>
      <fieldset className="calendar space-y-4 min-w-0" disabled={pending || !!error}>
        <h2>保留設定 · {saved ? saved + " 天" : "已停用"}</h2>
        <p>預設停用。輸入 1 至 3650 天，留空可停用。儲存後仍需手動預覽與確認，系統不會自動清理。</p>
        <div className="flex flex-wrap items-end gap-3">
          <label>保留天數<input type="number" min="1" max="3650" value={value === "invalid" ? "" : value} aria-invalid={!valid}
            onChange={event => {
              reset()
              setDraft(event.target.validity.badInput ? "invalid" : event.target.value)
            }}/></label>
          <button disabled={!valid || unchanged} onClick={() => perform("save")}>儲存保留設定</button>
          <button className="primary" disabled={!saved || !unchanged} onClick={() => perform("preview")}>預覽清理</button>
        </div>
        {!valid && <p role="alert" className="warning">請輸入 1 至 3650 的整數或留空。</p>}
        {preview && <section className="space-y-2 border-t pt-4" aria-live="polite">
          <h3>清理預覽 · 每批最多 10 份</h3>
          <p className="wrap-anywhere">截止時間（不含）<time dateTime={preview.cutoff ?? undefined}>{preview.cutoff ? formatUtcCutoff(preview.cutoff) : "—"}</time></p>
          <p>預估符合條件 {preview.eligible_catalogs} 份清單 · {preview.eligible_offers} 筆報價 · {bytes(preview.eligible_bytes)}</p>
          <p>未符合清理條件 {preview.not_eligible_catalogs} 份（包含設定停用、未到期、空清單、受保護或無效／未選取資料）。</p>
          <p className="font-semibold">已驗證本批 {preview.batch_catalogs} 份清單 · {preview.batch_offers} 筆報價 · {bytes(preview.batch_bytes)}</p>
          {preview.batch_catalogs > 0 && preview.cutoff ? <>
            <p className="warning">清理將永久刪除本批報價明細，保留歷史票價摘要。請先完成資料庫備份並驗證還原。</p>
            <label><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)}/>我已完成備份並了解清理無法復原</label>
            <button className="danger" disabled={!confirmed} onClick={() => perform("prune")}>確認清理本批</button>
          </> : <p>目前沒有可清理的明細。</p>}
        </section>}
      </fieldset>
    </>}
  </div>
}
