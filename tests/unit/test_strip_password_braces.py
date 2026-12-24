"""``strip_password`` removes a braced ODBC password whole, including ``;`` and ``}}``."""

from __future__ import annotations

import pytest

from ms_access_mcp.errors import strip_password


@pytest.mark.parametrize("key", ["PWD", "Password", "Jet OLEDB:Database Password"])
@pytest.mark.parametrize(
    ("value", "rest"),
    [
        ("{a;b}}c}", ";SERVER=h"),
        ("{}", ";SERVER=h"),
        ("{a}}}", ";SERVER=h"),
        ("plain", ";SERVER=h"),
        ("'q;x'", ";SERVER=h"),
        ("{a;b", ""),  # cut off: everything after it may be the password
    ],
)
def test_the_whole_value_is_removed(key, value, rest):
    text = f"ODBC;DRIVER={{D}};{key}={value};SERVER=h"

    assert strip_password(text) == "ODBC;DRIVER={D}" + rest
