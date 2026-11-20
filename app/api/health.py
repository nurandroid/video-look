from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.db.session import check_db
from app.services.storage import check_storage

router = APIRouter()


@router.get("/health")
async def health() -> JSONResponse:
    result: dict[str, str] = {}
    for name, check in (("db", check_db), ("minio", check_storage)):
        try:
            await check()
            result[name] = "ok"
        except Exception as exc:
            result[name] = f"error: {type(exc).__name__}"
    status = 200 if all(v == "ok" for v in result.values()) else 503
    return JSONResponse(result, status_code=status)
