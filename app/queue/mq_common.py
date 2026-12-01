from __future__ import annotations

import json

from app.exceptions import InputFormatException
from app.logging import get_logger
from app.queue import metrics

logger = get_logger(__name__)


@metrics.common_message_parsing_time.time()
def common_message_parser(message: str | bytes):
    try:
        # Due to RHCLOUD-3610 we're receiving messages with invalid unicode code points (invalid surrogate pairs)
        # Python pretty much ignores that but it is not possible to store such strings in the database (db INSERTS
        # blow up)
        parsed_message = json.loads(message)
        return parsed_message
    except (TypeError, ValueError) as exc:
        # The "extra" dict cannot have a key named "msg" or "message"
        # otherwise an exception in thrown in the logging code
        logger.exception("Unable to parse json message from message queue", extra={"incoming_message": message})
        metrics.common_message_parsing_failure.labels("invalid").inc()
        raise InputFormatException("Invalid Kafka JSON message") from exc


def decode_kafka_headers(headers: list[tuple[str, bytes]] | None) -> dict[str, str]:
    """Decode Kafka message headers into a plain dict of strings."""
    result = {}
    try:
        for key, value in headers or []:
            result[key] = value.decode("utf-8") if isinstance(value, bytes) else value
    except UnicodeDecodeError as exc:
        raise InputFormatException("Invalid UTF-8 in Kafka message headers") from exc
    return result
