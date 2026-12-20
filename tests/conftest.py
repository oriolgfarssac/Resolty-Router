"""Tests never read the developer's .env files, and run paid endpoints against mocked providers only."""
import os

os.environ["GATEWAY_ENV_FILES"] = "false"
os.environ.setdefault("GATEWAY_ALLOW_PAID_INFERENCE", "true")
