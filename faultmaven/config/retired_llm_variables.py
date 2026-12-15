"""The LLM variables #3436 retired, refused wherever settings are built (R9).

A role is one ``<ROLE>_PROVIDER`` and ``<ROLE>_MODEL`` pair. The per-provider
model variables that pair replaces are refused rather than ignored: ignored,
an old ``GEMINI_MODEL`` would silently become the spec default. Checked in
``build_settings``, so the API, a reload and every ``fm-*`` command that loads
the settings (``fm-migrate`` does not) refuse alike. Any letter case is the same variable; a blank value sets
nothing and is not refused.
"""

from typing import List, Mapping, Tuple

#: The providers that had ``<P>_MODEL`` and ``<P>_<ROLE>_MODEL`` settings.
_PROVIDERS = (
    "openai anthropic fireworks groq cohere gemini huggingface openrouter azure".split()
)
#: The roles of the old per-provider ``<P>_<ROLE>_MODEL`` matrix.
_MATRIX_ROLES = (
    "chat",
    "multimodal",
    "synthesis",
    "classifier",
    "code",
    "da",
    "knowledge",
)


class RetiredLLMVariableError(RuntimeError):
    """Settings name a retired LLM variable. Not a ``ValueError``: the message
    names variables only, never their values."""


def _retired() -> dict:
    """Every retired name, upper case, to the replacement its message gives."""
    retired = {}
    for provider in _PROVIDERS:
        retired[f"{provider.upper()}_MODEL"] = (
            f"CHAT_MODEL if {provider} is CHAT_PROVIDER, or <ROLE>_MODEL; "
            "otherwise delete it: a fallback runs the model spec default"
        )
        for role in _MATRIX_ROLES:
            name = f"{provider.upper()}_{role.upper()}_MODEL"
            if role == "chat":
                retired[name] = "CHAT_MODEL (it was never sent)"
            elif role in ("multimodal", "code"):
                retired[name] = "delete it: nothing sends as that role"
            else:
                retired[name] = (
                    f"{role.upper()}_MODEL with {role.upper()}_PROVIDER={provider}"
                )
    retired["LOCAL_LLM_MODEL"] = "the <ROLE>_MODEL of each role on local"
    retired["CODE_PROVIDER"] = "delete it: nothing sends as that role"
    retired["MULTIMODAL_PROVIDER"] = "delete it: nothing sends as that role"
    return retired


RETIRED_LLM_VARIABLES = _retired()


def retired_llm_variables(environ: Mapping[str, str]) -> List[Tuple[str, str]]:
    """``(name, replacement)`` for each retired variable *environ* sets."""
    return [
        (key, RETIRED_LLM_VARIABLES[key.upper()])
        for key, value in environ.items()
        if key.upper() in RETIRED_LLM_VARIABLES and str(value).strip()
    ]


def refuse_retired_llm_variables(environ: Mapping[str, str]) -> None:
    """Raise naming every retired variable *environ* sets, with its
    replacement (#3436, R9)."""
    found = retired_llm_variables(environ)
    if found:
        lines = "; ".join(f"{name}: use {fix}" for name, fix in found)
        raise RetiredLLMVariableError(
            f"Retired LLM variable(s) set, which no longer configure anything: "
            f"{lines}. A role is set by <ROLE>_PROVIDER and <ROLE>_MODEL "
            "(CHAT_PROVIDER and CHAT_MODEL for chat). See .env.example section 1."
        )
