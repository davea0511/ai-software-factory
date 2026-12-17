import warnings

# Starlette's TestClient warns when the installed httpx is the v1 package the VPS venv uses.
warnings.filterwarnings(
    "ignore",
    message="Using `httpx` with `starlette.testclient` is deprecated",
)
