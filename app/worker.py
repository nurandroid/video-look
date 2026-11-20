import logging
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("worker")

POLL_SECONDS = 5


def main() -> None:
    log.info("worker started")
    while True:
        # Обработка видео появится в задаче 3.
        log.info("worker alive")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
