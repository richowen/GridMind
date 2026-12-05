/** Shows a password screen until the API accepts the saved key. A no-op if the server has no password set. */

import { useCallback, useEffect, useState, type FormEvent, type ReactNode } from 'react'
import { Zap } from 'lucide-react'
import { api } from '@/api/client'
import { clearApiKey, setApiKey, UNAUTHORIZED_EVENT } from '@/api/auth'
import Card from '@/components/ui/Card'
import Button from '@/components/ui/Button'

type Status = 'checking' | 'locked' | 'ok'

export default function AuthGate({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<Status>('checking')
  const [password, setPassword] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const check = useCallback(async () => {
    try {
      await api.get('/auth/check')
      setStatus('ok')
      return true
    } catch (e) {
      // 401 = password needed. Any other failure (backend down) also lands here
      // so the user sees something rather than a blank page.
      const unauthorized = e instanceof Error && e.message.startsWith('API 401')
      setStatus('locked')
      if (!unauthorized) setError('Cannot reach the GridMind backend.')
      return false
    }
  }, [])

  useEffect(() => {
    check()
    const onUnauthorized = () => {
      clearApiKey()
      setStatus('locked')
    }
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized)
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized)
  }, [check])

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError(null)
    setApiKey(password)
    const ok = await check()
    if (!ok) {
      clearApiKey()
      setError((prev) => prev ?? 'Wrong password.')
    } else {
      setPassword('')
    }
    setBusy(false)
  }

  if (status === 'ok') return <>{children}</>
  if (status === 'checking') return null

  return (
    <div className="min-h-screen bg-background flex items-center justify-center px-4">
      <Card className="w-full max-w-sm">
        <div className="flex items-center gap-2 mb-5">
          <div className="flex h-8 w-8 items-center justify-center rounded-full bg-signal text-signal-foreground">
            <Zap size={16} />
          </div>
          <span className="font-display text-lg text-foreground">GridMind</span>
        </div>
        <form onSubmit={submit} className="space-y-3">
          <label className="block text-sm text-muted-foreground" htmlFor="gm-password">
            Enter the GridMind password
          </label>
          <input
            id="gm-password"
            type="password"
            autoFocus
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="w-full bg-background border border-border rounded-lg px-3 py-2 text-sm text-foreground focus:outline-none focus:ring-1 focus:ring-signal"
          />
          {error && <p className="text-xs text-red-400">{error}</p>}
          <Button type="submit" variant="signal" className="w-full" disabled={busy || !password}>
            Unlock
          </Button>
        </form>
      </Card>
    </div>
  )
}
