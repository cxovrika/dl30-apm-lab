# DL30 APM Lab

Interactive human-input APM distribution, player profiling, and same-hero comparison dashboard across **DreamLeague Season 30** (Patch 7.42a).

## What It Measures

Every action is extracted directly from Dota 2 Source 2 replays (`.dem`) via `DOTA_UM_SpectatorPlayerUnitOrders` (message `547`) using `gem-dota`:

- **Human Unit Orders only**: Synthetic key-up `CONTINUE (33)` events are excluded automatically; pause periods and post-game ticks are stripped via the replay game clock.
- **Exact Repeat Deduplication**: Distinguishes unique intentional orders from exact back-to-back identical spam clicks (matching order type, unit selection, target, ability, coordinates, and queue flag).
- **Alive Only (default)**: Excludes dead time and orders issued while dead so APM reflects active play speed.
- **Auto-Repeat Right Mouse Detection & `No Hold-RMB` Filter**: Identifies players using `dota_player_auto_repeat_right_mouse` and optionally filters out automatic right-click hold/repeat pulses so Auto-RMB and Manual players can be compared on an equal footing.
- **Action Breakdown**: Splits APM across Move, Attack (Attack Target vs Attack-Move / A-click), Cast, Hold/Stop, and Items/Other.
- **Distribution & Tempo Zones**: 15-second window KDE curves, Typical (median) & Peak (95th percentile burst) APM, and phase-by-phase / minute-by-minute trajectories.

## Views

1. **All Players** — Sortable tournament leaderboard across all 120 pros with role, Auto-RMB, multi-game, phase, and search filters.
2. **Player Profile** — Tournament-wide average or single-match deep dive compared against position average or the player's own baseline.
3. **Same-Hero Diff** — Head-to-head comparison between any two pros on the same `(Position, Hero)` (defaulting to each player's Hero Average with a per-side Match picker).
4. **Insights** — Tournament-wide trends across all 203 replays: role APM comparison (with Auto-RMB control), Auto-RMB adoption & category gap breakdown, 24-team APM vs Win Rate reality check, within-player hero mechanical lift, variance explained & action DNA, phase rhythm, and the 120-pro Click Discipline Map.

All active tab, player/hero/match selections, filters, and sort states are synced to URL query parameters for shareable deep links.

## Local Preview

```bash
python3 -m http.server 8000
# open http://localhost:8000
```
