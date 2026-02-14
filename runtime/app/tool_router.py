# core/runtime/app/tool_router.py
"""
Tool Router Module for Tandem Infrastructure
Resolves schema-router coupling by providing centralized routing logic.
"""
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    # Forward declaration to avoid circular dependency with api_server
    from api_server import ForgeSubmitRequest

class ToolRouter:
    """
    Handles schema-aware routing for ForgeSubmitRequest objects.
    Determines if a request targets a path-bound file operation or 
    defaults to CLI/tool execution fallback.
    """

    VALID_PATH_OPS = ['list_dir', 'read_file', 'write_file']

    def _is_path_bound_operation(self, request: 'ForgeSubmitRequest') -> bool:
        """
        Inspects ForgeSubmitRequest for path/op parameters before enforcing CLI fallback.
        
        Args:
            request: The incoming ForgeSubmitRequest object.
            
        Returns:
            bool: True if the request contains valid path-bound operation parameters.
        """
        # Validate presence of 'path'
        if not hasattr(request, 'path') or not request.path:
            return False
            
        # Validate presence of 'op'
        if not hasattr(request, 'op') or not request.op:
            return False
            
        # Validate operation is a recognized path-bound literal
        if request.op not in self.VALID_PATH_OPS:
            return False
            
        return True
