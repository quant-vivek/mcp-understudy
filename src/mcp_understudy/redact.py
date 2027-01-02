"""Mask secrets in the response to a tool call before it is saved.

Names and patterns can only find what somebody thought of, so this misses things. Whoever shares
a file still has to check it.

A masked value keeps its JSON type, and no field is added, renamed or removed. Replaying a masked
call against the live server therefore shows no drift. Where that is impossible, because the secret
is the name of a field or an argument that the mock has to recognise, the call has to be left out.

What is reported is the rule that found something, never the value.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, TypeAlias

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from pydantic import JsonValue

    from mcp_understudy.models import JsonObject, ToolCall, ToolResponse

MASK: Final = "[redacted]"
"""What a masked text becomes. Numbers become 0 and booleans false."""

# Without names such as "token", "cursor" and "session_id": agents pass those on to the next call,
# which would no longer match in the mock.
_NAMES: Final = (
    "password",
    "passwd",
    "secret",
    "client_secret",
    "api_key",
    "access_token",
    "refresh_token",
    "id_token",
    "private_key",
    "authorization",
    "cookie",
    "set_cookie",
)

# A token starts where no word is going on. The end of an escape looks like a part of a word: of
# one such as \n that is written out, of a URL escape, and of a colour code for a terminal.
_ESCAPE: Final = r"(?<=\\[nrt])|(?<=%[0-9A-Fa-f]{2})|(?<=[0-9;\[]m)"
_START: Final = rf"(?:(?<![A-Za-z0-9])|{_ESCAPE})"

# Each of these takes linear time for any text, since the text comes from the server. Where words
# could look like a token, it needs a digit near the start. A kind stands before those that may
# match a part of it.
_TOKENS: Final = (
    (
        "private key",
        r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY(?: BLOCK)?-----(?:"
        r"(?:(?!-----)[\s\S])*+-----END [A-Z ]{0,30}PRIVATE KEY(?: BLOCK)?-----"
        # One that was cut off. Without the lines of a key, it is only a text about keys.
        r"|(?:(?:[\r\n]|\\[rn])++[A-Za-z0-9+/=]{40,}+)++(?:(?:[\r\n]|\\[rn])++[A-Za-z0-9+/=]*+)?)",
    ),
    (
        "GitHub token",
        rf"{_START}(?:gh[pousr]_[A-Za-z0-9]{{36,}}|github_pat_[A-Za-z0-9_]{{36,}}"
        r"|ghs_[0-9]++_eyJ[A-Za-z0-9_.-]{20,})",
    ),
    (
        # OpenAI, Anthropic and others. "sk" is also the language code of Slovak, as in the address
        # of a page, so what has hyphens needs a known prefix.
        "sk- API key",
        rf"{_START}sk-(?=[A-Za-z_-]{{0,100}}[0-9])"
        r"(?:(?:ant|proj|svcacct|admin|or)-[A-Za-z0-9_-]{40,}|[A-Za-z0-9]{20,})",
    ),
    ("AWS access key", rf"{_START}A[KS]IA[A-Z0-9]{{16}}(?![A-Za-z0-9])"),
    ("Google API key", rf"{_START}AIza[A-Za-z0-9_-]{{35}}(?![A-Za-z0-9_-])"),
    ("Stripe key", rf"{_START}[rs]k_(?:live|test)_[A-Za-z0-9]{{20,}}"),
    (
        "Slack token",
        rf"{_START}(?:xox[abcdeprs]|xapp)-(?=[A-Za-z-]{{0,100}}[0-9])"
        r"(?:[A-Za-z0-9+/=-]|%[0-9A-Fa-f]{2}){10,}",
    ),
    (
        "JWT",
        rf"(?:(?<![A-Za-z0-9_-])|{_ESCAPE})"
        r"eyJ[A-Za-z0-9_-]{10,}+(?:\.[A-Za-z0-9_-]*+){1,3}\.[A-Za-z0-9_-]+",
    ),
    (
        "bearer token",
        r"(?i:(?<=bearer[ \t]))(?=[A-Za-z._~+/-]{0,100}[0-9])[A-Za-z0-9._~+/-]{16,}=*",
    ),
)

# Fields of a content block that say what it is, or that hold binary data.
_KEPT: Final = frozenset({"type", "mimeType", "data", "blob"})

_JSON_TOKEN: Final = re.compile(r'"(?:[^"\\]|\\.)*+"|[{}\[\],:]|[^\s{}\[\],:"]++', re.DOTALL)
_BLANK: Final = "\ufeff \t\r\n"
_SURROGATE: Final = re.compile("[\ud800-\udfff]")


@dataclass(frozen=True, slots=True)
class Masked:
    """A response that can be saved."""

    response: ToolResponse
    found: Mapping[str, int]
    """How many values each rule masked. Empty if the response is unchanged."""


@dataclass(frozen=True, slots=True)
class Withheld:
    """A call that has to be left out, since masking would make its recording useless.

    With a masked argument, the mock would not recognise the call. With a masked field name, the
    result would have another shape than the real one.
    """

    where: Literal["arguments", "field names"]
    found: Mapping[str, int]
    """How many values each rule would have masked there."""


Redaction: TypeAlias = Masked | Withheld


@dataclass(frozen=True, slots=True)
class Redactor:
    """Finds and masks secrets by the names of fields, and by patterns in any text.

    ``names`` and ``patterns`` are added to the built-in rules, unless ``built_in`` is false. Names
    are compared as a whole, without regard to case, ``_`` and ``-``. Patterns are regular
    expressions, and everything that one matches is masked. They are also applied to numbers.

    Raises:
        ValueError: A pattern is not valid, or a name has nothing to compare.
    """

    names: Sequence[str] = ()
    # Not shown, because somebody may have put a secret there.
    patterns: Sequence[str] = field(default=(), repr=False)
    built_in: bool = True
    _names: Mapping[str, str] = field(init=False, repr=False, compare=False)
    _patterns: Sequence[tuple[str, re.Pattern[str]]] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        built_in = _NAMES if self.built_in else ()
        names = {_normalise(name): name for name in (*self.names, *built_in)}
        if "" in names:
            raise ValueError(f"{names['']!r} cannot be the name of a field to mask")
        patterns = [(kind, re.compile(text)) for kind, text in _TOKENS if self.built_in]
        for number, text in enumerate(self.patterns, start=1):
            try:
                patterns.append((f"pattern {number}", re.compile(text)))
            except (re.error, OverflowError, RecursionError) as error:
                raise ValueError(
                    f"redaction pattern {number} is not a valid regular expression: {error}"
                ) from error
        object.__setattr__(self, "_names", names)
        object.__setattr__(self, "_patterns", patterns)

    def redact(self, call: ToolCall, response: ToolResponse) -> Redaction:
        """Mask the response to a call, or find that the call has to be left out."""
        arguments = _Pass(self._names, self._patterns)
        arguments.mask(call.arguments)
        if found := arguments.found + arguments.found_in_names:
            return Withheld("arguments", dict(found))

        result = _Pass(self._names, self._patterns)
        masked = response.model_copy(
            update={
                "content": [result.mask_block(block) for block in response.content],
                "structured_content": result.mask(response.structured_content),
                "meta": result.mask(response.meta),
            }
        )
        if result.found_in_names:
            return Withheld("field names", dict(result.found_in_names))
        return Masked(masked, dict(result.found))


class _Pass:
    """Masks the values of one call, and counts what each rule finds."""

    def __init__(
        self, names: Mapping[str, str], patterns: Sequence[tuple[str, re.Pattern[str]]]
    ) -> None:
        self._names = names
        self._patterns = patterns
        self.found: Counter[str] = Counter()
        self.found_in_names: Counter[str] = Counter()

    def mask_block(self, block: JsonObject) -> JsonObject:
        """Mask a content block. Its own fields belong to the protocol, so names do not apply."""
        masked: JsonObject = {}
        for key, value in block.items():
            if key in _KEPT and isinstance(value, str):
                masked[key] = value
            elif key == "resource" and isinstance(value, dict):
                masked[key] = self.mask_block(value)
            else:
                masked[key] = self.mask(value)
        return masked

    def mask(self, value: JsonValue, rule: str | None = None) -> JsonValue:
        """Mask a value. With a rule, which is that of a field around it, mask all of it."""
        if isinstance(value, dict):
            masked: JsonObject = {}
            for name, item in value.items():
                own_rule = self._check_name(name)
                masked[name] = self.mask(item, rule or own_rule)
            return masked
        if isinstance(value, list):
            return [self.mask(item, rule) for item in value]
        if isinstance(value, str):
            return self._mask_text(value, rule)
        if value is None:
            return None
        return self._mask_scalar(value, json.dumps(value), rule)

    def _check_name(self, name: str) -> str | None:
        """The rule that masks everything in the field with this name, if there is one."""
        self.found_in_names.update(rule for rule, _, _ in self._matches(name))
        return self._names.get(_normalise(name))

    def _mask_scalar(self, value: float | bool, text: str, rule: str | None) -> float | bool:
        if rule is None and not isinstance(value, bool):
            rule = next((rule for rule, _, _ in self._matches(text)), None)
        # What is false or 0 already is neither changed nor counted.
        if rule is None or value == 0:
            return value
        self.found[rule] += 1
        return False if isinstance(value, bool) else 0

    def _mask_text(self, text: str, rule: str | None) -> str:
        if rule is not None:
            if text != MASK:
                self.found[rule] += 1
            return MASK
        if _is_json(text) or _is_json_lines(text):
            return self._mask_json(text)
        parts: list[str] = []
        end = 0
        for kind, start, stop in self._matches(text):
            self.found[kind] += 1
            parts += text[end:start], MASK
            end = stop
        return "".join((*parts, text[end:]))

    def _matches(self, text: str) -> list[tuple[str, int, int]]:
        """What the patterns match, in order, with matches that overlap joined into one."""
        spans = [
            (match.start(), order, match.end(), kind)
            for order, (kind, pattern) in enumerate(self._patterns)
            for match in pattern.finditer(text)
            if match[0]
        ]
        joined: list[tuple[str, int, int]] = []
        for start, _, stop, kind in sorted(spans):
            if joined and start < joined[-1][2]:
                first_kind, first_start, last_stop = joined[-1]
                joined[-1] = first_kind, first_start, max(last_stop, stop)
            else:
                joined.append((kind, start, stop))
        return joined

    def _mask_json(self, text: str) -> str:
        """Mask the values in JSON text, and keep everything between them as it is.

        Parsing and writing it again would change the spacing and the numbers, and would drop
        fields that are there twice. This also copes with any depth. Text that was too deep to check
        can turn out not to be JSON after all.
        """
        parts: list[str] = []
        end = 0
        # For each object and list around the current token: whether it is an object, and its rule.
        # The first entry stands for the text itself.
        around: list[tuple[bool, str | None]] = [(False, None)]
        is_name = False
        rule: str | None = None
        for token in _JSON_TOKEN.finditer(text, len(text) - len(text.lstrip(_BLANK))):
            word = token[0]
            if word in ("{", "["):
                is_name = word == "{"
                around.append((is_name, rule))
            elif word in ("}", "]"):
                if len(around) > 1:
                    rule = around.pop()[1]
            elif word == ",":
                is_name, rule = around[-1]
            elif word == ":":
                is_name = False
            elif is_name:
                name = _parse_word(word)
                own_rule = self._check_name(name if isinstance(name, str) else word)
                rule = around[-1][1] or own_rule
            else:
                masked = self._mask_word(word, rule)
                if masked != word:
                    parts += text[end : token.start()], masked
                    end = token.end()
        return "".join((*parts, text[end:]))

    def _mask_word(self, word: str, rule: str | None) -> str:
        """Mask a text, number, boolean or null as it is written in JSON."""
        if word == "null":
            return word
        value = _parse_word(word)
        if value is word:
            return self._mask_text(word, rule)
        if isinstance(value, str):
            masked = self._mask_text(value, rule)
            return word if masked == value else _quote(masked, like=word)
        kept = self._mask_scalar(value, word, rule)
        return word if kept == value else json.dumps(kept)


def _normalise(name: str) -> str:
    return re.sub("[_-]", "", unicodedata.normalize("NFKC", name).casefold())


def _is_json(text: str) -> bool:
    """Whether a text is a JSON object, list or string. Others have nothing to look into."""
    text = text.lstrip(_BLANK)
    if not text.startswith(("{", "[", '"')):
        return False
    try:
        _parse(text)
    except RecursionError:
        return True
    except ValueError:
        return False
    return True


def _is_json_lines(text: str) -> bool:
    """Whether each line of a text is a JSON object or list of its own, as in many logs."""
    lines = [line for line in text.split("\n") if line.strip(_BLANK)]
    return bool(lines) and all(
        line.lstrip(_BLANK).startswith(("{", "[")) and _is_json(line) for line in lines
    )


def _parse(text: str) -> Any:  # noqa: ANN401
    """Parse JSON, including line breaks in a string, and integers too long for Python."""
    return json.loads(text, strict=False, parse_int=float)


def _parse_word(word: str) -> Any:  # noqa: ANN401
    """Parse a single JSON value, or return the same text if it is none."""
    try:
        return _parse(word)
    except ValueError:
        return word


def _quote(text: str, *, like: str) -> str:
    """Write a text as JSON, with escapes for non-English letters if the original had them."""
    return json.dumps(text, ensure_ascii=like.isascii() or bool(_SURROGATE.search(text)))
