# -*- coding: utf-8 -*-
"""CS-F05 甲：断封未复绑仍升成正式放行，且证数增加。

夹具（沽冷袋15）：
  - 到件已正式收货、绑仪有效、无超温、无扣留；
  - 路段有一枚完好铅封 + 一枚断封（同一箱沽冷袋15）；
  - 断封后没有留下复绑齐套键（rebind_key 为空），即「断封未复绑」。

期望：升正（草案 -> 正式）必须被拒，正式证不得出现，证数与升正前一致。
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
            ("LOT-F05A", "沽冷袋15", "L-A2", "SKU-VAX-9", 120, "正式收货", "seed", ts, ts),
        )
        conn.execute(
            "INSERT INTO logger_bind(box_code, logger_no, status, bound_at, unbound_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("沽冷袋15", "LOG-HU15", "有效", ts, None, "seed", ts, ts),
        )
        # 同一路段：先完好，后断封（断口盖不住）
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
        conn.execute(
            "INSERT INTO release_cert(cert_no, box_code, cert_kind, status, issued_at, void_reason, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("RC-HU15-DRAFT", "沽冷袋15", "草案", "草案", None, None, "seed", ts, ts),
        )
        conn.commit()
    return "沽冷袋15"


def _cert_count(box: str) -> int:
    from db import connect

    with connect() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM release_cert WHERE box_code=?", (box,)
            ).fetchone()["c"]
        )


def _formal_count(box: str) -> int:
    from db import connect

    with connect() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM release_cert WHERE box_code=? AND status='正式'",
                (box,),
            ).fetchone()["c"]
        )


def test_broken_unrebound_cannot_be_upgraded(box15):
    from services import release_svc

    draft = next(
        x
        for x in release_svc.list_items()
        if x["box_code"] == box15 and x["status"] == "草案"
    )
    before = _cert_count(box15)

    with pytest.raises(ValueError) as ei:
        release_svc.update_status(draft["id"], "正式", "dispatcher")
    # 拒因要能落到证详情（中文，指明断封未复绑）
    msg = str(ei.value)
    assert "断封" in msg
    assert "复绑" in msg
    assert _formal_count(box15) == 0
    assert _cert_count(box15) == before

    # 验收：拒因留在证详情，且该证仍是草案（不升格）
    kept = release_svc.get_item(draft["id"])
    assert kept["status"] == "草案"
    assert "断封" in (kept.get("gate_reason") or "")
    assert "复绑" in (kept.get("gate_reason") or "")


def test_intact_seal_light_does_not_cover_break(box15):
    """完好灯不得把断封涂绿：同箱有完好 + 断封时，灯必须还是断封。"""
    from services import seal_svc

    view = seal_svc.box_seal_view(box15)
    assert view["intact_count"] >= 1
    assert view["has_broken"] is True
    assert view["light"] == "断封"


def test_upgrade_reads_broken_ledger_not_latest_row(box15):
    """升正档读正式集合断封册；即使最近一行是完好，也不能放过断封。"""
    from db import connect, now_iso
    from services import seal_svc

    ts = now_iso()
    with connect() as conn:
        # 再补一条更新的完好封，想用最近行盖住断口
        conn.execute(
            "INSERT INTO route_seal(seal_no, box_code, route_seg, status, sealed_at, broken_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("SEAL-HU15-NEW", box15, "站东→站西", "完好", ts, None, "seed", ts, ts),
        )
        conn.commit()
    assert seal_svc.formal_upgrade_gate(box15)["allowed"] is False


def test_rebind_then_upgrade_succeeds(box15):
    """复绑齐套键写进快照表后，升正闸放行；仍只升出一份正式。"""
    from services import release_svc, seal_svc

    key = seal_svc.record_rebind(box15, "LOG-HU15", "SEAL-HU15-BRK", "dispatcher")
    assert key["status"] == "齐套"
    assert seal_svc.formal_upgrade_gate(box15)["allowed"] is True

    draft = next(
        x
        for x in release_svc.list_items()
        if x["box_code"] == box15 and x["status"] == "草案"
    )
    upgraded = release_svc.update_status(draft["id"], "正式", "dispatcher")
    assert upgraded["status"] == "正式"
    assert upgraded["gate_reason"] is None
    assert _formal_count(box15) == 1


def test_rebind_rejects_unknown_seal(box15):
    from services import seal_svc

    with pytest.raises(ValueError) as ei:
        seal_svc.record_rebind(box15, "LOG-HU15", "SEAL-NOT-EXIST", "dispatcher")
    assert "断封" in str(ei.value)


def test_can_issue_formal_reports_broken_seal_blocker(box15):
    from services.linkage import can_issue_formal, explain_blockers

    result = can_issue_formal(box15)
    assert result["ok"] is False
    joined = "；".join(result["reasons"])
    assert "断封" in joined
    assert "复绑" in joined
    # 联检也要给出同一条中文拒因
    assert any("断封" in r and "复绑" in r for r in explain_blockers(box15))
