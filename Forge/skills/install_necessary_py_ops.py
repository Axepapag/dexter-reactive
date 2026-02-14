import subprocess
import sys
from typing import Dict, Any, List

__tool_prefix__ = "py_ops"

def install_necessary_packages(packages: List[str] = ["fastapi", "uvicorn"]) -> Dict[str, Any]:
    '''
    Installs necessary Python packages using pip via subprocess.
    
    Args:
        packages (List[str]): A list of package names to install. 
                             Defaults to ["fastapi", "uvicorn"].
                             
    Returns:
        Dict[str, Any]: A dictionary containing success status and the installation output or error.
    '''
    try:
        # Use sys.executable to ensure installation occurs in the current environment
        command = [sys.executable, "-m", "pip", "install"] + packages
        
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True
        )
        
        return {
            "success": True,
            "data": {
                "stdout": result.stdout,
                "packages_installed": packages
            }
        }
    except subprocess.CalledProcessError as e:
        return {
            "success": False,
            "error": f"Installation failed with exit code {e.returncode}: {e.stderr or e.stdout}"
        }
    except Exception as e:
        return {
            "success": False,
            "error": f"An unexpected error occurred: {str(e)}"
        }

def check_package_installed(package_name: str) -> Dict[str, Any]:
    '''
    Checks if a specific package is currently installed in the environment.
    
    Args:
        package_name (str): The name of the package to check.
        
    Returns:
        Dict[str, Any]: Success status and a boolean indicating if the package exists.
    '''
    try:
        import importlib.util
        spec = importlib.util.find_spec(package_name)
        installed = spec is not None
        return {
            "success": True,
            "data": {
                "package": package_name,
                "is_installed": installed
            }
        }
    except Exception as e:
        return {
            "success": False,
            "error": str(e)
        }