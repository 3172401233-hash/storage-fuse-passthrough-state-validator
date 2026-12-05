"""Declarative event-stream runner.

A scenario is a list of event dicts (or a JSON document with
``page_size`` and ``events``).  Supported event types::

    {"type": "seed",       "inode": 1, "data": "OLD"}        # data|hex|b64
    {"type": "open",       "id": "r1", "inode": 1, "mode": "r",
                           "direct_io": false, "cache": "cached",
                           "passthrough": false}
    {"type": "read",       "handle": "r1", "offset": 0, "length": 16}
    {"type": "write",      "handle": "w1", "offset": 0, "data": "NEW"}
    {"type": "truncate",   "inode": 1, "size": 6, "source": "passthrough",
                           "handle": "w1"}
    {"type": "invalidate", "inode": 1, "offset": 0, "length": 4096,
                           "reason": "notify_inval_inode"}
    {"type": "restart"}
    {"type": "close",      "handle": "r1"}
    {"type": "backend_write", "inode": 1, "offset": 0, "data": "X"}
    {"type": "recover",    "inode": 1}

The runner feeds events to :class:`PassthroughFSM` and returns the final
validator report.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Union

from .fsm import PassthroughFSM
from .model import ValidationReport, decode_bytes
from .report import build_report


class ScenarioError(ValueError):
    pass


@dataclass
class ScenarioResult:
    fsm: PassthroughFSM
    report: ValidationReport


def _data(event: Mapping[str, Any], field: str = "data") -> bytes:
    if field in event and event[field] is not None:
        return decode_bytes(event[field])
    if "hex" in event and event["hex"] is not None:
        try:
            return bytes.fromhex(str(event["hex"]))
        except ValueError as exc:
            raise ScenarioError("invalid hex in event: %r" % (event,)) from exc
    if "b64" in event and event["b64"] is not None:
        import base64

        try:
            return base64.b64decode(str(event["b64"]))
        except Exception as exc:  # noqa: BLE001 - scenario input validation
            raise ScenarioError("invalid b64 in event: %r" % (event,)) from exc
    raise ScenarioError("event is missing data/hex/b64: %r" % (event,))


def _require(event: Mapping[str, Any], key: str, index: int) -> Any:
    if key not in event or event[key] is None:
        raise ScenarioError("event #%d (%s) missing required field %r"
                            % (index, event.get("type"), key))
    return event[key]


def apply_event(fsm: PassthroughFSM, event: Mapping[str, Any], index: int = 0) -> Any:
    if not isinstance(event, Mapping):
        raise ScenarioError("event #%d must be an object, got %r" % (index, type(event)))
    event_type = event.get("type")
    if not event_type:
        raise ScenarioError("event #%d has no type: %r" % (index, event))

    if event_type == "seed":
        inode = int(_require(event, "inode", index))
        return fsm.seed(inode, _data(event))

    if event_type == "open":
        handle_id = str(_require(event, "id", index))
        inode = int(_require(event, "inode", index))
        return fsm.open(
            handle_id=handle_id,
            inode=inode,
            mode=event.get("mode", "r"),
            direct_io=bool(event.get("direct_io", False)),
            cache=event.get("cache"),
            passthrough=bool(event.get("passthrough", False)),
        )

    if event_type == "read":
        handle_id = str(_require(event, "handle", index))
        return fsm.read(
            handle_id=handle_id,
            offset=int(event.get("offset", 0)),
            length=int(event.get("length", 4096)),
        )

    if event_type == "write":
        handle_id = str(_require(event, "handle", index))
        return fsm.write(
            handle_id=handle_id,
            offset=int(event.get("offset", 0)),
            data=_data(event),
        )

    if event_type == "backend_write" or event_type == "external_write":
        inode = int(_require(event, "inode", index))
        return fsm.external_write(inode, int(event.get("offset", 0)), _data(event))

    if event_type == "truncate":
        inode = int(_require(event, "inode", index))
        return fsm.truncate(
            inode=inode,
            size=int(_require(event, "size", index)),
            source=str(event.get("source", "fuse")),
            handle_id=event.get("handle"),
        )

    if event_type == "invalidate":
        inode = int(_require(event, "inode", index))
        offset = event.get("offset")
        length = event.get("length")
        return fsm.invalidate(
            inode=inode,
            offset=None if offset is None else int(offset),
            length=None if length is None else int(length),
            reason=str(event.get("reason", "scenario invalidate event")),
        )

    if event_type == "restart":
        return fsm.restart()

    if event_type == "close":
        return fsm.close(str(_require(event, "handle", index)))

    if event_type == "recover":
        inode = int(_require(event, "inode", index))
        return fsm.recover_inode(inode, reason=str(event.get("reason", "scenario recover")))

    raise ScenarioError("event #%d has unknown type %r" % (index, event_type))


def run_scenario(
    events: List[Mapping[str, Any]],
    page_size: int = 4096,
) -> ScenarioResult:
    fsm = PassthroughFSM(page_size=page_size)
    for index, event in enumerate(events):
        apply_event(fsm, event, index)
    report = build_report(fsm)
    return ScenarioResult(fsm=fsm, report=report)


def load_scenario(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        doc = json.load(handle)
    if isinstance(doc, list):
        return {"page_size": 4096, "events": doc}
    if not isinstance(doc, dict) or "events" not in doc:
        raise ScenarioError("scenario JSON must be a list or an object with 'events'")
    return doc


def run_scenario_file(path: str) -> ScenarioResult:
    doc = load_scenario(path)
    return run_scenario(doc["events"], page_size=int(doc.get("page_size", 4096)))
