"""#3471: a list over lines (#3180) or a sibling name/value pair (#3274)
inside a JSON string literal, at any decoded level the main reading reads
(``_DECODED_LEVELS``), is read as the same list or pair written at that level
directly. Its spans map back, whole escapes, and the level reads only add to
the reading without them (``_levels`` emptied, the oracle here). Every value
is a fake."""

from __future__ import annotations

import json
import re

import pytest
import yaml

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    read_units,
    redact_spans,
)
from faultmaven.modules.preprocessing.extractors.config_extractor import (
    StructuredConfigExtractor,
)
from tests.unit.infrastructure.security.grammar_corpus import failing_shapes
from tests.unit.infrastructure.security.test_secret_patterns_1980 import _HOSTILE
from tests.wallclock import assert_linear_growth

SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}


def _dumped(inner: str, depth: int) -> str:
    """``inner`` written in ``depth`` JSON string literals, one in another."""
    for _ in range(depth):
        inner = json.dumps({"msg": inner})
    return inner


def _manifest(**container) -> dict:
    container = {"name": "app", "image": "app:1.2", **container}
    spec = {"template": {"spec": {"containers": [container]}}}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "spec": spec}


def _yaml_env(*pairs: tuple) -> str:
    return "env:\n" + "".join(f"- name: {k}\n  value: {v}\n" for k, v in pairs)


def _main(text: str, patterns, monkeypatch) -> list:
    """``text`` read with no view read at a decoded level."""
    with monkeypatch.context() as patched:
        patched.setattr(secret_patterns, "_levels", lambda *_: [])
        return find_redaction_spans(text, patterns)


def _covered(spans) -> set:
    return {i for span in spans for i in range(span.start, span.end)}


#: Each text and the values the level reads add, both sets: the issue's rows,
#: the named limits it lifts (#3274's pairs, #3180's lists inside a JSON string,
#: escape levels deeper than ``\\"``), one row per serializer family of the
#: plan's probe, and levels 3 and 4.
READ = [
    (
        json.dumps({"data": {"values.yaml": _yaml_env(("DB_PASSWORD", "yj-8"))}}),
        ["yj-8"],
    ),
    (json.dumps({"x": "command:\n- mysql\n- -pS3cret\n"}), ["S3cret"]),
    (
        "log: "
        + json.dumps(
            json.dumps(
                {"env": [{"name": "API_KEY", "value": "esc-pretty-9"}]}, indent=2
            )
        ),
        ["esc-pretty-9"],
    ),
    (
        "log: " + json.dumps(json.dumps('{"name": "API_KEY", "value": "deep-9"}')),
        ["deep-9"],
    ),
    ('{"x": "- mysql\\n- -pS3cret"}', ["S3cret"]),
    (
        '{"config.json": "{\\n  \\"cmd\\": [\\n    \\"mysql\\",\\n    \\"-pS3cret\\"\\n  ]\\n}"}',
        ["S3cret"],
    ),
    # kubectl get cm -o json, a values file in its data
    (
        json.dumps(
            {
                "kind": "ConfigMap",
                "data": {
                    "values.yaml": _yaml_env(
                        ("DB_PASSWORD", "cm-pw-1"), ("LOG_LEVEL", "info")
                    )
                },
            },
            indent=4,
        ),
        ["cm-pw-1"],
    ),
    (_dumped(_yaml_env(("API_KEY", "env-d1-2")), 1), ["env-d1-2"]),
    (_dumped(_yaml_env(("AUTH_TOKEN", "env-d2-3")), 2), ["env-d2-3"]),
    (_dumped("command:\n- mysql\n- -u\n- root\n- -pcmdd1x4\n- db\n", 1), ["cmdd1x4"]),
    (
        _dumped("command:\n- sh\n- -c\nargs:\n- mysqldump\n- -uroot\n- -pcmdd2x5\n", 2),
        ["cmdd2x5"],
    ),
    # a log line holding a pretty-printed manifest, and one holding YAML
    (
        "log: "
        + json.dumps(
            json.dumps(
                _manifest(env=[{"name": "SECRET_KEY", "value": "pretty-6"}]), indent=2
            )
        ),
        ["pretty-6"],
    ),
    (
        json.dumps(
            {
                "level": "info",
                "msg": "applying\nspec:\n  containers:\n  - name: app\n    env:\n"
                "    - name: REDIS_PASSWORD\n      value: yaml-log-7\n"
                "    command:\n    - mysql\n    - -pyamllog8\n",
            }
        ),
        ["yaml-log-7", "yamllog8"],
    ),
    (_dumped(_yaml_env(("DB_PASSWORD", "d3-deep")), 3), ["d3-deep"]),
    (_dumped(_yaml_env(("DB_PASSWORD", "d4-deep")), 4), ["d4-deep"]),
    # A span the main reading starts on an escape (`\u00e9`, `\\`) in a
    # literal holding a pair, and one it ends on an escape (`\u0045`) glued
    # to a pair's name, which only the level's mark opens.
    (
        json.dumps(
            {"x": "api_key: \u00e9edge-1\n" + _yaml_env(("DB_PASSWORD", "pw-2"))}
        ),
        ["\\u00e9edge-1", "pw-2"],
    ),
    (
        json.dumps({"x": "api_key: \\edge-3\n" + _yaml_env(("DB_PASSWORD", "pw-4"))}),
        ["\\\\edge-3", "pw-4"],
    ),
    (
        '{"x": "say \\"hi\\"\\nAKIAIOSFODNN7EXAMPL\\u0045'
        "name='DB_PASSWORD'\\nvalue='glued-5'\\n\"}",
        ["AKIAIOSFODNN7EXAMPL\\u0045", "glued-5"],
    ),
]

#: One row per family of the critique's adversarial probe, where the main
#: reading already covers part of the literal: each character it covers stays
#: covered.
KEPT = [
    _dumped(
        json.dumps(
            {
                "config": {"db_password": "pj-1"},  # pragma: allowlist secret
                "env": [{"name": "API_KEY", "value": "pj-2"}],
                "token": "pj-3",
            },
            indent=2,
        ),
        2,
    ),
    _dumped(
        json.dumps(
            {
                "env": [{"name": "API_KEY", "value": "cj-1 x"}],
                "apiKey": "cj-2",  # pragma: allowlist secret
            }
        ),
        1,
    ),
    _dumped(
        "apiKey: ym-1\n"
        + _yaml_env(("REDIS_PASSWORD", 'pa"ym-2'), ("PORT", "8080"))
        + "command:\n- mysql\n- -pym3\n",
        2,
    ),
    _dumped(
        "{env: [{name: API_KEY, value: yf-1\\d+x},\n    {name: PORT, value: 1}]}\n", 2
    ),
    json.dumps(
        {
            "metadata": {
                "annotations": {
                    "last-applied-configuration": json.dumps(
                        _manifest(env=[{"name": "DB_PASSWORD", "value": "la-1"}]),
                        separators=(",", ":"),
                    )
                    + "\n"
                }
            },
            **_manifest(env=[{"name": "DB_PASSWORD", "value": "la-1"}]),
        },
        indent=4,
    ),
    "metadata:\n  annotations:\n    last-applied-configuration: '"
    + json.dumps(_manifest(env=[{"name": "GITHUB_TOKEN", "value": "ly-1,x}"}]))
    + "\n\n      '\n",
    json.dumps(
        {
            "data": {
                ".env": "DB_PASSWORD=cm-1\nPORT=8080\n",
                "values.yaml": _yaml_env(("SECRET_KEY", "password=cm-2")),
                "config.json": json.dumps(
                    {
                        "env": [{"name": "DB_PASSWORD", "value": "cm-3"}],
                        "token": "cm-4",
                    },
                    indent=2,
                ),
            }
        },
        indent=4,
    ),
    json.dumps(
        {"a": _yaml_env(("REDIS_PASSWORD", "it's-tl-1")), "c": "apiKey: tl-2\n"}
    ),
    json.dumps(
        {"lines": _yaml_env(("DB_PASSWORD", "ll-1")).splitlines(True)}, indent=2
    ),
    "env:\n- name: DB_PASSWORD\n  value: rl-1\nnote: '"
    + json.dumps({"x": _yaml_env(("API_KEY", "rl-2"))})
    + "'\n",
]

#: Texts the level reads leave as the main reading reads them: no list or pair
#: at a level, an untriggered one, a Windows path, prose, and a pair whose
#: lines sit in two literals, which no level joins (a named limit, #3514).
SAME = [
    json.dumps({"msg": "connect failed\nretrying in 5s\n- not a list\n"}),
    _dumped(_yaml_env(("LOG_LEVEL", "debug"), ("PORT", "8080")), 1),
    json.dumps({"path": "C:\\new\\folder\\name: API_KEY"}),
    json.dumps({"msg": "password: hunter2x\nport: 5432\n"}),
    json.dumps({"data": {"values.yaml": "env:\n  DB_PASSWORD: yaml-in-json-8\n"}}),
    json.dumps({"a": "env:\n- name: DB_PASSWORD\n", "b": "  value: split-1\n"}),
    json.dumps({"lines": ["- name: DB_PASSWORD\n", "  value: split-2\n"]}, indent=2),
]


_URL = "postgres://app:pw9@db/app"
_CMD = "- -p hunter2\n- -h\n- db\n- --ssl\n"

#: A credential URL starting the line after a list item or a pair's value: the
#: main reading's span starts on the ``n`` of the ``\\n`` escape, so its mark
#: joins the two lines, as the second pass decodes them. The masked read
#: reads the masked level's own views, so one pass reads what the second does.
JOINED = [
    (
        json.dumps({"data": {"values.yaml": _yaml_env(("DB_PASSWORD", "j-1")) + _URL}}),
        "j-1",
    ),
    (json.dumps({"x": "command:\n- mysql\n- -pj2secret\n" + _URL + "\n"}), "j2secret"),
    (json.dumps({"x": "- name: DB_PASSWORD\n  value: |-\n    j-3\n" + _URL}), "j-3"),
    (
        json.dumps({"x": _yaml_env(("DB_PASSWORD", "j-4")) + "https://u:p9@h.io/x\n"}),
        "j-4",
    ),
    (
        json.dumps({"x": _yaml_env(("REDIS_PASSWORD", "j-5")) + "redis://:p9@h:6379"}),
        "j-5",
    ),
    (
        _dumped(_yaml_env(("API_KEY", "j-6")) + "mongodb+srv://u:p9@c.io/db\n", 2),
        "j-6",
    ),
    # A raw `mysql ` line before a list at a level: the main reading reads a
    # mark glued to `-p` on over the escaped line break and the next item's
    # dash, which joins that item to the `-p` item at the level, and the list
    # view reads it. The levels are read again under the join, and past
    # `_LEVEL_ROUNDS` the line still growing goes whole, as `_find`'s does, so
    # one pass reads what every later one would (the review of #3517, A).
    (_dumped("mysql -uroot\ncommand:\n- mysql\n" + _CMD, 1), "hunter2"),
    (
        _dumped("mysql -uroot\ncommand:\n- mysql\n" + _CMD.replace("p ", "p"), 1),
        "hunter2",
    ),
    (_dumped("mysqldump -h db\nargs:\n- -p'j 7'\n- --quick\n- app\n", 2), "j 7"),
    (_dumped("mysql\n- mysql\n" + _CMD, 3), "hunter2"),
    (_dumped("mysql -uroot\n- mysql\n" + _CMD + "- --quick\n" * 9, 1), "hunter2"),
]


@pytest.mark.parametrize("text, value", JOINED)
@pytest.mark.parametrize("name", sorted(SETS))
def test_a_mark_joining_a_levels_lines_is_read_as_the_second_pass(
    text, value, name, monkeypatch
):
    patterns = SETS[name]
    covered = _covered(find_redaction_spans(text, patterns))
    at = text.index(value)
    assert set(range(at, at + len(value))) <= covered
    assert _covered(_main(text, patterns, monkeypatch)) <= covered
    assert failing_shapes(text, patterns, redact_spans) == []


@pytest.mark.parametrize("text, values", READ)
@pytest.mark.parametrize("name", sorted(SETS))
def test_a_view_at_a_decoded_level_is_read(text, values, name, monkeypatch):
    patterns = SETS[name]
    spans = find_redaction_spans(text, patterns)
    covered = _covered(spans)
    for value in values:
        at = text.index(value)
        assert set(range(at, at + len(value))) <= covered, (value, text)
    assert _covered(_main(text, patterns, monkeypatch)) <= covered
    assert failing_shapes(text, patterns, redact_spans) == []
    monkeypatch.setattr(secret_patterns, "_PAIR_GATE", re.compile(""))
    assert find_redaction_spans(text, patterns) == spans


@pytest.mark.parametrize("text", KEPT)
@pytest.mark.parametrize("name", sorted(SETS))
def test_a_level_read_keeps_what_the_main_reading_covers(text, name, monkeypatch):
    patterns = SETS[name]
    spans = find_redaction_spans(text, patterns)
    assert _covered(_main(text, patterns, monkeypatch)) <= _covered(spans)
    assert failing_shapes(text, patterns, redact_spans) == []
    monkeypatch.setattr(secret_patterns, "_PAIR_GATE", re.compile(""))
    assert find_redaction_spans(text, patterns) == spans


@pytest.mark.parametrize("text", SAME)
@pytest.mark.parametrize("name", sorted(SETS))
def test_a_text_with_no_view_at_a_level_reads_as_main(text, name, monkeypatch):
    patterns = SETS[name]
    assert find_redaction_spans(text, patterns) == _main(text, patterns, monkeypatch)


def _u_written(inner: str) -> str:
    """``inner``, JSON-encoded four deep, as a pair's value in a literal that
    writes every backslash and quote as a ``\\u`` escape: the raw text holds
    no ``\\"``, and its first level holds the whole nesting."""
    body = "- name: API_KEY\n  value: " + _dumped(inner, 4) + "\n"
    for char, escape in (("\\", "\\u005c"), ('"', "\\u0022"), ("\n", "\\n")):
        body = body.replace(char, escape)
    return '{"m": "' + body + '"}'


def test_read_units_charges_each_levels_views(monkeypatch):
    """The charge ``read_units``' docstring states: each decoded level's lists
    and pair view, as the raw text's (``_view_units``), under the level's own
    nesting multiplier (``_nesting``), not the raw text's."""
    sp, raised = secret_patterns, 0
    texts = [text for text, _ in READ] + [_u_written("password: x\n- -pS3cret\n")]
    for text in texts:
        nesting = sp._nesting(text)
        base = len(text) * (3 if sp._may_swallow(text) else 1)
        base += 2 * sp._view_units(text)
        levels = [d[0] for d in sp._view_levels(text)]
        extra = sum(2 * sp._view_units(d) * sp._nesting(d) for d in levels)
        with monkeypatch.context() as patched:
            patched.setattr(sp, "_view_levels", lambda *_: iter(()))
            assert read_units(text) == nesting * base
        assert read_units(text) == nesting * base + extra, text
        raised += any(sp._nesting(d) > nesting for d in levels)
    assert raised and sp._nesting(texts[-1]) == 1


def test_the_level_reads_ask_the_callers_twice_once(monkeypatch):
    """Each level's views take the caller's ``twice``, shared with the raw
    text's: one ask a call, and a refusal is None."""
    text = _dumped(
        "- mysql,'x\n- -pS3cret\n" + _dumped(_yaml_env(("DB_PASSWORD", "hunter2")), 1),
        1,
    )
    real = find_redaction_spans

    def asking(view, patterns, twice=None):
        if "DB_PASSWORD: hunter2" in view and twice is not None and not twice():
            return None
        return real(view, patterns, twice)

    monkeypatch.setattr(secret_patterns, "find_redaction_spans", asking)
    for grant in (True, False):
        asked: list = []
        spans = real(text, SECRET_PATTERNS, lambda: asked.append(1) or grant)
        assert asked == [1]
        at = text.index("hunter2")
        assert spans is None if not grant else any(s.start <= at < s.end for s in spans)


#: The linear-time test's shapes the level reader reads (those holding a list
#: or a pair view), each read at levels 1 and 4. The other shapes are read at
#: a level as main reads them; a level 4 deep writes each quote 16 wide, so the
#: smallest size tried shrinks with the depth, and may move up once more.
_VIEWED = [
    name
    for name, (build, small, _) in sorted(_HOSTILE.items())
    if secret_patterns._view_units(build(small) + "\n")
]


@pytest.mark.parametrize("depth", [1, 4])
@pytest.mark.parametrize("name", _VIEWED)
def test_a_hostile_shape_in_a_literal_costs_linear_time(name, depth):
    build, small, escalations = _HOSTILE[name]
    assert_linear_growth(
        lambda text: [find_redaction_spans(text, p) for p in SETS.values()],
        lambda n: _dumped(build(n) + "\n", depth),
        small=max(small >> depth, 8),
        label=f"{name} at level {depth}",
        max_escalations=escalations + 1,
        undecided_repeats=2,
    )


def _last_applied(manifest: dict) -> str:
    """``kubectl get -o yaml`` of ``manifest``: the manifest, with itself as
    compact JSON in its last-applied annotation."""
    manifest = {"metadata": {"name": "web"}, **manifest}
    shown = json.loads(json.dumps(manifest))
    applied = json.dumps(manifest, separators=(",", ":")) + "\n"
    key = "kubectl.kubernetes.io/last-applied-configuration"
    shown["metadata"]["annotations"] = {key: applied}
    return yaml.safe_dump(shown, sort_keys=False, width=1 << 20)


def _quoted_env(n: int) -> str:
    """A values file's env list of ``n`` entries, some names a key, some values
    quoted (``value: "3600"``), so the annotation's JSON writes ``\\"``."""
    names = ("SETTING", "API_TOKEN", "DB_PASSWORD", "CACHE_TTL", "SECRET_KEY")
    values = ('"3600"', "info", '"true"', "postgres", "8080")
    return _yaml_env(*((f"{names[i % 5]}_{i}", values[i % 5]) for i in range(n)))


#: kubectl output whose annotation the level views read (the review of #3517,
#: finding B): an Argo CD Application with 135 env entries in its Helm values,
#: and a Deployment with a quoted env value.
KUBECTL = [
    _last_applied(
        {
            "apiVersion": "argoproj.io/v1alpha1",
            "kind": "Application",
            "metadata": {"name": "web", "namespace": "argocd"},
            "spec": {
                "project": "default",
                "source": {
                    "repoURL": "https://git.example/apps.git",
                    "path": "charts/web",
                    "helm": {"values": _quoted_env(135)},
                },
            },
        }
    ),
    _last_applied(
        _manifest(
            env=[
                {"name": "TIMEOUT", "value": '"3600"'},
                {"name": "DB_PASSWORD", "value": "s3cret-dp"},
            ]
        )
    ),
]


@pytest.mark.parametrize("text", KUBECTL)
def test_kubectl_output_stays_within_the_extractors_budget(text):
    """Each level is charged under its own nesting, not the raw text's: a
    quoted value in the annotation's JSON does not multiply the views of a
    level that holds no ``\\"``, so the extract keeps what main's keeps."""
    result = StructuredConfigExtractor().extract(text)
    assert "read_budget_reached" not in result.file_meta


#: A named limit, as on main (the review of #3517, finding C): a YAML
#: double-quoted scalar the emitter folds over lines (``\\`` ending a line,
#: ``\\ `` continuing it) is not joined, so what follows the fold stays clear,
#: in a pair as written directly.
FOLDED = [
    yaml.safe_dump({"env": [{"name": "API_KEY", "value": "t\tx " + "y" * 75 + " f9"}]}),
    yaml.safe_dump({"API_KEY": "t\tx " + "y" * 75 + " f9"}),
]


@pytest.mark.parametrize("text", FOLDED)
@pytest.mark.parametrize("name", sorted(SETS))
def test_a_folded_double_quoted_scalar_is_a_named_limit(text, name, monkeypatch):
    patterns = SETS[name]
    covered = _covered(find_redaction_spans(text, patterns))
    assert "\\\n" in text and not covered & set(range(text.index(" f9"), len(text)))
    assert _covered(_main(text, patterns, monkeypatch)) <= covered
