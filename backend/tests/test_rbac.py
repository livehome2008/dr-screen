"""RBAC 权限矩阵测试。

**回归背景**：早期 `require_roles` 的判定写作

    if user.role not in roles and user.role not in ROLE_PERMISSIONS.get(user.role, set()):

`ROLE_PERMISSIONS[role]` 恒包含 role 自身，因此第二个条件**永远为 False**，
整个 `and` 表达式恒为 False —— 权限检查形同虚设，任何登录用户都能访问
审计日志、质控看板、模型注册表等受限端点。

这里把完整矩阵固定下来，防止再次退化。
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.core.security import ROLE_PERMISSIONS, require_roles
from app.models.entities import UserRole


def _allowed(role: UserRole, required: tuple[UserRole, ...]) -> bool:
    """模拟 require_roles 的判定。"""
    dep = require_roles(*required)

    class _User:
        pass

    user = _User()
    user.role = role
    try:
        dep(user=user)
        return True
    except HTTPException:
        return False


#: (用户角色, 所需角色, 是否应放行)
RBAC_MATRIX: list[tuple[UserRole, tuple[UserRole, ...], bool]] = [
    # 技师：只能做技师的事
    (UserRole.TECHNICIAN, (UserRole.TECHNICIAN,), True),
    (UserRole.TECHNICIAN, (UserRole.TECHNICIAN, UserRole.PRIMARY_DOCTOR), True),
    (UserRole.TECHNICIAN, (UserRole.OPHTHALMOLOGIST,), False),
    (UserRole.TECHNICIAN, (UserRole.QC_MANAGER,), False),
    (UserRole.TECHNICIAN, (UserRole.ALGO_ENGINEER,), False),
    (UserRole.TECHNICIAN, (UserRole.AUDITOR,), False),
    (UserRole.TECHNICIAN, (UserRole.ADMIN,), False),
    # 全科医师
    (UserRole.PRIMARY_DOCTOR, (UserRole.TECHNICIAN, UserRole.PRIMARY_DOCTOR), True),
    (UserRole.PRIMARY_DOCTOR, (UserRole.OPHTHALMOLOGIST,), False),
    (UserRole.PRIMARY_DOCTOR, (UserRole.AUDITOR,), False),
    # 眼科医师：可代行技师/全科，但不能做质控/审计/算法
    (UserRole.OPHTHALMOLOGIST, (UserRole.TECHNICIAN,), True),
    (UserRole.OPHTHALMOLOGIST, (UserRole.PRIMARY_DOCTOR,), True),
    (UserRole.OPHTHALMOLOGIST, (UserRole.OPHTHALMOLOGIST,), True),
    (UserRole.OPHTHALMOLOGIST, (UserRole.READING_CENTER_DOCTOR,), True),
    (UserRole.OPHTHALMOLOGIST, (UserRole.QC_MANAGER,), False),
    (UserRole.OPHTHALMOLOGIST, (UserRole.ALGO_ENGINEER,), False),
    (UserRole.OPHTHALMOLOGIST, (UserRole.AUDITOR,), False),
    # 质控员：可做临床与质控，不能做算法工程
    (UserRole.QC_MANAGER, (UserRole.TECHNICIAN,), True),
    (UserRole.QC_MANAGER, (UserRole.OPHTHALMOLOGIST,), True),
    (UserRole.QC_MANAGER, (UserRole.QC_MANAGER,), True),
    (UserRole.QC_MANAGER, (UserRole.ALGO_ENGINEER,), False),
    (UserRole.QC_MANAGER, (UserRole.AUDITOR,), False),
    # 算法工程师：可代行质控
    (UserRole.ALGO_ENGINEER, (UserRole.ALGO_ENGINEER,), True),
    (UserRole.ALGO_ENGINEER, (UserRole.QC_MANAGER,), True),
    (UserRole.ALGO_ENGINEER, (UserRole.AUDITOR,), False),
    # 审计员：只读审计
    (UserRole.AUDITOR, (UserRole.AUDITOR,), True),
    (UserRole.AUDITOR, (UserRole.QC_MANAGER,), True),
    (UserRole.AUDITOR, (UserRole.TECHNICIAN,), False),
    (UserRole.AUDITOR, (UserRole.OPHTHALMOLOGIST,), False),
    # 知识管理员
    (UserRole.MEDICAL_KEEPER, (UserRole.MEDICAL_KEEPER,), True),
    (UserRole.MEDICAL_KEEPER, (UserRole.OPHTHALMOLOGIST,), True),
    (UserRole.MEDICAL_KEEPER, (UserRole.TECHNICIAN,), False),
    # 管理员：全通
    (UserRole.ADMIN, (UserRole.TECHNICIAN,), True),
    (UserRole.ADMIN, (UserRole.AUDITOR,), True),
    (UserRole.ADMIN, (UserRole.ALGO_ENGINEER,), True),
    # 患者端只对自己开放
    (UserRole.PATIENT, (UserRole.PATIENT,), True),
    (UserRole.PATIENT, (UserRole.TECHNICIAN,), False),
    (UserRole.PATIENT, (UserRole.OPHTHALMOLOGIST,), False),
]


@pytest.mark.parametrize(
    ("role", "required", "expected"),
    RBAC_MATRIX,
    ids=[f"{r.value}->{'-'.join(q.value for q in req)}" for r, req, _ in RBAC_MATRIX],
)
def test_rbac_matrix(role: UserRole, required: tuple[UserRole, ...], expected: bool):
    assert _allowed(role, required) is expected


def test_every_role_has_a_permission_entry():
    """每个角色都必须在 ROLE_PERMISSIONS 中有条目，否则会静默变成"无权限"。"""
    for role in UserRole:
        assert role in ROLE_PERMISSIONS, f"角色 {role.value} 缺少权限定义"


def test_每个角色包含自身():
    """角色自身必须包含在权限集合中（否则无法访问自己级别的端点）。"""
    for role, perms in ROLE_PERMISSIONS.items():
        assert role in perms, f"角色 {role.value} 的权限集合应包含自身"


def test_admin_can_do_everything():
    for role in UserRole:
        assert _allowed(UserRole.ADMIN, (role,)) is True


def test_patient_cannot_reach_clinical_endpoints():
    """患者角色不得触及任何临床/运维端点。"""
    for role in UserRole:
        if role is UserRole.PATIENT:
            continue
        assert _allowed(UserRole.PATIENT, (role,)) is False
