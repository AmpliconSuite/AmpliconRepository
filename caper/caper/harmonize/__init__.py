"""Sample-metadata harmonization: controlled per-sample fields derived from what
submitters wrote, each with a record of why it holds the value it holds.

The design is ``docs/metadata-harmonization-spec.md``; the build order is
``docs/metadata-harmonization-plan.md``. Raw metadata is never modified here:
everything this package produces is derived, and rebuildable from the project
documents plus the authoritative stores (vocabulary, rules, decisions).

Modules:

``normalize``  blank-equivalence and the folding that decides when two
               spellings are the same evidence
``vocab``      the pinned OncoTree release and the closed enumerations
``rules``      synonyms, crosswalk, search groupings, criteria notes: one
               published version at a time
``evidence``   which sheet columns are evidence for which field, and the
               group key built from them
``resolve``    pure: evidence + vocabulary + rules -> one provenance record
               per field
``indexing``   pure: one project document -> its samples' harmonized values,
               its review groups and per-field coverage, for the feature index
``store``      the group registry (derived) and the seen set (append-only)
``coverage``   the admin coverage report, read from what indexing recorded

Only ``store`` and ``coverage`` touch a database. The rest touch no database,
clock or network, so they run the same in a request, in the indexer, in a test
and offline against a snapshot.
"""
