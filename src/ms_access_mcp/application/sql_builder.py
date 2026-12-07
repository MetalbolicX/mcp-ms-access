"""SQL Builder — pure functions for SQL construction and row extraction.

Port from oracle services/sql_builder.py.
"""

from __future__ import annotations

from typing import Any

from ..backends.dao_sql import quote_ident


def build_select(
    table_name: str,
    columns: list[str] | None,
    where: str | None,
    order_by: list[str] | None,
) -> str:
    """Build SELECT statement with optional column list, WHERE, ORDER BY.

    columns=None → SELECT *
    columns=[] → invalid (should not reach here)
    columns=[...] → SELECT col, col, ...
    """
    cols = "*" if columns is None else ", ".join(quote_ident(col) for col in columns)
    sql = f"SELECT {cols} FROM {quote_ident(table_name)}"
    if where:
        sql += f" WHERE {where}"
    if order_by:
        sql += f" ORDER BY {', '.join(quote_ident(column) for column in order_by)}"
    return sql


def validate_columns(requested: list[str], available: list[str]) -> None:
    """Raise ValueError if any requested column not in available."""
    available_set = set(available)
    for col in requested:
        if col not in available_set:
            raise ValueError(f"Invalid column '{col}' not found in table schema")


def extract_rows(query_result: dict | list) -> list[dict]:
    """Safely extract row dicts from varying query result formats."""
    if isinstance(query_result, dict):
        return query_result.get("rows", []) if query_result.get("success", False) else []
    return query_result


def normalize_value(value: Any) -> str:
    """Normalize a value for comparison or storage, converting None to placeholder."""
    return "<NULL>" if value is None else str(value)


# ---------------------------------------------------------------------------
# Read-only SQL classification
# ---------------------------------------------------------------------------

# A read-only session may only send statements that start with one of these keywords.
_READ_KEYWORDS = frozenset({"SELECT", "TRANSFORM"})
_PARAMETERS_KEYWORD = "PARAMETERS"
_INTO_KEYWORD = "INTO"

# Characters that may precede the first keyword without changing what the statement is:
# ordinary whitespace plus a byte-order mark, a zero-width space and NUL, none of which
# ``str.isspace`` reports. They are copied onto the statement from clients that keep a
# file's encoding mark or a stray control byte, so a legitimate SELECT must still read.
_SKIPPABLE_LEADING = " \t\r\n\f\v\ufeff\u200b\x00"

# Token kinds emitted by ``_tokenize_sql``. Literals and bracketed/backticked names are
# kept as opaque single tokens so keywords inside them are never misread as SQL syntax.
_WORD = "word"
_PUNCT = "punct"
_LITERAL = "literal"
_QUOTED_NAME = "quoted-name"


def _tokenize_sql(sql: str) -> list[tuple[str, str]]:
    """Split SQL into (kind, text) tokens, skipping the body of literals and names.

    Words are upper-cased so keyword matching is case-insensitive. String literals
    (single or double quoted, with doubled-quote escapes), bracketed names and
    backticked names each collapse to one opaque token.
    """
    tokens: list[tuple[str, str]] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char.isspace():
            index += 1
        elif char in {"'", '"'}:
            quote = char
            index += 1
            while index < length:
                if sql[index] == quote:
                    if index + 1 < length and sql[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            tokens.append((_LITERAL, quote))
        elif char == "[":
            close = sql.find("]", index + 1)
            index = length if close == -1 else close + 1
            tokens.append((_QUOTED_NAME, "[]"))
        elif char == "`":
            close = sql.find("`", index + 1)
            index = length if close == -1 else close + 1
            tokens.append((_QUOTED_NAME, "``"))
        elif char.isalpha() or char == "_":
            end = index
            while end < length and (sql[end].isalnum() or sql[end] in "_$"):
                end += 1
            tokens.append((_WORD, sql[index:end].upper()))
            index = end
        elif char.isdigit():
            end = index
            while end < length and (sql[end].isdigit() or sql[end] == "."):
                end += 1
            tokens.append((_PUNCT, sql[index:end]))
            index = end
        else:
            tokens.append((_PUNCT, char))
            index += 1
    return tokens


def _skip_leading_parens(tokens: list[tuple[str, str]], index: int) -> int:
    """Return the index of the first token after any leading opening parentheses."""
    while index < len(tokens) and tokens[index] == (_PUNCT, "("):
        index += 1
    return index


def _starts_with_read_keyword(tokens: list[tuple[str, str]]) -> bool:
    """Return whether the first token of a statement is a keyword that may start a read."""
    if not tokens:
        return False
    kind, text = tokens[0]
    return kind == _WORD and text in _READ_KEYWORDS


def _has_trailing_statement(tokens: list[tuple[str, str]]) -> bool:
    """Return whether a ``;`` is followed by anything that would be a second statement."""
    for position, token in enumerate(tokens):
        if token == (_PUNCT, ";"):
            return any(later != (_PUNCT, ";") for later in tokens[position + 1 :])
    return False


def _statement_tokens(tokens: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Return the tokens of the statement itself, dropping any leading ``PARAMETERS ...;``."""
    start = _skip_leading_parens(tokens, 0)
    if start >= len(tokens) or tokens[start] != (_WORD, _PARAMETERS_KEYWORD):
        return tokens[start:]
    cursor = start + 1
    while cursor < len(tokens) and tokens[cursor] != (_PUNCT, ";"):
        cursor += 1
    if cursor >= len(tokens):
        return []  # unterminated parameter clause: no statement to run
    return tokens[_skip_leading_parens(tokens, cursor + 1) :]


def is_read_query(sql: str) -> bool:
    """Return whether ``sql`` is a single read-only statement.

    Accepted: a statement whose first keyword is ``SELECT`` (but not
    ``SELECT ... INTO``), ``TRANSFORM``, or ``PARAMETERS ...;`` followed by one of
    those. Keyword matching is case-insensitive and leading whitespace, opening
    parentheses, a byte-order mark, a zero-width space and NUL are ignored. ``INTO``
    is only detected as a word outside string literals and bracketed/backticked names,
    so ``SELECT 'into' AS x`` and ``SELECT [into] FROM T`` stay readable. A ``;`` that
    ends the ``PARAMETERS`` clause is allowed and a single trailing ``;`` is harmless,
    but any separator followed by another statement is rejected.
    """
    tokens = _tokenize_sql(sql.lstrip(_SKIPPABLE_LEADING))
    statement = _statement_tokens(tokens)
    if not _starts_with_read_keyword(statement):
        return False
    if any(token == (_WORD, _INTO_KEYWORD) for token in tokens):
        return False
    return not _has_trailing_statement(statement)

