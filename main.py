import os

from loguru import logger

from app.core.app import app  # noqa: F401
from app.core.config import settings

if __name__ == "__main__" and settings.APP_ENV != "vercel":
    import uvicorn

    PORT = os.getenv("PORT", settings.PORT)
    reload = settings.APP_ENV == "development"
    logger.info(f"Starting Watchly: APP_ENV={settings.APP_ENV} reload={reload} port={PORT}")
    # No access log: it prints every request path, and the path starts with the account token.
    uvicorn.run("app.core.app:app", host="0.0.0.0", port=int(PORT), reload=reload, access_log=False)
