from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.db.models import Role, User
from app.db.session import get_session
from app.schemas.auth import RoleIn, UserOut
from app.services.auth import CannotDemoteSelf, UserNotFound, change_role

router = APIRouter(prefix="/api/users", tags=["users"])


@router.patch("/{user_id}/role", response_model=UserOut)
async def set_role(
    user_id: int,
    data: RoleIn,
    admin: Annotated[User, Depends(require_role(Role.admin))],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    try:
        return await change_role(session, admin, user_id, data.role)
    except CannotDemoteSelf:
        raise HTTPException(status_code=400, detail="Admin cannot demote themselves") from None
    except UserNotFound:
        raise HTTPException(status_code=404, detail="User not found") from None
