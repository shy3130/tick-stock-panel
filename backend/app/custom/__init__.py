"""Backend secondary-development modules.

Copy ``_template.py.example`` to a non-underscore ``.py`` module to enable it.
"""
from app.strategy_library import library_root

_root = library_root()
if _root is not None:
    # Core modules have priority. Never put the library on global sys.path.
    __path__.append(str(_root / "backend/app/custom"))
