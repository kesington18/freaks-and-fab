import { Html5Qrcode } from 'html5-qrcode'
import { useEffect, useRef, useState } from 'react'

/** Camera QR scanner. A repeat of the same code within 2.5 s is ignored. */
export function Scanner({ onCode }: { onCode: (code: string) => void }) {
  const handler = useRef(onCode)
  handler.current = onCode
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const scanner = new Html5Qrcode('qr-reader')
    let last = { code: '', at: 0 }
    let started = false
    scanner
      .start(
        { facingMode: 'environment' },
        { fps: 10, qrbox: { width: 220, height: 220 } },
        (text) => {
          const now = Date.now()
          if (text === last.code && now - last.at < 2500) return
          last = { code: text, at: now }
          handler.current(text)
        },
        () => undefined,
      )
      .then(() => {
        started = true
      })
      .catch(() => setError('Camera not available. Allow camera access (the site must be https), or type the code below.'))
    return () => {
      if (started) scanner.stop().then(() => scanner.clear()).catch(() => undefined)
    }
  }, [])

  return (
    <div>
      <div id="qr-reader" className="overflow-hidden rounded-xl bg-black" />
      {error && <p className="mt-2 text-sm text-red-700">{error}</p>}
    </div>
  )
}
