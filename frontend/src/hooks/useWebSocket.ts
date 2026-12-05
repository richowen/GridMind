/** WebSocket hook — connects to /ws, handles reconnect, parses messages. */

import { useEffect, useRef, useState, useCallback } from 'react'
import type { WSMessage } from '@/types/domain'
import { getApiKey, notifyUnauthorized } from '@/api/auth'

// Use the same host/port the user is on — nginx proxies /ws to the backend
const WS_URL = `ws://${window.location.host}/ws`
const RECONNECT_DELAY = 5000
/** Server closes with this code when the password is wrong. */
const WS_UNAUTHORIZED = 4401

export function useWebSocket() {
  const [connected, setConnected] = useState(false)
  const [lastMessage, setLastMessage] = useState<WSMessage | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const reconnectTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  const connect = useCallback(() => {
    if (wsRef.current?.readyState === WebSocket.OPEN) return

    const ws = new WebSocket(WS_URL)
    wsRef.current = ws

    ws.onopen = () => {
      // First message authenticates the socket when the server has a password set
      // (ignored by the server otherwise).
      const key = getApiKey()
      if (key) ws.send(JSON.stringify({ type: 'auth', key }))
      setConnected(true)
      if (reconnectTimer.current) clearTimeout(reconnectTimer.current)
    }

    ws.onclose = (event) => {
      setConnected(false)
      if (event.code === WS_UNAUTHORIZED) {
        notifyUnauthorized() // show the login screen instead of retrying forever
        return
      }
      reconnectTimer.current = setTimeout(connect, RECONNECT_DELAY)
    }

    ws.onerror = () => {
      ws.close()
    }

    ws.onmessage = (event) => {
      try {
        const msg = JSON.parse(event.data) as WSMessage
        setLastMessage(msg)
      } catch {
        // ignore malformed messages
      }
    }
  }, [])

  useEffect(() => {
    connect()
    return () => {
      if (reconnectTimer.current) clearTimeout(reconnectTimer.current)
      wsRef.current?.close()
    }
  }, [connect])

  return { connected, lastMessage }
}
