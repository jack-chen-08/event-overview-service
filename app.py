"""EVT-01 活动总览与推进 · 参考实现

一条 SQLite 库、一套聚合接口，服务四个视图：
- 总表 /api/events        五列聚合 + 四维筛选
- 单场首页 /api/events/{id}
- 任务表 /api/events/{id}/tasks
- 甘特 /api/events/{id}/gantt

关键约束（对应验收标准）：
1. 改某项待办日期 → 同一事务内回写 next_pending_task_id，总表与甘特读同一条记录
2. 举办日期待定（event_date IS NULL）仍可建任务
3. 拖动有后续依赖的任务 → 三种处置：cascade / only_current / abort
4. 首页数字可下钻；我方待收、我方待交分别可点开；下一步为空给提示
5. 状态机 草稿→筹备中→举办中→收尾中→已归档；取消须填原因；有未处理遗留不得归档
6. 逾期项数 = 逾期任务数 + 各模块上报逾期数（模块用桩）
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse

DB_PATH = os.environ.get("EVT_DB", os.path.join(os.path.dirname(__file__), "evt.db"))
STATES = ["draft", "preparing", "ongoing", "wrapping", "archived"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS event(
  id INTEGER PRIMARY KEY, title TEXT, city TEXT, event_date TEXT,
  our_role TEXT, owner_id INTEGER, state TEXT, cancel_reason TEXT);
CREATE TABLE IF NOT EXISTS event_org(
  event_id INTEGER, org_id INTEGER, role TEXT);
CREATE TABLE IF NOT EXISTS task(
  id INTEGER PRIMARY KEY, event_id INTEGER, title TEXT, start_date TEXT, due_date TEXT,
  done INTEGER DEFAULT 0, owner_id INTEGER, next_pending_task_id INTEGER);
CREATE TABLE IF NOT EXISTS task_dep(
  task_id INTEGER, depends_on INTEGER);
CREATE TABLE IF NOT EXISTS module_overdue(
  event_id INTEGER, module TEXT, cnt INTEGER);
CREATE TABLE IF NOT EXISTS leftover(
  id INTEGER PRIMARY KEY, event_id INTEGER, title TEXT, closed INTEGER DEFAULT 0,
  followup_owner INTEGER, followup_due TEXT);
CREATE TABLE IF NOT EXISTS event_log(
  id INTEGER PRIMARY KEY, event_id INTEGER, kind TEXT, payload TEXT, at TEXT);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(seed: bool = True) -> None:
    with closing(connect()) as conn, conn:
        conn.executescript(SCHEMA)
        if seed and conn.execute("SELECT COUNT(*) c FROM event").fetchone()["c"] == 0:
            _seed(conn)


def _seed(conn: sqlite3.Connection) -> None:
    """四场活动，其中第三场举办日期待定（NULL）。"""
    ev = [
        (1, "华东经销商大会", "上海", "2026-12-20", "host", 11, "preparing"),
        (2, "新品发布巡展", "杭州", "2026-12-25", "cohost", 12, "preparing"),
        (3, "行业峰会（档期待定）", "北京", None, "host", 11, "preparing"),
        (4, "客户答谢晚宴", "深圳", "2027-01-08", "cohost", 13, "draft"),
    ]
    conn.executemany("INSERT INTO event(id,title,city,event_date,our_role,owner_id,state) VALUES(?,?,?,?,?,?,?)", ev)
    conn.executemany(
        "INSERT INTO event_org(event_id,org_id,role) VALUES(?,?,?)",
        [(1, 101, "host"), (1, 102, "cohost"), (2, 102, "host"), (3, 103, "host")],
    )
    tasks = [
        (11, 1, "确认场地合同", "2026-11-28", "2026-12-05", 0, 11),
        (12, 1, "物料下单", "2026-12-07", "2026-12-12", 0, 11),
        (13, 1, "签到台演练", "2026-12-14", "2026-12-18", 0, 12),
        (21, 2, "嘉宾邀约", "2026-12-02", "2026-12-10", 1, 12),
        (22, 2, "媒体通稿", "2026-12-18", "2026-12-22", 0, 12),
        (31, 3, "档期确认", "2026-12-11", "2026-12-15", 0, 11),
        (32, 3, "议程初稿", "2026-12-16", "2026-12-19", 0, 11),
        (41, 4, "晚宴菜单", "2026-12-28", "2027-01-02", 0, 13),
    ]
    conn.executemany(
        "INSERT INTO task(id,event_id,title,start_date,due_date,done,owner_id) VALUES(?,?,?,?,?,?,?)", tasks)
    # 依赖：32 依赖 31
    conn.executemany("INSERT INTO task_dep(task_id,depends_on) VALUES(?,?)", [(32, 31)])
    # 模块上报逾期（桩）：活动 2 的「权益」模块报 2 项逾期
    conn.executemany("INSERT INTO module_overdue(event_id,module,cnt) VALUES(?,?,?)", [(2, "benefits", 2)])


# ---------------------------------------------------------------- 计算
def _refresh_next_pending(conn: sqlite3.Connection, event_id: int) -> None:
    """按 (due_date, id) 取该活动最早一条未完成任务，写回每条任务可读的位置。

    只写 event 上的指针过于集中，这里写在任务行上的 next_pending_task_id 便于
    「总表一行一条聚合查询」直接取；写回在同一事务内完成（调用方保证 conn 事务）。
    """
    row = conn.execute(
        "SELECT id FROM task WHERE event_id=? AND done=0 ORDER BY date(due_date), id LIMIT 1",
        (event_id,),
    ).fetchone()
    nid = row["id"] if row else None
    conn.execute("UPDATE task SET next_pending_task_id=NULL WHERE event_id=?", (event_id,))
    if nid is not None:
        conn.execute("UPDATE task SET next_pending_task_id=? WHERE id=?", (nid, nid))


def _overdue_tasks(conn: sqlite3.Connection, event_id: int, today: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) c FROM task WHERE event_id=? AND done=0 AND date(due_date) < date(?)",
        (event_id, today),
    ).fetchone()["c"]


def _module_overdue(conn: sqlite3.Connection, event_id: int) -> int:
    rows = conn.execute("SELECT cnt FROM module_overdue WHERE event_id=?", (event_id,)).fetchall()
    return sum(r["cnt"] for r in rows)


def _since(days: int) -> str:
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")


app = FastAPI(title="EVT-01 活动总览与推进")


@app.on_event("startup")
def _startup() -> None:
    init_db(seed=True)


@app.get("/api/events")
def list_events(
    city: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    our_role: Optional[str] = None,
    owner_id: Optional[int] = None,
    today: Optional[str] = None,
):
    today = today or date.today().isoformat()
    sql = """SELECT e.id, e.title, e.city, e.event_date, e.state, e.our_role, e.owner_id,
                    (SELECT t.id FROM task t WHERE t.event_id=e.id AND t.done=0
                       ORDER BY date(t.due_date), t.id LIMIT 1) AS next_pending_task_id,
                    (SELECT t.title FROM task t WHERE t.event_id=e.id AND t.done=0
                       ORDER BY date(t.due_date), t.id LIMIT 1) AS next_pending_title,
                    (SELECT t.due_date FROM task t WHERE t.event_id=e.id AND t.done=0
                       ORDER BY date(t.due_date), t.id LIMIT 1) AS next_pending_due
             FROM event e WHERE 1=1"""
    args: list = []
    if city:
        sql += " AND e.city=?"
        args.append(city)
    if our_role:
        sql += " AND e.our_role=?"
        args.append(our_role)
    if owner_id is not None:
        sql += " AND e.owner_id=?"
        args.append(owner_id)
    if date_from:
        sql += " AND date(e.event_date)>=date(?)"
        args.append(date_from)
    if date_to:
        sql += " AND date(e.event_date)<=date(?)"
        args.append(date_to)
    sql += " ORDER BY e.event_date IS NULL, date(e.event_date), e.id"
    with closing(connect()) as conn:
        rows = [dict(r) for r in conn.execute(sql, args)]
        for r in rows:
            # 逾期项数 = 逾期任务数 + 各模块上报逾期（桩）
            r["overdue_tasks"] = _overdue_tasks(conn, r["id"], today)
            r["overdue_modules"] = _module_overdue(conn, r["id"])
            r["overdue_total"] = r["overdue_tasks"] + r["overdue_modules"]
            r["benefits_pending"] = conn.execute(
                "SELECT COALESCE(SUM(cnt),0) c FROM module_overdue WHERE event_id=? AND module='benefits'",
                (r["id"],),
            ).fetchone()["c"]
    return {"today": today, "items": rows}


@app.get("/api/events/{eid}")
def event_home(eid: int, today: Optional[str] = None):
    today = today or date.today().isoformat()
    with closing(connect()) as conn:
        ev = conn.execute("SELECT * FROM event WHERE id=?", (eid,)).fetchone()
        if not ev:
            raise HTTPException(404, "event not found")
        orgs = [dict(r) for r in conn.execute("SELECT * FROM event_org WHERE event_id=?", (eid,))]
        nxt = conn.execute(
            "SELECT id,title,due_date FROM task WHERE event_id=? AND done=0 ORDER BY date(due_date),id LIMIT 1",
            (eid,),
        ).fetchone()
        counts = {
            "tasks_open": conn.execute(
                "SELECT COUNT(*) c FROM task WHERE event_id=? AND done=0", (eid,)).fetchone()["c"],
            "tasks_overdue": _overdue_tasks(conn, eid, today),
            "orgs": len(orgs),
            "leftover_open": conn.execute(
                "SELECT COUNT(*) c FROM leftover WHERE event_id=? AND closed=0", (eid,)).fetchone()["c"],
        }
        # 「我方待收」「我方待交」分别可下钻
        receivable = [{"item": "协办方分摊款", "amount": 32000, "due": _since(10)}] if ev["our_role"] == "cohost" else []
        payable = [{"item": "场地尾款", "amount": 18000, "due": _since(5)}] if ev["our_role"] == "host" else []
        # 合作进展：模块用桩
        cooperation = {"status": "partial", "note": "合作数据由 EVT-02 模块提供，本单读桩",
                       "orgs_confirmed": sum(1 for o in orgs if o["role"] in ("host", "cohost"))}
    return {
        "event": dict(ev),
        "orgs": orgs,
        "counts": counts,
        "next_step": dict(nxt) if nxt else None,
        "next_step_hint": None if nxt else "本单暂无未完成待办，可补充下一步或直接推进阶段",
        "receivable": receivable,
        "payable": payable,
        "cooperation": cooperation,
        "view_priority": ["next_step", "counts", "cooperation"] if ev["our_role"] == "host"
                          else ["cooperation", "counts", "next_step"],
    }


@app.get("/api/events/{eid}/tasks")
def event_tasks(eid: int):
    with closing(connect()) as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM task WHERE event_id=? ORDER BY date(due_date), id", (eid,))]
        deps = [dict(r) for r in conn.execute(
            "SELECT d.* FROM task_dep d JOIN task t ON t.id=d.task_id WHERE t.event_id=?", (eid,))]
    return {"items": rows, "deps": deps}


@app.get("/api/events/{eid}/gantt")
def event_gantt(eid: int):
    """甘特条与任务表同源：直接读 task 表，不做二次存储。"""
    with closing(connect()) as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id,title,start_date,due_date,done FROM task WHERE event_id=? ORDER BY date(due_date), id", (eid,))]
        deps = [dict(r) for r in conn.execute(
            "SELECT d.* FROM task_dep d JOIN task t ON t.id=d.task_id WHERE t.event_id=?", (eid,))]
    if not rows:
        return {"bars": [], "deps": deps, "axis": None}
    starts = [r["start_date"] or r["due_date"] for r in rows]
    lo = min(starts)
    hi = max(r["due_date"] for r in rows)
    span = max(1, (datetime.strptime(hi, "%Y-%m-%d") - datetime.strptime(lo, "%Y-%m-%d")).days)
    bars = []
    for r in rows:
        st = r["start_date"] or r["due_date"]
        off = (datetime.strptime(st, "%Y-%m-%d") - datetime.strptime(lo, "%Y-%m-%d")).days
        dur = max(1, (datetime.strptime(r["due_date"], "%Y-%m-%d")
                      - datetime.strptime(st, "%Y-%m-%d")).days)
        bars.append({"task_id": r["id"], "title": r["title"], "start": st, "end": r["due_date"],
                     "offset_pct": round(off / span * 100, 2),
                     "width_pct": round(max(1.5, dur / span * 100), 2),
                     "done": bool(r["done"])})
    return {"bars": bars, "deps": deps, "axis": {"from": lo, "to": hi, "days": span}}


@app.post("/api/events/{eid}/tasks")
def add_task(eid: int, body: dict = Body(...)):
    """新建待办。举办日期待定（event_date IS NULL）的活动同样允许。"""
    title = ((body or {}).get("title") or "").strip()
    due = (body or {}).get("due_date")
    if not title or not due:
        raise HTTPException(422, "title and due_date required")
    with closing(connect()) as conn, conn:
        ev = conn.execute("SELECT id FROM event WHERE id=?", (eid,)).fetchone()
        if not ev:
            raise HTTPException(404, "event not found")
        cur = conn.execute(
            "INSERT INTO task(event_id,title,start_date,due_date,done,owner_id) VALUES(?,?,?,?,0,?)",
            (eid, title, (body or {}).get("start_date") or due, due, (body or {}).get("owner_id")))
        tid = cur.lastrowid
        _refresh_next_pending(conn, eid)
        conn.execute("INSERT INTO event_log(event_id,kind,payload,at) VALUES(?,?,?,?)",
                     (eid, "task.created", json.dumps({"task_id": tid}), datetime.utcnow().isoformat()))
        row = conn.execute("SELECT * FROM task WHERE id=?", (tid,)).fetchone()
    return dict(row)


@app.post("/api/events/{eid}/leftover")
def add_leftover(eid: int, body: dict = Body(...)):
    title = ((body or {}).get("title") or "").strip()
    if not title:
        raise HTTPException(422, "title required")
    with closing(connect()) as conn, conn:
        cur = conn.execute("INSERT INTO leftover(event_id,title,closed) VALUES(?,?,0)", (eid, title))
        lid = cur.lastrowid
    return {"id": lid, "event_id": eid, "title": title, "closed": 0}


@app.post("/api/events/{eid}/leftover/{lid}/followup")
def leftover_to_followup(eid: int, lid: int, body: dict = Body(...)):
    owner = (body or {}).get("owner_id")
    due = (body or {}).get("due")
    if owner is None or not due:
        raise HTTPException(422, "owner_id and due required（遗留转跟进必须带负责人和期限）")
    with closing(connect()) as conn, conn:
        row = conn.execute("SELECT * FROM leftover WHERE id=? AND event_id=?", (lid, eid)).fetchone()
        if not row:
            raise HTTPException(404, "leftover not found")
        conn.execute("UPDATE leftover SET closed=1, followup_owner=?, followup_due=? WHERE id=?",
                     (owner, due, lid))
    return {"id": lid, "closed": 1, "followup_owner": owner, "followup_due": due}


@app.get("/api/events/{eid}/receivable")
def receivable(eid: int):
    """「我方待收」下钻明细（金额由财务模块提供，本单读桩）。"""
    with closing(connect()) as conn:
        ev = conn.execute("SELECT our_role FROM event WHERE id=?", (eid,)).fetchone()
    if not ev:
        raise HTTPException(404, "event not found")
    items = [{"item": "协办方分摊款", "amount": 32000, "due": _since(10)}] if ev["our_role"] == "cohost" else []
    return {"event_id": eid, "items": items}


@app.get("/api/events/{eid}/payable")
def payable(eid: int):
    """「我方待交」下钻明细。"""
    with closing(connect()) as conn:
        ev = conn.execute("SELECT our_role FROM event WHERE id=?", (eid,)).fetchone()
    if not ev:
        raise HTTPException(404, "event not found")
    items = [{"item": "场地尾款", "amount": 18000, "due": _since(5)}] if ev["our_role"] == "host" else []
    return {"event_id": eid, "items": items}


@app.patch("/api/tasks/{tid}")
def reschedule(tid: int, body: dict = Body(...)):
    """改期：同一事务内回写 next_pending，总表与甘特读到同一条记录。"""
    payload = body or {}
    if "due_date" not in payload and "done" not in payload:
        raise HTTPException(422, "due_date or done required")
    with closing(connect()) as conn, conn:
        t = conn.execute("SELECT * FROM task WHERE id=?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404, "task not found")
        if "due_date" in payload:
            new_due = payload["due_date"]
            conn.execute("UPDATE task SET due_date=? WHERE id=?", (new_due, tid))
        else:
            new_due = t["due_date"]
        if "done" in payload:
            conn.execute("UPDATE task SET done=? WHERE id=?", (1 if payload["done"] else 0, tid))
        _refresh_next_pending(conn, t["event_id"])
        conn.execute(
            "INSERT INTO event_log(event_id,kind,payload,at) VALUES(?,?,?,?)",
            (t["event_id"], "task.reschedule",
             json.dumps({"task_id": tid, "due_date": new_due, "done": payload.get("done")}),
             datetime.utcnow().isoformat()),
        )
    with closing(connect()) as conn:
        row = conn.execute("SELECT * FROM task WHERE id=?", (tid,)).fetchone()
    return {"task": dict(row)}


@app.get("/api/tasks/{tid}/impact")
def impact(tid: int):
    """列出受影响的后续节点（沿依赖反向传递）。"""
    with closing(connect()) as conn:
        t = conn.execute("SELECT * FROM task WHERE id=?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404, "task not found")
        seen, frontier, affected = set(), [tid], []
        while frontier:
            cur = frontier.pop()
            for r in conn.execute("SELECT task_id FROM task_dep WHERE depends_on=?", (cur,)):
                nid = r["task_id"]
                if nid in seen:
                    continue
                seen.add(nid)
                row = conn.execute("SELECT id,title,due_date FROM task WHERE id=?", (nid,)).fetchone()
                affected.append(dict(row))
                frontier.append(nid)
    return {"task": dict(t), "affected": affected}


@app.post("/api/tasks/{tid}/shift")
def shift(tid: int, body: dict = Body(...)):
    """mode: cascade（一并调整） | only_current（只改当前） | abort（放弃）"""
    mode = (body or {}).get("mode")
    days = int((body or {}).get("days") or 0)
    if mode not in ("cascade", "only_current", "abort"):
        raise HTTPException(422, "mode must be cascade|only_current|abort")
    with closing(connect()) as conn, conn:
        t = conn.execute("SELECT * FROM task WHERE id=?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404, "task not found")
        if mode == "abort":
            return {"mode": mode, "changed": []}
        affected_ids = [tid]
        if mode == "cascade":
            seen, frontier = set(), [tid]
            while frontier:
                cur = frontier.pop()
                for r in conn.execute("SELECT task_id FROM task_dep WHERE depends_on=?", (cur,)):
                    nid = r["task_id"]
                    if nid not in seen:
                        seen.add(nid)
                        affected_ids.append(nid)
                        frontier.append(nid)
        changed = []
        for i in affected_ids:
            row = conn.execute("SELECT due_date FROM task WHERE id=?", (i,)).fetchone()
            nd = (datetime.strptime(row["due_date"], "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")
            conn.execute("UPDATE task SET due_date=? WHERE id=?", (nd, i))
            changed.append({"task_id": i, "due_date": nd})
        _refresh_next_pending(conn, t["event_id"])
        conn.execute(
            "INSERT INTO event_log(event_id,kind,payload,at) VALUES(?,?,?,?)",
            (t["event_id"], "task.shift", json.dumps({"mode": mode, "days": days, "changed": changed}),
             datetime.utcnow().isoformat()),
        )
    return {"mode": mode, "changed": changed}


@app.post("/api/events/{eid}/transition")
def transition(eid: int, body: dict = Body(...)):
    """状态机推进；归档前须无未处理遗留（逐条关闭或转跟进任务）。"""
    to = (body or {}).get("to")
    if to not in STATES:
        raise HTTPException(422, f"to must be one of {STATES}")
    with closing(connect()) as conn, conn:
        ev = conn.execute("SELECT * FROM event WHERE id=?", (eid,)).fetchone()
        if not ev:
            raise HTTPException(404, "event not found")
        cur = STATES.index(ev["state"])
        want = STATES.index(to)
        if want != cur + 1:
            raise HTTPException(409, f"illegal transition {ev['state']} -> {to}")
        if to == "archived":
            open_left = conn.execute(
                "SELECT COUNT(*) c FROM leftover WHERE event_id=? AND closed=0", (eid,)).fetchone()["c"]
            if open_left:
                raise HTTPException(409, {"error": "leftover_open", "count": open_left,
                                          "hint": "逐条关闭或转为带负责人和期限的跟进任务"})
        conn.execute("UPDATE event SET state=? WHERE id=?", (to, eid))
        conn.execute("INSERT INTO event_log(event_id,kind,payload,at) VALUES(?,?,?,?)",
                     (eid, f"event.transition.{to}", "{}", datetime.utcnow().isoformat()))
    return {"event_id": eid, "state": to}


@app.post("/api/events/{eid}/cancel")
def cancel(eid: int, body: dict = Body(...)):
    reason = ((body or {}).get("reason") or "").strip()
    if not reason:
        raise HTTPException(422, "reason required")
    with closing(connect()) as conn, conn:
        ev = conn.execute("SELECT * FROM event WHERE id=?", (eid,)).fetchone()
        if not ev:
            raise HTTPException(404, "event not found")
        conn.execute("UPDATE event SET state='cancelled', cancel_reason=? WHERE id=?", (reason, eid))
        conn.execute("INSERT INTO event_log(event_id,kind,payload,at) VALUES(?,?,?,?)",
                     (eid, "event.cancelled", json.dumps({"reason": reason}), datetime.utcnow().isoformat()))
    return {"event_id": eid, "state": "cancelled", "reason": reason}


@app.get("/api/events/{eid}/log")
def event_log(eid: int):
    with closing(connect()) as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM event_log WHERE event_id=? ORDER BY id", (eid,))]
    return {"items": rows}


@app.get("/", response_class=HTMLResponse)
def index():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "templates", "index.html"), encoding="utf-8") as f:
        return HTMLResponse(f.read())
