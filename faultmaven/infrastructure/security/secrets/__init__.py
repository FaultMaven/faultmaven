"""The single-pass secret finder every consumer reads with: each extent
decided once, and idempotent by construction, because a written mark is an atom
that no reader reads. ``reading.read`` is a consumer's entry point,
``engine.read`` the pass itself.
"""
