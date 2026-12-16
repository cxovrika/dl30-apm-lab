from __future__ import annotations

import bisect
import bz2
import json
import math
import os
import queue
import shutil
import socket
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import _gem_native
import gem
import zstandard as zstd
from gem.parser import ReplayParser
from gem.proto import dota_usermessages_pb2 as um
from gem.proto.demo_pb2 import (
    CDemoFullPacket,
    CDemoPacket,
    DEM_FullPacket,
    DEM_Packet,
    DEM_SignonPacket,
)

# Force IPv4 so Valve replay CDNs never stall on unreachable IPv6 routes
_ORIG_GETADDRINFO = socket.getaddrinfo


def _ipv4_getaddrinfo(*args, **kwargs):
    res = _ORIG_GETADDRINFO(*args, **kwargs)
    v4 = [r for r in res if r[0] == socket.AF_INET]
    return v4 or res


socket.getaddrinfo = _ipv4_getaddrinfo

ROOT = Path(__file__).resolve().parent.parent
WORK_DIR = Path(os.environ.get("DL30_WORK_DIR", str(ROOT / "work")))
PARSED_DIR = Path(os.environ.get("DL30_PARSED_DIR", str(WORK_DIR / "parsed")))
PARSED_DIR.mkdir(parents=True, exist_ok=True)
TMP_DEM_DIR = WORK_DIR / "tmp_dems"
TMP_DEM_DIR.mkdir(parents=True, exist_ok=True)
SALTS_PATH = Path(os.environ.get("DL30_SALTS_PATH", str(WORK_DIR / "dl30_salts.json")))
FAILURES_PATH = WORK_DIR / "parse_failures.json"
OD_CACHE_PATH = WORK_DIR / "od_cache.json"

OD_CACHE = json.loads(OD_CACHE_PATH.read_text()) if OD_CACHE_PATH.exists() else {}

# 5 action categories (0..4): Move, Attack, Cast, Hold/Stop, Items/Other
CAT_IDX = {
    1: 0, 2: 0, 28: 0, 29: 0, 39: 0,
    3: 1, 4: 1,
    5: 2, 6: 2, 7: 2, 8: 2, 9: 2, 11: 2, 20: 2, 26: 2, 30: 2, 34: 2, 40: 2,
    10: 3, 21: 3, 33: 3,
}

TID_ORDERS = um.DOTA_UM_SpectatorPlayerUnitOrders


def download_bz2(mid: int, url: str) -> Path:
    bz2_path = TMP_DEM_DIR / f"{mid}.dem.bz2"
    tmp_path = TMP_DEM_DIR / f"{mid}.dem.bz2.part"
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "dl30-apm-tool/1.0"})
            with urllib.request.urlopen(req, timeout=120) as resp, open(tmp_path, "wb") as out:
                shutil.copyfileobj(resp, out, length=1024 * 512)
            os.replace(tmp_path, bz2_path)
            return bz2_path
        except urllib.error.HTTPError as e:
            tmp_path.unlink(missing_ok=True)
            last_err = e
            if e.code in (404, 410):
                raise
            time.sleep(2.0 * (attempt + 1))
        except Exception as e:
            tmp_path.unlink(missing_ok=True)
            last_err = e
            time.sleep(2.0 * (attempt + 1))
    assert last_err is not None
    raise last_err


def decompress_to_dem(mid: int, bz2_path: Path) -> Path:
    dem_path = TMP_DEM_DIR / f"{mid}.dem"
    with open(bz2_path, "rb") as f:
        magic = f.read(8)
    tmp_dem = TMP_DEM_DIR / f"{mid}.dem.tmp"
    try:
        if magic.startswith(b"\x28\xb5\x2f\xfd"):
            dctx = zstd.ZstdDecompressor()
            with open(bz2_path, "rb") as src, open(tmp_dem, "wb") as dst:
                dctx.copy_stream(src, dst)
        elif magic.startswith(b"BZh"):
            with bz2.open(bz2_path, "rb") as src, open(tmp_dem, "wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 512)
        elif magic.startswith(b"PBDEMS2"):
            shutil.move(str(bz2_path), str(tmp_dem))
        else:
            raise ValueError(f"Unknown replay magic: {magic!r}")
        os.replace(tmp_dem, dem_path)
    finally:
        bz2_path.unlink(missing_ok=True)
        tmp_dem.unlink(missing_ok=True)
    return dem_path


def capture_controllers(dem_path: Path, full_scan: bool = False) -> dict[int, int]:
    """Map CDOTAPlayerController entindex -> player_id (0..9)."""
    controller_to_pid: dict[int, int] = {}
    p = ReplayParser(dem_path)

    def _on_ent(ent, op):
        if ent.get_class_name() == "CDOTAPlayerController":
            pid = ent.get_int32("m_nPlayerID")
            if pid is None or pid < 0:
                pid = ent.get_int32("m_iPlayerID")
            if pid is not None and 0 <= pid < 10:
                controller_to_pid[ent.get_index()] = pid
                if not full_scan and len(controller_to_pid) == 10 and p.tick > 1000:
                    p.stop_after_tick(p.tick)

    p.on_entity(_on_ent)
    p.parse()
    return controller_to_pid


def parse_dem_file(mid: int, bz2_path_str: str, delete_after: bool = True) -> dict:
    """CPU worker: decompress .dem.bz2, parse replay, and atomically write JSON."""
    t0 = time.perf_counter()
    bz2_path = Path(bz2_path_str)
    dem_path: Path | None = None
    out_file = PARSED_DIR / f"{mid}.json"
    if out_file.exists():
        if delete_after and bz2_path.parent == TMP_DEM_DIR:
            bz2_path.unlink(missing_ok=True)
        return {"mid": mid, "cached": True, "dt": 0.0}

    try:
        dem_path = decompress_to_dem(mid, bz2_path)
        match = gem.parse(dem_path)
        controller_to_pid = capture_controllers(dem_path, full_scan=False)

        clock = match.game_clock
        pauses = list(clock.pauses) if clock else []

        def in_pause(tick: int) -> bool:
            for gp in pauses:
                if tick >= gp.start_tick and (gp.end_tick is None or tick < gp.end_tick):
                    return True
            return False

        raw_by_ent: list[tuple[int, int, int, tuple[int, ...], int, int, tuple | None, bool]] = []
        unmapped = set()
        stream = _gem_native.DemoStream.from_path(str(dem_path))
        try:
            for tick, outer_type, data in stream:
                pkt_data = None
                if outer_type in (DEM_Packet, DEM_SignonPacket):
                    pkt = CDemoPacket()
                    pkt.ParseFromString(data)
                    pkt_data = pkt.data
                elif outer_type == DEM_FullPacket:
                    fp = CDemoFullPacket()
                    fp.ParseFromString(data)
                    if fp.HasField("packet"):
                        pkt_data = fp.packet.data
                if not pkt_data:
                    continue
                for _tid, payload in _gem_native.read_inner_messages(pkt_data, {TID_ORDERS}):
                    m = um.CDOTAUserMsg_SpectatorPlayerUnitOrders()
                    m.ParseFromString(payload)
                    if m.entindex not in controller_to_pid:
                        unmapped.add(m.entindex)
                    pos = (m.position.x, m.position.y, m.position.z) if m.HasField("position") else None
                    raw_by_ent.append((tick, m.entindex, m.order_type, tuple(m.units), m.target_index, m.ability_id, pos, m.queue))
        finally:
            stream.close()

        if unmapped:
            full_map = capture_controllers(dem_path, full_scan=True)
            controller_to_pid.update(full_map)

        orders_by_pid: dict[int, list] = defaultdict(list)
        still_unmapped = 0
        for rec in raw_by_ent:
            pid = controller_to_pid.get(rec[1])
            if pid is None:
                still_unmapped += 1
                continue
            orders_by_pid[pid].append(rec)

        od = OD_CACHE.get(str(mid), {})
        od_matches = 0
        od_checked = 0
        for od_p in od.get("players", []):
            od_act = od_p.get("actions")
            if od_act:
                od_checked += 1
                pslot = od_p["player_slot"]
                pid = pslot if pslot < 128 else (pslot - 128) + 5
                our_cnt = Counter(str(r[2]) for r in orders_by_pid[pid])
                if dict(our_cnt) == od_act:
                    od_matches += 1

        dur_s = int(match.duration)
        if dur_s <= 0:
            raise ValueError(f"Invalid match duration: {dur_s}")
        n_mins = math.ceil(dur_s / 60)
        n_b15 = dur_s // 15
        post_tick = match.post_game_tick

        phases = [
            ("laning", 0, min(600, dur_s)),
            ("early_mid", 600, min(1200, dur_s)),
            ("mid_late", 1200, min(2100, dur_s)),
            ("late", 2100, dur_s),
        ]

        players_out = []
        for p in match.players:
            pid = p.player_id
            raw = orders_by_pid[pid]

            p_times_gt = []
            p_hp_gt = []
            dead_m = Counter()
            alive_m = Counter()
            dead_ph = Counter()
            alive_ph = Counter()

            for tk, hp in zip(p.times, p.hp_t):
                if post_tick and tk > post_tick:
                    continue
                if in_pause(tk):
                    continue
                gt = clock.game_seconds_at(tk) if clock else None
                if gt is None:
                    continue
                p_times_gt.append(gt)
                p_hp_gt.append(hp)
                if 0 <= gt <= dur_s:
                    mi = min(int(gt) // 60, n_mins - 1)
                    if hp == 0:
                        dead_m[mi] += 1
                    else:
                        alive_m[mi] += 1
                    for ph_id, ps, pe in phases:
                        if ps <= gt < pe:
                            if hp == 0:
                                dead_ph[ph_id] += 1
                            else:
                                alive_ph[ph_id] += 1
                            break

            def is_alive_at(gt_val: float) -> bool:
                if gt_val < 0 or not p_times_gt:
                    return True
                idx = bisect.bisect_left(p_times_gt, gt_val)
                if idx >= len(p_times_gt):
                    idx = len(p_times_gt) - 1
                elif idx > 0 and abs(p_times_gt[idx - 1] - gt_val) < abs(p_times_gt[idx] - gt_val):
                    idx -= 1
                return p_hp_gt[idx] > 0

            b15_all = [0] * n_b15
            b15_uniq = [0] * n_b15
            b15_c33 = [0] * n_b15

            m_all = [0] * n_mins
            m_uniq = [0] * n_mins
            m_c33 = [0] * n_mins
            m_alive_all = [0] * n_mins
            m_alive_uniq = [0] * n_mins
            m_alive_c33 = [0] * n_mins

            ph_acc = {
                ph_id: {
                    "all": 0, "uniq": 0, "a_all": 0, "a_uniq": 0, "c33": 0, "a_c33": 0,
                    "cat_all": [0, 0, 0, 0, 0], "cat_uniq": [0, 0, 0, 0, 0],
                    "cat_a_all": [0, 0, 0, 0, 0], "cat_a_uniq": [0, 0, 0, 0, 0],
                    "atk_sub": [0, 0, 0, 0],
                    "atk_a_sub": [0, 0, 0, 0],
                }
                for ph_id, _, _ in phases
            }

            mv_dts = Counter()
            mv_d_by_dt: dict[int, list[float]] = defaultdict(list)
            mv_r02_cur = 0
            mv_r02_runs: list[int] = []
            mv_r4_cur = 0
            mv_r4_runs: list[int] = []
            mv_r6_cur = 0
            mv_r6_runs: list[int] = []
            prev_mv = None
            prev_in_game_ot = None
            mv_adj_pairs = 0
            mv_adj_02 = 0
            atk4_pairs = 0
            atk4_dt0 = 0
            atk4_dt02 = 0
            prev_atk4 = None

            prev_sig = None
            c33_total = 0
            for tick, _ent, ot, units, target, ability, pos, queue_flag in raw:
                sig = (ot, units, target, ability, pos, queue_flag)
                is_rep = (sig == prev_sig)
                prev_sig = sig

                if post_tick and tick > post_tick:
                    continue
                if in_pause(tick):
                    continue
                gt = clock.game_seconds_at(tick) if clock else None
                if gt is None or gt < 0:
                    continue

                if ot == 1 and pos is not None:
                    if prev_mv is not None:
                        dt_mv = tick - prev_mv[0]
                        dist_mv = math.hypot(pos[0] - prev_mv[2][0], pos[1] - prev_mv[2][1])
                        mv_dts[min(dt_mv, 12)] += 1
                        if dt_mv <= 6:
                            mv_d_by_dt[dt_mv].append(dist_mv)
                        if prev_in_game_ot == 1 and units == prev_mv[1]:
                            mv_adj_pairs += 1
                            if dt_mv <= 2:
                                mv_adj_02 += 1
                        if dt_mv <= 2:
                            mv_r02_cur += 1
                        else:
                            if mv_r02_cur:
                                mv_r02_runs.append(mv_r02_cur)
                                mv_r02_cur = 0
                        if dt_mv == 4:
                            mv_r4_cur += 1
                        else:
                            if mv_r4_cur:
                                mv_r4_runs.append(mv_r4_cur)
                                mv_r4_cur = 0
                        if dt_mv == 6:
                            mv_r6_cur += 1
                        else:
                            if mv_r6_cur:
                                mv_r6_runs.append(mv_r6_cur)
                                mv_r6_cur = 0
                    prev_mv = (tick, units, pos)
                elif ot == 4:
                    if prev_atk4 is not None and prev_in_game_ot == 4 and target == prev_atk4[1]:
                        atk4_pairs += 1
                        dt_a = tick - prev_atk4[0]
                        if dt_a == 0:
                            atk4_dt0 += 1
                        if dt_a <= 2:
                            atk4_dt02 += 1
                    prev_atk4 = (tick, target)
                prev_in_game_ot = ot

                is_c33 = (ot == 33)
                if is_c33:
                    c33_total += 1
                alive = is_alive_at(gt)
                ci = CAT_IDX.get(ot, 4)

                bi = int(gt // 15)
                if 0 <= bi < n_b15:
                    b15_all[bi] += 1
                    if not is_rep:
                        b15_uniq[bi] += 1
                    if is_c33:
                        b15_c33[bi] += 1

                mi = min(int(gt) // 60, n_mins - 1)
                m_all[mi] += 1
                if not is_rep:
                    m_uniq[mi] += 1
                if is_c33:
                    m_c33[mi] += 1
                if alive:
                    m_alive_all[mi] += 1
                    if not is_rep:
                        m_alive_uniq[mi] += 1
                    if is_c33:
                        m_alive_c33[mi] += 1

                for ph_id, ps, pe in phases:
                    if ps <= gt < pe or (ph_id == "late" and gt >= ps):
                        pa = ph_acc[ph_id]
                        pa["all"] += 1
                        pa["cat_all"][ci] += 1
                        if ot == 3:
                            pa["atk_sub"][0] += 1
                            if not is_rep:
                                pa["atk_sub"][1] += 1
                        elif ot == 4:
                            pa["atk_sub"][2] += 1
                            if not is_rep:
                                pa["atk_sub"][3] += 1
                        if not is_rep:
                            pa["uniq"] += 1
                            pa["cat_uniq"][ci] += 1
                        if is_c33:
                            pa["c33"] += 1
                        if alive:
                            pa["a_all"] += 1
                            pa["cat_a_all"][ci] += 1
                            if ot == 3:
                                pa["atk_a_sub"][0] += 1
                                if not is_rep:
                                    pa["atk_a_sub"][1] += 1
                            elif ot == 4:
                                pa["atk_a_sub"][2] += 1
                                if not is_rep:
                                    pa["atk_a_sub"][3] += 1
                            if not is_rep:
                                pa["a_uniq"] += 1
                                pa["cat_a_uniq"][ci] += 1
                            if is_c33:
                                pa["a_c33"] += 1
                        break

            if mv_r02_cur:
                mv_r02_runs.append(mv_r02_cur)
            if mv_r4_cur:
                mv_r4_runs.append(mv_r4_cur)
            if mv_r6_cur:
                mv_r6_runs.append(mv_r6_cur)

            mv_n = sum(mv_dts.values())
            d02_all = mv_d_by_dt[0] + mv_d_by_dt[2]
            move_arm = {
                "n": mv_n,
                "p0": round(100.0 * mv_dts[0] / mv_n, 2) if mv_n else 0.0,
                "p2": round(100.0 * mv_dts[2] / mv_n, 2) if mv_n else 0.0,
                "p4": round(100.0 * mv_dts[4] / mv_n, 2) if mv_n else 0.0,
                "p6": round(100.0 * mv_dts[6] / mv_n, 2) if mv_n else 0.0,
                "adj02": round(100.0 * mv_adj_02 / mv_adj_pairs, 2) if mv_adj_pairs else 0.0,
                "med_d0": round(statistics.median(mv_d_by_dt[0]), 1) if mv_d_by_dt[0] else None,
                "med_d2": round(statistics.median(mv_d_by_dt[2]), 1) if mv_d_by_dt[2] else None,
                "med_d02": round(statistics.median(d02_all), 1) if d02_all else None,
                "med_d4": round(statistics.median(mv_d_by_dt[4]), 1) if mv_d_by_dt[4] else None,
                "med_d6": round(statistics.median(mv_d_by_dt[6]), 1) if mv_d_by_dt[6] else None,
                "pct_d02_near": round(100.0 * sum(1 for x in d02_all if x <= 50.0) / len(d02_all), 1) if d02_all else 0.0,
                "r02_3": sum(1 for x in mv_r02_runs if x >= 3),
                "max_r02": max(mv_r02_runs, default=0),
                "r4_4": sum(1 for x in mv_r4_runs if x >= 4),
                "max_r4": max(mv_r4_runs, default=0),
                "r6_4": sum(1 for x in mv_r6_runs if x >= 4),
                "max_r6": max(mv_r6_runs, default=0),
                "atk4_n": atk4_pairs,
                "atk4_p0": round(100.0 * atk4_dt0 / atk4_pairs, 2) if atk4_pairs else 0.0,
                "atk4_p02": round(100.0 * atk4_dt02 / atk4_pairs, 2) if atk4_pairs else 0.0,
            }

            m_alive_s = []
            for mi in range(n_mins):
                span = min((mi + 1) * 60, dur_s) - mi * 60
                tot_h = alive_m[mi] + dead_m[mi]
                eff = span * (alive_m[mi] / tot_h) if tot_h > 0 else span
                m_alive_s.append(round(eff, 1))

            ph_out = {}
            ph_cats = {}
            ph_cats_a = {}
            ph_atk_sub = {}
            ph_atk_a_sub = {}
            for ph_id, ps, pe in phases:
                ph_dur = max(0, pe - ps)
                tot_h = alive_ph[ph_id] + dead_ph[ph_id]
                ph_a_s = ph_dur * (alive_ph[ph_id] / tot_h) if tot_h > 0 else ph_dur
                pa = ph_acc[ph_id]
                assert pa["atk_sub"][0] + pa["atk_sub"][2] == pa["cat_all"][1]
                assert pa["atk_sub"][1] + pa["atk_sub"][3] == pa["cat_uniq"][1]
                assert pa["atk_a_sub"][0] + pa["atk_a_sub"][2] == pa["cat_a_all"][1]
                assert pa["atk_a_sub"][1] + pa["atk_a_sub"][3] == pa["cat_a_uniq"][1]
                ph_out[ph_id] = [
                    pa["all"], pa["uniq"], pa["a_all"], pa["a_uniq"],
                    pa["c33"], pa["a_c33"], ph_dur, round(ph_a_s, 1)
                ]
                ph_cats[ph_id] = [pa["cat_all"], pa["cat_uniq"]]
                ph_cats_a[ph_id] = [pa["cat_a_all"], pa["cat_a_uniq"]]
                ph_atk_sub[ph_id] = pa["atk_sub"]
                ph_atk_a_sub[ph_id] = pa["atk_a_sub"]

            players_out.append({
                "pid": pid,
                "side": "radiant" if p.team == 2 else "dire",
                "team_name": match.radiant_team_name if p.team == 2 else match.dire_team_name,
                "player_name": p.player_name,
                "hero": gem.constants.hero_display(p.hero_name),
                "hero_npc": p.hero_name,
                "kda": [p.kills, p.deaths, p.assists],
                "gpm": p.gold_per_min,
                "dead_s": p.life_state_dead,
                "c33_tot": c33_total,
                "ph": ph_out,
                "cats": ph_cats,
                "cats_a": ph_cats_a,
                "atk_sub": ph_atk_sub,
                "atk_a_sub": ph_atk_a_sub,
                "move_arm": move_arm,
                "b15_all": b15_all,
                "b15_uniq": b15_uniq,
                "b15_c33": b15_c33 if c33_total > 0 else None,
                "m_all": m_all,
                "m_uniq": m_uniq,
                "m_c33": m_c33 if c33_total > 0 else None,
                "m_alive_all": m_alive_all,
                "m_alive_uniq": m_alive_uniq,
                "m_alive_c33": m_alive_c33 if c33_total > 0 else None,
                "m_alive_s": m_alive_s,
            })

        result = {
            "mid": mid,
            "dur_s": dur_s,
            "rad": match.radiant_team_name,
            "dire": match.dire_team_name,
            "rad_win": bool(match.radiant_win),
            "rad_score": match.radiant_score,
            "dire_score": match.dire_score,
            "pauses": len(pauses),
            "unmapped": still_unmapped,
            "od_parity": f"{od_matches}/{od_checked}",
            "players": players_out,
        }
        tmp_out = PARSED_DIR / f"{mid}.json.tmp"
        tmp_out.write_text(json.dumps(result))
        os.replace(tmp_out, out_file)
        dt = time.perf_counter() - t0
        return {
            "mid": mid, "cached": False, "dt": dt, "dur_m": dur_s // 60,
            "rad": match.radiant_team_name, "dire": match.dire_team_name,
            "unmapped": still_unmapped, "orders": len(raw_by_ent),
        }
    finally:
        if delete_after:
            if bz2_path.parent == TMP_DEM_DIR:
                bz2_path.unlink(missing_ok=True)
            if dem_path is not None and dem_path.parent == TMP_DEM_DIR:
                dem_path.unlink(missing_ok=True)


def main() -> None:
    max_mins = 8.5
    if len(sys.argv) >= 2:
        try:
            max_mins = float(sys.argv[1])
        except ValueError:
            pass

    # Clean up any leftover temp files from a prior interrupted batch
    for stale in TMP_DEM_DIR.glob("*"):
        stale.unlink(missing_ok=True)

    salts = json.loads(SALTS_PATH.read_text())
    ordered = sorted(salts.values(), key=lambda r: (r.get("start_time") or 0, r["match_id"]))
    todo = [r for r in ordered if not (PARSED_DIR / f"{r['match_id']}.json").exists()]
    already = len(ordered) - len(todo)
    print(f"Total DL30 matches: {len(ordered)} | already parsed: {already} | to fetch+parse: {len(todo)} | budget={max_mins:.1f}m", flush=True)
    if not todo:
        print("Nothing to do — all matches already parsed!", flush=True)
        return

    t_start = time.perf_counter()
    deadline = t_start + max_mins * 60.0
    failures: dict[str, str] = json.loads(FAILURES_PATH.read_text()) if FAILURES_PATH.exists() else {}
    stop_ev = threading.Event()
    ready_q: queue.Queue[tuple[int, str | None, str | None] | None] = queue.Queue(maxsize=12)
    dl_work_q: queue.Queue[dict | None] = queue.Queue()
    for r in todo:
        dl_work_q.put(r)
    n_dl = 10
    for _ in range(n_dl):
        dl_work_q.put(None)

    active_dl = n_dl
    active_lock = threading.Lock()

    def dl_worker() -> None:
        nonlocal active_dl
        try:
            while not stop_ev.is_set():
                try:
                    item = dl_work_q.get_nowait()
                except queue.Empty:
                    return
                if item is None:
                    return
                mid = int(item["match_id"])
                url = item.get("replay_url")
                if not url:
                    ready_q.put((mid, None, "missing replay_url"))
                    continue
                try:
                    bz2_path = download_bz2(mid, url)
                    if stop_ev.is_set():
                        bz2_path.unlink(missing_ok=True)
                        return
                    ready_q.put((mid, str(bz2_path), None))
                except Exception as e:
                    if not stop_ev.is_set():
                        ready_q.put((mid, None, f"download failed: {e}"))
        finally:
            with active_lock:
                active_dl -= 1
                if active_dl == 0:
                    ready_q.put(None)

    threads = [threading.Thread(target=dl_worker, daemon=True) for _ in range(n_dl)]
    for th in threads:
        th.start()

    done_cnt = 0
    total_todo = len(todo)
    pending: dict = {}
    max_parse_workers = 2

    with ProcessPoolExecutor(max_workers=max_parse_workers) as pool:
        eof = False
        while not eof or pending:
            if not stop_ev.is_set() and time.perf_counter() >= deadline:
                print(f"[BUDGET] Reached {max_mins:.1f}m — draining {len(pending)} active parses cleanly...", flush=True)
                stop_ev.set()
                eof = True

            while not eof and len(pending) < max_parse_workers + 1:
                try:
                    msg = ready_q.get(timeout=0.3 if pending else 2.0)
                except queue.Empty:
                    break
                if msg is None:
                    eof = True
                    break
                mid, bz2_str, err = msg
                if err or not bz2_str:
                    done_cnt += 1
                    failures[str(mid)] = err or "unknown download error"
                    print(f"[{already + done_cnt}/{len(ordered)}] [FAIL-DL] {mid}: {err}", flush=True)
                else:
                    fut = pool.submit(parse_dem_file, mid, bz2_str, True)
                    pending[fut] = mid

            finished = [f for f in list(pending) if f.done()]
            if not finished and pending:
                time.sleep(0.2)
                continue
            for fut in finished:
                mid = pending.pop(fut)
                done_cnt += 1
                try:
                    info = fut.result()
                    failures.pop(str(mid), None)
                    elapsed = time.perf_counter() - t_start
                    rate = done_cnt / elapsed if elapsed > 0 else 0
                    eta_m = ((total_todo - done_cnt) / rate / 60.0) if rate > 0 else 0
                    print(
                        f"[{already + done_cnt}/{len(ordered)}] [DONE] {mid} "
                        f"({info.get('rad')} vs {info.get('dire')}, {info.get('dur_m')}m, {info.get('orders')} ord) "
                        f"work={info.get('dt', 0):.1f}s | q={ready_q.qsize()} | elapsed={elapsed/60:.1f}m | ETA={eta_m:.1f}m",
                        flush=True,
                    )
                except Exception as e:
                    failures[str(mid)] = f"parse failed: {e}"
                    print(f"[{already + done_cnt}/{len(ordered)}] [FAIL-PARSE] {mid}: {e}", flush=True)

    stop_ev.set()
    # Drain any prefetched .bz2 left in queue and clean up
    while not ready_q.empty():
        try:
            msg = ready_q.get_nowait()
            if msg and msg[1]:
                Path(msg[1]).unlink(missing_ok=True)
        except queue.Empty:
            break
    for stale in TMP_DEM_DIR.glob("*"):
        stale.unlink(missing_ok=True)

    FAILURES_PATH.write_text(json.dumps(failures, indent=2))
    tot_elapsed = (time.perf_counter() - t_start) / 60.0
    parsed_now = len(list(PARSED_DIR.glob("*.json")))
    print(f"\nBATCH FINISHED in {tot_elapsed:.1f}m | parsed={parsed_now}/{len(ordered)} | failures={len(failures)}", flush=True)
    if failures:
        print("Failures:", json.dumps(failures, indent=2), flush=True)


if __name__ == "__main__":
    main()
