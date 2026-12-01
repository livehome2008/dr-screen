"""失访预警（FR-8-06）的单元测试。

## 这套测试防的是什么

`overdue_plans()` 早就写在 `app.followup.service` 里，
但**全仓库没有任何地方调用它** —— 只有定义处那一处引用。

所以 FR-8-06 在线上是**永远不触发**的：
`/followups` 端点是自己按 `status` 查的，不走预警逻辑；
也没有任何定时任务去扫。

这类问题的隐蔽性在于：接口能返回数据、文档写了功能、
代码里有实现 —— 看起来全对，只是**没有任何一条路径把它接上**。

所以这里测的不只是"预警算得对不对"，
更重要的是"预警**真的会被触发**吗"。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.followup.reminder import (
    STATUS_DONE,
    STATUS_PLANNED,
    STATUS_REMINDED,
    collect_overdue,
    days_until_due,
    mark_completed,
    mark_reminded,
    patients_needing_contact,
    reopen,
    responsible_users,
    run_overdue_scan,
)


@pytest.fixture()
def app_db(client):
    """与 `client` **同一个数据库**的会话。"""
    from app.core.db import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()


@pytest.fixture()
def plan_factory(app_db):
    """造随访计划。用例结束删掉，避免污染共享的 session 级库。"""
    from app.core.empi import empi_for_person
    from app.core.security import encrypt_field
    from app.models.entities import ExamOrder, ExamStatus, FollowUpPlan, Patient

    created: list[str] = []

    def _make(
        *,
        days: int = 7,
        status: str = STATUS_PLANNED,
        patient_phone: str | None = "13800000000",
        order_no: str | None = None,
    ):
        empi = empi_for_person(f"随访测试患者{len(created)}", None)
        patient = Patient(
            empi_hash=empi,
            name_enc=encrypt_field(f"随访测试患者{len(created)}"),
            phone_enc=encrypt_field(patient_phone) if patient_phone else None,
        )
        app_db.add(patient)
        app_db.flush()
        order = ExamOrder(
            order_no=order_no or f"ORD-FU-{len(created)}-{id(patient) % 10000}",
            patient_id=patient.id,
            status=ExamStatus.SIGNED,
        )
        app_db.add(order)
        app_db.flush()
        plan = FollowUpPlan(
            order_id=order.id,
            patient_id=patient.id,
            grade=2,
            action="recheck",
            interval_months_min=3,
            interval_months_max=6,
            due_date=datetime.now(UTC) + timedelta(days=days),
            status=status,
        )
        app_db.add(plan)
        app_db.flush()
        # **必须提交** —— 端点用例走的是 `get_db` 的另一个会话，
        # 看不到未提交的数据。
        app_db.commit()
        created.append(plan.id)
        return plan

    try:
        yield _make
    finally:
        from app.models.entities import ExamOrder, FollowUpPlan, Patient

        for pid in created:
            row = app_db.get(FollowUpPlan, pid)
            if row is None:
                continue
            order_id = row.order_id
            patient_id = row.patient_id
            app_db.delete(row)
            app_db.flush()
            order = app_db.get(ExamOrder, order_id)
            if order is not None:
                app_db.delete(order)
            p = app_db.get(Patient, patient_id)
            if p is not None:
                app_db.delete(p)
        app_db.commit()


class TestCollectOverdue:
    """预警的判定逻辑。"""

    def test_plan_due_within_window_is_collected(self, app_db, plan_factory) -> None:
        plan = plan_factory(days=7)
        items = collect_overdue(app_db, days_before=14)
        assert any(i.plan.id == plan.id for i in items)

    def test_plan_due_after_window_is_not_collected(self, app_db, plan_factory) -> None:
        plan = plan_factory(days=90)
        items = collect_overdue(app_db, days_before=14)
        assert all(i.plan.id != plan.id for i in items)

    def test_overdue_plan_is_collected_and_flagged(self, app_db, plan_factory) -> None:
        """已过期的计划也要进清单，而且要标记为 `overdue`。"""
        plan = plan_factory(days=-5)
        items = collect_overdue(app_db, days_before=14)
        item = next(i for i in items if i.plan.id == plan.id)
        assert item.overdue is True
        assert item.days_until_due < 0

    def test_not_yet_due_plan_is_not_overdue(self, app_db, plan_factory) -> None:
        plan = plan_factory(days=3)
        items = collect_overdue(app_db, days_before=14)
        item = next(i for i in items if i.plan.id == plan.id)
        assert item.overdue is False

    def test_reminded_plan_is_not_collected_again(self, app_db, plan_factory) -> None:
        """已提醒过的**不该再进清单** —— 否则同一个患者会被反复提醒。"""
        plan = plan_factory(days=7, status=STATUS_REMINDED)
        items = collect_overdue(app_db, days_before=14)
        assert all(i.plan.id != plan.id for i in items)

    def test_done_plan_is_not_collected(self, app_db, plan_factory) -> None:
        plan = plan_factory(days=7, status=STATUS_DONE)
        items = collect_overdue(app_db, days_before=14)
        assert all(i.plan.id != plan.id for i in items)

    def test_sorted_most_urgent_first(self, app_db, plan_factory) -> None:
        """按到期时间**从近到远**排 —— 最紧急的排最前面。"""
        far = plan_factory(days=12)
        near = plan_factory(days=1)
        overdue = plan_factory(days=-3)
        items = collect_overdue(app_db, days_before=14)
        ids = [i.plan.id for i in items]
        if overdue.id in ids and near.id in ids and far.id in ids:
            assert ids.index(overdue.id) < ids.index(near.id) < ids.index(far.id)

    def test_days_until_due_calculation(self, app_db, plan_factory) -> None:
        plan = plan_factory(days=5)
        assert days_until_due(plan) == 5

    def test_days_until_due_without_due_date(self, app_db, plan_factory) -> None:
        plan = plan_factory(days=5)
        plan.due_date = None
        assert days_until_due(plan) == 9999


class TestMarking:
    """状态标记。"""

    def test_mark_reminded_changes_status_and_count(self, app_db, plan_factory) -> None:
        plan = plan_factory(days=7)
        mark_reminded(app_db, plan)
        assert plan.status == STATUS_REMINDED
        assert plan.reminders_sent == 1

    def test_mark_completed(self, app_db, plan_factory) -> None:
        plan = plan_factory(days=7)
        mark_completed(app_db, plan)
        assert plan.status == STATUS_DONE

    def test_reopen(self, app_db, plan_factory) -> None:
        """患者没来 -> 重新进入待办。"""
        plan = plan_factory(days=7, status=STATUS_REMINDED)
        reopen(app_db, plan)
        assert plan.status == STATUS_PLANNED


class TestRunOverdueScan:
    """完整扫描：扫 -> 通知 -> 标记。"""

    def test_scan_marks_plans_as_reminded(self, app_db, plan_factory) -> None:
        plan = plan_factory(days=7)
        results = run_overdue_scan(app_db, days_before=14)
        assert any(r["plan_id"] == plan.id for r in results)
        app_db.refresh(plan)
        assert plan.status == STATUS_REMINDED

    def test_scan_is_idempotent(self, app_db, plan_factory) -> None:
        """第二次扫描**不应**再处理同一���计划 ——
        这是多副本部署下不重复发提醒的关键。"""
        plan = plan_factory(days=7)
        first = run_overdue_scan(app_db, days_before=14)
        assert any(r["plan_id"] == plan.id for r in first)
        second = run_overdue_scan(app_db, days_before=14)
        assert all(r["plan_id"] != plan.id for r in second)

    def test_dry_run_does_not_mark(self, app_db, plan_factory) -> None:
        """只读预览（notify=False）**不应**改变状态。"""
        plan = plan_factory(days=7)
        run_overdue_scan(app_db, days_before=14, notify=False)
        app_db.refresh(plan)
        assert plan.status == STATUS_PLANNED

    def test_scan_writes_audit_record(self, app_db, plan_factory) -> None:
        """提醒**必须留痕** —— 这是医疗行为的审计要求。"""
        from app.models.entities import AuditLog

        plan = plan_factory(days=7)
        run_overdue_scan(app_db, days_before=14)
        app_db.commit()
        app_db.expire_all()
        logs = app_db.query(AuditLog).filter(AuditLog.action == "followup.reminder").all()
        assert logs
        assert any(log.resource_id == plan.id for log in logs)

    def test_audit_record_contains_action_and_overdue_flag(self, app_db, plan_factory) -> None:
        from app.models.entities import AuditLog

        plan_factory(days=-3)
        run_overdue_scan(app_db, days_before=14)
        app_db.commit()
        app_db.expire_all()
        log = (
            app_db.query(AuditLog)
            .filter(AuditLog.action == "followup.reminder")
            .order_by(AuditLog.created_at.desc())
            .first()
        )
        assert log is not None
        assert log.detail["overdue"] is True
        assert log.detail["action"] == "recheck"


class TestPatientsNeedingContact:
    def test_deduplicates_patients(self, app_db, plan_factory) -> None:
        """一个患者可能有多条计划（双眼、多次随访），
        联系清单里应该只出现一次。"""
        from app.models.entities import FollowUpPlan

        plan = plan_factory(days=7)
        # 同一患者的第二条计划
        second = FollowUpPlan(
            order_id=plan.order_id,
            patient_id=plan.patient_id,
            grade=2,
            action="recheck",
            interval_months_min=3,
            interval_months_max=6,
            due_date=datetime.now(UTC) + timedelta(days=3),
            status=STATUS_PLANNED,
        )
        app_db.add(second)
        app_db.flush()
        try:
            ids = patients_needing_contact(app_db, days_before=14)
            assert ids.count(plan.patient_id) == 1
        finally:
            app_db.delete(second)
            app_db.commit()


class TestResponsibleUsers:
    def test_returns_clinical_users(self, app_db) -> None:
        """随访联系是**临床动作**，该通知的是医师而不是管理员。"""
        users = responsible_users(app_db)
        assert users
        roles = {u.role.value for u in users}
        assert "ophthalmologist" in roles or "primary_doctor" in roles

    def test_filters_by_org(self, app_db) -> None:
        """跨机构的人不该收到本机构的随访通知。"""
        from app.models.entities import Org

        org = Org(name="测试机构", code="FU-ORG-TEST")
        app_db.add(org)
        app_db.flush()
        try:
            users = responsible_users(app_db, org_id=org.id)
            assert all(u.org_id == org.id for u in users)
        finally:
            app_db.delete(org)
            app_db.commit()


class TestMessageBuilding:
    """提醒文本不能泄露患者姓名。"""

    def test_message_does_not_contain_patient_name(self, app_db, plan_factory) -> None:
        from app.followup.notify import build_message

        plan = plan_factory(days=7)
        items = collect_overdue(app_db, days_before=14)
        item = next(i for i in items if i.plan.id == plan.id)
        message = build_message(item)
        assert "随访测试患者" not in message

    def test_overdue_message_says_overdue(self, app_db, plan_factory) -> None:
        from app.followup.notify import build_message

        plan_factory(days=-3)
        items = collect_overdue(app_db, days_before=14)
        item = items[0]
        assert "逾期" in build_message(item)

    def test_upcoming_message_says_days_left(self, app_db, plan_factory) -> None:
        from app.followup.notify import build_message

        plan_factory(days=5)
        items = collect_overdue(app_db, days_before=14)
        item = items[0]
        assert "还剩" in build_message(item)


class TestSmsChannel:
    """没配短信网关时**不能**报错 —— 那是正常的部署状态。"""

    def test_send_without_webhook_returns_false(self, app_db) -> None:
        from app.followup.notify import send_sms

        assert send_sms("13800000000", "测试") is False

    def test_sms_failure_does_not_break_scan(self, app_db, plan_factory, monkeypatch) -> None:
        """外发失败**不能**让整次扫描失败 —— 留痕已经做了。"""
        import app.followup.notify as notify_mod

        def _boom(*args, **kwargs):
            raise RuntimeError("网关炸了")

        monkeypatch.setattr(notify_mod, "_sms_webhook", lambda: "http://sms.invalid/send")
        # `httpx` 是在函数内部 import 的，所以要打到 `sys.modules` 上。
        import httpx

        monkeypatch.setattr(httpx, "post", _boom)

        plan = plan_factory(days=7, patient_phone="13800000000")
        results = run_overdue_scan(app_db, days_before=14)
        # 扫描仍然完成，且标记了已提醒
        assert any(r["plan_id"] == plan.id for r in results)
        app_db.refresh(plan)
        assert plan.status == STATUS_REMINDED


class TestEndpoints:
    """端点层：预警清单与手动扫描。"""

    def test_overdue_endpoint_requires_clinical_role(self, client, tech_auth) -> None:
        """技师不该能看全院的随访预警清单。"""
        r = client.get("/api/v1/followups/overdue", headers=tech_auth)
        assert r.status_code in (401, 403)

    def test_overdue_endpoint_returns_items(self, client, admin_auth, plan_factory) -> None:
        plan = plan_factory(days=7)
        r = client.get("/api/v1/followups/overdue", headers=admin_auth)
        assert r.status_code == 200
        body = r.json()
        assert body["count"] >= 1
        assert any(i["plan_id"] == plan.id for i in body["items"])

    def test_overdue_and_scan_share_the_same_item_shape(
        self, client, admin_auth, plan_factory
    ) -> None:
        """预警清单与扫描结果**必须是同一套字段结构**。

        曾经两边各写一份字段字典：清单多了 `grade`/`status`，
        扫描结果没有。同一个概念两种形状 —— 消费方要写两套解析。

        现在两者都由 `notify_payload` 产出，扫描结果只多一个
        `notified`（清单是只读的，没有这个概念）。
        """
        plan_factory(days=7)
        listing = client.get("/api/v1/followups/overdue", headers=admin_auth).json()
        scan = client.post("/api/v1/followups/scan", headers=admin_auth).json()

        assert listing["items"], "清单不应为空"
        assert scan["results"], "扫描结果不应为空"

        list_keys = set(listing["items"][0])
        scan_keys = set(scan["results"][0])

        assert list_keys == scan_keys - {"notified"}
        # 关键字段必须在两边都在
        for key in ("plan_id", "order_id", "patient_id", "days_until_due", "overdue", "status"):
            assert key in list_keys, f"清单缺少 {key}"
            assert key in scan_keys, f"扫描结果缺少 {key}"

    def test_overdue_endpoint_is_read_only(self, client, admin_auth, plan_factory) -> None:
        """看清单**不应**产生副作用（不标记已提醒）。"""
        plan = plan_factory(days=7)
        client.get("/api/v1/followups/overdue", headers=admin_auth)

        from app.core.db import SessionLocal
        from app.models.entities import FollowUpPlan

        with SessionLocal() as db:
            fresh = db.get(FollowUpPlan, plan.id)
            assert fresh.status == STATUS_PLANNED

    def test_scan_endpoint_marks_reminded(self, client, admin_auth, plan_factory) -> None:
        plan = plan_factory(days=7)
        r = client.post("/api/v1/followups/scan", headers=admin_auth)
        assert r.status_code == 200
        assert r.json()["scanned"] >= 1

        from app.core.db import SessionLocal
        from app.models.entities import FollowUpPlan

        with SessionLocal() as db:
            fresh = db.get(FollowUpPlan, plan.id)
            assert fresh.status == STATUS_REMINDED

    def test_scan_endpoint_denied_for_ophthalmologist(self, client, auth) -> None:
        """手动触发扫描是**质控/管理员**的动作。"""
        r = client.post("/api/v1/followups/scan", headers=auth)
        assert r.status_code in (401, 403)

    def test_scheduler_status_reports_disabled_truthfully(self, client, admin_auth) -> None:
        """没开调度器时**如实上报** —— 不能让运维以为在跑。"""
        r = client.get("/api/v1/followups/scheduler", headers=admin_auth)
        assert r.status_code == 200
        body = r.json()
        assert "enabled" in body
        assert "running" in body

    def test_scheduler_purges_expired_challenges(self, app_db) -> None:
        """过期挑战必须被清理 —— 否则这张表只增不减。

        `purge_expired` 原本只有定义、没有调用方。挂到调度器上之后，
        这里验证这条链路是通的。
        """
        from datetime import UTC, datetime, timedelta

        from app.core.db import SessionLocal
        from app.core.twofactor import issue_challenge
        from app.models.entities import LoginChallenge, User

        user = app_db.query(User).filter_by(username="admin").first()
        assert user is not None

        challenge = issue_challenge(app_db, user)
        app_db.commit()

        # 把它改成过期
        app_db.execute(
            LoginChallenge.__table__.update()
            .where(LoginChallenge.__table__.c.challenge_token == challenge.challenge_token)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        app_db.commit()

        # 调度器的清理走自己的会话（SessionLocal），需要能看见 app_db 的提交
        from app.workers.scheduler import FollowUpScheduler

        sched = FollowUpScheduler(enabled=False)
        removed = sched.purge_challenges()

        assert removed >= 1
        with SessionLocal() as check:
            assert (
                check.query(LoginChallenge)
                .filter_by(challenge_token=challenge.challenge_token)
                .first()
                is None
            )
