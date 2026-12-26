import { useState, type ReactNode } from 'react'

export type NoticeKind = 'ok' | 'warn' | 'error' | 'info'
const STYLES: Record<NoticeKind, string> = {
  ok: 'bg-emerald-50 text-emerald-900 ring-emerald-200',
  warn: 'bg-amber-50 text-amber-900 ring-amber-200',
  error: 'bg-red-50 text-red-900 ring-red-200',
  info: 'bg-sky-50 text-sky-900 ring-sky-200',
}

export function Notice({ kind, children }: { kind: NoticeKind; children: ReactNode }) {
  return <div className={`rounded-lg px-3 py-2 text-sm ring-1 ${STYLES[kind]}`}>{children}</div>
}

export function Field({ label, children, hint }: { label: string; children: ReactNode; hint?: string }) {
  return (
    <label className="block">
      <span className="label">{label}</span>
      {children}
      {hint && <span className="mt-1 block text-xs text-slate-500">{hint}</span>}
    </label>
  )
}

export function Modal({ title, children, onClose }: { title: string; children: ReactNode; onClose: () => void }) {
  return (
    <div className="fixed inset-0 z-50 flex items-end justify-center bg-black/40 p-0 sm:items-center sm:p-4" onClick={onClose}>
      <div className="max-h-[90vh] w-full max-w-md overflow-y-auto rounded-t-2xl bg-white p-5 sm:rounded-2xl" onClick={(e) => e.stopPropagation()}>
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-lg font-semibold">{title}</h2>
          <button className="text-2xl leading-none text-slate-400" aria-label="Close" onClick={onClose}>
            ×
          </button>
        </div>
        {children}
      </div>
    </div>
  )
}

/** Asks for a 4-digit PIN. The PIN lives only in this component's state and is wiped after use. */
export function PinDialog({
  title,
  confirmLabel = 'Confirm',
  extra,
  onSubmit,
  onClose,
}: {
  title: string
  confirmLabel?: string
  extra?: ReactNode
  onSubmit: (pin: string) => Promise<void>
  onClose: () => void
}) {
  const [pin, setPin] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function submit() {
    setBusy(true)
    setError(null)
    try {
      await onSubmit(pin)
      setPin('')
      onClose()
    } catch (e) {
      setPin('')
      setError(e instanceof Error ? e.message : 'Something went wrong')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal title={title} onClose={onClose}>
      <div className="space-y-3">
        {extra}
        <Field label="Owner PIN">
          <input
            className="input tracking-[0.5em]"
            type="password"
            inputMode="numeric"
            autoComplete="off"
            maxLength={4}
            autoFocus
            value={pin}
            onChange={(e) => setPin(e.target.value.replace(/\D/g, ''))}
            onKeyDown={(e) => e.key === 'Enter' && pin.length === 4 && void submit()}
          />
        </Field>
        {error && <Notice kind="error">{error}</Notice>}
        <div className="flex gap-2">
          <button className="btn-secondary flex-1" onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button className="btn-primary flex-1" onClick={() => void submit()} disabled={busy || pin.length !== 4}>
            {busy ? 'Working…' : confirmLabel}
          </button>
        </div>
      </div>
    </Modal>
  )
}

export function timeAgo(iso: string): string {
  const mins = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 60000))
  if (mins < 1) return 'just now'
  if (mins < 60) return `${mins} min ago`
  const h = Math.floor(mins / 60)
  return h < 24 ? `${h} h ago` : `${Math.floor(h / 24)} d ago`
}

export const METHOD_LABEL: Record<string, string> = {
  CASH: 'Cash',
  POS_CARD: 'Card (POS)',
  BANK_TRANSFER: 'Transfer',
  PLATFORM: 'Delivery app',
}
