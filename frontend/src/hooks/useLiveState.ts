/** Combines WebSocket live state with initial REST state for the dashboard. */

import { useEffect, useState } from 'react'
import { useWebSocket } from './useWebSocket'
import type { LiveState } from '@/types/domain'

const INITIAL_STATE: LiveState = {
  battery_soc: null,
  battery_mode: null,
  solar_power_kw: null,
  solar_forecast_today_kwh: null,
  solar_forecast_source: null,
  solar_forecast_next_hour_kw: null,
  current_price_pence: null,
  price_classification: null,
  recommended_mode: null,
  decision_reason: null,
  live_charge_rate_kw: null,
  vpp_event: null,
  backup: null,
  last_updated: null,
}

export function useLiveState() {
  const { connected, lastMessage } = useWebSocket()
  const [state, setState] = useState<LiveState>(INITIAL_STATE)

  useEffect(() => {
    if (!lastMessage) return
    if (lastMessage.type === 'state' || lastMessage.type === 'optimization_result') {
      setState(prev => ({ ...prev, ...lastMessage.data }))
    }
  }, [lastMessage])

  // Expose lastMessage so consumers (e.g. Controls) can react to any WS event
  // without opening a second WebSocket connection via useWebSocket directly.
  return { state, connected, lastMessage }
}
