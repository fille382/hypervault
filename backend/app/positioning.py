"""Top-trader positioning: how the leaderboard's best wallets sit on each coin.

A poor man's "smart money" view. Paid analytics services watch every wallet on
Hyperliquid from their own node; we can't, but the leaderboard cache already
knows the top-100 wallets by 30-day PnL. This module looks up their open
positions in a slow background sweep and aggregates them per coin
("top traders: 64% long / 36% short on ETH").

Quota: each wallet is one weight-2 clearinghouseState call, paced so a sweep
spends at most ~SWEEP_WEIGHT_PER_MIN of the shared /info read budget, and it
backs off whenever the rest of the app is already using the budget heavily.
The sweeper only runs while someone is looking (an /api/positioning request in
the last IDLE_STOP_SECONDS), so an idle backend spends nothing.

Main-dex coins only: builder-dex (HIP-3) positions would need one extra
request per dex per wallet, multiplying the cost for niche markets.
"""
import asyncio
import logging
import time
from typing import Optional

from .hl_info import HLInfo, HLRateLimited, parse_positions
from .leaderboard import LeaderboardCache

logger = logging.getLogger("hypervault.positioning")

# The cohort: top wallets by 30-day PnL — recent winners, not all-time whales
# whose edge may be years old.
COHORT_WINDOW = "month"
COHORT_SORT = "pnl"
COHORT_SIZE = 100

SWEEP_INTERVAL_SECONDS = 300  # a new sweep starts this long after the last one started
RETRY_SECONDS = 30  # after a failed sweep (e.g. the leaderboard is still loading at boot)
REQUEST_SPACING_SECONDS = 1.2  # 50 wallets/min -> ~100 weight/min while sweeping
# Yield to the rest of the app: if the shared read budget (900/min) is already
# this busy, wait before spending more on a background nicety.
BUDGET_BACKOFF_THRESHOLD = 500
BACKOFF_SECONDS = 5.0
MAX_ATTEMPTS = 3  # per wallet per sweep; a wallet that keeps failing keeps its old snapshot
IDLE_STOP_SECONDS = 600  # stop sweeping when nobody has asked for this long
SNAPSHOT_MAX_AGE_SECONDS = 1800  # older per-wallet snapshots are left out of the numbers
TOP_HOLDERS = 10


def _side_summary(rows: list[dict]) -> dict:
    size = sum(r["size"] for r in rows)
    entry_weight = sum(r["size"] * r["entryPx"] for r in rows if r["entryPx"] is not None)
    return {
        "count": len(rows),
        "notional": sum(r["notional"] for r in rows),
        # Size-weighted average entry: where this side is, on average, in profit or under water.
        "avgEntry": (entry_weight / size) if size else None,
        "unrealizedPnl": sum(r["unrealizedPnl"] or 0.0 for r in rows),
    }


class TopTraderPositioning:
    def __init__(self, info: HLInfo, leaderboard: LeaderboardCache) -> None:
        self._info = info
        self._leaderboard = leaderboard
        # lowercased address -> {"ts", "positions", "address", "name", "rank", "accountValue"}
        self._snapshots: dict[str, dict] = {}
        self._cohort: list[dict] = []  # [{address, name, rank, accountValue}] best first
        self._task: Optional[asyncio.Task] = None
        self._last_wanted = 0.0
        self._sweeping = False
        self._sweep_done = 0  # wallets processed in the current sweep
        self._last_sweep_at: Optional[int] = None  # epoch ms of the last finished sweep
        self._error: Optional[str] = None

    async def aclose(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def _ensure_running(self) -> None:
        self._last_wanted = time.time()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while time.time() - self._last_wanted < IDLE_STOP_SECONDS:
            started = time.time()
            wait = SWEEP_INTERVAL_SECONDS
            try:
                await self._sweep()
                self._error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — keep the old snapshots, try again later
                self._error = f"{type(exc).__name__}: {exc}"
                logger.warning("positioning sweep failed: %s", self._error)
                wait = RETRY_SECONDS
            finally:
                self._sweeping = False
            await asyncio.sleep(max(5.0, wait - (time.time() - started)))

    async def _sweep(self) -> None:
        board = await self._leaderboard.top(COHORT_WINDOW, COHORT_SORT, COHORT_SIZE)
        cohort = [
            {
                "address": t["address"],
                "name": t["name"],
                "rank": t["rank"],
                "accountValue": t["accountValue"],
            }
            for t in board["traders"]
        ]
        if not cohort:
            raise RuntimeError("leaderboard returned no traders")
        self._cohort = cohort
        members = {c["address"].lower() for c in cohort}
        for addr in list(self._snapshots):
            if addr not in members:  # dropped out of the top 100
                del self._snapshots[addr]

        self._sweeping = True
        self._sweep_done = 0
        for member in cohort:
            if time.time() - self._last_wanted >= IDLE_STOP_SECONDS:
                return  # nobody is looking any more — stop mid-sweep
            await self._fetch_one(member)
            self._sweep_done += 1
            await asyncio.sleep(REQUEST_SPACING_SECONDS)
        self._last_sweep_at = int(time.time() * 1000)

    async def _fetch_one(self, member: dict) -> None:
        for _ in range(MAX_ATTEMPTS):
            if self._info.budget_used() >= BUDGET_BACKOFF_THRESHOLD:
                await asyncio.sleep(BACKOFF_SECONDS)
                continue
            try:
                state = await self._info.clearinghouse_state(member["address"])
            except HLRateLimited:
                await asyncio.sleep(BACKOFF_SECONDS)
                continue
            except Exception as exc:  # noqa: BLE001 — one bad wallet shouldn't stop the sweep
                logger.debug("positioning: %s failed: %s", member["address"], exc)
                return
            self._snapshots[member["address"].lower()] = {
                **member,
                "ts": time.time(),
                "positions": parse_positions(state),
            }
            return

    def coin(self, coin: str) -> dict:
        """Aggregated top-trader positioning on one coin. Starts the sweeper if idle."""
        self._ensure_running()
        supported = ":" not in coin  # builder-dex coins aren't scanned (see module doc)
        now = time.time()
        fresh = [s for s in self._snapshots.values() if now - s["ts"] <= SNAPSHOT_MAX_AGE_SECONDS]

        rows: list[dict] = []
        if supported:
            for snap in fresh:
                for p in snap["positions"]:
                    if p["coin"] != coin or not p["size"]:
                        continue
                    rows.append(
                        {
                            "address": snap["address"],
                            "name": snap["name"],
                            "rank": snap["rank"],
                            "side": p["side"],
                            "size": p["size"],
                            "notional": p["positionValue"] or 0.0,
                            "entryPx": p["entryPx"],
                            "unrealizedPnl": p["unrealizedPnl"],
                            "leverage": p["leverage"],
                            "liquidationPx": p["liquidationPx"],
                        }
                    )
        rows.sort(key=lambda r: r["notional"], reverse=True)

        return {
            "coin": coin,
            "supported": supported,
            "cohort": {"window": COHORT_WINDOW, "sort": COHORT_SORT, "size": len(self._cohort) or COHORT_SIZE},
            "walletsScanned": len(fresh),
            "sweeping": self._sweeping,
            "sweepProgress": self._sweep_done if self._sweeping else None,
            "updatedAt": self._last_sweep_at,
            "error": self._error,
            "long": _side_summary([r for r in rows if r["side"] == "long"]),
            "short": _side_summary([r for r in rows if r["side"] == "short"]),
            "holders": rows[:TOP_HOLDERS],
        }
