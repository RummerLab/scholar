"""Shorthands for scraper messages. ``logging_config.setup_logging`` decides where they go."""

import logging

logger = logging.getLogger(__name__)


def print_error(message: object) -> None:
    logger.error("%s", message)


def print_warn(message: object) -> None:
    logger.warning("%s", message)


def print_info(message: object) -> None:
    logger.info("%s", message)


def print_misc(*args: object) -> None:
    logger.info("%s", " ".join(str(arg) for arg in args))
