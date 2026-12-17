import { type ReactNode } from "react"
import * as Dialog from "@radix-ui/react-dialog"
import { ChevronLeft, ChevronRight, X } from "lucide-react"
import { ApiError } from "./api"

export function Feedback({ error, pending }: { error?: Error | null, pending?: boolean }) {
  if (error) return <p role="alert">{error instanceof ApiError ? error.message : "暫時無法連線，請稍後再試。"}</p>
  if (pending) return <p role="status" className="muted">載入中…</p>
}

export function Modal({ title, children, close, compact }: {
  title: string, children: ReactNode, close: () => void, compact?: boolean,
}) {
  return <Dialog.Root open onOpenChange={open => { if (!open) close() }}>
    <Dialog.Portal>
      <Dialog.Overlay className="veil">
        <Dialog.Content aria-describedby={undefined} className={compact ? "dialog compact" : "dialog"}>
          <div className="row mb-5">
            <Dialog.Title>{title}</Dialog.Title>
            <Dialog.Close className="icon" aria-label="關閉"><X/></Dialog.Close>
          </div>
          {children}
        </Dialog.Content>
      </Dialog.Overlay>
    </Dialog.Portal>
  </Dialog.Root>
}

export function Pager({ offset, count, change }: { offset: number, count: number, change: (offset: number) => void }) {
  if (!offset && count < 50) return null
  return <div className="flex items-center justify-end gap-3 my-5">
    <button className="icon" aria-label="上一頁" disabled={!offset} onClick={() => change(offset - 50)}><ChevronLeft/></button>
    第 {offset / 50 + 1} 頁
    <button className="icon" aria-label="下一頁" disabled={count < 50} onClick={() => change(offset + 50)}><ChevronRight/></button>
  </div>
}
