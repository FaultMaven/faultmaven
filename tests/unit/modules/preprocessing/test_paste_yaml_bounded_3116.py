"""The paste classifier never loads YAML holding an anchor or alias, or
nesting past ``YAML_MAX_DEPTH`` (#3116 B5a).

``paste_shape`` runs on the event loop over every paste. ``main`` loaded the
sample whenever its lines looked like YAML, and PyYAML's merge keys copy the
merged pairs once per alias: five levels of ``<<: [*a x10]`` (427 bytes) took
0.29 s, six (508 bytes) 2.9 s. Deep flow nesting is quadratic in libyaml's
parse and load alike. Both are now refused from the parse events, which build
no values, so such a sample is not claimed and the next rule decides.
"""

from __future__ import annotations

import pytest
import yaml

from faultmaven.models.api import DataType
from faultmaven.modules.preprocessing.classifier import DataClassifier
from faultmaven.modules.preprocessing.paste_shapes import (
    SAMPLE_CHARS,
    YAML_MAX_DEPTH,
    paste_shape,
)
from tests.unit.modules.preprocessing.test_paste_shapes_2361 import MINTED, PASTE
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit]


def _merge_aliases(levels: int) -> str:
    """Each level merges the one below ten times: exponential on load."""
    out = ["l0: &l0", "  a: 1", "  b: 2"]
    for k in range(1, levels + 1):
        merged = ", ".join([f"*l{k - 1}"] * 10)
        out += [f"l{k}: &l{k}", f"  <<: [{merged}]", f"  n{k}: 1", f"  m{k}: 2"]
    return "\n".join(out) + "\n"


def _deep_flow(depth: int) -> str:
    """A mapping whose last value nests ``depth`` flow sequences."""
    return "a: 1\nb: 2\nc:\n  d: " + "[" * depth + "]" * depth + "\n"


COMPOSE = """\
x-common: &common
  restart: unless-stopped
  environment:
    LOG_LEVEL: info
services:
  api:
    <<: *common
    image: app/api:1.4
    ports:
      - "8080:8080"
  worker:
    <<: *common
    image: app/worker:1.4
"""


@pytest.mark.parametrize(
    "sample",
    [_merge_aliases(5), _deep_flow(YAML_MAX_DEPTH - 1)],
    ids=["five-merge-alias-levels", "deep-flow-nesting"],
)
def test_an_unbounded_sample_is_not_loaded_or_claimed(sample, monkeypatch):
    """The deep-flow sample is one level past the bound: the mapping is
    level 1, ``c``'s level 2."""
    loads = []
    real_load = yaml.load
    monkeypatch.setattr(
        yaml, "load", lambda *a, **k: loads.append(a) or real_load(*a, **k)
    )

    assert paste_shape(sample) != (DataType.STRUCTURED_CONFIG, "yaml_mapping")
    assert loads == []


def test_nesting_up_to_the_bound_is_still_a_mapping():
    assert paste_shape(_deep_flow(YAML_MAX_DEPTH - 2)) == (
        DataType.STRUCTURED_CONFIG,
        "yaml_mapping",
    )


def test_an_anchored_compose_paste_is_uncertain_not_config():
    """Precision first: a compose file that shares a block through ``&x`` /
    ``<<: *x`` was config at 0.80, and is now uncertain."""
    result = DataClassifier().classify(MINTED, COMPOSE, source_metadata=PASTE)

    assert paste_shape(COMPOSE) is None
    assert result.classification_failed is True
    assert result.confidence == 0.50


#: Samples the rule admits and loads: no alias, nesting within the bound.
ADMITTED = {
    "block-mapping": lambda i: f"  k{i}:\n    a: {i}\n",
    "flow-at-the-bound": lambda i: (
        f"  k{i}: " + "[" * (YAML_MAX_DEPTH - 2) + "]" * (YAML_MAX_DEPTH - 2) + "\n"
    ),
    "flat-keys": lambda i: f"key_{i}: value {i}\n",
}


@pytest.mark.performance
@pytest.mark.parametrize("unit", ADMITTED.values(), ids=ADMITTED.keys())
def test_an_admitted_sample_is_linear_up_to_the_sample(unit):
    def payload(n: int) -> str:
        """Whole lines of ``unit`` filling ``n`` characters, a nested one
        under a ``root:`` key."""
        head = "root:\n" if unit(0).startswith(" ") else ""
        body = head + "".join(unit(i) for i in range(n))
        text = body[: body.rfind("\n", 0, n) + 1]
        assert paste_shape(text)[1] == "yaml_mapping"
        return text

    assert_linear_growth(
        paste_shape,
        payload,
        small=SAMPLE_CHARS // 64,
        step=8,
        max_escalations=0,
        undecided_repeats=2,
        label="paste_shape over an admitted YAML mapping",
    )


@pytest.mark.performance
def test_a_deep_nest_after_admitted_yaml_is_linear_up_to_the_sample():
    """Admitted YAML filling about half the sample, then one flow nest about
    a quarter of it deep: quadratic on ``main``, which loaded it, and linear
    once the scan stops at the 33rd level."""

    def payload(n: int) -> str:
        body = "root:\n" + "".join(f"  k{i}:\n    a: {i}\n" for i in range(n))
        head = body[: body.rfind("\n", 0, n // 2) + 1]
        return head + "  deep: " + "[" * (n // 4) + "]" * (n // 4) + "\n"

    assert_linear_growth(
        paste_shape,
        payload,
        small=SAMPLE_CHARS // 64,
        step=8,
        max_escalations=0,
        undecided_repeats=2,
        label="paste_shape over admitted YAML, then a nest n/4 deep",
    )
