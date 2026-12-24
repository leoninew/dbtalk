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
_MysqlBlockKind = Literal["begin", "if", "case_stmt", "case_expr", "loop", "while", "repeat"]
_MYSQL_END_CLAUSE_WORDS = frozenset({"IF", "CASE", "LOOP", "WHILE", "REPEAT"})
_MYSQL_BLOCK_CLOSE_WORD: dict[_MysqlBlockKind, str] = {
    "if": "IF",
    "case_stmt": "CASE",
    "loop": "LOOP",
    "while": "WHILE",
}
_MYSQL_ROUTINE_KEYWORDS = frozenset({"PROCEDURE", "FUNCTION", "TRIGGER", "EVENT"})
_MYSQL_CREATE_PREFIX_WORDS = frozenset({"OR", "REPLACE", "DEFINER", "AGGREGATE", "CURRENT_USER"})
_MYSQL_BOUNDARY_WORDS = frozenset({"BEGIN", "THEN", "ELSE", "DO", "REPEAT"})


@dataclass(frozen=True)
class DialectScriptSpec:
    """Declarative lexical and control rules for splitting SQL scripts."""

    name: str
    nested_block_comments: bool
    backslash_escapes: bool = False
    escape_string_prefix: bool = False
    dollar_quotes: bool = False
    bracket_identifiers: bool = False
    bracket_escape_double: bool = False
    backtick_identifiers: bool = False
    dash_comment_requires_whitespace: bool = False
    hash_comments: bool = False
    conditional_comments: bool = False
    supports_delimiter: bool = False
    batch_separator: Literal["semicolon", "go"] = "semicolon"
    strip_transaction_control: bool = True
    end_is_commit_alias: bool = False
    block_mode: Literal["none", "pg_atomic", "sqlite_trigger", "mysql_compound"] = "none"


@dataclass(frozen=True)
class _ScriptToken:
    kind: Literal["word", "quoted", "symbol", "delimiter"]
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
_MYSQL_SPEC = DialectScriptSpec(
    name="mysql",
    nested_block_comments=False,
    backslash_escapes=True,
    backtick_identifiers=True,
    dash_comment_requires_whitespace=True,
    hash_comments=True,
    conditional_comments=True,
    supports_delimiter=True,
    strip_transaction_control=True,
    end_is_commit_alias=False,
    block_mode="mysql_compound",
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
    "mysql": _MYSQL_SPEC,
    "mssql": _MSSQL_SPEC,
}


def sql_script_statements(script: str, *, dialect: DatabaseDriver | None = None) -> tuple[str, ...]:
    """Split a SQL script into executable statements or batches for a dialect."""

    spec = _SPECS.get(dialect) if dialect is not None else None
    if spec is None:
        return _legacy_sqlparse_statements(script)
    if spec.batch_separator == "go":
        return _tsql_batches(script, spec)
    if spec.supports_delimiter:
        return _delimited_statements(script, spec)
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


def _delimited_statements(script: str, spec: DialectScriptSpec) -> tuple[str, ...]:
    statements: list[str] = []
    statement_tokens: list[_ScriptToken] = []
    statement_start = 0
    offset = 0
    length = len(script)
    delimiter = ";"
    paren_depth = 0
    block_stack: list[_MysqlBlockKind] = []
    expect_compound_begin = False

    def reset_statement(next_start: int) -> None:
        nonlocal statement_start, paren_depth, expect_compound_begin
        statement_tokens.clear()
        statement_start = next_start
        paren_depth = 0
        block_stack.clear()
        expect_compound_begin = False

    def flush(end: int) -> None:
        if not statement_tokens:
            return
        if (
            spec.strip_transaction_control
            and _classify_transaction_control(statement_tokens, spec) == "strip"
        ):
            return
        statements.append(_strip_statement(script[statement_start:end]))

    while offset < length:
        character = script[offset]
        if character.isspace() or character == "\ufeff":
            offset += 1
            continue
        if (
            not statement_tokens
            and _is_line_start(script, offset)
            and (parsed_directive := _parse_delimiter_directive(script, offset, spec.name))
            is not None
        ):
            delimiter, offset = parsed_directive
            reset_statement(offset)
            continue
        token, next_offset = _scan_token(script, offset, spec, delimiter=delimiter)
        offset = next_offset
        if token is None:
            continue
        if token.kind == "delimiter":
            flush(token.start)
            reset_statement(token.end)
            continue
        if token.kind == "symbol":
            if token.text == "(":
                paren_depth += 1
            elif token.text == ")":
                paren_depth = max(0, paren_depth - 1)
            elif delimiter == ";" and token.text == ";" and paren_depth == 0 and not block_stack:
                flush(token.start)
                reset_statement(token.end)
                continue
            statement_tokens.append(token)
            continue

        if (
            spec.block_mode == "mysql_compound"
            and delimiter == ";"
            and token.kind == "word"
            and not _is_member_access(statement_tokens, len(statement_tokens))
            and not _is_alias_target(statement_tokens, len(statement_tokens))
            and not _is_mysql_end_clause_word(statement_tokens, token)
        ):
            if not block_stack:
                if expect_compound_begin:
                    if paren_depth == 0 and token.upper == "BEGIN":
                        block_stack.append("begin")
                        expect_compound_begin = False
                elif (
                    paren_depth == 0
                    and token.upper in _MYSQL_ROUTINE_KEYWORDS
                    and _is_mysql_compound_create_prefix(statement_tokens)
                ):
                    expect_compound_begin = True
            elif token.upper == "END":
                _pop_mysql_block(
                    script,
                    offset,
                    statement_tokens,
                    block_stack,
                    paren_depth,
                    spec,
                    delimiter,
                )
            else:
                _push_mysql_block(statement_tokens, token, paren_depth, block_stack)

        statement_tokens.append(token)

    flush(length)
    return tuple(statements)


def _tokenize(script: str, spec: DialectScriptSpec) -> list[_ScriptToken]:
    tokens: list[_ScriptToken] = []
    offset = 0
    length = len(script)
    while offset < length:
        token, offset = _scan_token(script, offset, spec)
        if token is not None:
            tokens.append(token)
    return tokens


def _scan_token(
    script: str,
    offset: int,
    spec: DialectScriptSpec,
    *,
    delimiter: str = ";",
) -> tuple[_ScriptToken | None, int]:
    length = len(script)
    character = script[offset]
    if character.isspace() or character == "\ufeff":
        return None, offset + 1
    if script.startswith("--", offset) and (
        not spec.dash_comment_requires_whitespace or _is_dash_comment_start(script, offset)
    ):
        newline = script.find("\n", offset + 2)
        return None, length if newline == -1 else newline + 1
    if spec.hash_comments and character == "#":
        newline = script.find("\n", offset + 1)
        return None, length if newline == -1 else newline + 1
    if spec.conditional_comments and script.startswith("/*!", offset):
        end = _conditional_comment_end(script, offset, spec.name)
        return _ScriptToken("quoted", script[offset:end], "", offset, end), end
    if script.startswith("/*", offset):
        end = (
            _nested_comment_end(script, offset, spec.name)
            if spec.nested_block_comments
            else _block_comment_end(script, offset, spec.name)
        )
        return None, end
    if spec.escape_string_prefix and _is_escape_string_start(script, offset):
        end = _backslash_quoted_end(script, offset + 1, "'", spec.name)
        return _ScriptToken("quoted", script[offset:end], "", offset, end), end
    if spec.backslash_escapes and character in "'\"":
        end = _backslash_quoted_end(script, offset, character, spec.name)
        return _ScriptToken("quoted", script[offset:end], "", offset, end), end
    if character in "'\"" or (spec.backtick_identifiers and character == "`"):
        end = _quoted_end(script, offset, character, spec.name, escape_double=True)
        return _ScriptToken("quoted", script[offset:end], "", offset, end), end
    if spec.bracket_identifiers and character == "[":
        end = _quoted_end(
            script,
            offset,
            "]",
            spec.name,
            escape_double=spec.bracket_escape_double,
        )
        return _ScriptToken("quoted", script[offset:end], "", offset, end), end
    if spec.dollar_quotes and character == "$":
        tag = _dollar_quote_tag(script, offset)
        if tag is not None:
            closing = script.find(tag, offset + len(tag))
            if closing == -1:
                raise DatabaseOperationError(
                    f"{spec.name} SQL file contains an unterminated dollar-quoted value"
                )
            end = closing + len(tag)
            return _ScriptToken("quoted", script[offset:end], "", offset, end), end
        return _ScriptToken("symbol", character, character, offset, offset + 1), offset + 1
    if delimiter != ";" and script.startswith(delimiter, offset):
        end = offset + len(delimiter)
        return _ScriptToken("delimiter", delimiter, "", offset, end), end
    if spec.batch_separator == "go":
        word = _TSQL_WORD.match(script, offset)
        if word is not None:
            end = word.end()
            raw = script[offset:end]
            return _ScriptToken("word", raw, raw.upper(), offset, end), end
        return _ScriptToken("symbol", character, character, offset, offset + 1), offset + 1
    if _is_identifier_start(character):
        end = offset + 1
        while (
            end < length
            and _is_identifier_continue(script[end])
            and not (delimiter != ";" and script.startswith(delimiter, end))
        ):
            end += 1
        raw = script[offset:end]
        return _ScriptToken("word", raw, raw.upper(), offset, end), end
    return _ScriptToken("symbol", character, character, offset, offset + 1), offset + 1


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


def _is_mysql_compound_create_prefix(statement_tokens: Sequence[_ScriptToken]) -> bool:
    if (
        not statement_tokens
        or statement_tokens[0].kind != "word"
        or statement_tokens[0].upper != "CREATE"
    ):
        return False
    last = statement_tokens[-1]
    if last.kind == "symbol" and last.text in {"=", "@", ".", "-"}:
        return False
    for index, token in enumerate(statement_tokens[1:], start=1):
        prev = statement_tokens[index - 1]
        if token.kind == "quoted" and (
            token.text.startswith("/*!") or (prev.kind == "symbol" and prev.text in {"=", "@"})
        ):
            continue
        if token.kind == "symbol" and (
            token.text in {"=", "@", ".", "-", "(", ")"}
            or (
                token.text.isdigit()
                and prev.kind == "symbol"
                and (prev.text in {"=", "@", ".", "-"} or prev.text.isdigit())
            )
        ):
            continue
        if token.kind == "word" and (
            token.upper in _MYSQL_CREATE_PREFIX_WORDS
            or (prev.kind == "symbol" and prev.text in {"=", "@", ".", "-"})
        ):
            continue
        return False
    return True


def _is_mysql_end_clause_word(
    statement_tokens: Sequence[_ScriptToken],
    token: _ScriptToken,
) -> bool:
    return (
        bool(statement_tokens)
        and statement_tokens[-1].kind == "word"
        and statement_tokens[-1].upper == "END"
        and token.upper in _MYSQL_END_CLAUSE_WORDS
    )


def _at_mysql_stmt_boundary(
    statement_tokens: Sequence[_ScriptToken],
    paren_depth: int,
    block_stack: Sequence[_MysqlBlockKind],
) -> bool:
    if paren_depth != 0 or not statement_tokens or block_stack[-1] == "case_expr":
        return False
    previous = statement_tokens[-1]
    if previous.kind == "symbol":
        return previous.text in {";", ":"}
    return previous.kind == "word" and previous.upper in _MYSQL_BOUNDARY_WORDS


def _is_mysql_handler_begin(
    statement_tokens: Sequence[_ScriptToken],
    paren_depth: int,
    block_stack: Sequence[_MysqlBlockKind],
) -> bool:
    if paren_depth != 0 or block_stack[-1] == "case_expr":
        return False
    inner: list[_ScriptToken] = []
    for token in reversed(statement_tokens):
        if (token.kind == "symbol" and token.text == ";") or (
            token.kind == "word" and token.upper == "BEGIN"
        ):
            break
        inner.append(token)
    if len(inner) < 4:
        return False
    inner.reverse()
    return (
        inner[0].kind == "word"
        and inner[0].upper == "DECLARE"
        and any(t.kind == "word" and t.upper == "HANDLER" for t in inner[1:])
        and any(t.kind == "word" and t.upper == "FOR" for t in inner[2:])
    )


def _push_mysql_block(
    statement_tokens: Sequence[_ScriptToken],
    token: _ScriptToken,
    paren_depth: int,
    block_stack: list[_MysqlBlockKind],
) -> None:
    word = token.upper
    at_boundary = _at_mysql_stmt_boundary(statement_tokens, paren_depth, block_stack)
    if word == "CASE":
        block_stack.append("case_stmt" if at_boundary else "case_expr")
        return
    if word == "BEGIN" and (
        at_boundary or _is_mysql_handler_begin(statement_tokens, paren_depth, block_stack)
    ):
        block_stack.append("begin")
        return
    if not at_boundary:
        return
    if word == "IF":
        block_stack.append("if")
    elif word == "LOOP":
        block_stack.append("loop")
    elif word == "WHILE":
        block_stack.append("while")
    elif word == "REPEAT":
        block_stack.append("repeat")


def _pop_mysql_block(
    script: str,
    offset: int,
    statement_tokens: Sequence[_ScriptToken],
    block_stack: list[_MysqlBlockKind],
    paren_depth: int,
    spec: DialectScriptSpec,
    delimiter: str,
) -> None:
    top = block_stack[-1]
    if top == "case_expr":
        block_stack.pop()
        return
    if paren_depth != 0:
        return
    lookahead = _peek_tokens(script, offset, spec, delimiter, 1)
    next_word = lookahead[0].upper if lookahead and lookahead[0].kind == "word" else None
    previous = statement_tokens[-1]
    if top == "repeat":
        if next_word == "REPEAT":
            block_stack.pop()
        return
    if top == "begin":
        if (
            (previous.kind == "symbol" and previous.text == ";")
            or (previous.kind == "word" and previous.upper == "BEGIN")
        ) and next_word not in _MYSQL_END_CLAUSE_WORDS:
            block_stack.pop()
        return
    if (
        previous.kind == "symbol"
        and previous.text == ";"
        and next_word == _MYSQL_BLOCK_CLOSE_WORD[top]
    ):
        block_stack.pop()


def _peek_tokens(
    script: str,
    offset: int,
    spec: DialectScriptSpec,
    delimiter: str,
    count: int,
) -> list[_ScriptToken]:
    result: list[_ScriptToken] = []
    length = len(script)
    while offset < length and len(result) < count:
        token, offset = _scan_token(script, offset, spec, delimiter=delimiter)
        if token is not None:
            result.append(token)
    return result


def _is_line_start(script: str, offset: int) -> bool:
    line_start = script.rfind("\n", 0, offset) + 1
    return all(character in " \t\r\ufeff" for character in script[line_start:offset])


def _is_dash_comment_start(script: str, offset: int) -> bool:
    after = offset + 2
    if after == len(script):
        return True
    next_char = script[after]
    return next_char.isspace() or ord(next_char) < 0x20


def _parse_delimiter_directive(
    script: str,
    offset: int,
    dialect_label: str,
) -> tuple[str, int] | None:
    if script[offset : offset + 9].upper() != "DELIMITER":
        return None
    after_keyword = offset + 9
    length = len(script)
    if after_keyword < length and script[after_keyword] not in " \t\r\n":
        return None
    line_end = script.find("\n", after_keyword)
    next_offset = length if line_end == -1 else line_end + 1
    raw_argument = script[after_keyword : length if line_end == -1 else line_end]
    delimiter = raw_argument.strip(" \t\r")
    if not delimiter or any(char.isspace() for char in delimiter) or "\\" in delimiter:
        raise DatabaseOperationError(
            f"{dialect_label} SQL file contains an invalid DELIMITER directive"
        )
    return delimiter, next_offset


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


def _backslash_quoted_end(
    script: str,
    start: int,
    delimiter: str,
    dialect_label: str,
) -> int:
    offset = start + 1
    length = len(script)
    while offset < length:
        character = script[offset]
        if character == "\\":
            offset += 2
            continue
        if character == delimiter:
            if offset + 1 < length and script[offset + 1] == delimiter:
                offset += 2
                continue
            return offset + 1
        offset += 1
    raise DatabaseOperationError(f"{dialect_label} SQL file contains an unterminated quoted value")


def _conditional_comment_end(script: str, start: int, dialect_label: str) -> int:
    offset = start + 3
    length = len(script)
    while offset < length:
        if script.startswith("*/", offset):
            return offset + 2
        character = script[offset]
        if script.startswith("--", offset) and _is_dash_comment_start(script, offset):
            newline = script.find("\n", offset + 2)
            offset = length if newline == -1 else newline + 1
        elif character == "#":
            newline = script.find("\n", offset + 1)
            offset = length if newline == -1 else newline + 1
        elif character in "'\"":
            offset = _backslash_quoted_end(script, offset, character, dialect_label)
        elif character == "`":
            offset = _quoted_end(script, offset, "`", dialect_label, escape_double=True)
        else:
            offset += 1
    raise DatabaseOperationError(f"{dialect_label} SQL file contains an unterminated comment")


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
