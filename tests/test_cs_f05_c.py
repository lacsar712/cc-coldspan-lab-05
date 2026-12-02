# -*- coding: utf-8 -*-
"""CS-F05 争用：同一仪号被复绑席与升正席同时升正，不得升出两份正式。

场景：沽冷袋15 的断封已复绑（rebind_key 齐套），复绑席与升正席各持一张
草案证，同时请求升正。期望：
  - 只有一张草案被升成正式（或两者都被拒，视闸门而定，但绝不出现两份正式）；
  - 同一 (box_code, logger_no) 的正式证唯一；
  - 旁路账册/审计记录能对账出争用结果。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))


@pytest.fixture()
def box15(tmp_path, monkeypatch):
    monkeypatch.setenv("COLDSPAN_DATA", str(tmp_path))
    from db import ensure_db, connect, now_iso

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
            ("LOT-F05C", "沽冷袋15", "L-A2", "SKU-VAX-9", 120, "正式收货", "seed", ts, ts),
        )
        conn.execute(
            "INSERT INTO logger_bind(box_code, logger_no, status, bound_at, unbound_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("沽冷袋15", "LOG-HU15", "有效", ts, None, "seed", ts, ts),
        )
        conn.execute(
            "INSERT INTO route_seal(seal_no, box_code, route_seg, status, sealed_at, broken_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("SEAL-HU15-BRK", "沽冷袋15", "站北→站东", "断封", ts, ts, "seed", ts, ts),
        )
        # 断封已复绑：齐套键刻进快照表
        conn.execute(
            "INSERT INTO rebind_key(box_code, logger_no, seal_no, status, frozen_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("沽冷袋15", "LOG-HU15", "SEAL-HU15-BRK", "齐套", ts, "seed", ts, ts),
        )
        # 两席各一张草案
        conn.execute(
            "INSERT INTO release_cert(cert_no, box_code, cert_kind, status, issued_at, void_reason, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("RC-HU15-REBIND", "沽冷袋15", "草案", "草案", None, None, "rebind", ts, ts),
        )
        conn.execute(
            "INSERT INTO release_cert(cert_no, box_code, cert_kind, status, issued_at, void_reason, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("RC-HU15-UPGRADE", "沽冷袋15", "草案", "草案", None, None, "upgrade", ts, ts),
        )
        conn.commit()
    return "沽冷袋15"


def _formal_count(box: str) -> int:
    from db import connect

    with connect() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM release_cert WHERE box_code=? AND status='正式'",
                (box,),
            ).fetchone()["c"]
        )


def test_concurrent_upgrade_single_formal(box15):
    from services import release_svc

    drafts = [x for x in release_svc.list_items() if x["box_code"] == box15]
    assert len(drafts) == 2
    ids = [d["id"] for d in drafts]

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def worker(cert_id: int) -> None:
        barrier.wait()
        try:
            release_svc.update_status(cert_id, "正式", "dispatcher")
            with lock:
                outcomes.append("ok")
        except ValueError as e:
            with lock:
                outcomes.append(f"rejected:{e}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert _formal_count(box15) == 1, f"升出多份正式：{outcomes}"
    assert outcomes.count("ok") == 1


def test_instrument_lock_blocks_second_formal(box15):
    """logger_svc 的仪号锁：同一仪号已升正后，第二次升正要被拒。"""
    from services import release_svc, logger_svc

    ids = [x["id"] for x in release_svc.list_items() if x["box_code"] == box15]
    release_svc.update_status(ids[0], "正式", "dispatcher")
    assert logger_svc.formal_logger_lock(box15, "LOG-HU15") is True
    with pytest.raises(ValueError) as ei:
        release_svc.update_status(ids[1], "正式", "dispatcher")
    assert "仪号" in str(ei.value) or "正式" in str(ei.value)
    assert _formal_count(box15) == 1
