# 活动总览与推进（EVT-01 参考实现）

一套聚合接口服务四个视图：总表、单场首页、任务表、甘特。本仓库对应客户工单
「活动总表、单场首页、任务表与甘特图、阶段归档」的七条验收标准，逐条有用例。

## 跑起来

```bash
pip install -r requirements.txt
uvicorn app:app --port 8063      # 打开 http://127.0.0.1:8063/
pytest -q                        # 7 passed（对应 7 条 AC）
```

## 验收标准 → 用例 → 命令

| AC | 要点 | 用例 | 复跑命令 |
|---|---|---|---|
| 1 | 改第三场某项待办日期 → 总表下一待办更新、甘特同步、其余三场不变 | `test_ac1_reschedule_updates_next_pending_and_gantt_others_unchanged` | `pytest -q -k ac1` |
| 2 | 举办日期待定仍可建任务、首页仍见合作进展 | `test_ac2_undated_event_can_add_task_and_shows_cooperation` | `pytest -q -k ac2` |
| 3 | 拖动有依赖任务：列出受影响节点／一并调整／只改当前／放弃 | `test_ac3_drag_three_modes` | `pytest -q -k ac3` |
| 4 | 主办/协办首页优先项不同；数字可下钻；待收待交分别点开；下一步为空给提示 | `test_ac4_home_numbers_drill_down_and_priority` | `pytest -q -k ac4` |
| 5 | 五段状态机；取消须填原因并发出事件；有遗留不得归档 | `test_ac5_state_machine_and_archive_guard` | `pytest -q -k ac5` |
| 6 | 四维筛选；逾期项数＝逾期任务＋模块上报（桩） | `test_ac6_filters_and_overdue_formula` | `pytest -q -k ac6` |
| 7 | 关键页面截图 | `docs/screenshots/overview.png`、`docs/screenshots/gantt.png` | 见 `docs/run/ac7.log` |

## 数据与集成口径

- 存储：SQLite 单库（`evt.db`，首次启动自动建表并灌四场示例活动，其中第三场 `event_date IS NULL`）。
- 其他模块（合作/权益、议程、报名签到）一律**用同签名桩**接入，接口返回结构与正式模块一致；
  逾期项数按 `逾期任务 + 各模块上报逾期` 相加，模块侧只报数、不落明细。
- 改期与推进都写 `event_log`（可审计），归档闸门在服务端强制，前端不可绕过。

## 未包含（属客户方或其他工单）

- 正式数据库迁移、鉴权、多租户隔离（EVT-01 范围外，按客户既有框架接入）。
- 甘特图的拖拽交互细节按客户设计稿实现，本仓先给数据契约 + 可运行视图。
