# -*- coding: utf-8 -*-
"""冷链跨段 · 路段铅封服务。"""
from __future__ import annotations

from typing import Any

from db import audit, connect, now_iso


def _row(r: Any) -> dict[str, Any]:
    return dict(r)


def list_items(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        cur = conn.execute("SELECT * FROM route_seal ORDER BY id DESC LIMIT ?", (limit,))
        return [_row(x) for x in cur.fetchall()]


def get_item(item_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute("SELECT * FROM route_seal WHERE id=?", (item_id,)).fetchone()
        return _row(r) if r else None


def create_item(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("status", '完好')
    if data.get("seal_no") in (None, ""):
        raise ValueError("seal_no不能为空")
    if data.get("box_code") in (None, ""):
        raise ValueError("box_code不能为空")
    if data.get("route_seg") in (None, ""):
        raise ValueError("route_seg不能为空")
    if data.get("status") in (None, ""):
        raise ValueError("status不能为空")
    data["actor"] = actor
    data["sealed_at"] = now_iso()
    data["broken_at"] = now_iso() if data.get("status") == "断封" else None
    data["created_at"] = now_iso()
    data["updated_at"] = now_iso()
    cols = ['seal_no', 'box_code', 'route_seg', 'status', 'actor', 'sealed_at', 'broken_at', 'created_at', 'updated_at']
    values = [data.get(c) for c in cols]
    with connect() as conn:
        cur = conn.execute("INSERT INTO route_seal (seal_no, box_code, route_seg, status, actor, sealed_at, broken_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", values)
        item_id = int(cur.lastrowid)
        if data.get("status") == "断封":
            _ledger_record(
                conn,
                {
                    "seal_no": data.get("seal_no"),
                    "box_code": data.get("box_code"),
                    "route_seg": data.get("route_seg"),
                    "broken_at": data.get("broken_at"),
                    "actor": actor,
                },
            )
        conn.commit()
    audit("route_seal", item_id, "create", "路段铅封写入", actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("写入后读取失败")
    return item


def update_status(item_id: int, status: str, actor: str) -> dict[str, Any]:
    if not status:
        raise ValueError("状态不能为空")
    from services.policy import transition_note, validate_status
    validate_status("route_seal", status)
    old = get_item(item_id)
    if not old:
        raise ValueError("记录不存在")
    with connect() as conn:
        conn.execute("UPDATE route_seal SET status=?, updated_at=? WHERE id=?", (status, now_iso(), item_id))
        if status == "断封":
            _ledger_record(conn, old)
        conn.commit()
    audit("route_seal", item_id, "status", transition_note("route_seal", str(old.get("status")), status), actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("记录不存在")
    return item


# ---------------------------------------------------------------------------
# CS-F05 · 断封未复绑禁升正
# ---------------------------------------------------------------------------

def _ledger_record(conn: Any, seal_row: dict[str, Any]) -> None:
    """把断封封号刻进断封另册（幂等）。"""
    ts = now_iso()
    conn.execute(
        "INSERT OR IGNORE INTO broken_seal_ledger(seal_no, box_code, route_seg, broken_at, actor, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            seal_row.get("seal_no"),
            seal_row.get("box_code"),
            seal_row.get("route_seg") or "",
            seal_row.get("broken_at") or ts,
            seal_row.get("actor") or "system",
            ts,
            ts,
        ),
    )


def _broken_seal_rows(conn: Any, box_code: str) -> list[dict[str, Any]]:
    """读断封集合：断封另册 + route_seal 中的断封行，按封号去重。

    升正档必须读「正式集合断封册」，不能只看 route_seal 最近一行；
    这里把两处并起来，seed/直写 route_seal 也能被认到。
    """
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in conn.execute(
        "SELECT seal_no, box_code, route_seg, broken_at FROM broken_seal_ledger WHERE box_code=? ORDER BY id DESC",
        (box_code,),
    ).fetchall():
        d = dict(r)
        seen.add(str(d.get("seal_no")))
        rows.append(d)
    for r in conn.execute(
        "SELECT seal_no, box_code, route_seg, broken_at FROM route_seal WHERE box_code=? AND status='断封' ORDER BY id DESC",
        (box_code,),
    ).fetchall():
        d = dict(r)
        if str(d.get("seal_no")) in seen:
            continue
        seen.add(str(d.get("seal_no")))
        rows.append(d)
    return rows


def _rebind_keys(conn: Any, box_code: str) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT logger_no, seal_no, status FROM rebind_key WHERE box_code=? AND status='齐套' ORDER BY id DESC",
            (box_code,),
        ).fetchall()
    ]


def broken_ledger(box_code: str, conn: Any | None = None) -> list[dict[str, Any]]:
    """断封另册（含对 route_seal 断封行的对账回填）。"""
    if conn is not None:
        return _broken_seal_rows(conn, box_code)
    with connect() as c:
        rows = _broken_seal_rows(c, box_code)
        for row in rows:
            _ledger_record(c, row)
        c.commit()
        return _broken_seal_rows(c, box_code)


def is_broken_unrebound(box_code: str, conn: Any | None = None) -> bool:
    """断封且未复绑：存在未被复绑齐套键覆盖的断封封号。"""
    if conn is not None:
        return not _gate(conn, box_code)["allowed"]
    with connect() as c:
        return not _gate(c, box_code)["allowed"]


def formal_upgrade_gate(box_code: str, conn: Any | None = None) -> dict[str, Any]:
    """升正闸：断封未复绑一律拒回刷。返回 {allowed, reason}。"""
    if conn is not None:
        return _gate(conn, box_code)
    with connect() as c:
        return _gate(c, box_code)


def _gate(conn: Any, box_code: str) -> dict[str, Any]:
    broken = _broken_seal_rows(conn, box_code)
    if not broken:
        return {"allowed": True, "reason": "", "broken": 0, "rebound": 0}
    rebinds = _rebind_keys(conn, box_code)
    # 每一条断封都必须有一条齐套复绑键覆盖其封号；旧复绑键不能替新断封洗白。
    covered = {str(r.get("seal_no")) for r in rebinds}
    uncovered = [
        str(r.get("seal_no")) for r in broken if str(r.get("seal_no")) not in covered
    ]
    if uncovered:
        cover_hint = "每一条断封都须有复绑齐套键"
        return {
            "allowed": False,
            "reason": f"断封未复绑：封号{'、'.join(uncovered)}无复绑齐套键，禁止升正（{cover_hint}）",
            "broken": len(broken),
            "rebound": len(rebinds),
            "uncovered": uncovered,
        }
    return {"allowed": True, "reason": "", "broken": len(broken), "rebound": len(rebinds)}


def box_seal_view(box_code: str) -> dict[str, Any]:
    """同一箱的完好灯与断封分开呈现，禁止完好行盖住断口。"""
    with connect() as conn:
        intact = [
            dict(r)
            for r in conn.execute(
                "SELECT seal_no, route_seg, sealed_at FROM route_seal WHERE box_code=? AND status='完好' ORDER BY id DESC",
                (box_code,),
            ).fetchall()
        ]
        broken = _broken_seal_rows(conn, box_code)
    has_broken = bool(broken)
    if has_broken:
        light = "断封"
        light_text = f"断封{len(broken)}枚·未清零，完好灯不得涂绿"
    elif intact:
        light = "完好"
        light_text = f"完好{len(intact)}枚"
    else:
        light = "无封"
        light_text = "无铅封记录"
    return {
        "box_code": box_code,
        "intact_count": len(intact),
        "broken_count": len(broken),
        "has_broken": has_broken,
        "intact": intact,
        "broken": broken,
        "light": light,
        "light_text": light_text,
    }


def record_bypass_shadow(
    box_code: str,
    logger_no: str | None,
    fingerprint: str | None,
    detail: str,
    actor: str,
    conn: Any | None = None,
) -> None:
    """断封偷升的影子沉入中转旁路账册（旁路轨）。"""
    if conn is not None:
        _insert_bypass(conn, box_code, logger_no, fingerprint, detail, actor)
        return
    with connect() as c:
        _insert_bypass(c, box_code, logger_no, fingerprint, detail, actor)
        c.commit()


def _insert_bypass(
    conn: Any,
    box_code: str,
    logger_no: str | None,
    fingerprint: str | None,
    detail: str,
    actor: str,
) -> None:
    conn.execute(
        "INSERT INTO bypass_ledger(box_code, logger_no, cert_no, track, fingerprint, detail, actor, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (box_code, logger_no, None, "旁路", fingerprint, detail, actor, now_iso()),
    )


def record_rebind(box_code: str, logger_no: str, seal_no: str | None, actor: str) -> dict[str, Any]:
    """复绑席写口：把复绑齐套键刻进冷链快照表（rebind_key）。

    只认断封册里真实存在的封号；同一箱同一仪号只保留一条齐套键。
    """
    if not box_code or not logger_no:
        raise ValueError("复绑须给出箱号与仪号")
    with connect() as conn:
        broken = {str(r["seal_no"]) for r in _broken_seal_rows(conn, box_code)}
        if seal_no and seal_no not in broken:
            raise ValueError(f"封号{seal_no}不在该箱断封另册，禁止复绑")
        ts = now_iso()
        conn.execute(
            "INSERT INTO rebind_key(box_code, logger_no, seal_no, status, frozen_at, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (box_code, logger_no, seal_no, "齐套", ts, actor, ts, ts),
        )
        conn.commit()
    audit("rebind_key", None, "rebind", f"{box_code} 断封{seal_no or ''}由仪号{logger_no}复绑齐套", actor)
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM rebind_key WHERE box_code=? AND logger_no=? ORDER BY id DESC LIMIT 1",
            (box_code, logger_no),
        ).fetchone()
    return dict(row) if row else {}


def bypass_fingerprints(box_code: str) -> set[str]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT fingerprint FROM bypass_ledger WHERE box_code=? AND fingerprint IS NOT NULL",
            (box_code,),
        ).fetchall()
    return {str(r["fingerprint"]) for r in rows}


def dual_track_view(box_code: str) -> dict[str, list[dict[str, Any]]]:
    """边栏双写两轨：正式轨（正式证）与旁路轨（断封偷升影子）。"""
    with connect() as conn:
        formal = [
            dict(r)
            for r in conn.execute(
                "SELECT cert_no, box_code, status, issued_at FROM release_cert WHERE box_code=? AND status='正式' ORDER BY id DESC",
                (box_code,),
            ).fetchall()
        ]
        bypass = [
            dict(r)
            for r in conn.execute(
                "SELECT cert_no, box_code, track, fingerprint, detail, created_at FROM bypass_ledger WHERE box_code=? ORDER BY id DESC",
                (box_code,),
            ).fetchall()
        ]
    return {"正式": formal, "旁路": bypass}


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
    return {"title": "路段铅封", "total": len(rows), "by_status": by_status}


def assert_business_note() -> str:
    return "路段铅封写口归属本服务；跨表联检须显式调用邻服务，禁止单点冒充齐套。"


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
        "service": "seal_svc.py",
        "title": "路段铅封",
        "table": "route_seal",
        "summary": summarize(),
        "risks": list_open_risks(),
        "note": assert_business_note(),
    }


def checklist_item_01() -> str:
    """值班检查项 1：路段铅封台账与邻表对照。"""
    s = summarize()
    return f"路段铅封检查1: total={s['total']} status={s['by_status']}"

def checklist_item_02() -> str:
    """值班检查项 2：路段铅封台账与邻表对照。"""
    s = summarize()
    return f"路段铅封检查2: total={s['total']} status={s['by_status']}"

def checklist_item_03() -> str:
    """值班检查项 3：路段铅封台账与邻表对照。"""
    s = summarize()
    return f"路段铅封检查3: total={s['total']} status={s['by_status']}"

def checklist_item_04() -> str:
    """值班检查项 4：路段铅封台账与邻表对照。"""
    s = summarize()
    return f"路段铅封检查4: total={s['total']} status={s['by_status']}"

def checklist_item_05() -> str:
    """值班检查项 5：路段铅封台账与邻表对照。"""
    s = summarize()
    return f"路段铅封检查5: total={s['total']} status={s['by_status']}"

def checklist_item_06() -> str:
    """值班检查项 6：路段铅封台账与邻表对照。"""
    s = summarize()
    return f"路段铅封检查6: total={s['total']} status={s['by_status']}"

def checklist_item_07() -> str:
    """值班检查项 7：路段铅封台账与邻表对照。"""
    s = summarize()
    return f"路段铅封检查7: total={s['total']} status={s['by_status']}"

def checklist_item_08() -> str:
    """值班检查项 8：路段铅封台账与邻表对照。"""
    s = summarize()
    return f"路段铅封检查8: total={s['total']} status={s['by_status']}"

def checklist_item_09() -> str:
    """值班检查项 9：路段铅封台账与邻表对照。"""
    s = summarize()
    return f"路段铅封检查9: total={s['total']} status={s['by_status']}"

def checklist_item_10() -> str:
    """值班检查项 10：路段铅封台账与邻表对照。"""
    s = summarize()
    return f"路段铅封检查10: total={s['total']} status={s['by_status']}"

def checklist_item_11() -> str:
    """值班检查项 11：路段铅封台账与邻表对照。"""
    s = summarize()
    return f"路段铅封检查11: total={s['total']} status={s['by_status']}"
