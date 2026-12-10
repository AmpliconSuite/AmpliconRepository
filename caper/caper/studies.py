"""Studies: the papers projects cite, kept with their metadata, and searched.

The home page's Study scope finds a study by its PubMed ID, title, journal,
first or last author, or by the name of a project that cites it (PCAWG, CCLE,
TCGA). Picking one leads to its projects.

**Where a study comes from.** A project names its paper in ``publication_link``,
free text: a PMID or a URL. Measured read-only on prod 2026-12-10: 37 of the 93
live projects carry one, naming 26 distinct papers by URL; 5 of those papers
are cited by more than one project (six projects, TCGA and PCAWG among them,
cite PMID 39402156), and 2 values name no paper at all ("Under review",
"eee"). ``project_references`` also reads ``publications``, a list, so that a
project can cite several papers once the forms allow it; nothing writes that
field yet.

**What is stored.** One document per reference in the ``publications``
collection, keyed by ``publications.publication_key`` of the reference's URL,
so a PMID and the PubMed URL of the same paper share one. It holds what PubMed
(or, for a DOI PubMed does not know, Crossref) says about the paper: title,
journal, year, authors with given names and surnames, PMID and DOI; or that
nothing was found, so a reference that names no paper is not asked about on
every search (``RETRY_AFTER``). References that are different URLs for one
paper (a journal URL and its PubMed record) are one study: a study is
identified by its PMID, else its DOI, else its reference.

**No search contacts another service.** When the index meets a reference it
holds no record for (a project just created, or a link just edited), it starts
one background thread that resolves the missing references and stores them;
until then the project is still found by its name and its link. Every writer
of ``publication_link`` is covered that way, with no hook in any of them. The
``refresh_publications`` command backfills, refreshes, and lists the references
that resolve to nothing so they can be corrected.

**Visibility.** Projects are read with ``search.accessible_project_queries``,
the Projects scope's own predicate: LIVE public projects, and the restricted
ones the visitor is a member of. A study shows only those projects, and a
study none of whose projects the visitor may see does not exist for them.
Nothing about projects is cached, so a project made private leaves the
suggestions at once.
"""

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from .harmonize.normalize import fold
from .publications import publication_key, publication_url
from .visibility import format_visibility_for_display, normalize_visibility_field

logger = logging.getLogger(__name__)

COLLECTION = 'publications'

# A reference that resolved to nothing is asked about again after this long.
RETRY_AFTER = timedelta(days=7)

# The dropdown's length; the results page lists every match.
SUGGESTIONS = 8

USER_AGENT = 'AmpliconRepository/1.0 (+https://ampliconrepository.org)'
EUTILS = 'https://eutils.ncbi.nlm.nih.gov/entrez/eutils/'
CROSSREF = 'https://api.crossref.org/works/'
# NCBI asks for at most 3 requests a second without an API key.
NCBI_PAUSE = 0.4

# Acronyms a study is known by that its paper may spell out instead.
ACRONYMS = {
    'tcga': 'the cancer genome atlas',
    'pcawg': 'pan cancer analysis of whole genomes',
    'ccle': 'cancer cell line encyclopedia',
    'hmf': 'hartwig medical foundation',
    'hcmi': 'human cancer models initiative',
    'glass': 'glioma longitudinal analysis',
}

# How much a word counts by the field it matched, and by how it matched.
WEIGHTS = {'pmid': 100, 'doi': 60, 'project': 10, 'acronym': 10, 'surname': 8,
           'title': 4, 'journal': 4, 'given': 3, 'year': 2, 'reference': 2}
WHOLE, START, INSIDE = 1.0, 0.75, 0.4


def _collection():
    from .utils import db_handle
    return db_handle[COLLECTION]


def _now():
    return datetime.now(timezone.utc)


# ── References ──────────────────────────────────────────────────────────────

def project_references(project):
    """The references a project cites, in order, each once."""
    listed = project.get('publications')
    if isinstance(listed, list) and listed:
        values = [item.get('reference') if isinstance(item, dict) else item for item in listed]
    else:
        values = [project.get('publication_link')]
    found = []
    for value in values:
        value = value.strip() if isinstance(value, str) else ''
        if value and value not in found:
            found.append(value)
    return found


def reference_key(reference):
    """The stored key of a reference, or '' when it is no link at all ("Under review")."""
    return publication_key(publication_url(reference))


_DOI = re.compile(r'(10\.\d{4,9}/[^\s?#]+)', re.IGNORECASE)


def identifiers(reference):
    """``{'pmid': ..., 'doi': ...}``, as far as the reference's URL says them."""
    url = publication_url(reference)
    if not url:
        return {}
    bare = re.sub(r'^https?://(www\.)?', '', url.strip(), flags=re.IGNORECASE)
    host, _, path = bare.partition('/')
    host = host.lower()
    path = urllib.parse.unquote(path)
    found = {}
    pmid = re.match(r'(?:pubmed/)?(\d{4,9})/?$', path) if host.endswith('ncbi.nlm.nih.gov') else None
    if pmid:
        found['pmid'] = pmid.group(1)
    elif host.endswith('nature.com'):
        article = re.match(r'articles/([A-Za-z0-9.\-]+)', path)
        if article:
            found['doi'] = '10.1038/' + article.group(1)
    elif host.endswith(('biorxiv.org', 'medrxiv.org')):
        content = re.match(r'content/(10\.1101/[\d.]*\d)(?:v\d+)?', path)
        if content:
            found['doi'] = content.group(1)
    elif host.endswith('researchsquare.com'):
        article = re.match(r'article/(rs-\d+)/(v\d+)', path)
        if article:
            found['doi'] = f'10.21203/rs.3.{article.group(1)}/{article.group(2)}'
    else:
        doi = _DOI.search(path)
        if doi:
            found['doi'] = doi.group(1).rstrip('.')
    if 'doi' in found:
        found['doi'] = found['doi'].lower()
    return found


# ── Fetching ────────────────────────────────────────────────────────────────

class NotFound(Exception):
    """The service answered that it has no such record."""


def fetch(url, timeout=15):
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise NotFound(url) from error
        raise


def _text(element):
    return ' '.join(''.join(element.itertext()).split()) if element is not None else ''


def parse_pubmed(xml_bytes):
    """One PubMed efetch record -> metadata, or None when it holds no article."""
    root = ET.fromstring(xml_bytes)
    article = root.find('.//PubmedArticle')
    if article is None:
        return None
    citation = article.find('MedlineCitation')
    journal = citation.find('Article/Journal')
    year = _text(journal.find('JournalIssue/PubDate/Year')) or \
        _text(journal.find('JournalIssue/PubDate/MedlineDate'))[:4]
    authors = []
    for author in citation.findall('Article/AuthorList/Author'):
        family, given = _text(author.find('LastName')), _text(author.find('ForeName'))
        collective = _text(author.find('CollectiveName'))
        if family or collective:
            authors.append({'family': family or collective, 'given': given})
    doi = ''
    for node in article.findall('PubmedData/ArticleIdList/ArticleId'):
        if node.get('IdType') == 'doi':
            doi = _text(node).lower()
    return {
        'pmid': _text(citation.find('PMID')),
        'doi': doi,
        'title': _text(citation.find('Article/ArticleTitle')).rstrip('.'),
        'journal': _text(journal.find('Title')),
        'journal_abbrev': _text(journal.find('ISOAbbreviation')),
        'year': int(year) if year[:4].isdigit() else None,
        'authors': authors,
        'source': 'pubmed',
    }


def parse_crossref(json_bytes):
    message = json.loads(json_bytes).get('message') or {}
    first = (lambda values: values[0] if values else '')
    issued = ((message.get('issued') or {}).get('date-parts') or [[None]])[0]
    # A preprint has no journal: bioRxiv names its server in the institution
    # (its group-title is a subject, "Cancer Biology"); Research Square has
    # only its publisher.
    journal = first(message.get('container-title'))
    institution = message.get('institution')
    if not journal and isinstance(institution, list) and institution:
        journal = institution[0].get('name', '')
    return {
        'pmid': '',
        'doi': (message.get('DOI') or '').lower(),
        'title': ' '.join(first(message.get('title')).split()),
        'journal': journal or message.get('publisher') or message.get('group-title') or '',
        'journal_abbrev': first(message.get('short-container-title')),
        'year': issued[0] if issued and isinstance(issued[0], int) else None,
        'authors': [{'family': a.get('family') or a.get('name', ''), 'given': a.get('given', '')}
                    for a in message.get('author') or [] if a.get('family') or a.get('name')],
        'source': 'crossref',
    }


def _pubmed(pmid, get):
    query = urllib.parse.urlencode({'db': 'pubmed', 'id': pmid, 'retmode': 'xml', 'tool': 'AmpliconRepository'})
    return parse_pubmed(get(EUTILS + 'efetch.fcgi?' + query))


def _pmid_for_doi(doi, get):
    query = urllib.parse.urlencode({'db': 'pubmed', 'term': f'"{doi}"[doi]', 'retmode': 'json',
                                    'tool': 'AmpliconRepository'})
    ids = json.loads(get(EUTILS + 'esearch.fcgi?' + query)).get('esearchresult', {}).get('idlist') or []
    return ids[0] if len(ids) == 1 else ''


def resolve(reference, get=fetch, pause=NCBI_PAUSE):
    """What is known about the paper *reference* names: a record to store.

    PubMed first, for a PMID or for a DOI PubMed knows; Crossref for any other
    DOI. ``status`` is ``resolved``, or ``unresolved`` with the reason; a
    network failure raises, so nothing is stored and the next search retries.
    """
    ids = identifiers(reference)
    record = None
    try:
        pmid = ids.get('pmid')
        if not pmid and ids.get('doi'):
            pmid = _pmid_for_doi(ids['doi'], get)
            time.sleep(pause)
        if pmid:
            record = _pubmed(pmid, get)
            time.sleep(pause)
        if record is None and ids.get('doi'):
            record = parse_crossref(get(CROSSREF + urllib.parse.quote(ids['doi'])))
    except NotFound:
        record = None
    if record and record.get('title'):
        record['doi'] = record.get('doi') or ids.get('doi', '')
        return dict(record, status='resolved', error='')
    reason = 'no PMID or DOI in the link' if not ids else 'no record found for ' + (
        f"PMID {ids['pmid']}" if ids.get('pmid') else f"DOI {ids['doi']}")
    return {'status': 'unresolved', 'error': reason, 'pmid': ids.get('pmid', ''), 'doi': ids.get('doi', '')}


# ── Storage ─────────────────────────────────────────────────────────────────

def stored(keys=None):
    """``{key: record}`` for *keys*, or every stored record."""
    query = {'_id': {'$in': list(keys)}} if keys is not None else {}
    return {doc['_id']: doc for doc in _collection().find(query)}


def store(reference, record):
    key = reference_key(reference)
    doc = dict(record, reference=publication_url(reference), checked_at=_now())
    _collection().replace_one({'_id': key}, dict(doc, _id=key), upsert=True)
    return key


def due(references, records, force=False):
    """The references to look up: never asked, or unresolved and asked long enough ago."""
    found, seen = [], set()
    for reference in references:
        key = reference_key(reference)
        if not key or key in seen:
            continue
        seen.add(key)
        record = records.get(key)
        checked = record and record.get('checked_at')
        if checked is not None and checked.tzinfo is None:
            checked = checked.replace(tzinfo=timezone.utc)
        if force or record is None or (record.get('status') != 'resolved'
                                       and (checked is None or _now() - checked > RETRY_AFTER)):
            found.append(reference)
    return found


def refresh(references, get=fetch, pause=NCBI_PAUSE):
    """Resolve and store each reference: ``[(reference, key, status or error)]``."""
    done = []
    for reference in references:
        try:
            record = resolve(reference, get=get, pause=pause)
        except Exception as error:  # a network failure: store nothing, say it
            done.append((reference, reference_key(reference), f'failed: {error}'))
            continue
        done.append((reference, store(reference, record), record['status']))
    return done


# Set to 0 to keep the site from resolving references in the background (the tests do).
RESOLVE_IN_BACKGROUND = os.environ.get('CAPER_RESOLVE_PUBLICATIONS', '1') != '0'
_resolving = threading.Lock()


def resolve_later(references):
    """Resolve *references* in one background thread, unless one is running."""
    if not references or not RESOLVE_IN_BACKGROUND or not _resolving.acquire(blocking=False):
        return False

    def run():
        try:
            refresh(references)
        except Exception:
            logger.exception('Resolving publication references failed')
        finally:
            _resolving.release()

    threading.Thread(target=run, name='resolve-publications', daemon=True).start()
    return True


# ── The index ───────────────────────────────────────────────────────────────

PROJECT_FIELDS = {'project_name': 1, 'publication_link': 1, 'publications': 1, 'private': 1}


def accessible_projects(user):
    from .search import accessible_project_queries
    from .utils import collection_handle
    projects, seen = [], set()
    for query in accessible_project_queries(user):
        for project in collection_handle.find(query, PROJECT_FIELDS):
            if project['_id'] not in seen:
                seen.add(project['_id'])
                projects.append(project)
    return projects


def build_studies(projects, records):
    """The studies *projects* make up, given the stored *records* by key.

    A study per paper (identified by PMID, else DOI, else reference), holding
    each project that cites it; a project citing nothing, or only text that is
    no link, is a study of its own, named after it.
    """
    studies = {}
    for project in projects:
        entry = {'id': str(project['_id']), 'name': project.get('project_name') or '',
                 'visibility': normalize_visibility_field(project.get('private'))}
        keys = [k for k in (reference_key(r) for r in project_references(project)) if k]
        if not keys:
            study = studies.setdefault('project:' + entry['id'], {
                'key': 'project:' + entry['id'], 'kind': 'project', 'title': entry['name'],
                'url': '', 'pmid': '', 'doi': '', 'journal': '', 'journal_abbrev': '', 'year': None,
                'authors': [], 'references': [], 'projects': []})
            study['projects'].append(entry)
            continue
        for key in keys:
            record = records.get(key) or {}
            resolved = record.get('status') == 'resolved'
            ident = ('pmid:' + record['pmid'] if resolved and record.get('pmid')
                     else 'doi:' + record['doi'] if resolved and record.get('doi') else 'ref:' + key)
            study = studies.get(ident)
            if study is None:
                study = studies[ident] = {
                    'key': ident, 'kind': 'paper' if resolved else 'reference',
                    'title': record.get('title') if resolved else '',
                    'url': record.get('reference') or 'https://' + key,
                    'pmid': record.get('pmid', '') if resolved else '',
                    'doi': record.get('doi', '') if resolved else '',
                    'journal': record.get('journal', '') if resolved else '',
                    'journal_abbrev': record.get('journal_abbrev', '') if resolved else '',
                    'year': record.get('year') if resolved else None,
                    'authors': record.get('authors') or [] if resolved else [],
                    'references': [], 'projects': []}
            if key not in study['references']:
                study['references'].append(key)
            if all(p['id'] != entry['id'] for p in study['projects']):
                study['projects'].append(entry)
    for study in studies.values():
        if study['pmid']:
            study['url'] = f"https://pubmed.ncbi.nlm.nih.gov/{study['pmid']}/"
        study['projects'].sort(key=lambda p: p['name'].lower())
        if not study['title']:
            study['title'] = ', '.join(p['name'] for p in study['projects'])
    return list(studies.values())


def studies_for(user):
    """Every study *user* can see, resolving in the background what is not yet known."""
    projects = accessible_projects(user)
    references = [r for p in projects for r in project_references(p)]
    keys = {k for k in (reference_key(r) for r in references) if k}
    records = stored(keys)
    resolve_later(due(references, records))
    return build_studies(projects, records)


# ── Matching ────────────────────────────────────────────────────────────────

def _words(text):
    return fold(text or '').split()


def _quality(word, folded_field):
    """How *word* matches the folded text of a field: whole word, word start, inside, or 0."""
    if not folded_field:
        return 0
    words = folded_field.split()
    if word in words:
        return WHOLE
    if any(w.startswith(word) for w in words):
        return START
    if len(word) >= 3 and any(word in w for w in words):
        return INSIDE
    return 0


def _fields(study):
    authors = study['authors']
    ends = [authors[0], authors[-1]] if len(authors) > 1 else authors
    title = fold(study['title'])
    return {
        'pmid': study['pmid'],
        'doi': study['doi'],
        'title': title,
        'journal': fold(study['journal'] + ' ' + study['journal_abbrev']),
        'surname': fold(' '.join(a['family'] for a in ends)),
        'given': fold(' '.join(a['given'] for a in ends)),
        'year': str(study['year'] or ''),
        'reference': fold(' '.join(study['references'])),
        'acronym': ' '.join(a for a, words in ACRONYMS.items() if words in title),
    }


def match(study, query):
    """``(score, matched fields, projects to narrow to)``, or None when a word matches nothing.

    Every word must match some field: an author's surname and a word of the
    title find the paper together. A word counts by the field it matches best.
    The projects to narrow to are those a project-name word named, and only
    when some word names nothing in the paper itself ("tcga"): "turner", the
    first author, leads to every project citing the paper, although one of
    them is named after him.
    """
    words = _words(query)
    raw = (query or '').strip().lower()
    if not words:
        return None
    fields = _fields(study)
    if raw and raw == study['doi']:
        return WEIGHTS['doi'], ['doi'], []
    names = {p['id']: fold(p['name']) for p in study['projects']}
    score, matched, by_name, narrow = 0.0, [], set(), False
    for word in words:
        best, where = 0.0, None
        if word == fields['pmid']:
            best, where = WEIGHTS['pmid'], 'pmid'
        for field in ('title', 'journal', 'surname', 'given', 'year', 'reference', 'acronym'):
            if field == 'year' or field == 'acronym':
                quality = WHOLE if word in fields[field].split() else 0
            else:
                quality = _quality(word, fields[field])
            if quality * WEIGHTS[field] > best:
                best, where = quality * WEIGHTS[field], field
        if not best:
            narrow = True   # nothing in the paper: only a project's name can match it
        named = [pid for pid, name in names.items() if _quality(word, name)]
        if named:
            quality = max(_quality(word, names[pid]) for pid in named)
            by_name.update(pid for pid in named if _quality(word, names[pid]) == quality)
            if quality * WEIGHTS['project'] > best:
                best, where = quality * WEIGHTS['project'], 'project'
        if not best:
            return None
        score += best
        if where not in matched:
            matched.append(where)
    return score, matched, sorted(by_name) if narrow else []


def search(studies, query, limit=None):
    """The studies matching *query*, best first, each with ``score``, ``matched``,
    and ``chosen``: the projects a pick leads to (those matched by name, else all)."""
    found = []
    for study in studies:
        result = match(study, query)
        if result is None:
            continue
        score, matched, by_name = result
        chosen = [p for p in study['projects'] if p['id'] in by_name]
        found.append(dict(study, score=score, matched=matched,
                          chosen=chosen or study['projects']))
    found.sort(key=lambda s: (-s['score'], -(s['year'] or 0), s['title'].lower()))
    return found[:limit] if limit else found


# ── Presenting ──────────────────────────────────────────────────────────────

def author_line(study):
    """"Kim … Verhaak": the first and last authors' surnames."""
    authors = study['authors']
    if not authors:
        return ''
    if len(authors) == 1:
        return authors[0]['family']
    joiner = ' & ' if len(authors) == 2 else ' … '
    return authors[0]['family'] + joiner + authors[-1]['family']


def suggestion(study):
    """One dropdown entry: what to show, and the projects a pick leads to."""
    return {
        'key': study['key'],
        'kind': study['kind'],
        'title': study['title'],
        'authors': author_line(study),
        'journal': study['journal_abbrev'] or study['journal'],
        'year': study['year'],
        'pmid': study['pmid'],
        'projects': [p['name'] for p in study['projects']],
        'project_ids': [p['id'] for p in study['chosen']],
        'matched': study['matched'],
    }


def full_name(author):
    return ' '.join(part for part in (author.get('given'), author.get('family')) if part)


MATCHED_WORDS = {'pmid': 'PMID', 'doi': 'DOI', 'project': 'project name', 'acronym': 'acronym',
                 'surname': 'author', 'given': 'author', 'title': 'title', 'journal': 'journal',
                 'year': 'year', 'reference': 'link'}


def results(query, user):
    """The results page's studies for *query*: each with its projects' sample
    counts and visibility, and the words saying how it matched."""
    from bson.objectid import ObjectId
    from .search import PROJECT_LIST_PROJECTION
    from .utils import collection_handle
    found = search(studies_for(user), query) if (query or '').strip() else []
    ids = {p['id'] for study in found for p in study['projects']}
    listed = {}
    if ids:
        for project in collection_handle.aggregate([
                {'$match': {'_id': {'$in': [ObjectId(i) for i in ids]}}},
                {'$project': PROJECT_LIST_PROJECTION}]):
            count = project.get('listed_sample_count')
            listed[str(project['_id'])] = count if count is not None else project.get('stored_sample_count') or 0
    for study in found:
        chosen = {p['id'] for p in study['chosen']}
        study['projects'] = [dict(p, samples=listed.get(p['id'], 0), matched=p['id'] in chosen,
                                  visibility=format_visibility_for_display(p['visibility']))
                             for p in study['projects']]
        ends = study['authors'][:1] + study['authors'][1:][-1:]
        study['author_names'] = [full_name(a) for a in ends]
        study['more_authors'] = len(study['authors']) > 2
        study['matched_words'] = list(dict.fromkeys(MATCHED_WORDS[m] for m in study['matched']))
        study['chosen_ids'] = [p['id'] for p in study['chosen']]
    return found
