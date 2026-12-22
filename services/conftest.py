import os

os.environ.setdefault("JWT_SECRET", "test-only-secret-0123456789abcdef")  # auth.py가 import 때 읽는다
