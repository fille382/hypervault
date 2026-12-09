import { useEffect, useState } from 'react'
import { getPositioning } from '../api.js'
import { coinLabel, fmtPrice, fmtSignedUsd, fmtUsdCompact, shortAddr } from '../format.js'

// The backend sweeps the top wallets slowly (~2 min per pass, every 5 min), so
// polling faster than this only re-reads the same numbers. While the first
// sweep is still filling in, poll a little quicker so the bar visibly grows.
const POLL_MS = 60000
const POLL_FILLING_MS = 15000

const WINDOW_LABEL = { day: '24h', week: '7d', month: '30d', allTime: 'all-time' }

// "Top 100 traders: 64% long / 36% short" for the charted coin, from the
// leaderboard's best wallets by recent PnL. Expand for the biggest holders.
export default function TopTraderStrip({ coin, onSelectVault }) {
  const [data, setData] = useState(null)
  const [err, setErr] = useState(null)
  const [open, setOpen] = useState(false)

  useEffect(() => {
    setData(null)
    setErr(null)
    if (!coin) return undefined
    let cancelled = false
    let timer = null
    const load = () => {
      if (document.visibilityState === 'hidden') {
        timer = setTimeout(load, POLL_MS)
        return
      }
      getPositioning(coin)
        .then((r) => {
          if (cancelled) return
          setData(r)
          setErr(null)
          const filling = r.sweeping && r.walletsScanned < r.cohort.size
          timer = setTimeout(load, filling ? POLL_FILLING_MS : POLL_MS)
        })
        .catch((e) => {
          if (cancelled) return
          setErr(e.message)
          timer = setTimeout(load, POLL_MS)
        })
    }
    load()
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [coin])

  // Builder-dex coins aren't scanned (each dex costs an extra request per wallet).
  if (!coin || (data && !data.supported)) return null

  const label = data
    ? `Top ${data.cohort.size} (${WINDOW_LABEL[data.cohort.window] || data.cohort.window} PnL)`
    : 'Top traders'

  if (!data) {
    return (
      <div className="tt-strip">
        <span className="peer-strip-label">{label}:</span>
        <span className="tt-note" title={err || undefined}>
          {err ? 'unavailable' : 'loading…'}
        </span>
      </div>
    )
  }

  const { long, short, walletsScanned, cohort, sweeping, sweepProgress, updatedAt, error } = data
  const holders = long.count + short.count
  const total = long.notional + short.notional
  const longPct = total ? (long.notional / total) * 100 : 50
  const progress = sweeping && walletsScanned < cohort.size
  const scanNote = progress
    ? `scanning ${sweepProgress ?? walletsScanned}/${cohort.size}…`
    : `${walletsScanned}/${cohort.size} wallets scanned`
  const title = [
    `Open positions of the top ${cohort.size} Hyperliquid wallets by ${
      WINDOW_LABEL[cohort.window] || cohort.window
    } PnL, on the main dex. Bar = long vs short notional.`,
    scanNote,
    updatedAt ? `last full pass ${new Date(updatedAt).toLocaleTimeString()}` : null,
    error ? `last pass failed: ${error}` : null,
  ]
    .filter(Boolean)
    .join('\n')

  if (!holders) {
    return (
      <div className="tt-strip" title={title}>
        <span className="peer-strip-label">{label}:</span>
        <span className="tt-note">
          {walletsScanned ? `none hold ${coinLabel(coin)}` : 'scanning…'}
          {progress && walletsScanned ? ` · ${scanNote}` : ''}
        </span>
      </div>
    )
  }

  return (
    <div className="tt-wrap">
      <div className="tt-strip" title={title}>
        <span className="peer-strip-label">{label}:</span>
        <span className="tt-side long num">
          ▲ {long.count} · {fmtUsdCompact(long.notional)}
        </span>
        <span className="tt-bar" aria-label={`${longPct.toFixed(0)}% long`}>
          <span className="tt-bar-long" style={{ width: `${longPct}%` }} />
          <span className="tt-bar-pct num">{longPct.toFixed(0)}% long</span>
        </span>
        <span className="tt-side short num">
          {fmtUsdCompact(short.notional)} · {short.count} ▼
        </span>
        <span className="tt-entries num">
          {long.avgEntry != null && <>avg entry L {fmtPrice(long.avgEntry)}</>}
          {long.avgEntry != null && short.avgEntry != null && ' · '}
          {short.avgEntry != null && <>S {fmtPrice(short.avgEntry)}</>}
        </span>
        {progress && <span className="tt-note">{scanNote}</span>}
        <button
          className="marker-chip tt-toggle"
          onClick={() => setOpen((o) => !o)}
          title={open ? 'Hide the biggest holders' : 'Show the biggest holders'}
        >
          {open ? '▴' : '▾'} holders
        </button>
      </div>
      {open && (
        <div className="tt-holders">
          {data.holders.map((h) => (
            <button
              key={h.address}
              className="tt-holder"
              title={`${h.name || h.address} — #${h.rank} by ${
                WINDOW_LABEL[cohort.window] || cohort.window
              } PnL. Click to view this wallet.`}
              onClick={() => onSelectVault?.(h.address)}
            >
              <span className="tt-rank num">#{h.rank}</span>
              <span className="peer-name">{h.name || shortAddr(h.address)}</span>
              <span className={`peer-side ${h.side}`}>
                {h.side === 'long' ? '▲' : '▼'} {h.side} {h.leverage ? `${h.leverage}x` : ''}
              </span>
              <span className="num">{fmtUsdCompact(h.notional)}</span>
              <span className="peer-entry num">@ {fmtPrice(h.entryPx)}</span>
              <span className={`peer-pnl num ${(h.unrealizedPnl || 0) >= 0 ? 'pos' : 'neg'}`}>
                {fmtSignedUsd(h.unrealizedPnl, 0)}
              </span>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
