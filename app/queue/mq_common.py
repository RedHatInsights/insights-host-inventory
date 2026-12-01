from __future__ import annotations

import json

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
    except json.decoder.JSONDecodeError:
        # The "extra" dict cannot have a key named "msg" or "message"
        # otherwise an exception in thrown in the logging code
        logger.exception("Unable to parse json message from message queue", extra={"incoming_message": message})
        metrics.common_message_parsing_failure.labels("invalid").inc()
        raise


def decode_kafka_headers(
    headers: list[tuple[str, bytes]] | None, *, skip_invalid_utf8: bool = False
) -> dict[str, str]:
    """Decode Kafka headers. Audit callers can skip optional headers with invalid UTF-8."""
    result = {}
    for key, value in headers or []:
        try:
            result[key] = value.decode("utf-8") if isinstance(value, bytes) else value
        except UnicodeDecodeError:
            if not skip_invalid_utf8:
                raise
    return result
