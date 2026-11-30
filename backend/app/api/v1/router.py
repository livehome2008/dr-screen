"""API v1 路由聚合。"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1.endpoints import auth, metrics, ops, orders, patient, rag, registry, tasks, three

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(orders.router)
api_router.include_router(rag.router)
api_router.include_router(three.router)
api_router.include_router(metrics.router)
api_router.include_router(ops.router)
api_router.include_router(registry.router)
api_router.include_router(tasks.router)
api_router.include_router(patient.router)
