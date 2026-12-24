"""Dialect-aware SQL script tokenization, splitting, and transaction preflight."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Literal, cast

import sqlparse
from sqlparse import tokens as sql_tokens

from .models import DatabaseDriver, DatabaseOperationError

_LEGACY_TRANSACTION_CONTROL = re.compile(
    r"^(?:START\s+TRANSACTION|BEGIN(?:\s+TRANSACTION)?|COMMIT|ROLLBACK)(?:\s+WORK)?$",
    re.IGNORECASE,
)
_TSQL_WORD = re.compile(r"[\w@#$]+")


@dataclass(frozen=True)
class DialectScriptSpec:
    """Declarative lexical and control rules for splitting SQL scripts."""

    name: str
    nested_block_comments: bool
    escape_string_prefix: bool = False
    dollar_quotes: bool = False
    bracket_identifiers: bool = False
    bracket_escape_double: bool = False
    backtick_identifiers: bool = False
    batch_separator: Literal["semicolon", "go"] = "semicolon"
    strip_transaction_control: bool = True
    end_is_commit_alias: bool = False
    block_mode: Literal["none", "pg_atomic", "sqlite_trigger"] = "none"


@dataclass(frozen=True)
class _ScriptToken:
    kind: Literal["word", "quoted", "symbol"]
    text: str
    upper: str
    start: int
    end: int


_POSTGRES_SPEC = DialectScriptSpec(
    name="postgresql",
    nested_block_comments=True,
    escape_string_prefix=True,
    dollar_quotes=True,
    strip_transaction_control=True,
    end_is_commit_alias=True,
    block_mode="pg_atomic",
)
_SQLITE_SPEC = DialectScriptSpec(
    name="sqlite",
    nested_block_comments=False,
    bracket_identifiers=True,
    bracket_escape_double=False,
    backtick_identifiers=True,
    strip_transaction_control=True,
    end_is_commit_alias=True,
    block_mode="sqlite_trigger",
)
_MSSQL_SPEC = DialectScriptSpec(
    name="mssql",
    nested_block_comments=True,
    bracket_identifiers=True,
    bracket_escape_double=True,
    batch_separator="go",
    strip_transaction_control=False,
    end_is_commit_alias=False,
    block_mode="none",
)
_SPECS: dict[DatabaseDriver, DialectScriptSpec] = {
    "postgresql": _POSTGRES_SPEC,
    "sqlite": _SQLITE_SPEC,
    "mssql": _MSSQL_SPEC,
}


def sql_script_statements(script: str, *, dialect: DatabaseDriver | None = None) -> tuple[str, ...]:
    """Split a SQL script into executable statements or batches for a dialect."""

    spec = _SPECS.get(dialect) if dialect is not None else None
    if spec is None:
        return _legacy_sqlparse_statements(script)
    if spec.batch_separator == "go":
        return _tsql_batches(script, spec)
    return _semicolon_statements(script, spec)


def _legacy_sqlparse_statements(script: str) -> tuple[str, ...]:
    statements: list[str] = []
    for raw in sqlparse.split(script, strip_semicolon=True):
        statement = raw.strip()
        if not statement:
            continue
        significant = _significant_sql(statement)
        if not significant or _LEGACY_TRANSACTION_CONTROL.fullmatch(significant) is not None:
            continue
        statements.append(statement)
    return tuple(statements)


def _significant_sql(statement: str) -> str:
    parts: list[str] = []
    tokenize = cast(Callable[[str], Iterator[tuple[object, str]]], sqlparse.lexer.tokenize)
    for ttype, value in tokenize(statement):
        if ttype in sql_tokens.Comment or ttype in (sql_tokens.Whitespace, sql_tokens.Newline):
            continue
        parts.append(value)
    return " ".join(parts).strip().rstrip(";").strip()


def _tsql_batches(script: str, spec: DialectScriptSpec) -> tuple[str, ...]:
    tokens = _tokenize(script, spec)
    separators: list[tuple[int, _ScriptToken]] = []
    for index, token in enumerate(tokens):
        if token.kind == "quoted":
            continue
        line_start = script.rfind("\n", 0, token.start) + 1
        line_end = script.find("\n", token.end)
        if line_end == -1:
            line_end = len(script)
        first_on_line = index == 0 or tokens[index - 1].end <= line_start
        if first_on_line and token.text in {":", "!"}:
            raise DatabaseOperationError(f"{spec.name} SQL files do not support SQLCMD commands")
        if token.text == "$" and script[token.end : token.end + 1] == "(":
            raise DatabaseOperationError(f"{spec.name} SQL files do not support SQLCMD variables")
        if token.upper == "GO" and first_on_line:
            if index + 1 < len(tokens) and tokens[index + 1].start < line_end:
                raise DatabaseOperationError(
                    f"{spec.name} SQL files support only standalone GO, not GO n"
                )
            separators.append((index, token))
    batches: list[str] = []
    start = 0
    token_start = 0
    for sep_index, separator in separators:
        if any(token.text != ";" for token in tokens[token_start:sep_index]):
            batches.append(script[start : separator.start].strip())
        start = separator.end
        token_start = sep_index + 1
    if any(token.text != ";" for token in tokens[token_start:]):
        batches.append(script[start:].strip())
    return tuple(batches)


def _semicolon_statements(script: str, spec: DialectScriptSpec) -> tuple[str, ...]:
    tokens = _tokenize(script, spec)
    statements: list[str] = []
    statement_tokens: list[_ScriptToken] = []
    statement_start = 0
    paren_depth = 0
    block_depth = 0
    expect_trigger_begin = False

    def flush(end: int) -> None:
        if not statement_tokens:
            return
        if (
            spec.strip_transaction_control
            and _classify_transaction_control(statement_tokens, spec) == "strip"
        ):
            return
        statements.append(_strip_statement(script[statement_start:end]))

    for index, token in enumerate(tokens):
        if token.kind == "symbol":
            if token.text == "(":
                paren_depth += 1
            elif token.text == ")":
                paren_depth = max(0, paren_depth - 1)
            elif token.text == ";" and paren_depth == 0 and block_depth == 0:
                flush(token.start)
                statement_tokens.clear()
                statement_start = token.end
                paren_depth = 0
                block_depth = 0
                expect_trigger_begin = False
                continue
            statement_tokens.append(token)
            continue

        if (
            token.kind == "word"
            and not _is_member_access(tokens, index)
            and not _is_alias_target(tokens, index)
        ):
            if spec.block_mode == "pg_atomic":
                if (
                    token.upper == "BEGIN"
                    and index + 1 < len(tokens)
                    and tokens[index + 1].kind == "word"
                    and tokens[index + 1].upper == "ATOMIC"
                ):
                    block_depth += 1
                elif block_depth > 0:
                    if token.upper == "CASE":
                        block_depth += 1
                    elif token.upper == "END" and (
                        block_depth > 1
                        or (paren_depth == 0 and _closes_compound_block(tokens, index, spec))
                    ):
                        block_depth -= 1
            elif spec.block_mode == "sqlite_trigger":
                if expect_trigger_begin and paren_depth == 0 and token.upper == "BEGIN":
                    block_depth = 1
                    expect_trigger_begin = False
                elif block_depth > 0:
                    if token.upper == "CASE":
                        block_depth += 1
                    elif token.upper == "END" and (
                        block_depth > 1
                        or (paren_depth == 0 and _closes_compound_block(tokens, index, spec))
                    ):
                        block_depth -= 1

        statement_tokens.append(token)
        if (
            spec.block_mode == "sqlite_trigger"
            and not expect_trigger_begin
            and block_depth == 0
            and len(statement_tokens) in (2, 3)
            and _is_sqlite_trigger_header(statement_tokens)
        ):
            expect_trigger_begin = True

    flush(len(script))
    return tuple(statements)


def _tokenize(script: str, spec: DialectScriptSpec) -> list[_ScriptToken]:
    tokens: list[_ScriptToken] = []
    offset = 0
    length = len(script)
    while offset < length:
        character = script[offset]
        if character.isspace() or character == "\ufeff":
            offset += 1
        elif script.startswith("--", offset):
            newline = script.find("\n", offset + 2)
            offset = length if newline == -1 else newline + 1
        elif script.startswith("/*", offset):
            offset = (
                _nested_comment_end(script, offset, spec.name)
                if spec.nested_block_comments
                else _block_comment_end(script, offset, spec.name)
            )
        elif spec.escape_string_prefix and _is_escape_string_start(script, offset):
            end = _escape_quoted_end(script, offset + 1, spec.name)
            tokens.append(_ScriptToken("quoted", script[offset:end], "", offset, end))
            offset = end
        elif character in "'\"" or (spec.backtick_identifiers and character == "`"):
            end = _quoted_end(script, offset, character, spec.name, escape_double=True)
            tokens.append(_ScriptToken("quoted", script[offset:end], "", offset, end))
            offset = end
        elif spec.bracket_identifiers and character == "[":
            end = _quoted_end(
                script,
                offset,
                "]",
                spec.name,
                escape_double=spec.bracket_escape_double,
            )
            tokens.append(_ScriptToken("quoted", script[offset:end], "", offset, end))
            offset = end
        elif spec.dollar_quotes and character == "$":
            tag = _dollar_quote_tag(script, offset)
            if tag is not None:
                closing = script.find(tag, offset + len(tag))
                if closing == -1:
                    raise DatabaseOperationError(
                        f"{spec.name} SQL file contains an unterminated dollar-quoted value"
                    )
                end = closing + len(tag)
                tokens.append(_ScriptToken("quoted", script[offset:end], "", offset, end))
                offset = end
            else:
                tokens.append(_ScriptToken("symbol", character, character, offset, offset + 1))
                offset += 1
        elif spec.batch_separator == "go":
            word = _TSQL_WORD.match(script, offset)
            if word is not None:
                end = word.end()
                raw = script[offset:end]
                tokens.append(_ScriptToken("word", raw, raw.upper(), offset, end))
                offset = end
            else:
                tokens.append(_ScriptToken("symbol", character, character, offset, offset + 1))
                offset += 1
        elif _is_identifier_start(character):
            end = offset + 1
            while end < length and _is_identifier_continue(script[end]):
                end += 1
            raw = script[offset:end]
            tokens.append(_ScriptToken("word", raw, raw.upper(), offset, end))
            offset = end
        else:
            tokens.append(_ScriptToken("symbol", character, character, offset, offset + 1))
            offset += 1
    return tokens


def _classify_transaction_control(
    tokens: Sequence[_ScriptToken],
    spec: DialectScriptSpec,
) -> Literal["keep", "strip"]:
    if tokens[0].kind != "word":
        return "keep"
    first = tokens[0].upper
    if first == "START":
        if len(tokens) < 2 or tokens[1].kind != "word" or tokens[1].upper != "TRANSACTION":
            return "keep"
        if len(tokens) == 2 or (
            len(tokens) == 3 and tokens[2].kind == "word" and tokens[2].upper == "WORK"
        ):
            return "strip"
        raise _transaction_option_error(spec)
    if first == "ROLLBACK":
        if _is_rollback_to_savepoint(tokens):
            return "keep"
        if _is_plain_transaction_control(tokens):
            return "strip"
        raise _transaction_option_error(spec)
    control_heads = {"BEGIN", "COMMIT", "END"} if spec.end_is_commit_alias else {"BEGIN", "COMMIT"}
    if first in control_heads:
        if _is_plain_transaction_control(tokens):
            return "strip"
        raise _transaction_option_error(spec)
    return "keep"


def _transaction_option_error(spec: DialectScriptSpec) -> DatabaseOperationError:
    return DatabaseOperationError(
        f"{spec.name} SQL files do not support transaction control options "
        "in single-transaction execution"
    )


def _is_plain_transaction_control(tokens: Sequence[_ScriptToken]) -> bool:
    if len(tokens) == 1:
        return True
    return (
        len(tokens) == 2 and tokens[1].kind == "word" and tokens[1].upper in {"WORK", "TRANSACTION"}
    )


def _is_rollback_to_savepoint(tokens: Sequence[_ScriptToken]) -> bool:
    if len(tokens) < 2:
        return False
    index = 1
    if tokens[index].kind == "word" and tokens[index].upper in {"WORK", "TRANSACTION"}:
        index += 1
    return index < len(tokens) and tokens[index].kind == "word" and tokens[index].upper == "TO"


def _is_member_access(tokens: Sequence[_ScriptToken], index: int) -> bool:
    return index > 0 and tokens[index - 1].kind == "symbol" and tokens[index - 1].text == "."


def _is_alias_target(tokens: Sequence[_ScriptToken], index: int) -> bool:
    return index > 0 and tokens[index - 1].kind == "word" and tokens[index - 1].upper == "AS"


def _closes_compound_block(
    tokens: Sequence[_ScriptToken],
    index: int,
    spec: DialectScriptSpec,
) -> bool:
    previous = tokens[index - 1]
    if previous.kind == "symbol" and previous.text == ";":
        return True
    return spec.block_mode == "pg_atomic" and previous.kind == "word" and previous.upper == "ATOMIC"


def _is_sqlite_trigger_header(statement_tokens: Sequence[_ScriptToken]) -> bool:
    if not all(token.kind == "word" for token in statement_tokens):
        return False
    words = tuple(token.upper for token in statement_tokens)
    return words == ("CREATE", "TRIGGER") or words in {
        ("CREATE", "TEMP", "TRIGGER"),
        ("CREATE", "TEMPORARY", "TRIGGER"),
    }


def _strip_statement(statement: str) -> str:
    start = 0
    end = len(statement)
    while start < end and (statement[start].isspace() or statement[start] == "\ufeff"):
        start += 1
    while end > start and (statement[end - 1].isspace() or statement[end - 1] == "\ufeff"):
        end -= 1
    return statement[start:end]


def _is_identifier_start(character: str) -> bool:
    return (
        character == "_"
        or ("A" <= character <= "Z")
        or ("a" <= character <= "z")
        or (ord(character) >= 0x80 and not character.isspace() and character != "\ufeff")
    )


def _is_identifier_continue(character: str) -> bool:
    return _is_identifier_start(character) or ("0" <= character <= "9") or character == "$"


def _is_dollar_tag_continue(character: str) -> bool:
    return _is_identifier_start(character) or ("0" <= character <= "9")


def _is_escape_string_start(script: str, offset: int) -> bool:
    return (
        script[offset] in "Ee"
        and offset + 1 < len(script)
        and script[offset + 1] == "'"
        and (offset == 0 or not _is_identifier_continue(script[offset - 1]))
    )


def _dollar_quote_tag(script: str, start: int) -> str | None:
    length = len(script)
    offset = start + 1
    if offset >= length:
        return None
    if script[offset] == "$":
        return "$$"
    if not _is_identifier_start(script[offset]):
        return None
    offset += 1
    while offset < length and _is_dollar_tag_continue(script[offset]):
        offset += 1
    if offset < length and script[offset] == "$":
        return script[start : offset + 1]
    return None


def _escape_quoted_end(script: str, start: int, dialect_label: str) -> int:
    offset = start + 1
    length = len(script)
    while offset < length:
        character = script[offset]
        if character == "\\":
            offset += 2
            continue
        if character == "'":
            if offset + 1 < length and script[offset + 1] == "'":
                offset += 2
                continue
            return offset + 1
        offset += 1
    raise DatabaseOperationError(f"{dialect_label} SQL file contains an unterminated quoted value")


def _quoted_end(
    script: str,
    start: int,
    delimiter: str,
    dialect_label: str,
    *,
    escape_double: bool,
) -> int:
    offset = start + 1
    while offset < len(script):
        if script[offset] == delimiter:
            if escape_double and script.startswith(delimiter * 2, offset):
                offset += 2
                continue
            return offset + 1
        offset += 1
    raise DatabaseOperationError(f"{dialect_label} SQL file contains an unterminated quoted value")


def _block_comment_end(script: str, start: int, dialect_label: str) -> int:
    closing = script.find("*/", start + 2)
    if closing == -1:
        raise DatabaseOperationError(f"{dialect_label} SQL file contains an unterminated comment")
    return closing + 2


def _nested_comment_end(script: str, start: int, dialect_label: str) -> int:
    depth = 1
    offset = start + 2
    while offset < len(script):
        if script.startswith("/*", offset):
            depth += 1
            offset += 2
        elif script.startswith("*/", offset):
            depth -= 1
            offset += 2
            if depth == 0:
                return offset
        else:
            offset += 1
    raise DatabaseOperationError(f"{dialect_label} SQL file contains an unterminated comment")


__all__ = [
    "DialectScriptSpec",
    "sql_script_statements",
]
