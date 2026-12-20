"""The single-pass secret finder (plan 7, stages B1-B5): each extent decided
once, and idempotent by construction, because a written mark is an atom that
no reader reads.

Built beside ``secret_patterns`` (D12) and not wired to any consumer until
stage C. ``engine.find_secrets`` is the entry point.
"""
