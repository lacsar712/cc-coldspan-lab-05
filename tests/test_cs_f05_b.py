# -*- coding: utf-8 -*-
"""CS-F05 乙：完好灯不得把断封涂绿。

夹具：同一箱沽冷袋15 同时有一条完好铅封与一条断封。
期望：
  - 升正档（正式集合断封册）读到断封，判定不可升正；
  - 列表/状态灯把「完好」与「断封」分开，不得以完好行覆盖断封行；
  - 边栏双写两轨能读出旁路轨的断封影子。
"""
from __future__ import annotations

import sys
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
            ("LOT-F05B", "沽冷袋15", "L-A2", "SKU-VAX-9", 120, "正式收货", "seed", ts, ts),
        )
        conn.execute(
            "INSERT INTO logger_bind(box_code, logger_no, status, bound_at, unbound_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("沽冷袋15", "LOG-HU15", "有效", ts, None, "seed", ts, ts),
        )
        conn.execute(
            "INSERT INTO route_seal(seal_no, box_code, route_seg, status, sealed_at, broken_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("SEAL-HU15-OK", "沽冷袋15", "仓A→站北", "完好", ts, None, "seed", ts, ts),
        )
        conn.execute(
            "INSERT INTO route_seal(seal_no, box_code, route_seg, status, sealed_at, broken_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("SEAL-HU15-BRK", "沽冷袋15", "站北→站东", "断封", ts, ts, "seed", ts, ts),
        )
        conn.commit()
    return "沽冷袋15"


def test_seal_view_splits_intact_and_broken(box15):
    from services import seal_svc

    view = seal_svc.box_seal_view(box15)
    assert view["has_broken"] is True
    assert view["intact_count"] == 1
    assert view["broken_count"] == 1
    # 两轨分开呈现，不能用完好灯盖住断口
    assert view["light"] != "完好"
    assert "断封" in view["light_text"]


def test_upgrade_reads_formal_broken_ledger(box15):
    from services import seal_svc

    # 断封另册：升正档只读本册，不能只看 route_seal 的最近一行
    ledger = seal_svc.broken_ledger(box15)
    assert any(r["seal_no"] == "SEAL-HU15-BRK" for r in ledger)

    gate = seal_svc.formal_upgrade_gate(box15)
    assert gate["allowed"] is False
    assert "断封" in gate["reason"]
    assert "复绑" in gate["reason"]


def test_sidebar_dual_track(box15):
    from services import seal_svc

    # 断封偷升的影子进旁路账册；边栏要能双写两轨
    seal_svc.record_bypass_shadow(
        box_code=box15,
        logger_no="LOG-HU15",
        fingerprint="fp-hu15",
        detail="断封未复绑，影子沉入旁路",
        actor="tester",
    )
    tracks = seal_svc.dual_track_view(box15)
    assert set(tracks.keys()) >= {"正式", "旁路"}
    assert any(r["fingerprint"] == "fp-hu15" for r in tracks["旁路"])


def test_old_rebind_key_cannot_cover_new_break(box15):
    """旧复绑键不能替新断封洗白：新断封同样要复绑。"""
    from db import connect, now_iso
    from services import seal_svc

    # 先给已有断封复绑，闸门放行
    seal_svc.record_rebind(box15, "LOG-HU15", "SEAL-HU15-BRK", "dispatcher")
    assert seal_svc.formal_upgrade_gate(box15)["allowed"] is True

    ts = now_iso()
    with connect() as conn:
        conn.execute(
            "INSERT INTO route_seal(seal_no, box_code, route_seg, status, sealed_at, broken_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("SEAL-HU15-BRK2", box15, "站东→站西", "断封", ts, ts, "seed", ts, ts),
        )
        conn.commit()

    gate = seal_svc.formal_upgrade_gate(box15)
    assert gate["allowed"] is False
    assert "SEAL-HU15-BRK2" in gate["reason"]
