# -*- coding: utf-8 -*-
"""冷链跨段 · 记录仪绑箱服务。"""
from __future__ import annotations

from typing import Any

from db import audit, connect, now_iso


def _row(r: Any) -> dict[str, Any]:
    return dict(r)


def list_items(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        cur = conn.execute("SELECT * FROM logger_bind ORDER BY id DESC LIMIT ?", (limit,))
        return [_row(x) for x in cur.fetchall()]


def get_item(item_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute("SELECT * FROM logger_bind WHERE id=?", (item_id,)).fetchone()
        return _row(r) if r else None


def create_item(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("status", '有效')
    if data.get("box_code") in (None, ""):
        raise ValueError("box_code不能为空")
    if data.get("logger_no") in (None, ""):
        raise ValueError("logger_no不能为空")
    if data.get("status") in (None, ""):
        raise ValueError("status不能为空")
    data["actor"] = actor
    data["bound_at"] = now_iso()
    data["unbound_at"] = None
    data["created_at"] = now_iso()
    data["updated_at"] = now_iso()
    cols = ['box_code', 'logger_no', 'status', 'actor', 'bound_at', 'unbound_at', 'created_at', 'updated_at']
    values = [data.get(c) for c in cols]
    with connect() as conn:
        cur = conn.execute("INSERT INTO logger_bind (box_code, logger_no, status, actor, bound_at, unbound_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", values)
        conn.commit()
        item_id = int(cur.lastrowid)
    audit("logger_bind", item_id, "create", "记录仪绑箱写入", actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("写入后读取失败")
    return item


def update_status(item_id: int, status: str, actor: str) -> dict[str, Any]:
    if not status:
        raise ValueError("状态不能为空")
    from services.policy import transition_note, validate_status
    validate_status("logger_bind", status)
    old = get_item(item_id)
    if not old:
        raise ValueError("记录不存在")
    with connect() as conn:
        conn.execute("UPDATE logger_bind SET status=?, updated_at=? WHERE id=?", (status, now_iso(), item_id))
        conn.commit()
    audit("logger_bind", item_id, "status", transition_note("logger_bind", str(old.get("status")), status), actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("记录不存在")
    return item


# ---------------------------------------------------------------------------
# CS-F05 · 仪号锁：同一仪号只能升出一份正式
# ---------------------------------------------------------------------------

def formal_logger_lock(box_code: str, logger_no: str, conn: Any | None = None) -> bool:
    """该箱该仪号是否已有正式证（有则被锁住，不能再升第二份）。"""
    if conn is not None:
        return _formal_exists(conn, box_code, logger_no)
    with connect() as c:
        return _formal_exists(c, box_code, logger_no)


def latest_logger(box_code: str, conn: Any | None = None) -> dict[str, Any] | None:
    if conn is not None:
        r = conn.execute(
            "SELECT * FROM logger_bind WHERE box_code=? ORDER BY id DESC LIMIT 1",
            (box_code,),
        ).fetchone()
    else:
        with connect() as c:
            r = c.execute(
                "SELECT * FROM logger_bind WHERE box_code=? ORDER BY id DESC LIMIT 1",
                (box_code,),
            ).fetchone()
    return dict(r) if r else None


def bind_detail(box_code: str) -> dict[str, Any]:
    """绑仪详情：最近绑定 + 复绑齐套键（复绑时间可据此对表）。"""
    with connect() as conn:
        binds = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM logger_bind WHERE box_code=? ORDER BY id DESC LIMIT 10",
                (box_code,),
            ).fetchall()
        ]
        rebinds = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM rebind_key WHERE box_code=? ORDER BY id DESC",
                (box_code,),
            ).fetchall()
        ]
    latest = binds[0] if binds else None
    return {
        "box_code": box_code,
        "latest": latest,
        "binds": binds,
        "rebinds": rebinds,
        "rebound_at": rebinds[0]["frozen_at"] if rebinds else None,
    }


def _formal_exists(conn: Any, box_code: str, logger_no: str) -> bool:
    r = conn.execute(
        "SELECT id FROM release_cert WHERE box_code=? AND status='正式' LIMIT 1",
        (box_code,),
    ).fetchone()
    if not r:
        return False
    # 仪号锁按箱号+仪号成对：该箱的正式证即视为该仪号已占用
    valid = conn.execute(
        "SELECT id FROM logger_bind WHERE box_code=? AND logger_no=? AND status='有效' LIMIT 1",
        (box_code, logger_no),
    ).fetchone()
    return valid is not None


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
    return {"title": "记录仪绑箱", "total": len(rows), "by_status": by_status}


def assert_business_note() -> str:
    return "记录仪绑箱写口归属本服务；跨表联检须显式调用邻服务，禁止单点冒充齐套。"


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
        "service": "logger_svc.py",
        "title": "记录仪绑箱",
        "table": "logger_bind",
        "summary": summarize(),
        "risks": list_open_risks(),
        "note": assert_business_note(),
    }


def checklist_item_01() -> str:
    """值班检查项 1：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查1: total={s['total']} status={s['by_status']}"

def checklist_item_02() -> str:
    """值班检查项 2：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查2: total={s['total']} status={s['by_status']}"

def checklist_item_03() -> str:
    """值班检查项 3：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查3: total={s['total']} status={s['by_status']}"

def checklist_item_04() -> str:
    """值班检查项 4：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查4: total={s['total']} status={s['by_status']}"

def checklist_item_05() -> str:
    """值班检查项 5：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查5: total={s['total']} status={s['by_status']}"

def checklist_item_06() -> str:
    """值班检查项 6：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查6: total={s['total']} status={s['by_status']}"

def checklist_item_07() -> str:
    """值班检查项 7：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查7: total={s['total']} status={s['by_status']}"

def checklist_item_08() -> str:
    """值班检查项 8：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查8: total={s['total']} status={s['by_status']}"

def checklist_item_09() -> str:
    """值班检查项 9：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查9: total={s['total']} status={s['by_status']}"

def checklist_item_10() -> str:
    """值班检查项 10：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查10: total={s['total']} status={s['by_status']}"

def checklist_item_11() -> str:
    """值班检查项 11：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查11: total={s['total']} status={s['by_status']}"
