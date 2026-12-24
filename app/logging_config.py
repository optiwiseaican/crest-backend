import logging

from .config import settings


def configure_logging(level=None):
    """Console logging for the whole app. Level comes from LOG_LEVEL unless given."""
    if level is None:
        level = getattr(logging, str(settings.LOG_LEVEL).upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger().setLevel(level)
