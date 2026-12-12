"""体积限制：读取与修改。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from .. import limits
from ..db import get_session

router = APIRouter(prefix="/api/settings", tags=["settings"])


class LimitsUpdate(BaseModel):
    values: dict[str, float]


@router.get("/limits")
async def get_limits():
    """带默认值与中文用途说明，前端直接渲染。"""
    return {"items": limits.snapshot()}


@router.put("/limits")
async def put_limits(payload: LimitsUpdate, session: AsyncSession = Depends(get_session)):
    items = await limits.save_to_db(session, payload.values)
    await session.commit()
    return {"items": items}
