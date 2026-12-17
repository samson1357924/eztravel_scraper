import { useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Link, useSearchParams } from "react-router-dom"
import { api, type AlertEvent, type Channel } from "./api"
import { channelNames, money, stamp, status } from "./format"
import { Feedback, Modal, Pager } from "./ui"

const fields = {
  line: { LINE_CHANNEL_ACCESS_TOKEN: "LINE 存取權杖", LINE_USER_ID: "LINE 使用者 ID" },
  telegram: { TELEGRAM_BOT_TOKEN: "Telegram Bot Token", TELEGRAM_CHAT_ID: "Telegram Chat ID" },
  email: { GMAIL_USER: "Gmail 帳號", GMAIL_PASSWORD: "應用程式密碼", TO_EMAIL: "收件人信箱" },
}
const reasons: Record<string, string> = {
  target: "達到目標價", history_low: "歷史新低", relative_drop: "降幅達標", rearm: "再次達標",
  first: "首次符合", range_lowest: "區間最低", summary: "每日摘要",
}

function ChannelSettings({ item }: { item: Channel }) {
  const client = useQueryClient()
  const [editing, setEditing] = useState(false)
  const { channel, enabled, configured, test } = item
  const name = channelNames[channel]
  const mutation = useMutation({
    mutationFn: async (action: HTMLFormElement | "toggle" | "test") => {
      if (action === "test") return api.testChannel(channel)
      if (action === "toggle") return api.updateChannel(channel, !enabled)
      const form = new FormData(action)
      action.querySelectorAll<HTMLInputElement>('input[type="password"]').forEach(input => { input.value = "" })
      const values = Object.fromEntries(Object.keys(fields[channel]).map(key => [key, String(form.get(key)).trim()]))
      return api.updateChannel(channel, form.has("enabled"), values)
    },
    onSuccess: async () => {
      await client.invalidateQueries({queryKey:["channels"]})
      setEditing(false)
    },
  })
  return <li className="channel">
    <h2>{name}</h2>
    <div aria-live="polite">
      <span className={enabled ? "accent" : "muted"}>{!configured ? "未設定" : enabled ? "已啟用" : "已停用"}</span>
      {configured && <span className="muted">&emsp;••••••••</span>}
      {test && <p className={test === "failed" ? "warning" : "muted"}>測試{status[test]}</p>}
      {test === "sending" && <p className="muted">若超過一分鐘仍未收到，可再次測試。重試可能收到重複通知。</p>}
      {!editing && <Feedback error={mutation.error}/>}
    </div>
    <div className="flex gap-3">
      {configured && <button aria-label={(enabled ? "停用 " : "啟用 ") + name} className="plain" disabled={mutation.isPending}
        onClick={() => mutation.mutate("toggle")}>{enabled ? "停用" : "啟用"}</button>}
      {enabled && <button aria-label={"測試 " + name} disabled={test === "pending" || mutation.isPending}
        onClick={() => mutation.mutate("test")}>測試</button>}
      <button aria-label={"設定 " + name} disabled={mutation.isPending} onClick={() => {mutation.reset(); setEditing(true)}}>設定</button>
    </div>
    {editing && <Modal title={"設定 " + name} compact close={() => setEditing(false)}>
      <form autoComplete="off" className="space-y-4" onSubmit={e => {e.preventDefault(); mutation.mutate(e.currentTarget)}}>
        {configured && <p className="muted">儲存後將取代此管道的所有設定。</p>}
        {Object.entries(fields[channel]).map(([key, label]) =>
          <label key={key}>{label}<input type="password" autoComplete="new-password" required maxLength={2048} name={key}/></label>)}
        <label><input type="checkbox" name="enabled" defaultChecked={!configured || enabled}/>啟用通知</label>
        <Feedback error={mutation.error}/>
        <button className="primary w-full" disabled={mutation.isPending}>儲存設定</button>
      </form>
    </Modal>}
  </li>
}

export function EventRow({ event }: { event: AlertEvent }) {
  const {payload, deliveries} = event
  return <li className="event">
    <div>
      <Link to={"/tasks/" + event.task_id}>{payload.origin} → {payload.destination}&emsp;{payload.departure_date}</Link>
      <p className="muted">{stamp(event.created_at, true)} · {payload.source} · {payload.mode === "calendar" ? "日曆參考價" : "明細票價"} · {payload.verified ? "已驗證" : "未驗證"} · 觀測 {stamp(payload.observed_at, true)} · 任務版本 {payload.task_version}{payload.summary_date && ` · 摘要 ${payload.summary_date}（${payload.summary_count} 筆）`}</p>
    </div>
    <div>
      TWD {money(payload.price_minor)}
      <p className="accent">{payload.reasons.map(reason => reasons[reason]).join("、")}</p>
    </div>
    <div>
      {!deliveries.length && <span className="muted">無傳送紀錄</span>}
      {deliveries.map(delivery => <div key={delivery.id}>
        <p className={delivery.status === "failed" ? "warning" : ""}>{channelNames[delivery.channel]}&emsp;{status[delivery.status]}</p>
        {delivery.status === "retry" && <p className="muted">下次重試 {stamp(delivery.next_attempt_at)}</p>}
      </div>)}
    </div>
  </li>
}

export function Events({taskId, compact = false}: {taskId?: string, compact?: boolean}) {
  const [offset, setOffset] = useState(0)
  const events = useQuery({queryKey:["events",taskId,offset], queryFn:() => api.events(taskId, offset)})
  return <section className="section">
    <div className="row mb-4">
      <h2>{compact ? "近期通知" : "通知紀錄"}</h2>
      {taskId && <Link to={compact ? "/notifications?task=" + taskId : "/notifications"}>{compact ? "查看全部" : "查看所有任務"}</Link>}
    </div>
    <Feedback pending={events.isPending} error={events.error}/>
    {events.data?.length === 0 && <p className="muted">尚無通知紀錄</p>}
    <ul className="lined">{events.data?.slice(0,compact ? 3 : 50).map(event => <EventRow key={event.id} event={event}/>)}</ul>
    {!compact && <Pager offset={offset} count={events.data?.length ?? 0} change={setOffset}/>}
  </section>
}

export default function Notifications() {
  const [params] = useSearchParams()
  const taskId = params.get("task") || undefined
  const channels = useQuery({
    queryKey:["channels"], queryFn:api.channels,
    refetchInterval: query => query.state.data?.some(c => c.test === "pending" || c.test === "sending") ? 3000 : 15000,
  })
  return <section className="page">
    <h1 className="mb-6">通知設定</h1>
    <Feedback pending={channels.isPending} error={channels.error}/>
    <ul className="lined">{channels.data?.map(item => <ChannelSettings key={item.channel} item={item}/>)}</ul>
    <Events taskId={taskId} key={taskId}/>
  </section>
}
