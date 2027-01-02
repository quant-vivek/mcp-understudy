"""Compare the results of repeated sample calls with the recorded ones, by shape.

Results differ from run to run, so values are never compared: only which fields there are, and
the JSON type of each. The consumer reads results, so losing something it could read is breaking
and gaining something is a warning.

One sample proves little about a value that is allowed to vary. A type or a missing field that the
recorded output schema spells out is therefore only a warning: the consumer was told to expect it.
A schema that merely allows anything, like the one of an untyped ``dict``, has told it nothing.

Findings hold types and field names but no values, and refer to a sample by its position. Results
and arguments can be private, and reports end up in CI logs.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

from mcp_understudy._schema import (
    Budget,
    SchemaDocument,
    TooComplexError,
    json_type,
    mapping,
    string_list,
)
from mcp_understudy.differ import Change, ChangeKind, Severity
from mcp_understudy.models import ToolResponse
from mcp_understudy.recorder import CallSkipped

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from pydantic import JsonValue

    from mcp_understudy.models import Contract, JsonObject, SampleCall
    from mcp_understudy.recorder import CallFailure, ReplayOutcome

# Generous for real tools. It stops a hostile or generated schema from hanging a CI job.
_MAX_STEPS: Final = 50_000

# Shorter arguments, such as a page number, are not worth hiding and would garble the message.
_MIN_HIDDEN: Final = 4


def diff_replay(baseline: Contract, outcomes: Sequence[ReplayOutcome]) -> list[Change]:
    """Compare recorded responses with what the same calls gave now.

    There must be one outcome for each sample in the contract, in the same order, which is what
    ``replay_contract`` returns. Samples that were not replayed are skipped.
    """
    schemas = {tool.name: tool.output_schema for tool in baseline.tools}
    changes: list[Change] = []
    for index, (sample, outcome) in enumerate(zip(baseline.samples, outcomes, strict=True)):
        if outcome is not None and not isinstance(outcome, CallSkipped):
            differ = _SampleDiffer(sample, f"samples[{index}]", schemas[sample.tool])
            changes.extend(differ.diff(outcome))
    return changes


class _SampleDiffer:
    """Compares the two results of one call."""

    def __init__(self, sample: SampleCall, root: str, schema: JsonObject | None) -> None:
        self._sample = sample
        self._root = root
        self._schemas: list[JsonValue] = [] if schema is None else [schema]
        self._document = SchemaDocument(schema or {}, Budget(_MAX_STEPS))
        self._changes: list[Change] = []

    def diff(self, outcome: ToolResponse | CallFailure) -> list[Change]:
        old = self._sample.response
        if not isinstance(outcome, ToolResponse):
            message = "call now gets no usable answer"
            self._add(Severity.BREAKING, "", message, after=self._redact(outcome.message))
        elif outcome.is_error and not old.is_error:
            after = self._redact(_error_text(outcome))
            self._add(Severity.BREAKING, "", "call now fails", after=after)
        elif old.is_error and not outcome.is_error:
            self._add(Severity.WARNING, "", "call used to fail, and now works")
        else:
            try:
                self._diff_responses(old, outcome)
            except RecursionError:
                message = "result is too deeply nested to compare"
                self._add(Severity.WARNING, "", message)
        return self._changes

    def _add(
        self,
        severity: Severity,
        path: str,
        message: str,
        before: str | None = None,
        after: str | None = None,
    ) -> None:
        kind, name = ChangeKind.BEHAVIOUR, self._sample.tool
        path = self._root + path
        self._changes.append(Change(severity, kind, "tool", name, path, message, before, after))

    def _redact(self, text: str) -> str:
        """Cut the call's arguments out of an error message, which often quotes them."""
        found: set[str] = set()
        pending: list[JsonValue] = [self._sample.arguments]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
            elif isinstance(value, (str, int, float)) and len(str(value)) >= _MIN_HIDDEN:
                found.add(str(value))
        # The longest first, because one argument can be part of another.
        for value in sorted(found, key=lambda item: (-len(item), item)):
            text = text.replace(value, "…")
        return text

    # -- responses --------------------------------------------------------------------

    def _diff_responses(self, old: ToolResponse, new: ToolResponse) -> None:
        before, after = old.structured_content, new.structured_content
        path = ".structuredContent"
        if before is not None and after is not None:
            self._diff_values([before], [after], self._schemas, path)
        elif before is not None:
            self._add(Severity.BREAKING, path, "structured content removed")
        else:
            if after is not None:
                self._add(Severity.WARNING, path, "structured content added")
            # Text is all that the consumer had to go by. Next to structured content it is a
            # rendering of the same data, and comparing it would report everything twice.
            self._diff_values(_parsed_texts(old), _parsed_texts(new), [], ".content[].text")

        # The number of blocks may vary: servers send a list as one block for each item. So an
        # empty list has none, which says nothing if the list is there as structured content.
        kinds, new_kinds = _kinds(old), _kinds(new)
        is_empty_list = before is not None and after is not None and not (kinds and new_kinds)
        if kinds != new_kinds and not is_empty_list:
            message = "kinds of content changed"
            self._add(Severity.WARNING, ".content", message, kinds or "none", new_kinds or "none")

    # -- values -----------------------------------------------------------------------

    def _diff_values(
        self,
        olds: Sequence[JsonValue],
        news: Sequence[JsonValue],
        schemas: Iterable[JsonValue],
        path: str,
    ) -> None:
        """Compare all the values seen in one place before with all those seen there now.

        There is more than one value inside lists. Their items are compared as a group, because
        nothing says which old item belongs to which new one: lists grow, shrink and get sorted
        differently. That way

        * only a type that no item had before is a change. Mixed lists need not stay as mixed.
        * only a field that every item had can go missing. One that some items lacked was
          optional already.
        * an empty list, before or now, says nothing about its items.
        """
        if not olds or not news:
            return
        branches = self._branches(schemas)
        old_types, new_types = _types(olds), _types(news)
        if unseen := new_types - old_types:
            declared = {_type_name(branch.get("type")) for branch in branches}
            severity = Severity.WARNING if unseen <= declared else Severity.BREAKING
            before, after = _label(old_types), _label(new_types)
            self._add(severity, path, f"value is now {after}", before, after)

        self._diff_fields(
            [value for value in olds if isinstance(value, dict)],
            [value for value in news if isinstance(value, dict)],
            [branch for branch in branches if branch.get("type") == "object"],
            path,
        )
        self._diff_values(
            [item for value in olds if isinstance(value, list) for item in value],
            [item for value in news if isinstance(value, list) for item in value],
            [branch["items"] for branch in branches if "items" in branch],
            f"{path}[]",
        )

    def _diff_fields(
        self, olds: list[JsonObject], news: list[JsonObject], branches: list[JsonObject], path: str
    ) -> None:
        if not olds or not news:
            return
        old_fields, new_fields = _fields(olds), _fields(news)
        for name in dict.fromkeys([*old_fields, *new_fields]):
            before, after = old_fields.get(name, []), new_fields.get(name, [])
            at = f"{path}.{name}"
            if not before:
                self._add(Severity.WARNING, at, "field added", after=_label(_types(after)))
                continue
            if len(before) == len(olds) and len(after) < len(news):
                severity = Severity.WARNING if _is_optional(name, branches) else Severity.BREAKING
                message = "field missing from some items" if after else "field removed"
                self._add(severity, at, message, before=_label(_types(before)))
            self._diff_values(before, after, _field_schemas(name, branches), at)

    def _branches(self, schemas: Iterable[JsonValue]) -> list[JsonObject]:
        """The alternatives that the recorded output schema gives for a value."""
        try:
            nodes = [self._document.resolve(schema) for schema in schemas]
            return [
                branch
                for node in nodes
                if node is not None
                for branch in self._document.branches(node)
            ]
        except (TooComplexError, RecursionError):
            return []  # As if there were no schema, which is the stricter reading.


def _is_optional(name: str, branches: list[JsonObject]) -> bool:
    """Whether the schema mentions a field, and also allows an object without it."""
    return bool(_field_schemas(name, branches)) and any(
        name not in string_list(branch, "required") for branch in branches
    )


def _field_schemas(name: str, branches: list[JsonObject]) -> list[JsonValue]:
    schemas: list[JsonValue] = []
    for branch in branches:
        properties = mapping(branch, "properties")
        if name in properties:
            schemas.append(properties[name])
        elif others := mapping(branch, "additionalProperties"):
            schemas.append(others)
    return schemas


def _fields(objects: list[JsonObject]) -> dict[str, list[JsonValue]]:
    """The values of each field, over all objects that have it."""
    fields: dict[str, list[JsonValue]] = {}
    for item in objects:
        for name, value in item.items():
            fields.setdefault(name, []).append(value)
    return fields


def _types(values: Iterable[JsonValue]) -> set[str]:
    return {_type_name(json_type(value)) for value in values}


def _type_name(name: JsonValue) -> str:
    """Whole numbers and decimals are one type: a price of 2.0 is often sent as 2."""
    return "number" if name == "integer" else str(name)


def _label(types: set[str]) -> str:
    return " | ".join(sorted(types))


def _kinds(response: ToolResponse) -> str:
    return ", ".join(sorted({str(block.get("type")) for block in response.content}))


def _texts(response: ToolResponse) -> list[str]:
    texts = [block.get("text") for block in response.content if block.get("type") == "text"]
    return [text for text in texts if isinstance(text, str)]


def _error_text(response: ToolResponse) -> str:
    return "\n".join(_texts(response))


def _parsed_texts(response: ToolResponse) -> list[JsonValue]:
    """The text blocks that hold a JSON object or list. Others are prose, or might be."""
    values: list[JsonValue] = []
    for text in _texts(response):
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, (dict, list)):
            values.append(value)
    return values
