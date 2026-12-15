"""Base record types for addons and the foundation's own grant claims."""

from .base import AngeeDataModel, AngeeModel
from .grants import GrantOrigin

__all__ = ["AngeeDataModel", "AngeeModel", "GrantOrigin"]
