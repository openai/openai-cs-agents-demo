"""Validate the small part of the ChatKit protocol used by this text-only demo."""

from __future__ import annotations

import json
from typing import Annotated, Any

from chatkit.types import (
    ItemsListReq,
    ThreadsAddUserMessageReq,
    ThreadsCreateReq,
    ThreadsDeleteReq,
    ThreadsGetByIdReq,
    ThreadsListReq,
    ThreadsUpdateReq,
)
from fastapi import HTTPException, Request
from pydantic import Field, TypeAdapter

MAX_BODY_BYTES = 32 * 1024
MAX_MESSAGE_CHARS = 4000

Operation = (
    ThreadsCreateReq
    | ThreadsAddUserMessageReq
    | ThreadsGetByIdReq
    | ThreadsListReq
    | ItemsListReq
    | ThreadsUpdateReq
    | ThreadsDeleteReq
)
_adapter = TypeAdapter(Annotated[Operation, Field(discriminator="type")])


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate key")
    return obj


async def read_operation(request: Request) -> Operation:
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Expected application/json")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise HTTPException(413, "Request too large")
        body.extend(chunk)
    try:
        data = json.loads(body.decode(), object_pairs_hook=_unique_keys)
        operation = _adapter.validate_python(data, strict=True)
        if data["params"].keys() - type(operation.params).model_fields.keys():
            raise ValueError("Invalid operation parameters")
    except (ValueError, RecursionError):
        raise HTTPException(400, "Invalid or unsupported ChatKit request") from None

    if isinstance(operation, (ThreadsCreateReq, ThreadsAddUserMessageReq)):
        message = operation.params.input
        if (
            message.attachments
            or message.inference_options.model is not None
            or message.inference_options.tool_choice is not None
            or any(part.type != "input_text" for part in message.content)
            or not "".join(part.text for part in message.content).strip()
        ):
            raise HTTPException(400, "Expected a text message")
        if sum(len(part.text) for part in message.content) > MAX_MESSAGE_CHARS:
            raise HTTPException(413, "Message too long")
    elif isinstance(operation, (ThreadsListReq, ItemsListReq)):
        if operation.params.limit is not None and not 1 <= operation.params.limit <= 100:
            raise HTTPException(400, "Invalid page size")
    elif isinstance(operation, ThreadsUpdateReq) and (
        not operation.params.title.strip() or len(operation.params.title) > 200
    ):
        raise HTTPException(400, "Invalid thread title")
    return operation
