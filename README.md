# DL30 Habits & APM Lab

Interactive Dota 2 behavioral habits, human-input APM, camera mechanics, and item-awareness lab across all **203 DreamLeague Season 30** pro replays (Patch 7.42a, 122 pros, 2,030 pro player-games) plus 20 custom Immortal matches.

## What It Measures

Every metric is extracted directly from Source 2 `.dem` replays via native Rust `gem-core` parsing:

- **True Human APM & 8-Category Action Breakdown**: Counts intentional human actions while alive across Move, Attack (Direct Target vs Attack-Move / A-Click Ground), Camera (Grip Drag, Edge-Pan Drag, Minimap/F1/Jump), Cast Spells (Targeted vs No-Target/Toggle), Hold/Stop, Items & Courier, Inspect Units (Enemy Heroes vs Allies/Creeps/Wards), and Unit Micro (illusions/summons). Auto-Repeat RMB hold chains are collapsed to 1 action per press, and Move can be hidden globally across all tabs.
- **5 Game Phases**: Full Game (`0:00–End`), Laning (`0–7m`), Early (`7–15m`), Mid (`15–30m`), and Late (`30m+`).
- **Fog-of-War Visibility-Gated Item Awareness**: Tracks enemy item arrivals (excluding consumables & Iron Branch) starting from the moment the enemy steps into your team's vision, Pre-Kill / Pre-Engage target inspections (`≤15s`), and highlights every visible no-check stretch `≥45s` on the 0–7m timeline (pausing during fog & death).
- **Camera Discipline & Speed**: Measures Camera Grip vs Edge-Pan vs Hybrid split, estimates `dota_camera_speed` from sustained straight-axis edge-panning, and tracks off-hero map glances (`>1600u`) vs tunnel-vision stretches.
- **Mouse Travel (`SW/m`)**: Resolution-independent cursor distance measured in Screen Widths per minute, including a tournament-wide `Camera Grip % vs Mouse Travel` scatter analysis.

## Views

1. **Player Profile** — Setup fingerprint (camera style, estimated camera speed, quickcast, Auto-RMB, shop hotkey), 4-ring visual gauges with role-average ticks, neutral peer diffs, Hero Pool Habit Shifts, 0–7m Enemy Clicks & Item Arrivals timeline, 4 thematic scorecards, and expandable 8-category Human Action Distribution.
2. **Head-to-Head** — Side-by-side comparison of any two players (averages or specific matches) with twin donut gauges, aligned 0–7m timelines, diverging center-zero Human Action Breakdown Diff, and full behavioral diff table.
3. **All Pros & Trends** — Role Benchmarks heatmap (`Pos 1–Pos 5`), Camera Style cursor mileage breakdown, interactive `Camera Grip % vs Mouse Travel` scatter plot, and sortable leaderboard (`APM`, `Item/Core React`, `Pre-Kill`, `Mouse SW/m`, `Cam`, `Cam Spd`).

Active tab, game phase, `Hide Move`, player/match selections, and leaderboard filters sync to URL query parameters for shareable deep links.

## Local Preview

```bash
python3 -m http.server 8000
# open http://localhost:8000
```
