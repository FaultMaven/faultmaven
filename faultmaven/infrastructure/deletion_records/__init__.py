"""The store for the record of a delete (ADR-022): the port and its two adapters.

A case delete writes both states (``CaseService.hard_delete_case``): ``requested``
before it clears anything, unless the case is marked already, and ``completed`` in
the row's transaction.
``infrastructure/tasks/finish_deletes.py`` lists the ``requested`` to finish a
delete that stopped after its mark. A document delete writes none.
"""
