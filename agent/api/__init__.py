from .dashboard_routes import dashboard_router
from .model_routes import model_router
from .project_routes import project_router
from .routes import router

__all__ = ["router", "dashboard_router", "project_router", "model_router"]
