"""
Some of the utils used by salt

PLEASE DO NOT ADD ANY NEW FUNCTIONS TO THIS FILE.

New functions should be organized in other files under salt/utils/. Please
consult the dev team if you are unsure where a new function should go.
"""

from pathlib import Path as _Path

# Keep direct imports such as salt.modules.aptpkg working for extensions.
__path__.append(str(_Path(__file__).resolve().parents[1] / "ext" / "compat" / "utils"))
