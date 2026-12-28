"""The OAuth recorder's closed sets are what ``OAuthService`` passes (#2749).

Read from the service's direct calls of the recorder's methods, so a value no test
drives is still tied: a new code that is not declared fails here, and so does a
declared one nothing passes.
"""

import ast
import inspect

import pytest

from faultmaven.modules.auth.domain.services import oauth_service
from faultmaven.modules.auth.infrastructure.metrics import oauth_metrics
from faultmaven.modules.auth.infrastructure.metrics.oauth_metrics import (
    OAuthMetricsRecorder,
)
from tests import undeclared_label_values

pytestmark = pytest.mark.unit

#: Each recorder argument that reaches a closed label as passed: the collectors
#: it labels, and the label.
_CLOSED_ARGUMENTS = {
    ("record_token_exchange", "grant_type"): (
        ("oauth_token_exchange_duration", "grant_type"),
        ("oauth_token_exchange_errors", "grant_type"),
        ("oauth_tokens_issued", "grant_type"),
    ),
    ("record_token_exchange", "error_code"): (
        ("oauth_token_exchange_errors", "error_code"),
    ),
    ("record_token_exchange", "client_id"): (("oauth_tokens_issued", "client_id"),),
    ("record_token_revocation", "token_type"): (
        ("oauth_tokens_revoked", "token_type"),
    ),
    ("record_pkce_failure", "client_id"): (
        ("oauth_pkce_verification_failures", "client_id"),
    ),
    ("record_code_replay_attempt", "client_id"): (
        ("oauth_code_replay_attempts", "client_id"),
    ),
    ("record_code_expired", "client_id"): (("oauth_codes_expired", "client_id"),),
}


def _passed(method: str, argument: str) -> set:
    """Every value the service's calls of *method* give *argument*; a value
    that is not a literal fails, since nothing here can tie it."""
    signature = inspect.signature(getattr(OAuthMetricsRecorder, method))
    values = set()
    for node in ast.walk(ast.parse(inspect.getsource(oauth_service))):
        if not isinstance(node, ast.Call) or getattr(node.func, "attr", "") != method:
            continue
        keywords = {k.arg: k.value for k in node.keywords}
        given = signature.bind(None, *node.args, **keywords).arguments
        if argument in given:
            value = given[argument]
            assert isinstance(
                value, ast.Constant
            ), f"{method}({argument}=...) at line {node.lineno} is not a literal"
            values.add(value.value)
    return values


@pytest.mark.parametrize("method, argument", sorted(_CLOSED_ARGUMENTS))
def test_a_closed_set_is_what_the_service_passes(method, argument):
    passed = _passed(method, argument)
    assert passed, f"OAuthService never calls {method}"
    for collector, label in _CLOSED_ARGUMENTS[method, argument]:
        declared = getattr(oauth_metrics, collector)._closed_sets[label]
        assert passed == declared - {"other"}, collector


def test_every_closed_oauth_label_is_tied_or_set_by_the_recorder():
    tied = {pair for pairs in _CLOSED_ARGUMENTS.values() for pair in pairs}
    closed = {
        (name, label)
        for name, collector in vars(oauth_metrics).items()
        for label in getattr(collector, "_closed_sets", ())
    }
    assert closed - tied == {
        # Both written by the recorder itself, from a bool and a constant.
        ("oauth_token_exchange_duration", "status"),
        ("oauth_invalid_client_attempts", "attempted_client_id"),
    }


#: Each recorder call that can carry an undeclared value, and the label it names.
_UNDECLARED = {
    "error_code": lambda r: r.record_token_exchange(
        "authorization_code", "unknown", 0.1, False, error_code="NO_SUCH_CODE"
    ),
    "grant_type": lambda r: r.record_token_exchange("no_such_grant", "x", 0.1, True),
    "token_type": lambda r: r.record_token_revocation("no_such_type"),
    "client_id": lambda r: r.record_pkce_failure("configured"),
}


@pytest.mark.parametrize("label", sorted(_UNDECLARED))
def test_an_undeclared_value_is_reported_with_metrics_on_or_off(request, label):
    """The recorder catches the raise, so only the record fails the test. The
    collectors here are no-ops in the standalone run and real in the cloud one."""
    _UNDECLARED[label](OAuthMetricsRecorder(["configured"]))
    (message,) = undeclared_label_values.take(request.node.nodeid)
    assert f": {label}=" in message


@pytest.mark.parametrize("method", ["record_token_exchange", "record_token_revocation"])
def test_production_never_fails_the_grant(metrics_in_production_mode, caplog, method):
    recorder = OAuthMetricsRecorder()
    if method == "record_token_exchange":
        recorder.record_token_exchange("no_such_grant", "x", 0.1, False, "NO_SUCH")
    else:
        recorder.record_token_revocation("no_such_type")
    assert [r for r in caplog.records if r.levelname == "ERROR"] == []
