"""Cohorts: the home page's Cohort scope, a search over the projects themselves.

A cohort is a project, or the projects sharing a name (TCGA, PCAWG, CCLE).
The scope matches what each project says about itself: its name, its
description, and the acronym its name or description spells out (a project
describing "The Cancer Genome Atlas" is found by "tcga"). Nothing is looked up
elsewhere and nothing is stored: a project's cited paper is shown as the link
it carries, because a paper resolved from that link is only as right as the
link, and keeping it current would be upkeep of its own.

Every word must match one of the fields, as a whole word, the start of a word,
or (in a name, for words of three letters or more) inside a word; a name match
counts most. Projects are read with ``search.accessible_project_queries``: LIVE
public projects, and the restricted ones the visitor is a member of.

The dropdown shows no sample count. Measured read-only on prod 2026-12-10: the
stored ``sample_count`` disagreed with the length of ``sample_data`` on 8 of 93
live projects, and counting ``sample_data`` for every project took 274 ms
against 87 ms for the fields matched here. The results page lists the counted
numbers.
"""

from .harmonize.normalize import fold
from .visibility import normalize_visibility_field

# The dropdown's length; the results page lists every match.
SUGGESTIONS = 8

# Acronyms a cohort is known by that its name or description may spell out instead.
ACRONYMS = {
    'tcga': 'the cancer genome atlas',
    'pcawg': 'pan cancer analysis of whole genomes',
    'ccle': 'cancer cell line encyclopedia',
    'hmf': 'hartwig medical foundation',
    'hcmi': 'human cancer models initiative',
    'glass': 'glioma longitudinal analysis',
}

# How much a word counts by the field it matched, and by how it matched.
WEIGHTS = {'name': 10, 'acronym': 10, 'description': 2}
WHOLE, START, INSIDE = 1.0, 0.75, 0.4

PROJECT_FIELDS = {'project_name': 1, 'description': 1, 'private': 1}


def accessible_projects(user):
    """The projects *user* may see, each once, with the fields matched here."""
    from .search import accessible_project_queries
    from .utils import collection_handle
    projects, seen = [], set()
    for query in accessible_project_queries(user):
        for project in collection_handle.find(query, PROJECT_FIELDS):
            if project['_id'] not in seen:
                seen.add(project['_id'])
                projects.append(project)
    return projects


def _quality(word, folded, inside=True):
    """How *word* matches *folded* text: a whole word, a word's start, inside a word, or 0."""
    words = folded.split()
    if word in words:
        return WHOLE
    if any(w.startswith(word) for w in words):
        return START
    if inside and len(word) >= 3 and any(word in w for w in words):
        return INSIDE
    return 0


def _fields(project):
    name = fold(project.get('project_name') or '')
    description = fold(project.get('description') or '')
    spelled = ' ' + name + ' ' + description + ' '
    return {'name': name, 'description': description,
            'acronym': ' '.join(a for a, words in ACRONYMS.items() if ' ' + words + ' ' in spelled)}


def match(project, query):
    """``(score, fields matched)``, or None when some word of *query* matches nothing."""
    words = fold(query or '').split()
    if not words:
        return None
    fields = _fields(project)
    score, matched = 0.0, []
    for word in words:
        scores = {'name': _quality(word, fields['name']) * WEIGHTS['name'],
                  'acronym': (word in fields['acronym'].split()) * WEIGHTS['acronym'],
                  'description': _quality(word, fields['description'], inside=False) * WEIGHTS['description']}
        where = max(scores, key=scores.get)
        if not scores[where]:
            return None
        score += scores[where]
        if where not in matched:
            matched.append(where)
    return score, matched


def search(projects, query):
    """The projects matching *query*, best first, each with ``score`` and ``matched``."""
    found = []
    for project in projects:
        result = match(project, query)
        if result is not None:
            found.append(dict(project, score=result[0], matched=result[1]))
    found.sort(key=lambda p: (-p['score'], (p.get('project_name') or '').lower(), str(p['_id'])))
    return found


MATCHED_WORDS = {'name': 'name', 'acronym': 'name', 'description': 'description'}


def suggestion(project):
    """One dropdown entry: the project's name, what it says of itself, and where a pick leads."""
    return {
        'id': str(project['_id']),
        'name': project.get('project_name') or '',
        'description': (project.get('description') or '')[:160],
        'restricted': normalize_visibility_field(project.get('private')) != 'public',
        'matched': list(dict.fromkeys(MATCHED_WORDS[m] for m in project['matched'])),
        'project_ids': [str(project['_id'])],
    }


def suggestions(query, user):
    """The dropdown for *query*: an entry for every match when there are several,
    then the best ``SUGGESTIONS``; and how many more matched."""
    found = search(accessible_projects(user), query)
    entries = [suggestion(p) for p in found[:SUGGESTIONS]]
    if len(found) > 1:
        entries.insert(0, {'all': True, 'count': len(found), 'query': query,
                           'project_ids': [str(p['_id']) for p in found]})
    return entries, max(0, len(found) - SUGGESTIONS)


def results(query, user):
    """The results page's projects for *query*, best first, in the shape
    ``search.find_projects_by_name`` gives; every project when *query* is empty."""
    from .search import find_projects_by_name
    projects = find_projects_by_name(None, user)
    if not (query or '').strip():
        return projects
    return search(projects, query)
