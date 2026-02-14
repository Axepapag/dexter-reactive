"""
API entry point for uvicorn.
This module imports and exposes the FastAPI app from core.api
"""
from core.api import app

__all__ = ["app"]
