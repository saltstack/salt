"""
Execution Module Directory
"""

from pathlib import Path as _Path

# Keep direct imports such as salt.modules.aptpkg working for extensions.
__path__.append(str(_Path(__file__).resolve().parents[1] / "ext" / "compat" / "modules"))
