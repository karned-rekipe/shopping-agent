from adapters.input.fastapi.routers import AdminRouter, AgentRunRouter
from adapters.input.fastapi.dependencies import require_authenticated_request
from arclith import Arclith
from fastapi import Depends, FastAPI
from infrastructure.containers.agent_run_container import build_agent_run_service
from infrastructure.purge_registry import purge_registry


def register_routers(app: FastAPI, arclith: Arclith) -> None:
    protected = [Depends(require_authenticated_request)]
    service, logger = build_agent_run_service(arclith)
    purge_registry.register("agent_runs", service.purge)
    app.include_router(AgentRunRouter(service, logger).router, dependencies=protected)
    app.include_router(AdminRouter(purge_registry).router, dependencies=protected)
