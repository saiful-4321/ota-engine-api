from fastapi import APIRouter

from app.helpers.common import common_response

router = APIRouter()


@router.get("/health")
def read_health():
    """Says only that the engine runs: anyone can open it, so nothing about the server is told."""
    return common_response(200, "success")
