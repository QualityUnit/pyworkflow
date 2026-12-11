"""V1 API routes."""

from fastapi import APIRouter

from app.dependencies.auth import PROTECTED_API_DEPENDENCIES
from app.rest.v1.health import router as health_router
from app.rest.v1.runs import router as runs_router
from app.rest.v1.workflows import router as workflows_router

router = APIRouter()

# The only unauthenticated route. It reports liveness and exposes no workflow data.
router.include_router(health_router, tags=["health"])

# Everything else requires authentication. Add new routers here, not to `router` above.
protected_router = APIRouter(dependencies=PROTECTED_API_DEPENDENCIES)
protected_router.include_router(workflows_router, prefix="/workflows", tags=["workflows"])
protected_router.include_router(runs_router, prefix="/runs", tags=["runs"])
router.include_router(protected_router)
