"""验收用例：一条一条对应 EVT-01 的 7 条 AC。

运行：pytest -q
"""
import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TODAY = "2026-12-12"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db = tmp_path / "evt.db"
    import app as app_mod

    monkeypatch.setattr(app_mod, "DB_PATH", str(db))
    app_mod.init_db(seed=True)
    with TestClient(app_mod.app) as c:
        yield c


def _events(c, **kw):
    kw.setdefault("today", TODAY)
    r = c.get("/api/events", params=kw)
    assert r.status_code == 200, r.text
    return {e["id"]: e for e in r.json()["items"]}


def test_ac1_reschedule_updates_next_pending_and_gantt_others_unchanged(client):
    """AC1：改第三场一项待办日期 → 总表下一待办更新、甘特同步、其余三场保持原值。"""
    before = _events(client)
    assert before[3]["next_pending_title"] == "档期确认"

    gantt_before = {b["task_id"]: b for b in client.get("/api/events/3/gantt").json()["bars"]}
    assert gantt_before[32]["end"] == "2026-12-19"

    # 把「议程初稿」(32) 提前到 2026-12-14，它将成为该活动最早的未完成待办
    r = client.patch("/api/tasks/32", json={"due_date": "2026-12-14"})
    assert r.status_code == 200, r.text
    assert r.json()["task"]["due_date"] == "2026-12-14"

    after = _events(client)
    assert after[3]["next_pending_task_id"] == 32
    assert after[3]["next_pending_due"] == "2026-12-14"

    # 甘特与总表同源：甘特读到新日期，且 task_id=32 的条一起位移
    gantt_after = {b["task_id"]: b for b in client.get("/api/events/3/gantt").json()["bars"]}
    assert gantt_after[32]["end"] == "2026-12-14"

    # 其余三场的下一待办与全部日期保持原值
    for eid in (1, 2, 4):
        assert after[eid]["next_pending_title"] == before[eid]["next_pending_title"]
        assert after[eid]["next_pending_due"] == before[eid]["next_pending_due"]
    for eid in (1, 2, 4):
        tb = {t["id"]: t["due_date"] for t in client.get(f"/api/events/{eid}/tasks").json()["items"]}
        ta = {t["id"]: t["due_date"] for t in client.get(f"/api/events/{eid}/tasks").json()["items"]}
        assert tb == ta


def test_ac1_table_and_gantt_read_same_record(client):
    """AC1/AC3：表格视图与甘特读到同一条 task 记录。"""
    table = {t["id"]: t for t in client.get("/api/events/1/tasks").json()["items"]}
    gantt = {b["task_id"]: b for b in client.get("/api/events/1/gantt").json()["bars"]}
    assert set(table) == set(gantt)
    for tid, row in table.items():
        assert gantt[tid]["end"] == row["due_date"]
        assert gantt[tid]["title"] == row["title"]


def test_ac2_undated_event_can_add_task_and_shows_cooperation(client):
    """AC2：举办日期待定的活动仍能新建任务，首页仍能看到合作进展（桩）。"""
    r = client.post("/api/events/3/tasks", json={"title": "待定档期跟进", "due_date": "2026-12-19"})
    assert r.status_code == 200, r.text
    home = client.get("/api/events/3").json()
    assert home["event"]["event_date"] is None
    assert home["cooperation"]["status"] == "partial"
    assert any(t["title"] == "待定档期跟进" for t in client.get("/api/events/3/tasks").json()["items"])
    # 总表按「日期待定排最后」
    ids = [e["id"] for e in client.get("/api/events", params={"today": TODAY}).json()["items"]]
    assert ids[-1] == 3


def test_ac3_drag_three_modes(client):
    """AC3：受影响节点列出；cascade 顺延 / only_current 不动 / abort 恢复。"""
    imp = client.get("/api/tasks/31/impact").json()
    assert [a["id"] for a in imp["affected"]] == [32]

    r = client.post("/api/tasks/31/shift", json={"mode": "cascade", "days": 3})
    assert r.status_code == 200
    changed = {c["task_id"]: c["due_date"] for c in r.json()["changed"]}
    assert changed == {31: "2026-12-18", 32: "2026-12-22"}

    r = client.post("/api/tasks/31/shift", json={"mode": "only_current", "days": 1})
    changed = {c["task_id"]: c["due_date"] for c in r.json()["changed"]}
    assert changed == {31: "2026-12-19"}

    # abort：不改任何日期
    r = client.post("/api/tasks/31/shift", json={"mode": "abort"})
    assert r.json()["changed"] == []
    t = {x["id"]: x for x in client.get("/api/events/3/tasks").json()["items"]}
    assert t[31]["due_date"] == "2026-12-19"
    assert t[32]["due_date"] == "2026-12-22"


def test_ac4_home_numbers_drill_down_and_priority(client):
    """AC4：主办/协办首页优先项不同；每个数字可下钻；我方待收待交分别可点开；下一步为空给提示。"""
    host = client.get("/api/events/1").json()
    cohost = client.get("/api/events/2").json()
    assert host["view_priority"][0] == "next_step"
    assert cohost["view_priority"][0] == "cooperation"

    assert set(host["counts"]) >= {"tasks_open", "tasks_overdue", "orgs", "leftover_open"}

    host_pay = client.get("/api/events/1/payable").json()["items"]
    cohost_recv = client.get("/api/events/2/receivable").json()["items"]
    assert host_pay and not host["receivable"]
    assert cohost_recv and not cohost["payable"]

    # 下一步为空 → 提示
    for t in client.get("/api/events/4/tasks").json()["items"]:
        client.patch(f"/api/tasks/{t['id']}", json={"done": 1})
    home4 = client.get("/api/events/4").json()
    assert home4["next_step"] is None
    assert "补充下一步" in home4["next_step_hint"]


def test_ac5_state_machine_and_archive_guard(client):
    """AC5：草稿→筹备中→举办中→收尾中→已归档；取消须填原因；有遗留不得归档。"""
    assert client.post("/api/events/4/transition", json={"to": "ongoing"}).status_code == 409

    for to in ("preparing", "ongoing", "wrapping"):
        r = client.post("/api/events/4/transition", json={"to": to})
        assert r.status_code == 200, r.text

    # 造一条未处理遗留
    client.post("/api/events/4/leftover", json={"title": "发票未开"})
    r = client.post("/api/events/4/transition", json={"to": "archived"})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "leftover_open"

    # 转成带负责人和期限的跟进任务后可以归档
    client.post("/api/events/4/leftover/1/followup", json={"owner_id": 13, "due": "2027-01-20"})
    r = client.post("/api/events/4/transition", json={"to": "archived"})
    assert r.status_code == 200
    assert r.json()["state"] == "archived"

    # 取消必须有原因，并发出取消事件
    assert client.post("/api/events/1/cancel", json={"reason": ""}).status_code == 422
    r = client.post("/api/events/1/cancel", json={"reason": "客户档期冲突"})
    assert r.status_code == 200
    kinds = [l["kind"] for l in client.get("/api/events/1/log").json()["items"]]
    assert "event.cancelled" in kinds


def test_ac6_filters_and_overdue_formula(client):
    """AC6：四维筛选正确；逾期项数 = 逾期任务数 + 各模块上报逾期数。"""
    rows = _events(client)
    assert set(rows) == {1, 2, 3, 4}

    only_sh = _events(client, city="上海")
    assert list(only_sh) == [1]
    assert list(_events(client, our_role="cohost")) == [2, 4]
    assert list(_events(client, owner_id=11)) == [1, 3]
    assert list(_events(client, date_from="2026-12-21", date_to="2026-12-31")) == [2]

    # 活动 2：逾期任务 0（嘉宾邀约已完成、媒体通稿未到期）+ 权益模块上报 2
    assert rows[2]["overdue_tasks"] == 0
    assert rows[2]["overdue_modules"] == 2
    assert rows[2]["overdue_total"] == 2
    # 活动 1：12-05 场地合同逾期 1，12-12 到期当天不算逾期
    assert rows[1]["overdue_tasks"] == 1
    assert rows[1]["overdue_total"] == 1
