"""
The guard for #735 step 1: sample rows are read through ``project_samples``.

Feature rows are moving out of the project document (``runs``) into their own
collection.  Before any data moves, every reader and writer has to go through
``caper/caper/project_samples.py``, so that the move changes one module.  This
test reads the source and counts, per file, the two ways code reaches the rows
without the accessor:

  * a string constant that names the field: ``'runs'``, a dotted path
    ``'runs.<...>'``, or an aggregation reference containing ``'$runs'``;
  * ``iter_gridfs_file_ids``, the generic walker, which finds the rows' file
    ids only while the rows sit inside the document it is handed.  For a
    project document the accessor's ``version_file_ids`` is the call.  Counted:
    a call on one value (a whole document), the function passed on as a value,
    and an import that renames it.  Not counted: a call that names the key the
    value sits under (``iter_gridfs_file_ids(value, key)``), which walks part
    of a document, and the walker's own recursion.

Docstrings are not counted; comments are invisible to the AST.

The allowlist holds counts, so a file that converts one use and adds a
different one in the same commit passes.  Review catches that; the counts
catch the common case, a new use added beside the old ones.

The allowlist below was the step-1 work list, in counts per file, and is now
empty: any use outside the accessor fails.  Route it through
``project_samples`` instead, adding a function there if none fits.

What this cannot see, and is tracked by ``docs/project-samples-design.md``
instead:

  * paths built from pieces, as ``schema_validate`` builds ``runs.<key>...``
    from the schema's own node names;
  * whole-document copies and recursive walks that never name the field.
    ``purge-local-db``'s three collectors are of this kind; they are handed
    ``project_samples.with_rows(project)``, and ``tests/test_purge_local_db.py``
    checks that they still are;
  * rows handed on in a variable under another name.
"""

import ast
import os
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ACCESSOR = 'caper/caper/project_samples.py'

# The walker itself, which may recurse.
WALKER = 'iter_gridfs_file_ids'

# Remaining uses, by file.  Empty since 2026-12-17: every reader and writer
# that names the rows goes through the accessor.  Keep it empty; a use that
# cannot go through it needs an accessor function, not a line here.
ALLOWED = {}


def _python_files():
    listed = subprocess.run(
        ['git', 'ls-files', 'caper/caper/*.py', 'scripts/*.py'],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True).stdout.split()
    return sorted(path for path in listed
                  if '/tests/' not in path and '/migrations/' not in path)


def _docstrings(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                found.add(id(first.value))
    return found


def _names_the_rows(value):
    return value == 'runs' or value.startswith('runs.') or '$runs' in value


def _walks_part_of_a_document(call):
    """``iter_gridfs_file_ids(value, key)`` with a key that is not None."""
    second = (call.args[1] if len(call.args) > 1 else
              next((k.value for k in call.keywords if k.arg == 'parent_key'), None))
    return second is not None and not (isinstance(second, ast.Constant)
                                       and second.value is None)


def uses_outside_the_accessor(path):
    """``[(line, what)]`` for each way *path* reaches rows around the accessor."""
    with open(os.path.join(REPO_ROOT, path)) as handle:
        tree = ast.parse(handle.read(), filename=path)
    docstrings = _docstrings(tree)

    exempt = set()        # ids of walker references that are not uses
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == WALKER:
            exempt |= {id(inner) for inner in ast.walk(node)}
        elif (isinstance(node, ast.Call) and _walks_part_of_a_document(node)):
            exempt.add(id(node.func))

    uses = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in docstrings and _names_the_rows(node.value)):
            uses.append((node.lineno, f'names the field: {node.value[:40]!r}'))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == WALKER and alias.asname not in (None, WALKER):
                    uses.append((node.lineno, f'imports {WALKER} as {alias.asname}'))
        elif id(node) in exempt:
            continue
        elif ((isinstance(node, ast.Name) and node.id == WALKER)
              or (isinstance(node, ast.Attribute) and node.attr == WALKER)):
            uses.append((node.lineno, f'uses {WALKER} on a whole value'))
    return sorted(uses)


def _measured():
    measured = {}
    for path in _python_files():
        if path == ACCESSOR:
            continue
        uses = uses_outside_the_accessor(path)
        if uses:
            measured[path] = uses
    return measured


def test_no_new_way_around_the_accessor():
    over = []
    for path, uses in _measured().items():
        allowed = ALLOWED.get(path, 0)
        if len(uses) > allowed:
            lines = ', '.join(f'{line} ({what})' for line, what in uses)
            over.append(f'{path}: {len(uses)} uses, {allowed} allowed: {lines}')
    assert not over, (
        'Sample rows reached without caper/caper/project_samples.py. Read them '
        'with project_samples.rows() and a project document\'s file ids with '
        'project_samples.version_file_ids():\n  ' + '\n  '.join(over))


def test_the_allowlist_only_shrinks():
    measured = _measured()
    stale = [f'{path}: allowed {allowed}, found {len(measured.get(path, []))}'
             for path, allowed in ALLOWED.items()
             if len(measured.get(path, [])) < allowed]
    assert not stale, (
        'Uses were converted; lower their counts in ALLOWED (delete the line at '
        'zero) so they cannot come back unnoticed:\n  ' + '\n  '.join(stale))


@pytest.mark.parametrize('source, expected', [
    ("doc.get('runs')", 1),
    ("doc['runs']", 1),
    ("{'runs': 1}", 1),
    ("f'runs.{key}.0'", 1),
    ("{'$objectToArray': '$runs'}", 1),
    ("iter_gridfs_file_ids(doc)", 1),
    ("x.iter_gridfs_file_ids(doc)", 1),
    ("iter_gridfs_file_ids(doc, None)", 1),
    ("map(iter_gridfs_file_ids, docs)", 1),
    ("from m import iter_gridfs_file_ids as walk", 1),
    ("from m import iter_gridfs_file_ids", 0),
    ("iter_gridfs_file_ids(value, key)", 0),
    ("iter_gridfs_file_ids(value, parent_key=key)", 0),
    ("def iter_gridfs_file_ids(v, k=None):\n    yield from iter_gridfs_file_ids(v, None)", 0),
    ("'reruns'", 0),
    ("'runs of the pipeline'", 0),
    ('def f():\n    """runs"""\n', 0),
    ("# 'runs'", 0),
])
def test_the_scan_sees_each_spelling(tmp_path, monkeypatch, source, expected):
    """The scan finds what it claims to, and leaves prose alone."""
    monkeypatch.setattr(sys.modules[__name__], 'REPO_ROOT', str(tmp_path))
    (tmp_path / 'sample.py').write_text(source + '\n')
    assert len(uses_outside_the_accessor('sample.py')) == expected


# ---------------------------------------------------------------------------
# A project document never goes without its samples
# ---------------------------------------------------------------------------

REMOVERS = {'delete_one', 'delete_many', 'replace_one', 'find_one_and_delete',
            'find_one_and_replace', 'drop'}
PROJECT_HANDLES = {'collection_handle', 'collection_handle_primary', 'projects',
                   'projects_collection', 'collection'}


def removals_outside_the_accessor(path):
    """Lines of *path* that remove or replace a document of the projects collection."""
    with open(os.path.join(REPO_ROOT, path)) as handle:
        tree = ast.parse(handle.read(), filename=path)
    return sorted(
        (node.lineno, ast.unparse(node.func)) for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr in REMOVERS
        and ast.unparse(node.func.value).split('.')[-1] in PROJECT_HANDLES)


def test_project_documents_are_removed_through_the_accessor():
    """Its sample documents go with it, after it (project_samples.delete_version
    and replace_with_tombstone). A delete written directly leaves them behind."""
    found = {path: lines for path in _python_files() if path != ACCESSOR
             for lines in [removals_outside_the_accessor(path)] if lines}
    assert not found, found


@pytest.mark.parametrize('source, expected', [
    ("collection_handle.delete_one({'_id': 1})", 1),
    ("utils.collection_handle_primary.replace_one(q, t)", 1),
    ("projects.delete_many({})", 1),
    ("samples.delete_many({})", 0),
    ("project_samples.delete_version(collection_handle, q)", 0),
])
def test_the_removal_scan_sees_each_spelling(tmp_path, monkeypatch, source, expected):
    monkeypatch.setattr(sys.modules[__name__], 'REPO_ROOT', str(tmp_path))
    (tmp_path / 'sample.py').write_text(source + '\n')
    assert len(removals_outside_the_accessor('sample.py')) == expected
