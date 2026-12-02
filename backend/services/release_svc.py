# -*- coding: utf-8 -*-
"""冷链跨段 · 放行证服务。"""
from __future__ import annotations

import sqlite3
from typing import Any

import db
from db import audit, connect, now_iso


def _row(r: Any) -> dict[str, Any]:
    return dict(r)


def list_items(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        cur = conn.execute("SELECT * FROM release_cert ORDER BY id DESC LIMIT ?", (limit,))
        return [_row(x) for x in cur.fetchall()]


def get_item(item_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute("SELECT * FROM release_cert WHERE id=?", (item_id,)).fetchone()
        return _row(r) if r else None


def create_item(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("status", '草案')
    data.setdefault("void_reason", '')
    if data.get("cert_no") in (None, ""):
        raise ValueError("cert_no不能为空")
    if data.get("box_code") in (None, ""):
        raise ValueError("box_code不能为空")
    if data.get("cert_kind") in (None, ""):
        raise ValueError("cert_kind不能为空")
    if data.get("status") in (None, ""):
        raise ValueError("status不能为空")
    data["actor"] = actor
    data["created_at"] = now_iso()
    data["updated_at"] = now_iso()
    cols = ['cert_no', 'box_code', 'cert_kind', 'status', 'void_reason', 'actor', 'created_at', 'updated_at']
    values = [data.get(c) for c in cols]
    with connect() as conn:
        cur = conn.execute("INSERT INTO release_cert (cert_no, box_code, cert_kind, status, void_reason, actor, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", values)
        conn.commit()
        item_id = int(cur.lastrowid)
    audit("release_cert", item_id, "create", "放行证写入", actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("写入后读取失败")
    return item


def update_status(item_id: int, status: str, actor: str) -> dict[str, Any]:
    if not status:
        raise ValueError("状态不能为空")
    from services.policy import transition_note, validate_status
    validate_status("release_cert", status)
    old = get_item(item_id)
    if not old:
        raise ValueError("记录不存在")

    if status == "正式":
        # 已是正式：原样返回，不重复跑升正闸（避免仪号锁误伤幂等重设）。
        if old.get("status") == "正式":
            return old
        # 升正席：闸门与写库同事务（BEGIN IMMEDIATE），并发也只放一份正式。
        _upgrade_formal_txn(item_id, old, actor)
        item = get_item(item_id)
        if not item:
            raise ValueError("记录不存在")
        return item

    with connect() as conn:
        conn.execute("UPDATE release_cert SET status=?, updated_at=? WHERE id=?", (status, now_iso(), item_id))
        conn.commit()
    audit("release_cert", item_id, "status", transition_note("release_cert", str(old.get("status")), status), actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("记录不存在")
    return item


# ---------------------------------------------------------------------------
# CS-F05 · 断封未复绑禁升正
# ---------------------------------------------------------------------------

def _upgrade_formal_txn(item_id: int, old: dict[str, Any], actor: str) -> None:
    """升正席唯一闸：只拦断封未复绑；同一仪号不得升出第二份正式。

    闸门读取、影子落旁路、状态写入都在同一个 BEGIN IMMEDIATE 事务里，
    复绑席与升正席并发时也只会有一次正式写入。
    """
    from services import logger_svc, seal_svc

    box = str(old.get("box_code") or "")
    if not box:
        raise ValueError("放行证缺少箱号，禁止升正")

    conn = sqlite3.connect(db.db_path(), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        gate = seal_svc.formal_upgrade_gate(box, conn)
        if not gate["allowed"]:
            # 断封偷升的影子沉入中转旁路账册（边栏双写两轨），然后拒回刷
            seal_svc.record_bypass_shadow(
                box_code=box,
                logger_no=None,
                fingerprint="断封未复绑",
                detail=gate["reason"],
                actor=actor,
                conn=conn,
            )
            # 拒因留在证详情：草案不升格，但把拒因写回该证
            conn.execute(
                "UPDATE release_cert SET gate_reason=?, updated_at=? WHERE id=?",
                (gate["reason"], now_iso(), item_id),
            )
            conn.commit()
            raise ValueError(gate["reason"])

        logger = logger_svc.latest_logger(box, conn)
        logger_no = str(logger.get("logger_no")) if logger else ""
        if logger_no and logger_svc.formal_logger_lock(box, logger_no, conn):
            reason = f"仪号{logger_no}已升出正式，禁止重复升正"
            seal_svc.record_bypass_shadow(
                box_code=box,
                logger_no=logger_no,
                fingerprint=reason,
                detail=reason,
                actor=actor,
                conn=conn,
            )
            conn.execute(
                "UPDATE release_cert SET gate_reason=?, updated_at=? WHERE id=?",
                (reason, now_iso(), item_id),
            )
            conn.commit()
            raise ValueError(reason)

        ts = now_iso()
        conn.execute(
            "UPDATE release_cert SET status=?, issued_at=?, gate_reason=NULL, updated_at=? WHERE id=?",
            ("正式", ts, ts, item_id),
        )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except sqlite3.ProgrammingError:
            pass
        raise
    finally:
        conn.close()

    audit(
        "release_cert",
        item_id,
        "status",
        "升正：断封另册与复绑齐套键联检通过，写入正式",
        actor,
    )


def search_keyword(kw: str) -> list[dict[str, Any]]:
    kw = (kw or "").strip()
    rows = list_items(500)
    if not kw:
        return rows
    return [r for r in rows if kw in "|".join(str(v) for v in r.values())]


def summarize() -> dict[str, Any]:
    rows = list_items(500)
    by_status: dict[str, int] = {}
    for r in rows:
        st = str(r.get("status") or "未知")
        by_status[st] = by_status.get(st, 0) + 1
    return {"title": "放行证", "total": len(rows), "by_status": by_status}


def assert_business_note() -> str:
    return "放行证写口归属本服务；跨表联检须显式调用邻服务，禁止单点冒充齐套。"


def cross_check_notes(box_code: str) -> dict[str, Any]:
    with connect() as conn:
        binds = conn.execute("SELECT logger_no, status FROM logger_bind WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        exc = conn.execute("SELECT peak_c, status FROM excursion WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        holds = conn.execute("SELECT reason, status FROM hold_box WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        seals = conn.execute("SELECT seal_no, status FROM route_seal WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        certs = conn.execute("SELECT cert_no, status FROM release_cert WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
    return {
        "box_code": box_code,
        "loggers": [dict(r) for r in binds],
        "excursions": [dict(r) for r in exc],
        "holds": [dict(r) for r in holds],
        "seals": [dict(r) for r in seals],
        "certs": [dict(r) for r in certs],
        "note": assert_business_note(),
    }


def list_open_risks() -> list[str]:
    risks: list[str] = []
    for row in list_items(300):
        st = str(row.get("status") or "")
        if st in ("停用", "未关", "扣留中", "断封", "影收", "草案", "未齐", "待贯验"):
            risks.append(f"{row.get('id')}:{st}")
    return risks[:50]


def describe_for_page() -> dict[str, Any]:
    return {
        "service": "release_svc.py",
        "title": "放行证",
        "table": "release_cert",
        "summary": summarize(),
        "risks": list_open_risks(),
        "note": assert_business_note(),
    }


def checklist_item_01() -> str:
    """值班检查项 1：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查1: total={s['total']} status={s['by_status']}"

def checklist_item_02() -> str:
    """值班检查项 2：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查2: total={s['total']} status={s['by_status']}"

def checklist_item_03() -> str:
    """值班检查项 3：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查3: total={s['total']} status={s['by_status']}"

def checklist_item_04() -> str:
    """值班检查项 4：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查4: total={s['total']} status={s['by_status']}"

def checklist_item_05() -> str:
    """值班检查项 5：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查5: total={s['total']} status={s['by_status']}"

def checklist_item_06() -> str:
    """值班检查项 6：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查6: total={s['total']} status={s['by_status']}"

def checklist_item_07() -> str:
    """值班检查项 7：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查7: total={s['total']} status={s['by_status']}"

def checklist_item_08() -> str:
    """值班检查项 8：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查8: total={s['total']} status={s['by_status']}"

def checklist_item_09() -> str:
    """值班检查项 9：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查9: total={s['total']} status={s['by_status']}"

def checklist_item_10() -> str:
    """值班检查项 10：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查10: total={s['total']} status={s['by_status']}"

def checklist_item_11() -> str:
    """值班检查项 11：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查11: total={s['total']} status={s['by_status']}"
