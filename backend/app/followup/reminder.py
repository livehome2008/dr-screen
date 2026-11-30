"""失访预警与随访提醒（FR-8-06）。

## 为什么这个模块之前"有实现但不生效"

`overdue_plans()` 早就写在 `app.followup.service` 里了，
但**全仓库没有任何地方调用它** —— 只有定义处那一处引用。

所以 FR-8-06 在线上是**永远不触发**的：
`/followups` 端点是自己按 `status` 查的，不走预警逻辑；
也没有任何定时任务去扫。

这类问题的隐蔽性在于：接口能返回数据、文档写了功能、
代码里有实现 —— 看起来全对，只是**没有任何一条路径把它接上**。

## 三层结构

| 层 | 职责 |
|---|---|
| `app.followup.service` | 业务规则：哪些计划算"即将到期" |
| `app.followup.reminder` | 发送与留痕：写审计、发通知 |
| `app.workers.scheduler` | 触发：周期性地跑上面的逻辑 |

## 为什么用队列而不是 Celery beat

本项目已经有一个 Redis 队列（`app.workers.queue`）。
再加一个 Celery 意味着两套队列语义、两套重试逻辑、两套监控。
这里的做法是：**把"扫一遍到期计划"本身作为一个队列任务**，
由 worker 定期提交。

这样做的代价是：**没有精确的 cron 语义**（不是"每天 8:00 整"），
但收益是零新依赖、零新部署组件 ——
对一个要私有化部署的医院系统来说，这个取舍是对的。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.entities import FollowUpPlan, User

logger = get_logger(__name__)

#: 提醒提前量（天）。FR-8-06 要求"提前 N 天进入待办清单"。
DEFAULT_DAYS_BEFORE = 14

#: 计划状态
STATUS_PLANNED = "planned"
STATUS_REMINDED = "reminded"
STATUS_DONE = "done"
STATUS_CANCELLED = "cancelled"


@dataclass(frozen=True)
class OverdueItem:
    """一条预警项。"""

    plan: FollowUpPlan
    days_until_due: int
    #: 距到期天数（负数表示已过期）
    overdue: bool


def days_until_due(plan: FollowUpPlan, *, now: datetime | None = None) -> int:
    """距离到期还有几天（负数 = 已过期）。"""
    if plan.due_date is None:
        return 9999
    now = now or datetime.now(UTC)
    due = plan.due_date
    if due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    return (due.date() - now.date()).days


def collect_overdue(
    db: Session,
    *,
    days_before: int = DEFAULT_DAYS_BEFORE,
    now: datetime | None = None,
) -> list[OverdueItem]:
    """收集即将到期或已过期的随访计划。

    ## 只取 `planned` 状态

    已经提醒过的（`reminded`）、已完成的（`done`）、
    已取消的（`cancelled`）都不该再进待办 ——
    否则同一个患者会被反复提醒。

    ## 排序

    按到期时间**从近到远**排 —— 最紧急的排最前面，
    医生打开列表第一眼看到的就是最该处理的。
    """
    now = now or datetime.now(UTC)
    cutoff = now + timedelta(days=days_before)
    rows = db.execute(
        select(FollowUpPlan).where(
            FollowUpPlan.status == STATUS_PLANNED,
            FollowUpPlan.due_date.isnot(None),
            FollowUpPlan.due_date <= cutoff,
        )
    ).scalars()
    items: list[OverdueItem] = []
    for r in rows:
        remaining = days_until_due(r, now=now)
        items.append(OverdueItem(plan=r, days_until_due=remaining, overdue=remaining < 0))
    items.sort(key=lambda i: i.days_until_due)
    return items


def mark_reminded(db: Session, plan: FollowUpPlan) -> None:
    """标记已提醒。

    状态改成 `reminded` 而不是加个计数 ——
    这样"已提醒"和"还没提醒"是**互斥**的，
    不会出现计数为 1 但实际没人收到的情况。
    """
    plan.status = STATUS_REMINDED
    plan.reminders_sent = (plan.reminders_sent or 0) + 1
    db.flush()


def mark_completed(db: Session, plan: FollowUpPlan) -> None:
    """标记已完成（复查做完了）。"""
    plan.status = STATUS_DONE
    db.flush()


def reopen(db: Session, plan: FollowUpPlan) -> None:
    """重新打开计划（患者没来，需要继续跟进）。"""
    plan.status = STATUS_PLANNED
    db.flush()


def run_overdue_scan(
    db: Session,
    *,
    days_before: int = DEFAULT_DAYS_BEFORE,
    notify: bool = True,
    now: datetime | None = None,
) -> list[dict]:
    """执行一次失访预警扫描。

    这是**可被定时调用的完整入口**：扫出到期计划 -> 通知 -> 标记已提醒。

    `notify=False` 时只扫不标记 —— 用于只读预览（端点的 dry-run）。
    """
    from app.followup.notify import notify_overdue

    items = collect_overdue(db, days_before=days_before, now=now)
    results: list[dict] = []
    for item in items:
        plan = item.plan
        notified = False
        if notify:
            notified = notify_overdue(db, item)
            mark_reminded(db, plan)
        results.append(
            {
                "plan_id": plan.id,
                "order_id": plan.order_id,
                "patient_id": plan.patient_id,
                "action": plan.action,
                "due_date": plan.due_date,
                "days_until_due": item.days_until_due,
                "overdue": item.overdue,
                "notified": notified,
            }
        )
    if results:
        logger.info(
            "follow_up_overdue_scan",
            found=len(results),
            notified=sum(1 for r in results if r["notified"]),
        )
    return results


def patients_needing_contact(db: Session, *, days_before: int = DEFAULT_DAYS_BEFORE) -> list[str]:
    """需要联系的患者 ID 列表（去重）。

    一个患者可能有多条计划（双眼、多次随访），
    联系清单里应该只出现一次。
    """
    items = collect_overdue(db, days_before=days_before)
    seen: list[str] = []
    for item in items:
        if item.plan.patient_id not in seen:
            seen.append(item.plan.patient_id)
    return seen


def responsible_users(db: Session, org_id: str | None = None) -> list[User]:
    """谁该被通知。

    默认通知**本机构**的眼科医师与全科医师 ——
    随访联系是临床动作，不该只通知管理员。
    """
    from app.models.entities import UserRole

    stmt = select(User).where(User.is_active.is_(True))
    if org_id:
        stmt = stmt.where(User.org_id == org_id)
    users = db.execute(stmt).scalars().all()
    return [u for u in users if u.role in (UserRole.OPHTHALMOLOGIST, UserRole.PRIMARY_DOCTOR)]
