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

TID_ORDERS = 547
CAT_IDX = {
    1: 0, 2: 0, 31: 0,
    3: 1, 4: 1,
    5: 2, 6: 2, 7: 2, 8: 2, 9: 2, 20: 2, 32: 2,
    10: 3, 21: 3, 27: 3, 33: 3,
}


def download_bz2(mid: int, url: str) -> Path:
    dst = TMP_DEM_DIR / f"{mid}.dem.bz2"
    tmp = TMP_DEM_DIR / f"{mid}.dem.bz2.part"
    if dst.exists() and dst.stat().st_size > 1_000_000:
        return dst
    last_err = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "dl30-apm-lab/1.1"})
            with urllib.request.urlopen(req, timeout=45) as resp, open(tmp, "wb") as out:
                shutil.copyfileobj(resp, out, length=1 << 18)
            if tmp.stat().st_size < 100_000:
                raise RuntimeError(f"truncated download ({tmp.stat().st_size}B)")
            tmp.replace(dst)
            return dst
        except urllib.error.HTTPError as e:
            tmp.unlink(missing_ok=True)
            if e.code == 404:
                raise RuntimeError("HTTP Error 404: Not Found")
            last_err = e
            time.sleep(1.5 * (attempt + 1))
        except Exception as e:
            last_err = e
            tmp.unlink(missing_ok=True)
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"download failed after 4 tries: {last_err}")


def decompress_to_dem(mid: int, src_path: Path) -> Path:
    if src_path.suffix == ".dem":
        return src_path
    dem_path = TMP_DEM_DIR / f"{mid}.dem"
    with open(src_path, "rb") as f:
        magic = f.read(8)
    if magic.startswith(b"PBDEMS2\x00"):
        return src_path
    elif magic.startswith(b"BZh"):
        with bz2.open(src_path, "rb") as fin, open(dem_path, "wb") as fout:
            shutil.copyfileobj(fin, fout, length=1 << 18)
    elif magic[:4] == b"\x28\xb5\x2f\xfd":
        dctx = zstd.ZstdDecompressor()
        with open(src_path, "rb") as fin, open(dem_path, "wb") as fout:
            dctx.copy_stream(fin, fout)
    else:
        raise ValueError(f"Unknown replay magic: {magic!r}")
    return dem_path


def capture_controllers(dem_path: Path, full_scan: bool = False) -> dict[int, int]:
    controller_to_pid: dict[int, int] = {}
    p = ReplayParser(str(dem_path))

    def on_ent(e, _op):
        if e.get_class_name() == "CDOTAPlayerController":
            pid = e.get_int32("m_nPlayerID")
            if pid is not None and 0 <= pid < 10:
                controller_to_pid[e.index] = pid
                if not full_scan and len(controller_to_pid) == 10 and p.tick > 1000:
                    p.stop_after_tick(p.tick)

    p.on_entity(on_ent)
    p.parse()
    return controller_to_pid


def same_rmb(a, b) -> bool:
    """Return True if two valid orders belong to the same right-click action (Move or Attack Target)."""
    return a[1] in (1, 4) and a[1] == b[1] and a[2] == b[2] and (a[1] == 1 or a[3] == b[3])


def parse_dem_file(mid: int, src_path_str: str, delete_after: bool = True) -> dict:
    """Parse a replay into raw and Hold-RMB-filtered APM distributions."""
    t0 = time.perf_counter()
    out_path = PARSED_DIR / f"{mid}.json"
    if out_path.exists():
        return {"mid": mid, "cached": True, "dt": 0.0}

    src_path = Path(src_path_str)
    dem_path = None
    try:
        dem_path = decompress_to_dem(mid, src_path)
        controller_to_pid = capture_controllers(dem_path, full_scan=False)
        match = gem.parse(str(dem_path))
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
            controller_to_pid.update(capture_controllers(dem_path, full_scan=True))

        orders_by_pid: dict[int, list] = defaultdict(list)
        for rec in raw_by_ent:
            pid = controller_to_pid.get(rec[1])
            if pid is not None:
                orders_by_pid[pid].append(rec)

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
        total_orders = 0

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

            valid = []
            for tick, _ent, ot, units, target, ability, pos, queue_flag in raw:
                if ot == 33:
                    continue
                if post_tick and tick > post_tick:
                    continue
                if in_pause(tick):
                    continue
                gt = clock.game_seconds_at(tick) if clock else None
                if gt is None or gt < 0:
                    continue
                valid.append((tick, ot, units, target, ability, pos, queue_flag, gt))

            total_orders += len(valid)

            b15_all = [0] * n_b15
            b15_uniq = [0] * n_b15
            b15_c_all = [0] * n_b15
            b15_c_uniq = [0] * n_b15

            m_all = [0] * n_mins
            m_uniq = [0] * n_mins
            m_alive_all = [0] * n_mins
            m_alive_uniq = [0] * n_mins
            m_c_all = [0] * n_mins
            m_c_uniq = [0] * n_mins
            m_c_alive_all = [0] * n_mins
            m_c_alive_uniq = [0] * n_mins

            ph_acc = {
                ph_id: {
                    "all": 0, "uniq": 0, "a_all": 0, "a_uniq": 0,
                    "c_all": 0, "c_uniq": 0, "c_a_all": 0, "c_a_uniq": 0,
                    "cat_all": [0, 0, 0, 0, 0], "cat_uniq": [0, 0, 0, 0, 0],
                    "cat_a_all": [0, 0, 0, 0, 0], "cat_a_uniq": [0, 0, 0, 0, 0],
                    "cat_c_all": [0, 0, 0, 0, 0], "cat_c_uniq": [0, 0, 0, 0, 0],
                    "cat_c_a_all": [0, 0, 0, 0, 0], "cat_c_a_uniq": [0, 0, 0, 0, 0],
                    "atk_sub": [0, 0, 0, 0, 0, 0, 0, 0],
                    "atk_a_sub": [0, 0, 0, 0, 0, 0, 0, 0],
                }
                for ph_id, _, _ in phases
            }

            mv_dts = Counter()
            mv_d_by_dt: dict[int, list[float]] = defaultdict(list)
            prev_mv = None
            prev_in_game_ot = None
            atk4_pairs = 0
            atk4_dt0 = 0
            prev_atk4 = None

            # 3-state Hold-RMB FSM: separates Auto-RMB instant double-fire echoes and sustained hold trains
            nv = len(valid)
            fsm_st = 0  # 0=IDLE, 1=POST_ECHO, 2=HOLD_TRAIN
            prev_raw_sig = None
            prev_clean_sig = None

            for i, rec in enumerate(valid):
                tick, ot, units, target, ability, pos, queue_flag, gt = rec
                sig = (ot, units, target, ability, pos, queue_flag)

                is_raw_rep = (prev_raw_sig is not None and sig == prev_raw_sig)
                prev_raw_sig = sig

                if ot == 1 and pos is not None:
                    if prev_mv is not None:
                        dt_mv = tick - prev_mv[0]
                        dist_mv = math.hypot(pos[0] - prev_mv[2][0], pos[1] - prev_mv[2][1])
                        mv_dts[min(dt_mv, 12)] += 1
                        if dt_mv <= 6:
                            mv_d_by_dt[dt_mv].append(dist_mv)
                    prev_mv = (tick, units, pos)
                elif ot == 4:
                    if prev_atk4 is not None and prev_in_game_ot == 4 and target == prev_atk4[1]:
                        atk4_pairs += 1
                        if tick - prev_atk4[0] == 0:
                            atk4_dt0 += 1
                    prev_atk4 = (tick, target)
                prev_in_game_ot = ot

                is_pulse = False
                if i > 0 and same_rmb(valid[i - 1], rec):
                    dt = tick - valid[i - 1][0]
                    dt_next = (valid[i + 1][0] - tick) if (i + 1 < nv and same_rmb(rec, valid[i + 1])) else 99
                    if dt <= 2:
                        is_pulse = True
                        fsm_st = 2 if fsm_st == 2 else 1
                    elif fsm_st == 1 and dt == 4:
                        if dt_next <= 2:
                            fsm_st = 0
                        else:
                            is_pulse = True
                            fsm_st = 2
                    elif fsm_st == 2 and dt == 4:
                        if dt_next == 0:
                            fsm_st = 0
                        else:
                            is_pulse = True
                            fsm_st = 2
                    else:
                        fsm_st = 0
                else:
                    fsm_st = 0

                if is_pulse:
                    is_c_all = False
                    is_c_uniq = False
                else:
                    is_c_all = True
                    is_c_uniq = not (prev_clean_sig is not None and sig == prev_clean_sig)
                    prev_clean_sig = sig

                alive = is_alive_at(gt)
                ci = CAT_IDX.get(ot, 4)

                bi = int(gt // 15)
                if 0 <= bi < n_b15:
                    b15_all[bi] += 1
                    if not is_raw_rep:
                        b15_uniq[bi] += 1
                    if is_c_all:
                        b15_c_all[bi] += 1
                        if is_c_uniq:
                            b15_c_uniq[bi] += 1

                mi = min(int(gt) // 60, n_mins - 1)
                m_all[mi] += 1
                if not is_raw_rep:
                    m_uniq[mi] += 1
                if is_c_all:
                    m_c_all[mi] += 1
                    if is_c_uniq:
                        m_c_uniq[mi] += 1
                if alive:
                    m_alive_all[mi] += 1
                    if not is_raw_rep:
                        m_alive_uniq[mi] += 1
                    if is_c_all:
                        m_c_alive_all[mi] += 1
                        if is_c_uniq:
                            m_c_alive_uniq[mi] += 1

                for ph_id, ps, pe in phases:
                    if ps <= gt < pe or (ph_id == "late" and gt >= ps):
                        pa = ph_acc[ph_id]
                        pa["all"] += 1
                        pa["cat_all"][ci] += 1
                        if not is_raw_rep:
                            pa["uniq"] += 1
                            pa["cat_uniq"][ci] += 1
                        if is_c_all:
                            pa["c_all"] += 1
                            pa["cat_c_all"][ci] += 1
                            if is_c_uniq:
                                pa["c_uniq"] += 1
                                pa["cat_c_uniq"][ci] += 1
                        if ot == 3:
                            pa["atk_sub"][0] += 1
                            if not is_raw_rep:
                                pa["atk_sub"][1] += 1
                            if is_c_all:
                                pa["atk_sub"][4] += 1
                                if is_c_uniq:
                                    pa["atk_sub"][5] += 1
                        elif ot == 4:
                            pa["atk_sub"][2] += 1
                            if not is_raw_rep:
                                pa["atk_sub"][3] += 1
                            if is_c_all:
                                pa["atk_sub"][6] += 1
                                if is_c_uniq:
                                    pa["atk_sub"][7] += 1

                        if alive:
                            pa["a_all"] += 1
                            pa["cat_a_all"][ci] += 1
                            if not is_raw_rep:
                                pa["a_uniq"] += 1
                                pa["cat_a_uniq"][ci] += 1
                            if is_c_all:
                                pa["c_a_all"] += 1
                                pa["cat_c_a_all"][ci] += 1
                                if is_c_uniq:
                                    pa["c_a_uniq"] += 1
                                    pa["cat_c_a_uniq"][ci] += 1
                            if ot == 3:
                                pa["atk_a_sub"][0] += 1
                                if not is_raw_rep:
                                    pa["atk_a_sub"][1] += 1
                                if is_c_all:
                                    pa["atk_a_sub"][4] += 1
                                    if is_c_uniq:
                                        pa["atk_a_sub"][5] += 1
                            elif ot == 4:
                                pa["atk_a_sub"][2] += 1
                                if not is_raw_rep:
                                    pa["atk_a_sub"][3] += 1
                                if is_c_all:
                                    pa["atk_a_sub"][6] += 1
                                    if is_c_uniq:
                                        pa["atk_a_sub"][7] += 1
                        break

            mv_n = sum(mv_dts.values())
            d02_all = mv_d_by_dt[0] + mv_d_by_dt[2]
            move_arm = {
                "n": mv_n,
                "p0": round(100.0 * mv_dts[0] / mv_n, 2) if mv_n else 0.0,
                "p2": round(100.0 * mv_dts[2] / mv_n, 2) if mv_n else 0.0,
                "p4": round(100.0 * mv_dts[4] / mv_n, 2) if mv_n else 0.0,
                "med_d02": round(statistics.median(d02_all), 1) if d02_all else None,
                "atk4_p0": round(100.0 * atk4_dt0 / atk4_pairs, 2) if atk4_pairs else 0.0,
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
                ph_out[ph_id] = [
                    pa["all"], pa["uniq"], pa["a_all"], pa["a_uniq"],
                    ph_dur, round(ph_a_s, 1),
                    pa["c_all"], pa["c_uniq"], pa["c_a_all"], pa["c_a_uniq"],
                ]
                ph_cats[ph_id] = [pa["cat_all"], pa["cat_uniq"], pa["cat_c_all"], pa["cat_c_uniq"]]
                ph_cats_a[ph_id] = [pa["cat_a_all"], pa["cat_a_uniq"], pa["cat_c_a_all"], pa["cat_c_a_uniq"]]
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
                "ph": ph_out,
                "cats": ph_cats,
                "cats_a": ph_cats_a,
                "atk_sub": ph_atk_sub,
                "atk_a_sub": ph_atk_a_sub,
                "move_arm": move_arm,
                "b15_all": b15_all,
                "b15_uniq": b15_uniq,
                "b15_c_all": b15_c_all,
                "b15_c_uniq": b15_c_uniq,
                "m_all": m_all,
                "m_uniq": m_uniq,
                "m_alive_all": m_alive_all,
                "m_alive_uniq": m_alive_uniq,
                "m_c_all": m_c_all,
                "m_c_uniq": m_c_uniq,
                "m_c_alive_all": m_c_alive_all,
                "m_c_alive_uniq": m_c_alive_uniq,
                "m_alive_s": m_alive_s,
            })

        result = {
            "match_id": mid,
            "duration_s": dur_s,
            "radiant_team": match.radiant_team_name,
            "dire_team": match.dire_team_name,
            "radiant_win": bool(match.radiant_win),
            "players": players_out,
        }
        tmp_out = PARSED_DIR / f"{mid}.json.tmp"
        tmp_out.write_text(json.dumps(result, separators=(",", ":")))
        tmp_out.replace(out_path)
        return {
            "mid": mid,
            "rad": match.radiant_team_name,
            "dire": match.dire_team_name,
            "dur_m": round(dur_s / 60.0, 1),
            "orders": total_orders,
            "dt": round(time.perf_counter() - t0, 1),
        }
    finally:
        if delete_after:
            if src_path.parent == TMP_DEM_DIR:
                src_path.unlink(missing_ok=True)
            if dem_path is not None and dem_path.parent == TMP_DEM_DIR:
                dem_path.unlink(missing_ok=True)


def main() -> None:
    for stale in TMP_DEM_DIR.glob("*"):
        stale.unlink(missing_ok=True)
    salts = json.loads(SALTS_PATH.read_text())
    ordered = sorted(salts.values(), key=lambda r: (r.get("start_time") or 0, r["match_id"]))
    todo = [r for r in ordered if not (PARSED_DIR / f"{r['match_id']}.json").exists()]
    already = len(ordered) - len(todo)
    print(f"Total DL30 matches: {len(ordered)} | already parsed: {already} | to fetch+parse: {len(todo)}", flush=True)
    if not todo:
        return

    t_start = time.perf_counter()
    failures: dict[str, str] = json.loads(FAILURES_PATH.read_text()) if FAILURES_PATH.exists() else {}
    ready_q: queue.Queue = queue.Queue(maxsize=12)
    dl_q: queue.Queue = queue.Queue()
    for r in todo:
        dl_q.put(r)
    n_dl = min(10, len(todo))
    for _ in range(n_dl):
        dl_q.put(None)
    active = n_dl
    lock = threading.Lock()

    def dl_worker():
        nonlocal active
        try:
            while True:
                item = dl_q.get()
                if item is None:
                    return
                mid = int(item["match_id"])
                url = item.get("replay_url")
                if not url:
                    ready_q.put((mid, None, "missing replay_url"))
                    continue
                try:
                    p = download_bz2(mid, url)
                    ready_q.put((mid, str(p), None))
                except Exception as e:
                    ready_q.put((mid, None, f"download failed: {e}"))
        finally:
            with lock:
                active -= 1
                if active == 0:
                    ready_q.put(None)

    for _ in range(n_dl):
        threading.Thread(target=dl_worker, daemon=True).start()

    done = 0
    pending = {}
    with ProcessPoolExecutor(max_workers=2) as pool:
        eof = False
        while not eof or pending:
            while not eof and len(pending) < 3:
                try:
                    msg = ready_q.get(timeout=0.3 if pending else 2.0)
                except queue.Empty:
                    break
                if msg is None:
                    eof = True
                    break
                mid, p_str, err = msg
                if err or not p_str:
                    done += 1
                    failures[str(mid)] = err or "unknown download error"
                    print(f"[{already + done}/{len(ordered)}] [FAIL-DL] {mid}: {err}", flush=True)
                else:
                    fut = pool.submit(parse_dem_file, mid, p_str, True)
                    pending[fut] = mid
            for fut in [f for f in list(pending) if f.done()]:
                mid = pending.pop(fut)
                done += 1
                try:
                    info = fut.result()
                    failures.pop(str(mid), None)
                    el = time.perf_counter() - t_start
                    eta_m = ((len(todo) - done) * (el / done) / 60.0) if done else 0.0
                    print(f"[{already + done}/{len(ordered)}] [DONE] {mid} ({info.get('rad')} vs {info.get('dire')}, {info.get('dur_m')}m) {info.get('dt')}s | el={el/60:.1f}m | ETA={eta_m:.1f}m", flush=True)
                except Exception as e:
                    failures[str(mid)] = f"parse failed: {e}"
                    print(f"[{already + done}/{len(ordered)}] [FAIL-PARSE] {mid}: {e}", flush=True)
            if pending:
                time.sleep(0.15)

    FAILURES_PATH.write_text(json.dumps(failures, indent=2))
    print(f"BATCH FINISHED in {(time.perf_counter()-t_start)/60:.1f}m | parsed={len(list(PARSED_DIR.glob('*.json')))}/{len(ordered)} | failures={len(failures)}", flush=True)


if __name__ == "__main__":
    main()
