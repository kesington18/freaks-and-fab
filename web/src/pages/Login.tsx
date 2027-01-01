import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { ApiError } from '../lib/api'
import { useOnline } from '../lib/hooks'
import { useSession } from '../lib/session'
import { Field, Notice } from '../components/ui'

export function Login() {
  const { login } = useSession()
  const navigate = useNavigate()
  const online = useOnline()
  const [username, setUsername] = useState('')
  const [pin, setPin] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await login(username, pin)
      navigate('/', { replace: true }) // always land on the dashboard, not on the page that was open before
    } catch (err) {
      setPin('')
      setError(err instanceof ApiError ? (err.status === 429 ? 'Too many wrong PINs. Wait a few minutes and try again.' : err.message) : 'Cannot reach the server. Check the internet and try again.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="mx-auto flex min-h-screen max-w-sm flex-col justify-center p-6">
      <h1 className="mb-1 text-2xl font-bold text-emerald-800">Freaks &amp; Fab</h1>
      <p className="mb-6 text-sm text-slate-600">Sign in to start</p>
      <form className="card space-y-4" onSubmit={(e) => void submit(e)}>
        <Field label="Username">
          <input className="input" autoCapitalize="none" autoCorrect="off" autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} />
        </Field>
        <Field label="PIN">
          <input
            className="input tracking-[0.5em]"
            type="password"
            inputMode="numeric"
            autoComplete="current-password"
            maxLength={4}
            value={pin}
            onChange={(e) => setPin(e.target.value.replace(/\D/g, ''))}
          />
        </Field>
        {!online && <Notice kind="warn">You are offline. Signing in needs the internet.</Notice>}
        {error && <Notice kind="error">{error}</Notice>}
        <button className="btn-primary w-full" disabled={busy || !username.trim() || pin.length !== 4}>
          {busy ? 'Signing in…' : 'Sign in'}
        </button>
      </form>
    </div>
  )
}
