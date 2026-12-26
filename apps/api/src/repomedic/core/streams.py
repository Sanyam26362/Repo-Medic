"""Typed async Redis Streams transport helpers (producer, consumer groups, DLQ)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.asyncio import Redis
from redis.exceptions import ResponseError

TOPIC_INDEXING = "repomedic.indexing"
TOPIC_RUNS = "repomedic.runs"

_REQUIRED_FIELDS: frozenset[str] = frozenset(
    {"outbox_id", "topic", "aggregate_type", "aggregate_id", "payload", "created_at"}
)


def dlq_stream_name(stream: str) -> str:
    """Return the dead-letter stream name for the given stream."""
    return f"{stream}:dlq"


class StreamMessageDecodeError(ValueError):
    """Raised when a raw Redis Stream entry cannot be decoded into a StreamMessage."""


class StreamMessage(BaseModel):
    """Strict typed envelope transported over RepoMedic Redis Streams."""

    model_config = ConfigDict(frozen=True)

    message_id: str
    stream: str
    outbox_id: int = Field(ge=1)
    topic: str = Field(min_length=1)
    aggregate_type: str = Field(min_length=1)
    aggregate_id: str = Field(min_length=1)
    payload: dict[str, object]
    created_at: str = Field(min_length=1)

    def to_stream_fields(self) -> dict[str, str]:
        """Serialize message fields into Redis Stream string key/value pairs."""
        return serialize_outbox_fields(
            outbox_id=self.outbox_id,
            topic=self.topic,
            aggregate_type=self.aggregate_type,
            aggregate_id=self.aggregate_id,
            payload=self.payload,
            created_at=self.created_at,
        )

    @classmethod
    def from_stream_fields(
        cls,
        *,
        message_id: str,
        stream: str,
        fields: Mapping[str, object],
    ) -> StreamMessage:
        """Decode and validate a Redis Stream entry into a `StreamMessage`."""
        missing = sorted(key for key in _REQUIRED_FIELDS if key not in fields)
        if missing:
            raise StreamMessageDecodeError(
                f"Missing required stream fields: {', '.join(missing)}"
            )

        raw_payload = fields["payload"]
        if not isinstance(raw_payload, str):
            raise StreamMessageDecodeError("Field 'payload' must be a JSON string")

        try:
            decoded_payload = json.loads(raw_payload)
        except json.JSONDecodeError as exc:
            raise StreamMessageDecodeError(f"Invalid JSON in 'payload': {exc}") from exc

        if not isinstance(decoded_payload, dict):
            raise StreamMessageDecodeError("Field 'payload' must decode to a JSON object")

        raw_outbox_id = fields["outbox_id"]
        if isinstance(raw_outbox_id, bool) or not isinstance(raw_outbox_id, (str, int)):
            raise StreamMessageDecodeError("Field 'outbox_id' must be an integer string")

        try:
            outbox_id = int(raw_outbox_id)
        except ValueError as exc:
            raise StreamMessageDecodeError(f"Invalid integer 'outbox_id': {raw_outbox_id}") from exc

        try:
            return cls(
                message_id=message_id,
                stream=stream,
                outbox_id=outbox_id,
                topic=str(fields["topic"]),
                aggregate_type=str(fields["aggregate_type"]),
                aggregate_id=str(fields["aggregate_id"]),
                payload={str(k): v for k, v in decoded_payload.items()},
                created_at=str(fields["created_at"]),
            )
        except ValidationError as exc:
            raise StreamMessageDecodeError(f"Invalid stream message fields: {exc}") from exc


@dataclass(frozen=True, slots=True)
class RawStreamMessage:
    """Undecoded Redis Stream entry preserving raw fields for retry/DLQ handling."""

    message_id: str
    stream: str
    fields: dict[str, str]

    def parse(self) -> StreamMessage:
        """Decode and validate this entry into a typed `StreamMessage`."""
        return StreamMessage.from_stream_fields(
            message_id=self.message_id,
            stream=self.stream,
            fields=self.fields,
        )


class StreamPublisher(Protocol):
    """Callable protocol for publishing string fields to a Redis Stream."""

    async def __call__(self, stream: str, fields: Mapping[str, str], /) -> str: ...


def serialize_outbox_fields(
    *,
    outbox_id: int,
    topic: str,
    aggregate_type: str,
    aggregate_id: str,
    payload: Mapping[str, object],
    created_at: str | datetime,
) -> dict[str, str]:
    """Serialize outbox envelope fields into flat Redis Stream string values."""
    created_str = created_at.isoformat() if isinstance(created_at, datetime) else created_at
    return {
        "outbox_id": str(outbox_id),
        "topic": topic,
        "aggregate_type": aggregate_type,
        "aggregate_id": aggregate_id,
        "payload": json.dumps(payload, separators=(",", ":"), sort_keys=True),
        "created_at": created_str,
    }


def _normalize_fields(raw_fields: Mapping[object, object]) -> dict[str, str]:
    return {str(k): str(v) for k, v in raw_fields.items()}


async def publish_stream_message(
    redis: Redis,
    stream: str,
    fields: Mapping[str, str],
) -> str:
    """Append an entry to a Redis Stream via `XADD` and return its message ID."""
    # redis-py's typed FieldT dict is invariant over key/value union types.
    redis_field_t = bytes | bytearray | memoryview | str | int | float
    entry_fields: dict[redis_field_t, redis_field_t] = {}
    for key, value in fields.items():
        entry_fields[key] = value
    message_id = await redis.xadd(stream, entry_fields)
    return str(message_id)


async def ensure_consumer_group(
    redis: Redis,
    stream: str,
    group: str,
) -> None:
    """Idempotently create a Redis Streams consumer group starting from ID `0`."""
    try:
        await redis.xgroup_create(name=stream, groupname=group, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def read_group_messages(
    redis: Redis,
    *,
    stream: str,
    group: str,
    consumer: str,
    count: int = 10,
    block_ms: int = 1000,
) -> list[RawStreamMessage]:
    """Read new entries for a consumer group via `XREADGROUP` (`>`)."""
    response = await redis.xreadgroup(
        groupname=group,
        consumername=consumer,
        streams={stream: ">"},
        count=count,
        block=block_ms,
    )
    if not response:
        return []

    # redis-py 8.x XReadGroupResponse union includes non-tuple RESP variants.
    stream_batches = cast(
        list[tuple[object, list[tuple[object, Mapping[object, object]]]]],
        response,
    )
    messages: list[RawStreamMessage] = []
    for stream_name, entries in stream_batches:
        resolved_stream = str(stream_name)
        for message_id, raw_fields in entries:
            messages.append(
                RawStreamMessage(
                    message_id=str(message_id),
                    stream=resolved_stream,
                    fields=_normalize_fields(raw_fields),
                )
            )
    return messages


async def ack_message(
    redis: Redis,
    *,
    stream: str,
    group: str,
    message_id: str,
) -> int:
    """Acknowledge a processed entry via `XACK`."""
    acked = await redis.xack(stream, group, message_id)
    return int(acked)


async def reclaim_stale_messages(
    redis: Redis,
    *,
    stream: str,
    group: str,
    consumer: str,
    min_idle_time_ms: int,
    count: int = 10,
) -> list[RawStreamMessage]:
    """Claim pending idle entries via `XAUTOCLAIM` for crashed-worker recovery."""
    # redis-py xautoclaim returns [next_start_id, [(msg_id, fields), ...], deleted_ids]
    result = await redis.xautoclaim(
        name=stream,
        groupname=group,
        consumername=consumer,
        min_idle_time=min_idle_time_ms,
        start_id="0-0",
        count=count,
    )
    raw_entries = cast(list[tuple[object, Mapping[object, object]]], result[1])
    messages: list[RawStreamMessage] = []
    for message_id, raw_fields in raw_entries:
        if raw_fields is None:
            continue
        messages.append(
            RawStreamMessage(
                message_id=str(message_id),
                stream=stream,
                fields=_normalize_fields(raw_fields),
            )
        )
    return messages


async def get_delivery_count(
    redis: Redis,
    *,
    stream: str,
    group: str,
    message_id: str,
) -> int:
    """Return the delivery count for a pending message via `XPENDING` range."""
    entries = await redis.xpending_range(
        name=stream,
        groupname=group,
        min=message_id,
        max=message_id,
        count=1,
    )
    if not entries:
        return 0
    return int(entries[0]["times_delivered"])


async def send_to_dlq(
    redis: Redis,
    *,
    stream: str,
    group: str,
    message: RawStreamMessage | StreamMessage,
    error: str,
    deliveries: int | None = None,
) -> str:
    """Copy a poison/exhausted message to `<stream>:dlq` and `XACK` the original."""
    dlq_stream = dlq_stream_name(stream)
    original_fields = (
        message.to_stream_fields() if isinstance(message, StreamMessage) else dict(message.fields)
    )
    dlq_fields: dict[str, str] = {
        "original_stream": stream,
        "original_message_id": message.message_id,
        "error": error[:2000],
        "failed_at": datetime.now(UTC).isoformat(),
        "original_fields": json.dumps(original_fields, separators=(",", ":"), sort_keys=True),
    }
    if deliveries is not None:
        dlq_fields["deliveries"] = str(deliveries)

    dlq_message_id = await publish_stream_message(redis, dlq_stream, dlq_fields)
    await ack_message(redis, stream=stream, group=group, message_id=message.message_id)
    return dlq_message_id
