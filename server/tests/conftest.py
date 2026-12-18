"""Environment for the tests, set before app.py/auth.py are imported."""

import os
import tempfile

os.environ.setdefault("LESPHOTOS_SECRET", "test-secret-not-for-production-use")
os.environ.setdefault("LESPHOTOS_DATA_DIR", tempfile.mkdtemp(prefix="lesphotos-test-"))
