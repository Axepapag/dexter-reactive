"""
Hybrid execution wrapper that routes tool intents between HTTP API and CLI fallback.

Routes:
- Non-path-bound intents -> HTTP API via ForgeSubmitRequest
- Path-bound file operations -> CLI fallback with alerting

Alerting for path-bound operations tracks schema refactoring urgency via
logging and metrics.
"""

import logging
from typing import Dict, Any, Optional, Union
from dataclasses import dataclass, field
from enum import Enum

logger = logging.getLogger(__name__)


class RouteType(Enum):
    """Execution route types"""
    HTTP_API = "http_api"
    CLI_FALLBACK = "cli_fallback"


@dataclass
class ForgeSubmitRequest:
    """Request structure for HTTP API submission"""
    tool: str
    args: Dict[str, Any]
    action: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ExecutionResult:
    """Standardized execution result"""
    status: str  # 'success', 'error', 'fallback'
    result: Any
    route: RouteType
    metadata: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


class ToolRouter:
    """
    Hybrid execution wrapper that routes tool intents.
    
    Routing logic:
    - Non-path-bound tool intents -> HTTP API via ForgeSubmitRequest
    - Path-bound file operations -> CLI fallback
    - Fallbacks trigger logging + metrics to track schema refactoring urgency
    """
    
    # Define tools/actions requiring CLI fallback (path-bound operations)
    PATH_BOUND_OPERATIONS = {
        'file', 'file_ops',
        'read_file', 'write_file', 'replace_text',
        'list_files', 'list_dir', 'list_directory',
        'copy_file', 'move_file', 'delete_file'
    }
    
    def __init__(
        self,
        http_client=None,
        metrics=None,
        cli_executor=None,
        enable_metrics: bool = True
    ):
        """
        Initialize the tool router.
        
        Args:
            http_client: HTTP client for API submissions (with submit() method)
            metrics: Metrics collector (with increment() and tag() methods)
            cli_executor: CLI execution handler
            enable_metrics: Whether to collect metrics
        """
        self.http_client = http_client
        self.metrics = metrics
        self.cli_executor = cli_executor or self._default_cli_executor
        self.enable_metrics = enable_metrics
        
        # Track fallback statistics
        self.fallback_stats = {
            'total': 0,
            'by_tool': {},
            'by_action': {}
        }
    
    def route(
        self,
        tool: str,
        action: str,
        params: Dict[str, Any],
        metadata: Optional[Dict[str, Any]] = None
    ) -> ExecutionResult:
        """
        Route a tool intent based on type (path-bound or API-bound).
        
        Args:
            tool: The tool name
            action: The action to perform  
            params: Action parameters
            metadata: Optional metadata for the request
            
        Returns:
            ExecutionResult with status, result, and route info
        """
        if self._is_path_bound_operation(tool, action):
            return self._execute_cli_fallback(tool, action, params, metadata or {})
        else:
            return self._execute_http_api(tool, action, params, metadata or {})
    
    def _is_path_bound_operation(self, tool: str, action: str) -> bool:
        """
        Determine if an operation is path-bound requiring CLI fallback.
        
        Args:
            tool: The tool name
            action: The action name
            
        Returns:
            True if CLI fallback is needed
        """
        tool_lower = tool.lower()
        action_lower = action.lower()
        
        # Check if tool or action is in path-bound set
        is_path_bound = (
            tool_lower in self.PATH_BOUND_OPERATIONS or
            action_lower in self.PATH_BOUND_OPERATIONS or
            'path' in params or 'directory' in params or 'file' in params
        )
        
        return is_path_bound
    
    def _execute_http_api(
        self,
        tool: str,
        action: str,
        params: Dict[str, Any],
        metadata: Dict[str, Any]
    ) -> ExecutionResult:
        """
        Execute via HTTP API using ForgeSubmitRequest.
        
        Args:
            tool: The tool name
            action: The action name
            params: Action parameters
            metadata: Request metadata
            
        Returns:
            ExecutionResult from HTTP API call
        """
        request = ForgeSubmitRequest(
            tool=tool,
            args={"action": action, "params": params},
            action=action,
            metadata=metadata
        )
        
        logger.info(f"Routing to HTTP API: {tool}.{action}")
        
        try:
            if self.http_client:
                response = self.http_client.submit(request)
                return ExecutionResult(
                    status='success',
                    result=self._parse_response(response),
                    route=RouteType.HTTP_API,
                    metadata={
                        'request_id': metadata.get('request_id'),
                        'tool': tool,
                        'action': action
                    }
                )
            else:
                raise RuntimeError("HTTP client not configured for API routing")
                
        except Exception as e:
            logger.error(f"HTTP API execution failed: {e}")
            return ExecutionResult(
                status='error',
                result=None,
                route=RouteType.HTTP_API,
                error=str(e),
                metadata={'tool': tool, 'action': action}
            )
    
    def _execute_cli_fallback(
        self,
        tool: str,
        action: str,
        params: Dict[str, Any],
        metadata: Dict[str, Any]
    ) -> ExecutionResult:
        """
        Execute via CLI fallback with alerting (log + metrics).
        
        This method tracks all path-bound fallbacks to monitor schema
        refactoring urgency.
        
        Args:
            tool: The tool name
            action: The action name
            params: Action parameters
            metadata: Request metadata
            
        Returns:
            ExecutionResult from CLI execution
        """
        # Update statistics
        self.fallback_stats['total'] += 1
        self.fallback_stats['by_tool'][tool] = self.fallback_stats['by_tool'].get(tool, 0) + 1
        self.fallback_stats['by_action'][action] = self.fallback_stats['by_action'].get(action, 0) + 1
        
        # ALERT: Log the fallback with urgency context
        logger.warning(
            f"CLI FALLBACK TRIGGERED: Path-bound operation '{tool}.{action}' required CLI fallback. "
            f"Total fallbacks: {self.fallback_stats['total']}. "
            f"Schema refactoring may be needed for tool '{tool}' action '{action}'. "
            f"Urgency: {'HIGH' if self.fallback_stats['total'] > 100 else 'MEDIUM'}"
        )
        
        # ALERT: Metrics tracking
        if self.enable_metrics and self.metrics:
            self.metrics.increment('tool_router.cli_fallback')
            self.metrics.tag('tool', tool)
            self.metrics.tag('action', action)
            self.metrics.tag('urgency', 'high' if self.fallback_stats['total'] > 100 else 'medium')
        
        # Execute via CLI
        try:
            result = self.cli_executor(tool, action, params)
            
            return ExecutionResult(
                status='fallback',  # Indicates this was a fallback path
                result=result,
                route=RouteType.CLI_FALLBACK,
                metadata={
                    '_routing': 'cli_fallback',
                    'tool': tool,
                    'action': action,
                    'fallback_count': self.fallback_stats['total'],
                    'urgency': 'high' if self.fallback_stats['total'] > 100 else 'medium'
                }
            )
            
        except Exception as e:
            logger.error(f"CLI fallback execution failed for {tool}.{action}: {e}")
            return ExecutionResult(
                status='error',
                result=None,
                route=RouteType.CLI_FALLBACK,
                error=str(e),
                metadata={'tool': tool, 'action': action}
            )
    
    def _default_cli_executor(
        self,
        tool: str,
        action: str,
        params: Dict[str, Any]
    ) -> Any:
        """
        Default CLI execution handler.
        
        Args:
            tool: The tool name
            action: The action name
            params: Action parameters
            
        Returns:
            Result from CLI execution
        """
        logger.debug(f"Executing CLI command: {tool} {action} {params}")
        # This would interface with actual CLI implementation
        # Placeholder for direct subprocess or CLI bridge
        return {"cli_result": "execution_completed", "tool": tool, "action": action}
    
    def _parse_response(self, response) -> Dict[str, Any]:
        """
        Parse HTTP API response.
        
        Args:
            response: Raw response from HTTP API
            
        Returns:
            Parsed result dictionary
        """
        if isinstance(response, dict):
            return response
        if hasattr(response, 'json'):
            return response.json()
        if hasattr(response, 'text'):
            return {'response': response.text}
        return {'response': str(response)}
    
    def get_fallback_stats(self) -> Dict[str, Any]:
        """
        Get current fallback statistics.
        
        Returns:
            Dictionary of fallback statistics
        """
        return {
            **self.fallback_stats,
            'urgency': 'high' if self.fallback_stats['total'] > 100 else 'medium'
        }
    
    def reset_stats(self):
        """Reset fallback statistics."""
        self.fallback_stats = {'total': 0, 'by_tool': {}, 'by_action': {}}


def get_tool_router(
    http_client=None,
    metrics=None,
    cli_executor=None,
    enable_metrics: bool = True
) -> ToolRouter:
    """
    Factory function to get a configured ToolRouter instance.
    
    Args:
        http_client: Optional HTTP client for API submissions
        metrics: Optional metrics collector
        cli_executor: Optional CLI execution handler
        enable_metrics: Whether to enable metrics collection
        
    Returns:
        Configured ToolRouter instance
    """
    return ToolRouter(
        http_client=http_client,
        metrics=metrics,
        cli_executor=cli_executor,
        enable_metrics=enable_metrics
    )


# Convenience function for direct routing
def route_intent(
    tool: str,
    action: str,
    params: Dict[str, Any],
    router: Optional[ToolRouter] = None
) -> ExecutionResult:
    """
    Convenience function to route a tool intent.
    
    Args:
        tool: The tool name
        action: The action to perform
        params: Action parameters
        router: Optional ToolRouter instance (creates default if None)
        
    Returns:
        ExecutionResult from routing
    """
    if router is None:
        router = get_tool_router()
    return router.route(tool, action, params)
