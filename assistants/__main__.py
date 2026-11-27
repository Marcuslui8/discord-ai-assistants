import asyncio
import logging
import sys

from .app import App
from .config import Settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings()
    missing = settings.missing()
    if missing:
        sys.exit("缺少設定：" + ", ".join(missing) + "（請參考 .env.example）")
    asyncio.run(App(settings).run())


if __name__ == "__main__":
    main()
