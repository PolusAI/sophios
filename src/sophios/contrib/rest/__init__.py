"""Clean, stateless FastAPI compiler service for self-contained 0.2.0 `.wic` workflows."""
from .api import app, create_app

__all__ = ["app", "create_app"]
