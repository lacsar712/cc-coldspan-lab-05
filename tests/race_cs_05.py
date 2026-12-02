# -*- coding: utf-8 -*-
"""race_cs_05 · CS-F05 争用复现：复绑席与升正席同时升正同一仪号。

用法：
    python tests/race_cs_05.py            # 会先布置夹具，再起两线程同时升正
    python tests/race_cs_05.py --keep     # 保留临时库（打印路径）

判定：formal 计数必须为 1；否则打印「升出多份正式」并退出码 1。
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import threading
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))


def bootstrap(tmp: str, box: str) -> None:
    os.environ["COLDSPAN_DATA"] = tmp
    from db import connect, ensure_db, now_iso

    ensure_db()
    ts = now_iso()
    with connect() as conn:
        conn.execute(
            "INSERT INTO lane_zone(lane_code, zone_name, temp_set_c, status, note, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("L-A2", "A2冷冻廊", -20.0, "启用", "疫苗主廊", ts, ts),
        )
        conn.execute(
            "INSERT INTO intake_lot(lot_no, box_code, lane_code, product_sku, qty, status, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("LOT-RACE", box, "L-A2", "SKU-VAX-9", 120, "正式收货", "seed", ts, ts),
        )
        conn.execute(
            "INSERT INTO logger_bind(box_code, logger_no, status, bound_at, unbound_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (box, "LOG-HU15", "有效", ts, None, "seed", ts, ts),
        )
        conn.execute(
            "INSERT INTO route_seal(seal_no, box_code, route_seg, status, sealed_at, broken_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("SEAL-HU15-BRK", box, "站北→站东", "断封", ts, ts, "seed", ts, ts),
        )
        conn.execute(
            "INSERT INTO rebind_key(box_code, logger_no, seal_no, status, frozen_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (box, "LOG-HU15", "SEAL-HU15-BRK", "齐套", ts, "seed", ts, ts),
        )
        for cert_no, actor in (("RC-RACE-REBIND", "rebind"), ("RC-RACE-UPGRADE", "upgrade")):
            conn.execute(
                "INSERT INTO release_cert(cert_no, box_code, cert_kind, status, issued_at, void_reason, actor, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (cert_no, box, "草案", "草案", None, None, actor, ts, ts),
            )
        conn.commit()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    tmp = tempfile.mkdtemp(prefix="cs05_race_")
    box = "沽冷袋15"
    bootstrap(tmp, box)

    from db import connect
    from services import release_svc

    ids = [x["id"] for x in release_svc.list_items() if x["box_code"] == box]
    if len(ids) != 2:
        print(f"[setup] 期望两份草案，实际 {len(ids)}")
        return 2

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def worker(cert_id: int, who: str) -> None:
        barrier.wait()
        try:
            release_svc.update_status(cert_id, "正式", who)
            with lock:
                outcomes.append(f"{who}:ok")
        except ValueError as e:
            with lock:
                outcomes.append(f"{who}:rejected:{e}")

    threads = [
        threading.Thread(target=worker, args=(ids[0], "rebind")),
        threading.Thread(target=worker, args=(ids[1], "upgrade")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    with connect() as conn:
        formal = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM release_cert WHERE box_code=? AND status='正式'",
                (box,),
            ).fetchone()["c"]
        )

    print(f"[race] db={tmp}")
    print(f"[race] outcomes={outcomes}")
    print(f"[race] formal={formal}")
    if args.keep:
        print(f"[race] 保留库：{tmp}")

    if formal != 1:
        print("[race] FAIL · 升出多份正式")
        return 1
    print("[race] PASS · 同一仪号只升出一份正式")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
