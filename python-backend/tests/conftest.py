import os

# main creates the demo server at import time. Never use a developer's database in tests.
os.environ["CHATKIT_DB_PATH"] = ":memory:"
