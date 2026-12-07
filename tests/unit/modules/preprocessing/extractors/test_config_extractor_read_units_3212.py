"""#3212: every place the config extractor charges the grammar's read budget
charges ``read_units``, what the decoded reading reads, never the length
alone: an escaped text costs more than its length, so a budget's worst case
stays bounded: about 5 us a unit on a crafted MySQL command of open quoted
`-p` arguments, 1.3 s for a whole budget, as on main; 2.6 us on crafted keyed
lines against main's 2.2 (#3272's judge)."""

from __future__ import annotations

import json

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.modules.preprocessing.extractors import config_extractor
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]


def test_read_units_counts_each_escaped_level():
    plain = '{"password": "x y"}'
    one = json.dumps({"log": plain})
    four = one
    for _ in range(3):
        four = json.dumps({"log": four})
    per = secret_patterns._UNITS_PER_LEVEL
    assert secret_patterns.read_units(plain) == len(plain)
    assert secret_patterns.read_units(one) == len(one) * (1 + per)
    assert secret_patterns.read_units(four) == len(four) * (1 + 4 * per)


#: One input per charge site: a parsed scalar holding escaped JSON (a key's
#: or a value's read), a key=value file read whole, and an argument list.
SITES = {
    "scalar": json.dumps({"cmd": json.dumps({"password": "x y"})}),
    "whole": 'A=1\nB=2\nPASSWORD=\\"x y\\"\n',
    "list": 'cmd: ["mysql", "-p\\"x y\\""]\n',
}
_CHARGED = {
    "scalar": 'cmd={"password": "x y"}',
    "whole": 'A=1\nB=2\nPASSWORD=\\"x y\\"\n',
    "list": '["mysql", "-p\\"x y\\""]',
}


@pytest.mark.parametrize("site", sorted(SITES))
def test_each_charge_site_charges_read_units(monkeypatch, site):
    """A counting double: the text each site reads must be charged through
    ``read_units``, so a site charging ``len`` alone fails."""
    charged: list = []

    def counting(text):
        charged.append(text)
        return secret_patterns.read_units(text)

    monkeypatch.setattr(config_extractor, "read_units", counting)
    StructuredConfigExtractor().extract(SITES[site])
    assert _CHARGED[site] in charged
