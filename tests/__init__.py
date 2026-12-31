import os
import warnings

# Unit tests must not call Wayback or Google Trends. Trend tests inject fakes.
os.environ.setdefault("FEATURE_TREND_LOOKUP", "false")

# Starlette's TestClient warns when the installed httpx is the v1 package the VPS venv uses.
warnings.filterwarnings(
    "ignore",
    message="Using `httpx` with `starlette.testclient` is deprecated",
)
