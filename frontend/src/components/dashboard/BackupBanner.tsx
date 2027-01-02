/** Power cut backup status: an active power cut, the reserve being held, and why it was raised. */

import { ShieldCheck, TriangleAlert, Zap } from 'lucide-react'
import type { BackupStatus } from '@/types/domain'
import Pill from '@/components/ui/Pill'

const FEED_NAMES: Record<string, string> = {
  met_office: 'Met Office warnings',
  power_cut: 'National Grid power cuts',
}

const formatTime = (iso: string) =>
  new Date(iso).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' })

const formatHours = (hours: number) =>
  hours >= 24 ? '24 hours or more' : `${hours} ${hours === 1 ? 'hour' : 'hours'}`

export default function BackupBanner({ backup }: { backup: BackupStatus }) {
  const { reserve_percent, aim_percent, aim_hours, cover_hours, is_raised, saving_percent, saving_until, outage_since, risks, feed_errors } = backup
  const urgent = outage_since !== null || is_raised
  const Icon = outage_since ? Zap : is_raised ? TriangleAlert : ShieldCheck

  const title = outage_since
    ? `Grid down since ${formatTime(outage_since)}`
    : reserve_percent === null
      ? 'No battery reserve is being held'
      : cover_hours === null
        ? `Keeping at least ${reserve_percent}% of the battery for a power cut`
        : `The battery would last about ${formatHours(cover_hours)} in a power cut`

  return (
    <div className={`flex items-start gap-3 rounded-lg border p-4 ${
      urgent ? 'border-signal/40 bg-signal/10' : 'border-border bg-card'
    }`}>
      <span className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-pill ${
        urgent ? 'bg-signal text-signal-foreground' : 'bg-fog text-signal'
      }`}>
        <Icon className="h-4 w-4" />
      </span>
      <div className="flex-1 space-y-1 text-sm">
        <div className="flex flex-wrap items-center gap-2">
          {outage_since && <Pill variant="signal" size="xs">On battery</Pill>}
          {!outage_since && is_raised && <Pill variant="signal" size="xs">Raised</Pill>}
          <span className="font-medium text-foreground">{title}</span>
        </div>
        {!outage_since && reserve_percent !== null && aim_percent !== null && (
          <p className="text-muted-foreground">
            {aim_percent > reserve_percent
              ? `Aiming for ${aim_percent}%, enough for ${formatHours(aim_hours)} even if you use more than usual. Never planned below ${reserve_percent}%.`
              : `Keeping at least ${reserve_percent}%.`}
          </p>
        )}
        {!outage_since && saving_percent != null && (
          <p className="text-muted-foreground">
            {`Saving the battery for later. The inverter's minimum is held at ${saving_percent}%${
              saving_until ? ` until about ${formatTime(saving_until)}` : ''}, so the house runs on solar and the grid.`}
          </p>
        )}
        {outage_since && (
          <p className="text-muted-foreground">Immersions and your chosen devices are turned off to make the battery last.</p>
        )}
        {risks.map(risk => (
          <p key={`${risk.source}-${risk.start}-${risk.title}`} className="text-muted-foreground">
            <a href={risk.url} target="_blank" rel="noreferrer" className="underline hover:text-foreground">{risk.title}</a>
            {`, ${formatTime(risk.start)} to ${formatTime(risk.end)}`}
          </p>
        ))}
        {Object.entries(feed_errors).map(([feed, error]) => (
          <p key={feed} className="text-red-400">{`Couldn't check ${FEED_NAMES[feed] ?? feed}: ${error}`}</p>
        ))}
      </div>
    </div>
  )
}
