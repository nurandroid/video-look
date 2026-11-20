import asyncio
import logging
import shutil
import tempfile
from pathlib import Path

from app.services import processing

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("worker")

POLL_SECONDS = 5


def remove_stale_tempdirs() -> None:
    # Каталоги процесса, убитого посреди обработки (SIGKILL): restart сохраняет /tmp
    # контейнера. Worker в контейнере один, живых каталогов в этот момент нет.
    for path in Path(tempfile.gettempdir()).glob("videolook-*"):
        shutil.rmtree(path, ignore_errors=True)


async def run() -> None:
    log.info("worker started")
    remove_stale_tempdirs()
    while True:
        try:
            busy = await processing.run_once()
        except Exception:
            # БД или S3 недоступны: повторим в следующем цикле.
            log.exception("worker cycle failed")
            busy = False
        if not busy:
            await asyncio.sleep(POLL_SECONDS)


if __name__ == "__main__":
    asyncio.run(run())
