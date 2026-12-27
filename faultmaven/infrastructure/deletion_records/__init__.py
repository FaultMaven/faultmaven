"""The store for the record of a delete (ADR-022): the port and its two adapters.

Nothing marks a case or writes a ``requested`` yet, so a user's delete writes no
record. What is built is the finisher of a delete that stopped after its mark:
``infrastructure/tasks/finish_deletes.py`` lists the ``requested`` and
``CaseService.finish_delete`` writes the ``completed``.
"""
