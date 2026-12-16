from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
PARSED_DIR = Path(os.environ.get("DL30_PARSED_DIR", str(ROOT / "work" / "parsed")))
DL30_DIR = Path(os.environ.get("DL30_META_DIR", str(ROOT.parent / "dl30-draft-lab")))
DL30 = json.loads((DL30_DIR / "dl30.json").read_text())
HERO_ICONS = json.loads((DL30_DIR / "hero_icons.json").read_text())
TEAM_LOGOS_BY_SLUG = json.loads((DL30_DIR / "team_logos.json").read_text())

PHASE_KEYS = ("laning", "early_mid", "mid_late", "late")
PHASE_BINS = [
    (0, 999999),  # Full Game
    (0, 40),      # Laning (0-10m)
    (40, 80),     # Early-Mid (10-20m)
    (80, 140),    # Mid-Late (20-35m)
    (140, 999999) # Endgame (35m+)
]


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower().removeprefix("npc_dota_hero_"))


NPC_ALIAS = {
    "nevermore": "shadowfiend",
    "rattletrap": "clockwerk",
    "windrunner": "windranger",
    "zuus": "zeus",
    "necrolyte": "necrophos",
    "skeletonking": "wraithking",
    "wisp": "io",
    "shredder": "timbersaw",
    "magnataur": "magnus",
    "centaur": "centaurwarrunner",
    "doombringer": "doom",
    "obsidiandestroyer": "outworlddestroyer",
    "outworlddevourer": "outworlddestroyer",
    "furion": "naturesprophet",
    "treant": "treantprotector",
    "abyssalunderlord": "underlord",
}


def hkey(disp: str, npc: str = "") -> str:
    k = norm(disp)
    if k in NPC_ALIAS:
        return NPC_ALIAS[k]
    if npc:
        nk = norm(npc)
        if nk in NPC_ALIAS:
            return NPC_ALIAS[nk]
    return k


def compute_kde_dist(vals: list[float], is_rep: bool) -> list:
    """Return [p50 (Typical), p95 (Peak), zones4_pct, kde_int_arr] scaled to sum ~250."""
    if not vals:
        return [0, 0, [100, 0, 0, 0], [250]]
    arr = np.asarray(vals, dtype=np.float64)
    p50 = int(round(float(np.percentile(arr, 50))))
    p95 = int(round(float(np.percentile(arr, 95))))

    cuts = (20.0, 50.0, 80.0) if is_rep else (150.0, 250.0, 350.0)
    n = len(arr)
    z0 = int(round(100.0 * np.sum(arr < cuts[0]) / n))
    z1 = int(round(100.0 * np.sum((arr >= cuts[0]) & (arr < cuts[1])) / n))
    z2 = int(round(100.0 * np.sum((arr >= cuts[1]) & (arr < cuts[2])) / n))
    z3 = max(0, 100 - z0 - z1 - z2)
    zones = [z0, z1, z2, z3]
    diff_z = 100 - sum(zones)
    if diff_z != 0:
        zones[int(np.argmax(zones))] += diff_z

    if is_rep:
        step = 12.5
        bw = 10.5
        grid = np.arange(0.0, 200.0 + 0.1, step)
    else:
        step = 30.0
        bw = 26.0
        grid = np.arange(0.0, 690.0 + 0.1, step)

    diff_pos = (grid[:, None] - arr[None, :]) / bw
    diff_neg = (grid[:, None] + arr[None, :]) / bw
    dens = np.mean(np.exp(-0.5 * diff_pos * diff_pos) + np.exp(-0.5 * diff_neg * diff_neg), axis=1)
    s = float(np.sum(dens))
    if s > 0:
        scaled = [int(round(float(x) * 250.0 / s)) for x in dens]
    else:
        scaled = [250]
    while len(scaled) > 4 and scaled[-1] == 0:
        scaled.pop()
    return [p50, p95, zones, scaled]


def build_dist_pack(raw_pl_list: list[dict]) -> dict:
    """Pool 15s bins (with CONTINUE/order 33 permanently excluded) across one or more raw player dicts."""
    out = {}
    for key, kind in (("dA", "all"), ("dU", "uniq"), ("dR", "rep")):
        is_rep = (kind == "rep")
        ph_res = []
        for b0, b1 in PHASE_BINS:
            samples: list[float] = []
            for pl in raw_pl_list:
                ba = pl["b15_all"]
                bu = pl["b15_uniq"]
                bc = pl.get("b15_c33")
                lo = max(0, b0)
                hi = min(len(ba), b1)
                for i in range(lo, hi):
                    c = bc[i] if bc else 0
                    if kind == "all":
                        cnt = max(0, ba[i] - c)
                    elif kind == "uniq":
                        cnt = max(0, bu[i] - c)
                    else:
                        cnt = max(0, ba[i] - bu[i])
                    samples.append(cnt * 4.0)
            ph_res.append(compute_kde_dist(samples, is_rep))
        out[key] = ph_res
    return out


def main() -> None:
    # 1. Build metadata & team logo map from complete 204-match dl30.json
    meta_by_mh: dict[tuple[int, str], dict] = {}
    team_logos_by_name: dict[str, str] = {}

    for tslug, t in DL30["teams"].items():
        roster = t.get("roster", {})
        tname = t["name"]
        if tslug in TEAM_LOGOS_BY_SLUG:
            team_logos_by_name[tname] = TEAM_LOGOS_BY_SLUG[tslug]
        for m in t.get("matches", []):
            mid = m["id"]
            for d in m.get("draft", []):
                if d.get("t") == "P" and d.get("by") == "team" and d.get("pos") and d.get("h"):
                    pos = int(d["pos"])
                    pl = d.get("pl") or roster.get(str(pos), "?")
                    if pl == "Maladych":
                        pl = "Malady"
                    meta_by_mh[(mid, hkey(d["h"]))] = {
                        "pos": pos, "player": pl, "team": tname, "opp": m["opp"],
                        "win": bool(m["win"]), "date": m["date"], "hero": d["h"],
                    }

    # 2. Load ALL parsed replays from dl30_parsed_v2
    parsed_files = sorted(PARSED_DIR.glob("*.json"))
    all_records = []
    by_player_raw: dict[str, list[dict]] = defaultdict(list)
    by_pos_raw: dict[int, list[dict]] = defaultdict(list)
    unmatched = []

    for pf in parsed_files:
        m = json.loads(pf.read_text())
        mid = m["mid"]
        dur_s = m["dur_s"]
        for pl in m["players"]:
            info = (
                meta_by_mh.get((mid, hkey(pl["hero"], pl.get("hero_npc", ""))))
                or meta_by_mh.get((mid, hkey(pl.get("hero_npc", ""))))
            )
            if info is None:
                unmatched.append((mid, pl["player_name"], pl["hero"], pl.get("hero_npc", "")))
                continue
            rec = {"mid": mid, "dur_s": dur_s, "info": info, "raw": pl}
            all_records.append(rec)
            by_player_raw[info["player"]].append(rec)
            by_pos_raw[info["pos"]].append(rec)

    if unmatched:
        raise RuntimeError(f"Unmatched {len(unmatched)} player-hero rows: {unmatched[:10]}")

    # Determine each player's primary position (handles occasional lane swaps like Mirage/naive-)
    primary_pos = {
        pl: Counter(r["info"]["pos"] for r in recs).most_common(1)[0][0]
        for pl, recs in by_player_raw.items()
    }

    all_players = sorted(
        by_player_raw.keys(),
        key=lambda pl: (
            by_player_raw[pl][0]["info"]["team"] != "Team Yandex",
            -len(by_player_raw[pl]),
            by_player_raw[pl][0]["info"]["team"],
            primary_pos[pl],
            pl.lower(),
        ),
    )

    # 3. Build compact lossless normalized games array (CONTINUE 33 permanently stripped)
    games_out = []
    gid_by_key: dict[tuple[int, str, str], int] = {}
    heroes_used = set()
    teams_used = set()

    for pl_name in all_players:
        recs = sorted(by_player_raw[pl_name], key=lambda r: -r["mid"])
        for rec in recs:
            mid = rec["mid"]
            dur_s = rec["dur_s"]
            info = rec["info"]
            raw = rec["raw"]

            ph_clean = []
            cats_clean = []
            catsA_sparse = []
            atk_clean = [raw["atk_sub"][k] for k in PHASE_KEYS]
            atkA_sparse = []

            for pi, pk in enumerate(PHASE_KEYS):
                p = raw["ph"][pk]
                c33, ac33 = p[4], p[5]
                all_c = p[0] - c33
                uniq_c = p[1] - c33
                a_all_c = p[2] - ac33
                a_uniq_c = p[3] - ac33
                assert all_c >= uniq_c >= 0 and a_all_c >= a_uniq_c >= 0
                ph_clean.append([all_c, uniq_c, a_all_c, a_uniq_c, p[6], int(round(p[7]))])

                ca, cu = list(raw["cats"][pk][0]), list(raw["cats"][pk][1])
                ca[3] -= c33
                cu[3] -= c33
                assert sum(ca) == all_c and sum(cu) == uniq_c
                cats_clean.append([ca, cu])

                caa, cau = list(raw["cats_a"][pk][0]), list(raw["cats_a"][pk][1])
                caa[3] -= ac33
                cau[3] -= ac33
                assert sum(caa) == a_all_c and sum(cau) == a_uniq_c
                catsA_sparse.append(None if (caa == ca and cau == cu) else [caa, cau])

                aa = raw["atk_a_sub"][pk]
                atkA_sparse.append(None if aa == atk_clean[pi] else aa)

            mC = raw.get("m_c33")
            mAC = raw.get("m_alive_c33")
            mA_raw = raw["m_all"]
            mU_raw = raw["m_uniq"]
            mAA_raw = raw["m_alive_all"]
            mAU_raw = raw["m_alive_uniq"]
            mAS = raw["m_alive_s"]

            mA = [max(0, a - (mC[i] if mC else 0)) for i, a in enumerate(mA_raw)]
            mR = [max(0, a - u) for a, u in zip(mA_raw, mU_raw)]

            dm = []
            for mi in range(len(mA)):
                span = min((mi + 1) * 60, dur_s) - mi * 60
                alive_s = int(round(mAS[mi]))
                a_clean_alive = max(0, mAA_raw[mi] - (mAC[mi] if mAC else 0))
                d_all = max(0, mA[mi] - a_clean_alive)
                d_rep = max(0, mR[mi] - max(0, mAA_raw[mi] - mAU_raw[mi]))
                if alive_s < span or d_all > 0:
                    dm.append([mi, alive_s, d_all, d_rep])

            arm = raw["move_arm"]
            is_on = 1 if arm["p0"] >= 5.0 else 0
            dist_pack = build_dist_pack([raw])

            gid = len(games_out)
            entry = {
                "mid": mid,
                "dt": info["date"],
                "pl": info["player"],
                "tm": info["team"],
                "opp": info["opp"],
                "w": 1 if info["win"] else 0,
                "dur": dur_s,
                "pos": info["pos"],
                "hero": info["hero"],
                "kda": raw["kda"],
                "gpm": raw["gpm"],
                "ph": ph_clean,
                "cats": cats_clean,
                "atk": atk_clean,
                "arm": [
                    is_on,
                    round(arm["p0"], 1),
                    round(arm["p2"], 1),
                    round(arm["p4"], 1),
                    round(arm["med_d02"], 1) if arm["med_d02"] is not None else -1,
                    round(arm["atk4_p0"], 1),
                ],
                "mA": mA,
                "mR": mR,
                "dm": dm,
                **dist_pack,
            }
            if any(x is not None for x in catsA_sparse):
                entry["catsA"] = catsA_sparse
            if any(x is not None for x in atkA_sparse):
                entry["atkA"] = atkA_sparse

            games_out.append(entry)
            gid_by_key[(mid, info["player"], info["hero"])] = gid
            heroes_used.add(info["hero"])
            teams_used.add(info["team"])
            teams_used.add(info["opp"])

    # 4. Build ALL Same-Hero Diff groups ((pos, hero) with >= 2 distinct pros)
    ph_players: dict[tuple[int, str], dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for gid, g in enumerate(games_out):
        ph_players[(g["pos"], g["hero"])][g["pl"]].append(gid)

    groups_out = []
    sorted_ph = sorted(
        ((k, v) for k, v in ph_players.items() if len(v) >= 2),
        key=lambda kv: (
            # Keep p1_kez first as default showcase, then sort by distinct pros desc & total games desc
            kv[0] != (1, "Kez"),
            -len(kv[1]),
            -sum(len(gids) for gids in kv[1].values()),
            kv[0][0],
            kv[0][1],
        ),
    )
    for (pos, hero), pl_map in sorted_ph:
        # Order players within each hero pool: most games on hero desc, Team Yandex tiebreak, then total player games desc
        ordered_pls = sorted(
            pl_map.keys(),
            key=lambda pl: (
                -len(pl_map[pl]),
                games_out[pl_map[pl][0]]["tm"] != "Team Yandex",
                -len(by_player_raw[pl]),
                pl.lower(),
            ),
        )
        # Seed gids list with each player's latest gid (frontend HERO_GROUPS expands all gids per player)
        seed_gids = [max(pl_map[pl], key=lambda gid: games_out[gid]["mid"]) for pl in ordered_pls]
        gkey = f"p{pos}_{norm(hero)}"
        groups_out.append({"k": gkey, "pos": pos, "hero": hero, "gids": seed_gids})

    # 5. Player profiles
    profiles_out = []
    for pl_name in all_players:
        recs = sorted(by_player_raw[pl_name], key=lambda r: -r["mid"])
        gids = [gid_by_key[(r["mid"], r["info"]["player"], r["info"]["hero"])] for r in recs]
        raw_list = [r["raw"] for r in recs]
        prof = {
            "pl": pl_name,
            "tm": recs[0]["info"]["team"],
            "pos": primary_pos[pl_name],
            "gids": gids,
        }
        if len(gids) >= 2:
            prof["avg"] = build_dist_pack(raw_list)
        profiles_out.append(prof)

    # 6. Position benchmarks
    benchmarks_out = {}
    for pos in range(1, 6):
        recs = by_pos_raw[pos]
        raw_list = [r["raw"] for r in recs]
        ph_sum = [[0, 0, 0, 0, 0, 0] for _ in range(4)]
        cats_sum = [[[0] * 5, [0] * 5] for _ in range(4)]
        catsA_sum = [[[0] * 5, [0] * 5] for _ in range(4)]
        atk_sum = [[0, 0, 0, 0] for _ in range(4)]
        atkA_sum = [[0, 0, 0, 0] for _ in range(4)]
        arm_on_cnt = 0
        for r in raw_list:
            if r["move_arm"]["p0"] >= 5.0:
                arm_on_cnt += 1
            for pi, pk in enumerate(PHASE_KEYS):
                p = r["ph"][pk]
                c33, ac33 = p[4], p[5]
                ph_sum[pi][0] += (p[0] - c33)
                ph_sum[pi][1] += (p[1] - c33)
                ph_sum[pi][2] += (p[2] - ac33)
                ph_sum[pi][3] += (p[3] - ac33)
                ph_sum[pi][4] += p[6]
                ph_sum[pi][5] += int(round(p[7]))
                for j in range(5):
                    sub_c = c33 if j == 3 else 0
                    sub_ac = ac33 if j == 3 else 0
                    cats_sum[pi][0][j] += (r["cats"][pk][0][j] - sub_c)
                    cats_sum[pi][1][j] += (r["cats"][pk][1][j] - sub_c)
                    catsA_sum[pi][0][j] += (r["cats_a"][pk][0][j] - sub_ac)
                    catsA_sum[pi][1][j] += (r["cats_a"][pk][1][j] - sub_ac)
                for j in range(4):
                    atk_sum[pi][j] += r["atk_sub"][pk][j]
                    atkA_sum[pi][j] += r["atk_a_sub"][pk][j]

        b_dist = build_dist_pack(raw_list)
        benchmarks_out[str(pos)] = {
            "n": len(raw_list),
            "armPct": round(100.0 * arm_on_cnt / len(raw_list)),
            "ph": ph_sum,
            "cats": cats_sum,
            "catsA": catsA_sum,
            "atk": atk_sum,
            "atkA": atkA_sum,
            **b_dist,
        }

    unified_data = {
        "meta": {
            "league": "DreamLeague Season 30",
            "patch": "7.42a",
            "matches": len(parsed_files),
            "players": len(profiles_out),
            "games": len(games_out),
        },
        "phases": ["Laning", "Early-Mid", "Mid-Late", "Endgame"],
        "ranges": ["0–10m", "10–20m", "20–35m", "35m+"],
        "cats": ["Move", "Attack", "Cast", "Hold/Stop", "Items/Other"],
        "games": games_out,
        "groups": groups_out,
        "profiles": profiles_out,
        "benchmarks": benchmarks_out,
    }

    icons_out = {
        "heroes": {h: HERO_ICONS[h] for h in sorted(heroes_used) if h in HERO_ICONS},
        "teams": {t: team_logos_by_name[t] for t in sorted(teams_used) if t in team_logos_by_name},
    }

    data_path = ROOT / "data.json"
    icons_path = ROOT / "icons.json"
    data_path.write_text(json.dumps(unified_data, separators=(",", ":")))
    icons_path.write_text(json.dumps(icons_out, separators=(",", ":")))

    print(
        f"Wrote {data_path} ({data_path.stat().st_size / 1024 / 1024:.2f} MB) | "
        f"{len(parsed_files)} matches, {len(profiles_out)} players, {len(games_out)} games, {len(groups_out)} hero pools"
    )
    print(
        f"Wrote {icons_path} ({icons_path.stat().st_size / 1024:.1f} KB) | "
        f"{len(icons_out['heroes'])} heroes, {len(icons_out['teams'])} teams"
    )


if __name__ == "__main__":
    main()
