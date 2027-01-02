"""Masking secrets in the recorded result of a call."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from helpers import contract, tool
from mcp_understudy.models import ToolCall, ToolResponse
from mcp_understudy.redact import MASK, Masked, Redactor, Withheld
from mcp_understudy.replay import diff_replay

# Put together here, so that no scanner takes them for real ones.
LETTERS = "aB3dE6gH9jK2mN5pQ8sT"
GITHUB = "ghp_" + LETTERS * 2
GITHUB_FINE_GRAINED = "github_pat_" + LETTERS + "_" + LETTERS * 3
JWT = ".".join(("eyJ" + LETTERS, "eyJ" + LETTERS, LETTERS + "_-x"))
GITHUB_APP = "ghs_" + "123456_" + JWT
OPENAI = "sk-" + "proj-" + LETTERS + "-" + LETTERS
ANTHROPIC = "sk-" + "ant-api03-" + LETTERS + "_" + LETTERS
AWS = "AKIA" + "IOSFODNN7EXAMPLE"
AWS_TEMPORARY = "ASIA" + "IOSFODNN7EXAMPLE"
SLACK = "xoxb-" + "123456789012-" + LETTERS
SLACK_COOKIE = "xoxd-" + LETTERS + "1%2F" + LETTERS + "%3D"
SLACK_APP = "xapp-" + "1-A012-345-" + LETTERS
STRIPE = "sk_" + "live_" + LETTERS + "4"
GOOGLE = "AIza" + "Sy" + LETTERS + LETTERS[:13]
KEY_LINES = "\n".join([LETTERS * 3 + "AbC+"] * 3)
PEM = f"-----BEGIN RSA PRIVATE KEY-----\n{KEY_LINES}\nAbC=\n-----END RSA PRIVATE KEY-----"


def text(value: str, **fields: Any) -> dict[str, Any]:
    return {"type": "text", "text": value, **fields}


def response(*content: dict[str, Any], **fields: Any) -> ToolResponse:
    return ToolResponse.model_validate({"content": list(content), **fields})


def mask(*content: dict[str, Any], by: Redactor | None = None, **fields: Any) -> Masked:
    """Mask the result of a call without arguments."""
    result = (by or Redactor()).redact(ToolCall(tool="t"), response(*content, **fields))
    assert isinstance(result, Masked)
    return result


def mask_value(value: Any, by: Redactor | None = None) -> Any:
    """Mask structured content."""
    return mask(structuredContent=value, by=by).response.structured_content


def mask_text(value: str, by: Redactor | None = None) -> str:
    """Mask the text of a content block."""
    masked = mask(text(value), by=by).response.content[0]["text"]
    assert isinstance(masked, str)
    return masked


# -- names of fields ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        *("password", "passwd", "secret", "client_secret", "api_key", "access_token"),
        *("refresh_token", "id_token", "private_key", "authorization", "cookie", "set_cookie"),
        *("Password", "apiKey", "API-KEY", "Set-Cookie", "clientSecret", "__secret__"),
        "\uff50assword",  # A full-width p.
        "\u017fecret",  # A long s.
    ],
)
def test_fields_that_are_masked_by_default(name: str) -> None:
    assert mask_value({name: "x", "other": "x"}) == {name: MASK, "other": "x"}


@pytest.mark.parametrize(
    "name",
    [
        # Agents pass these on, so the mock has to give them out as they are.
        *("token", "next_token", "nextToken", "cursor", "session_id"),
        *("passwords", "password_hint", "secret name", "has_secret", "key", ""),
    ],
)
def test_fields_that_are_not_masked(name: str) -> None:
    result = mask(structuredContent={name: "x"})
    assert result.response.structured_content == {name: "x"}
    assert result.found == {}


def test_names_can_be_added() -> None:
    redactor = Redactor(names=["Customer-Email", "contrase\u00f1a"])
    value = {"customer_email": "x", "password": "x", "contrasen\u0303a": "x", "email": "x"}
    assert mask_value(value, redactor) == {
        "customer_email": MASK,
        "password": MASK,
        "contrasen\u0303a": MASK,
        "email": "x",
    }


def test_masked_values_keep_their_type_and_structure() -> None:
    value = {
        "secret": {
            "text": "x",
            "whole": 7,
            "decimal": 1.5,
            "flag": True,
            "nothing": None,
            "list": ["x", 7, [True, None], {}],
            "json": '{"a": 1}',
        }
    }
    masked = mask_value(value)
    assert masked == {
        "secret": {
            "text": MASK,
            "whole": 0,
            "decimal": 0,
            "flag": False,
            "nothing": None,
            "list": [MASK, 0, [False, None], {}],
            "json": MASK,
        }
    }
    assert masked["secret"]["flag"] is False
    assert masked["secret"]["whole"] is not False


def test_secrets_in_nested_lists() -> None:
    value = [[{"users": [{"name": "Ann", "password": "x"}, {"name": "Bo", "api_key": ["x"]}]}]]
    assert mask_value(value) == [
        [{"users": [{"name": "Ann", "password": MASK}, {"name": "Bo", "api_key": [MASK]}]}]
    ]


def test_the_original_is_left_alone() -> None:
    original = response(text('{"password": "x"}'), structuredContent={"password": ["x"]})
    before = original.model_copy(deep=True)
    Redactor().redact(ToolCall(tool="t"), original)
    assert original == before


# -- kinds of token ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "kind"),
    [
        (GITHUB, "GitHub token"),
        (GITHUB_FINE_GRAINED, "GitHub token"),
        (GITHUB_APP, "GitHub token"),
        (OPENAI, "sk- API key"),
        (ANTHROPIC, "sk- API key"),
        (AWS, "AWS access key"),
        (AWS_TEMPORARY, "AWS access key"),
        (SLACK, "Slack token"),
        (SLACK_COOKIE, "Slack token"),
        (SLACK_APP, "Slack token"),
        (STRIPE, "Stripe key"),
        (STRIPE.replace("sk_", "rk_").replace("live", "test"), "Stripe key"),
        (GOOGLE, "Google API key"),
        ("sk-" + LETTERS.lower() * 2, "sk- API key"),
        (JWT, "JWT"),
        (PEM, "private key"),
        (PEM.replace("RSA ", ""), "private key"),
        (PEM.replace("RSA ", "OPENSSH "), "private key"),
        (PEM.replace("KEY", "KEY BLOCK").replace("RSA", "PGP"), "private key"),
        (PEM.partition("\n-----END")[0], "private key"),
        (PEM.replace("\n", "\\n"), "private key"),
    ],
)
@pytest.mark.parametrize(
    "around",
    [
        *("{}", "Use {}, please.", 'KEY="{}"', "\u00e9{}\U0001f511"),
        # An escape before a token looks like a letter or digit that belongs to it.
        *("line\\n{}", "\x1b[32m{}\x1b[0m", "\x1b[m{}", "https://x.test/?next=%3Fk%3D{}"),
    ],
)
def test_known_tokens_in_prose(token: str, kind: str, around: str) -> None:
    result = mask(text(around.format(token)))
    assert result.response.content == [text(around.format(MASK))]
    assert result.found == {kind: 1}


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
def test_bearer_tokens_keep_the_word(scheme: str) -> None:
    result = mask(text(f"curl -H 'Authorization: {scheme} {LETTERS}=='"))
    assert result.response.content == [text(f"curl -H 'Authorization: {scheme} {MASK}'")]
    assert result.found == {"bearer token": 1}


def test_a_token_of_two_kinds_is_masked_once() -> None:
    result = mask(text(f"Bearer {JWT}"))
    assert result.response.content == [text(f"Bearer {MASK}")]
    assert result.found == {"JWT": 1}


@pytest.mark.parametrize(
    "harmless",
    [
        "task-management-for-very-long-projects-2024",
        "sk-fading-circle-with-a-very-long-name",
        "The bearer of this-very-long-certificate-of-honour",
        "Bearer YOUR_ACCESS_TOKEN_GOES_HERE",
        "https://example.com/blog/sk-slovakia-travel-guide-2024",
        "https://example.com/sk-admin-guide-2024",
        "ghp_short",
        "AKIA",
        "MAKIAIOSFODNN7EXAMPLES",
        "xoxo-hugs-and-kisses",
        "eyJhbGciOi",
        "It starts with -----BEGIN PRIVATE KEY----- and then there are some lines.",
        "-----BEGIN CERTIFICATE-----\n" + KEY_LINES + "\n-----END CERTIFICATE-----",
        "-----BEGIN PUBLIC KEY-----\n" + KEY_LINES + "\n-----END PUBLIC KEY-----",
        "d41d8cd98f00b204e9800998ecf8427e",
        "123e4567-e89b-12d3-a456-426614174000",
        "the password is hunter2",  # Nothing tells this from other prose.
    ],
)
def test_text_that_is_left_alone(harmless: str) -> None:
    result = mask(text(harmless), structuredContent={"x": harmless})
    assert result.response == response(text(harmless), structuredContent={"x": harmless})
    assert result.found == {}


def test_two_private_keys_with_text_between() -> None:
    assert mask_text(f"{PEM}\nand\n{PEM}") == f"{MASK}\nand\n{MASK}"


# -- patterns of the user ----------------------------------------------------------------


def test_patterns_can_be_added() -> None:
    result = mask(
        text("Ann <ann@example.com>, C-1234, C-5678"),
        structuredContent={"mail": "ann@example.com", "password": "x"},
        by=Redactor(patterns=[r"[\w.]+@[\w.]+", r"C-\d+"]),
    )
    assert result.response.content == [text(f"Ann <{MASK}>, {MASK}, {MASK}")]
    assert result.response.structured_content == {"mail": MASK, "password": MASK}
    # The pattern itself is not named, because somebody may have put a secret there.
    assert result.found == {"password": 1, "pattern 1": 2, "pattern 2": 2}


def test_numbers_that_a_pattern_matches() -> None:
    redactor = Redactor(patterns=[r"\d{16}"])
    assert mask_value([4111111111111111, 42, True], redactor) == [0, 42, True]
    assert mask_text('{"card": 4111111111111111, "n": 42}', redactor) == '{"card": 0, "n": 42}'


def test_overlapping_matches_are_masked_together() -> None:
    redactor = Redactor(patterns=["abcd", "cdef", "redacted"])
    assert mask_text("abcdef redacted", redactor) == f"{MASK} {MASK}"


def test_a_pattern_that_can_match_nothing() -> None:
    assert mask_text("a1b22", Redactor(patterns=[r"\d*"])) == f"a{MASK}b{MASK}"


@pytest.mark.parametrize("pattern", ["[", "(?P<x", "*", "a{99999999999999999999}"])
def test_an_invalid_pattern_is_an_error(pattern: str) -> None:
    with pytest.raises(ValueError, match="pattern 2 is not a valid regular expression"):
        Redactor(patterns=["x", pattern])


@pytest.mark.parametrize("name", ["", "_", "--"])
def test_a_name_without_letters_is_an_error(name: str) -> None:
    with pytest.raises(ValueError, match="name of a field"):
        Redactor(names=[name])


def test_without_the_built_in_rules() -> None:
    redactor = Redactor(names=["pin"], patterns=["C-1"], built_in=False)
    value = {"password": "x", "pin": "1", "text": f"{GITHUB} C-1"}
    assert mask_value(value, redactor) == {
        "password": "x",
        "pin": MASK,
        "text": f"{GITHUB} {MASK}",
    }


# -- JSON inside text --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('{"password":"x","n":1.50}', '{"password":"[redacted]","n":1.50}'),
        ('{\n\t"api_key" :  "x"\n}\n', '{\n\t"api_key" :  "[redacted]"\n}\n'),
        ('[{"secret": [1, -2.5e3, true, null]}]', '[{"secret": [0, 0, false, null]}]'),
        ('{"secret": {"a": "x"}, "b": "x"}', '{"secret": {"a": "[redacted]"}, "b": "x"}'),
        ('{"secret": ["x"], "b": ["x"]}', '{"secret": ["[redacted]"], "b": ["x"]}'),
        # Python would keep only the last of two equal fields.
        ('{"secret": "x", "secret": "y"}', '{"secret": "[redacted]", "secret": "[redacted]"}'),
        ('{"p\\u0061ssword": "x"}', '{"p\\u0061ssword": "[redacted]"}'),
        ('{"a": "password", "b": "x"}', '{"a": "password", "b": "x"}'),
        ('["password", "x"]', '["password", "x"]'),
        ('{"a": "\\"}", "secret": "x\\\\"}', '{"a": "\\"}", "secret": "[redacted]"}'),
        ('\ufeff{"secret": "x"}', '\ufeff{"secret": "[redacted]"}'),
        ('{"secret": "two\nlines"}', '{"secret": "[redacted]"}'),
        ('{"secret": NaN}', '{"secret": 0}'),
        ('{"secret": ' + "9" * 5000 + "}", '{"secret": 0}'),
    ],
)
def test_json_text_keeps_its_format(before: str, after: str) -> None:
    assert mask_text(before) == after


def test_tokens_inside_json_text() -> None:
    before = {"a": f"\u00fc {GITHUB}", "pem": PEM, "b": ["\U0001f511", "\u00fc"]}
    after = {"a": f"\u00fc {MASK}", "pem": MASK, "b": ["\U0001f511", "\u00fc"]}
    for ascii_only in (True, False):
        masked = mask_text(json.dumps(before, ensure_ascii=ascii_only, indent=2))
        assert masked == json.dumps(after, ensure_ascii=ascii_only, indent=2)


def test_half_of_an_emoji_next_to_a_token() -> None:
    masked = mask_text(f'{{"a": "\u00fc \\ud83d {GITHUB}"}}')
    assert json.loads(masked) == {"a": f"\u00fc \ud83d {MASK}"}
    masked.encode()  # It can be written to a file.


def test_json_inside_json_inside_text() -> None:
    def nest(password: str) -> str:
        inner = json.dumps({"password": password, "n": 1})
        return json.dumps({"result": json.dumps([inner])})

    assert mask_text(nest("x")) == nest(MASK)
    # This is how FastMCP wraps the text that a tool returns.
    assert mask_value({"result": nest("x")}) == {"result": nest(MASK)}


def test_one_json_value_on_each_line() -> None:
    before = '{"password": "x"}\n{"a": "b"}\r\n\n["c", {"secret": 1}]\n'
    after = f'{{"password": "{MASK}"}}\n{{"a": "b"}}\r\n\n["c", {{"secret": 0}}]\n'
    assert mask_text(before) == after
    prose = before + "done"
    assert mask_text(prose) == prose


@pytest.mark.parametrize("value", ['{"password": "x"', '{"password": "x"} {}', "{'password': 'x'}"])
def test_text_that_is_not_quite_json_is_prose(value: str) -> None:
    assert mask_text(f"{value} {AWS}") == f"{value} {MASK}"


# -- parts of a response -----------------------------------------------------------------


def test_every_part_of_a_response() -> None:
    secret = {"password": "x"}
    hidden = {"password": MASK}
    result = mask(
        text(json.dumps(secret), _meta=secret),
        {
            "type": "resource",
            "resource": {"uri": "file:///a", "text": json.dumps(secret), "_meta": secret},
            "_meta": secret,
        },
        {"type": "resource_link", "uri": f"https://x.test/?k={AWS}", "name": AWS},
        structuredContent=secret,
        _meta={"vendor/x": secret},
    )
    assert result.response == response(
        text(json.dumps(hidden), _meta=hidden),
        {
            "type": "resource",
            "resource": {"uri": "file:///a", "text": json.dumps(hidden), "_meta": hidden},
            "_meta": hidden,
        },
        {"type": "resource_link", "uri": f"https://x.test/?k={MASK}", "name": MASK},
        structuredContent=hidden,
        _meta={"vendor/x": hidden},
    )
    assert result.found == {"password": 7, "AWS access key": 2}


def test_binary_data_and_the_protocol_s_own_fields_are_left_alone() -> None:
    blocks: list[dict[str, Any]] = [
        {"type": "image", "data": AWS, "mimeType": "image/png"},
        {"type": "audio", "data": AWS, "mimeType": "audio/wav"},
        {"type": "resource", "resource": {"uri": "file:///a", "blob": AWS, "mimeType": "x/y"}},
        {"type": "resource_link", "uri": "file:///a", "name": "a"},
        text("a"),
    ]
    names = ["type", "data", "mimeType", "blob", "uri", "name", "text", "resource"]
    redactor = Redactor(names=names, patterns=["image|resource|text|x/y"])
    result = mask(*blocks, by=redactor)
    assert result.response.content == blocks
    assert result.found == {}


def test_data_that_is_not_binary() -> None:
    result = mask({"type": "vendor/json", "data": {"password": "x"}})
    assert result.response.content == [{"type": "vendor/json", "data": {"password": MASK}}]


def test_an_error_stays_an_error() -> None:
    result = mask(text(f"bad key {AWS}"), isError=True)
    assert result.response == response(text(f"bad key {MASK}"), isError=True)


# -- calls that have to be left out ------------------------------------------------------


@pytest.mark.parametrize(
    ("arguments", "found"),
    [
        ({"password": "x"}, {"password": 1}),
        ({"filter": [{"apiKey": ["x", "y"]}]}, {"api_key": 2}),
        ({"query": f"find {GITHUB}"}, {"GitHub token": 1}),
        ({"body": '{"secret": "x"}'}, {"secret": 1}),
        ({"secret": True}, {"secret": 1}),
        ({f"x{AWS}": 1, AWS: 2}, {"AWS access key": 1}),
    ],
)
def test_a_secret_in_the_arguments(arguments: dict[str, Any], found: dict[str, int]) -> None:
    call = ToolCall(tool="t", arguments=arguments)
    assert Redactor().redact(call, response()) == Withheld("arguments", found)


@pytest.mark.parametrize("arguments", [{"secret": False}, {"password": None}, {"api_key": []}])
def test_arguments_that_masking_would_not_change(arguments: dict[str, Any]) -> None:
    assert isinstance(
        Redactor().redact(ToolCall(tool="t", arguments=arguments), response()), Masked
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"structuredContent": {"keys": {AWS: {"active": True}}}},
        {"content": [text(json.dumps({"secret": {AWS: 1}}))]},
        {"_meta": {AWS: 1}},
    ],
)
def test_a_secret_in_the_name_of_a_field(fields: dict[str, Any]) -> None:
    result = Redactor().redact(ToolCall(tool="t"), ToolResponse.model_validate(fields))
    assert result == Withheld("field names", {"AWS access key": 1})


# -- hostile input -----------------------------------------------------------------------


def test_very_deep_nesting() -> None:
    depth = 80  # Pydantic allows 255 levels for a whole response, but on Windows only 100.
    value: Any = {"password": "x"}
    for _ in range(depth // 2):
        value = [{"a": value}]
    masked = mask(text(json.dumps(value)), structuredContent=value).response
    assert json.dumps(masked.structured_content) == json.dumps(value).replace('"x"', f'"{MASK}"')
    assert masked.content == [text(json.dumps(masked.structured_content))]


def test_json_text_that_is_too_deep_for_python() -> None:
    def nest(password: str) -> str:
        return "[" * 200_000 + f'{{"password": "{password}"}}' + "]" * 200_000

    assert mask_text(nest("x")) == nest(MASK)


@pytest.mark.parametrize(
    "rest", ["]" * 200_001 + ",", "}:", "{1:2, true:3, null:4}", ', "\\q": "\\q"', ', "', "\x00 {"]
)
def test_broken_text_that_is_too_deep_for_python(rest: str) -> None:
    before = "[" * 200_000 + f'{{"password": "x", "a": nul}} {AWS} {rest}'
    after = before.replace('"x"', f'"{MASK}"').replace(AWS, MASK)
    assert mask_text(before) == after


@pytest.mark.parametrize(
    "piece",
    [
        *("sk-", "eyJ", "-eyJ", "eyJaaaaaaaaaaaa.", "ghp_", "ghs_1_eyJ", "github_pat_", "xoxb-"),
        *("AKIA", "Bearer ", "bearer a", "-----BEGIN PRIVATE KEY-----", "-----BEGIN A "),
        *("-----BEGIN PRIVATE KEY-----\n" + "a" * 50, "a", " ", "\\", '"', "[", "\n", "-"),
    ],
)
def test_the_built_in_rules_are_fast_for_any_text(piece: str) -> None:
    long = piece * (300_000 // len(piece))
    start = time.perf_counter()
    mask(text(long), text(json.dumps([long])))
    assert time.perf_counter() - start < 5


# -- what the masked response is for -----------------------------------------------------


def test_masking_twice_changes_nothing_more() -> None:
    once = mask(text(f"{PEM} {GITHUB}"), structuredContent={"secret": ["x", 1, True, None]})
    again = Redactor().redact(ToolCall(tool="t"), once.response)
    assert again == Masked(once.response, {})


def test_replaying_a_masked_call_gives_no_drift() -> None:
    value = {
        "password": "x",
        "secret": {"n": 1, "f": 1.5, "b": True, "z": None, "l": ["x"]},
        "log": f"used {GITHUB}",
    }
    for live in (
        response(text(json.dumps(value)), structuredContent=value),
        response(text(json.dumps(value))),
    ):
        masked = Redactor().redact(ToolCall(tool="t"), live)
        assert isinstance(masked, Masked)
        assert masked.found
        baseline = contract(
            tools=[tool()], samples=[{"tool": "t", "arguments": {}, "response": masked.response}]
        )
        assert diff_replay(baseline, [live]) == []


def test_a_redactor_does_not_show_its_patterns() -> None:
    assert "hunter2" not in repr(Redactor(patterns=["hunter2"]))
