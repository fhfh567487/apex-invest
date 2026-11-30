"""Test-wide environment.

`app.py` reads ADMIN_EMAIL at import time, so the value has to exist before the
first test module imports the application.
"""

import os

os.environ.setdefault("ADMIN_EMAIL", "admin@example.test")
os.environ.setdefault("FLASK_SECRET_KEY", "test-only-secret")
