"""The store for the record of a delete (ADR-022): the port and its two adapters.

A case delete (``CaseService.hard_delete_case``) and an authored document's
(``KnowledgeService.delete_document``) write both states: ``requested`` before
anything is cleared, unless the row is marked already, and ``completed`` in the
row's transaction. ``fm-reset-kb`` writes only ``completed``.
``infrastructure/tasks/finish_deletes.py`` lists the ``requested`` to finish a
delete that stopped after its mark, and ``replay_deletes.py`` beside it the
``completed``, to delete again what a restore brought back. A tenant's erasure
writes both states too: ``fm-erase-tenant``, then ``erase_tenants.py``.
"""
