"""The one Jinja environment of the templates of the dashboard.

``app.py`` and ``auth.py`` render their pages with :data:`templates`, so that every
page, ``sign_in.html`` included, sees the same filters and globals. Each module
registers those it defines: ``auth.py`` the global ``signed_in_user``, ``app.py``
the rest. ``app.py`` imports ``auth.py``, so both are registered before the first
request.
"""

from __future__ import annotations

from pathlib import Path

from fastapi.templating import Jinja2Templates

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
