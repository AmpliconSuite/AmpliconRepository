"""`run`: download, AC, swap in AC's output, check and report, per project and resumable.

Each project works in its own directory, keyed by version id, with a state file. A step
clears its own output before it starts and is marked done only after it succeeds, so a crash
repeats at most the step it was in. A change of tools starts the project again.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import traceback

from . import archive, pins, plan as plan_module, report
from .archive import ProjectError
from .site_api import SiteError

# AC is asked for Gurobi by name, so a Gurobi failure should stop AC. If it was left to choose,
# BFBArchitect would move to MOSEK or CBC, even mid-run, and only log that. These are its log
# messages, checked in case that ever happens.
SOLVER_FALLBACK = re.compile(r'Gurobi unavailable|retrying with')
# AC catches a failure to write BFBArchitect's graph, cycles or plot, and only logs it.
BFB_OUTPUT_FAILURE = re.compile(r'Could not (write|create) BFBArchitect output')
STATE_FILE = 'state.json'
# Raise this when what a project's report checks or notes changes. A project built before then
# is reported again from what it has built, with no download, AC or rebuild.
REPORT_VERSION = 3


def log(message):
    print(message, flush=True)


def _run_logged(label, command, path, cwd=None, env=None):
    """Run a command, showing its output and keeping it in a file."""
    with open(path, 'w') as out:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, errors='replace', cwd=cwd, env=env)
        for line in process.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            out.write(line)
    if process.wait():
        raise ProjectError('%s exited with %d. Its output is in %s' % (label, process.returncode, path))


def _matching_lines(ac_dir, pattern):
    """Each matching line once: AC's log and its console output carry the same lines."""
    hits = {}
    for dirpath, _, names in os.walk(ac_dir):
        for name in sorted(names):
            if name.endswith(('.log', '.out')):
                with open(os.path.join(dirpath, name), errors='replace') as handle:
                    for line in handle:
                        if pattern.search(line):
                            hits.setdefault(line.strip(), '%s: %s' % (name, line.strip()))
    return list(hits.values())


def check_ac_output(ac_dir):
    """Stop if any amplicon in this AC run was solved without Gurobi, or lost its BFBArchitect
    outputs."""
    hits = _matching_lines(ac_dir, SOLVER_FALLBACK)
    if hits:
        raise ProjectError('%d solver fallback line(s): these results did not all use Gurobi. '
                           'First: %s' % (len(hits), hits[0]))
    hits = _matching_lines(ac_dir, BFB_OUTPUT_FAILURE)
    if hits:
        raise ProjectError('AC could not write BFBArchitect outputs for %d region(s). First: %s'
                           % (len(hits), hits[0]))


def _describe_options(options):
    return ' '.join(['--ref %s' % options['ref']] + options['flags'])


def safe_name(name, fallback):
    return re.sub(r'[^A-Za-z0-9_.-]+', '_', name).strip('_') or fallback


class ProjectRun:
    def __init__(self, entry, machine, tools, site):
        self.entry = entry
        self.machine = machine
        self.tools = tools
        self.site = site
        self.dir = os.path.join(machine.projects_dir, entry['id'])
        self.name = safe_name(entry['name'], entry['id'])
        self.tgz = os.path.join(self.dir, entry['id'] + '.tar.gz')
        self.unpacked = os.path.join(self.dir, 'download')
        self.input_dir = os.path.join(self.dir, 'ac_input')
        self.ac_input = os.path.join(self.input_dir, 'AC.input')
        self.ac_dir = os.path.join(self.dir, 'ac_new')
        self.check_dir = os.path.join(self.dir, 'check')
        local = entry.get('local_archive')
        self.source = 'local %s' % local['sha256'] if local else 'site'
        self.ac_prefix = os.path.join(self.ac_dir, self.name)
        self.state = self._load_state()

    def _state_path(self):
        return os.path.join(self.dir, STATE_FILE)

    def _load_state(self):
        os.makedirs(self.dir, exist_ok=True)
        fresh = self._fresh_state()
        try:
            with open(self._state_path()) as handle:
                state = json.load(handle)
        except FileNotFoundError:
            return fresh
        changed_source = state.get('source', 'site') != self.source
        if changed_source or state.get('tools') != self.tools.description:
            log('  %s changed since this project\'s last run, so it starts again'
                % ('the input archive' if changed_source else 'tools'))
            self._wipe(keep_archive=not changed_source)
            return fresh
        return state

    def _fresh_state(self):
        return {'id': self.entry['id'], 'tools': self.tools.description, 'source': self.source,
                'done': [], 'validation': {}, 'failed': None, 'result': None}

    def _wipe(self, keep_archive):
        for name in os.listdir(self.dir):
            path = os.path.join(self.dir, name)
            if path == self.tgz and keep_archive:
                continue
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)

    def ac_settings(self):
        """How AC is to be run on this project: the settings recovered from the unpacked input,
        and the flags to pass, with the project list's extra flags after them."""
        settings = archive.recover_settings(self.unpacked, self.entry.get('reference'))
        flags = list(settings['flags'])
        flags += [f for f in (self.entry.get('extra_ac_flags') or '').split() if f not in flags]
        return settings, flags

    def _ac_options(self, settings, flags):
        return {'ref': self._reference(settings), 'flags': flags}

    def restart_if_ac_options_changed(self):
        """Keep a classified project only while the AC options detected from its input now are
        the ones it was classified with. A fix to how options are detected then rebuilds exactly
        the projects it changes. Returns True if the project starts again.

        Not for a project whose Slurm job may still be running: this deletes its working files."""
        if 'classify' not in self.state['done']:
            return False
        before = self.state.get('ac_options')
        now = self._ac_options(*self.ac_settings()) if os.path.isdir(self.unpacked) else None
        if before is not None and now == before:
            return False
        if before is None:
            why = 'its state does not record the AC options it was classified with'
        elif now is None:
            why = 'its unpacked input is missing, so its AC options cannot be checked'
        else:
            why = 'AC options detected now (%s) differ from the ones it was classified with (%s)' % (
                _describe_options(now), _describe_options(before))
        log('  %s, so it starts again, keeping the downloaded archive' % why)
        self._restart()
        return True

    def restart_if_ac_output_refused(self):
        """Rebuild a project whose AC output the current checks refuse, keeping its download.
        Not once its upload has started. Returns True if the project starts again."""
        if 'classify' not in self.state['done'] or self.state.get('upload'):
            return False
        try:
            check_ac_output(self.ac_dir)
        except ProjectError as error:
            log('  %s, so it starts again, keeping the downloaded archive' % error)
            self._restart()
            return True
        return False

    def _restart(self):
        self._wipe(keep_archive=True)
        self.state = self._fresh_state()
        if os.path.exists(self.tgz) and not self.entry.get('local_archive'):
            self.state['done'].append('download')
        self._save_state()

    def is_built(self):
        """True if this project is built and reported by the current checks. One reported by
        older checks is set to report again, unless its upload has started."""
        result = self.state['result']
        if not result:
            return False
        if result.get('report_version') == REPORT_VERSION or self.state.get('upload'):
            return True
        log('  built, but reported by older checks, so it is reported again')
        self.state['result'] = None
        self.state['done'] = [step for step in self.state['done'] if step != 'report']
        self._save_state()
        return False

    def _save_state(self):
        partial = self._state_path() + '.tmp'
        with open(partial, 'w') as handle:
            json.dump(self.state, handle, indent=1)
        os.replace(partial, self._state_path())

    def _step(self, name, function, output_dir=None):
        if name in self.state['done']:
            log('  %s: already done' % name)
            return
        log('  %s ...' % name)
        if output_dir:
            shutil.rmtree(output_dir, ignore_errors=True)
            os.makedirs(output_dir)
        function()
        self.state['done'].append(name)
        self._save_state()

    # ---- the steps ----

    def _download(self):
        local = self.entry.get('local_archive')
        if local:
            self._copy_local(local)
        # A version's archive doesn't change, and only a complete file gets this name.
        elif not os.path.exists(self.tgz):
            self.site.download(self.entry['id'], self.tgz)

    def _copy_local(self, local):
        """The project list's archive instead of the site's, if it is still the file `plan` saw."""
        if not os.path.isfile(local['path']):
            raise ProjectError('the local archive %s is not there' % local['path'])
        partial = self.tgz + '.partial'
        shutil.copyfile(local['path'], partial)
        if os.path.getsize(partial) != local['bytes'] or plan_module.sha256(partial) != local['sha256']:
            os.remove(partial)
            raise ProjectError('%s has changed since `plan` recorded it. Run `plan` again.' % local['path'])
        os.replace(partial, self.tgz)

    def _unpack(self):
        archive.extract(self.tgz, self.unpacked)

    def _reference(self, settings):
        """A project list's override, then what AC used last time, which falls back to the site."""
        return self.entry.get('ref_override') or settings['ref']

    def _list_input(self, samples):
        """AC's own make_input.sh on the archive's samples, checked against run.json before AC
        runs for hours."""
        _run_logged('make_input.sh', self.tools.make_input_cmd + [
                        archive.samples_root(self.unpacked), os.path.join(self.input_dir, 'AC')],
                    os.path.join(self.input_dir, 'make_input.out'), env=self.tools.env())
        problems = archive.ac_input_problems(archive.read_ac_input(self.ac_input), samples)
        if problems:
            raise ProjectError('AC\'s input doesn\'t match the samples run.json names, so nothing '
                               'was run: %s' % '; '.join(problems))

    def _classify(self, samples, settings, flags):
        ref = self._reference(settings)
        if not ref:
            raise ProjectError('no reference for AC. Add a ref column to the project list.')
        self.state['ac_options'] = self._ac_options(settings, flags)
        command = self.tools.ac_cmd + ['--ref', ref, '-i', self.ac_input,
                                       '-o', self.ac_prefix, '--verbose_classification',
                                       '--jobs', str(self.machine.jobs),
                                       '--bfb_threads', str(self.machine.bfb_threads),
                                       '--bfb_solver', pins.REQUIRED_SOLVER] + flags
        _run_logged('AC', command, os.path.join(self.ac_dir, 'ac_console.out'), env=self.tools.env())
        check_ac_output(self.ac_dir)
        table = self.ac_prefix + '_result_table.tsv'
        new_calls, _ = report.load_result_table(table)
        classified = {sample for sample, _ in new_calls}
        unseen = [s for s in samples if s not in classified]
        if unseen:
            report.add_no_amp_rows(table, unseen, ref)
            log('  added no-amplification rows for %d sample(s), first %s' % (len(unseen), unseen[0]))

    def _swap(self):
        """The site's archive with its AC folder replaced. This is what goes to the site."""
        os.makedirs(self.machine.output_dir, exist_ok=True)
        final = os.path.join(self.machine.output_dir, self.name + '_reclass.tar.gz')
        archive.swap_ac_output(self.unpacked, self.ac_dir, final)
        validation = self.state['validation']
        validation['archive'] = final
        validation['archive_bytes'] = os.path.getsize(final)

    def _check(self):
        """Aggregate the new archive here as the site will when it takes it in, so a failure
        shows here rather than as a failed version on the site. The result isn't sent, but
        the upload compares what the site stores with it."""
        validation = self.state['validation']
        output = os.path.join(self.check_dir, self.name + '.tar.gz')
        _run_logged('the aggregator', self.tools.asa_cmd + ['--files', validation['archive'],
                                                            '-o', self.name],
                    os.path.join(self.check_dir, 'aggregator_console.out'),
                    cwd=self.check_dir, env=self.tools.env())
        if not os.path.exists(output):
            raise ProjectError('the aggregator did not produce %s' % output)
        subprocess.run(['gzip', '-t', output], check=True)
        manifest = archive.run_json_summary(output)
        validation['checked'] = output
        validation['archive_samples'] = len(manifest['samples'])
        validation['run_json_bytes'] = manifest['bytes']
        validation['new_content_bytes'] = archive.new_content_bytes(self.tgz, output)

    def _report(self, samples, settings, flags):
        new_calls, new_version = report.load_result_table(self.ac_prefix + '_result_table.tsv')
        old_calls = report.load_old_calls(archive.old_ac_dirs(self.unpacked))
        result = dict(
            self.state['validation'], name=self.entry['name'], id=self.entry['id'],
            url=self.site.project_url(self.entry['id']),
            ref=self._reference(settings), site_ref=self.entry.get('ac_ref'),
            # The API's version, because an archive without an AC log only has an older one.
            current_ac=self.entry.get('current_ac'), new_ac=new_version,
            tools=self.tools.description, settings=settings, flags=flags,
            extra_ac_flags=self.entry.get('extra_ac_flags'),
            local_archive=self.entry.get('local_archive'),
            expected_samples=self.entry.get('samples'),
            discovered_samples=len(samples),
            cnv_beds=sum(1 for paths in samples.values() if paths.get('cnv_calls_bed')),
            calls=report.compare_calls(old_calls, new_calls),
            known_false=report.known_false_removals(self.ac_dir), report_version=REPORT_VERSION)
        text = report.project_report(result)
        path = os.path.join(self.machine.output_dir, self.name + '_reclass_report.md')
        with open(path, 'w') as handle:
            handle.write(text)
        result['report'] = path
        self.state['result'] = result
        log('\n' + text)

    # ---- one project ----

    def prepare(self):
        """The download, on the machine with the network and the token. A Slurm job does the rest."""
        self._step('download', self._download)

    def execute(self, offline=False):
        self.restart_if_ac_options_changed() or self.restart_if_ac_output_refused()
        if self.is_built():
            log('  already built: %s' % self.state['result']['archive'])
            return
        self.state['failed'] = None
        if offline and 'download' not in self.state['done']:
            raise ProjectError('the archive was not downloaded before this job started')
        self._step('download', self._download)
        self._step('unpack', self._unpack, self.unpacked)
        archive.samples_root(self.unpacked)
        samples = archive.discover_samples(self.unpacked)
        if not samples:
            raise ProjectError('run.json names no samples with AA results or a CNV BED')
        problems = archive.structure_problems(samples)
        if problems:
            where = 'the local archive' if self.entry.get('local_archive') else 'the archive on the site'
            raise ProjectError('%s has a structural problem, so nothing was run. Fix it there, then '
                               'run again. %d sample(s), first %s' % (where, len(problems), problems[0]))
        settings, flags = self.ac_settings()
        log('  %d samples. Settings from %s: --ref %s %s' % (
            len(samples), settings['source'], self._reference(settings),
            ' '.join(flags) or '(no other flags)'))
        for note in settings['notes'] + settings['info']:
            log('    note: %s' % note)
        self._step('input', lambda: self._list_input(samples), self.input_dir)
        self._step('classify', lambda: self._classify(samples, settings, flags), self.ac_dir)
        self._step('swap', self._swap)
        self._step('check', self._check, self.check_dir)
        self._step('report', lambda: self._report(samples, settings, flags))
        self._save_state()


def save_state(machine, project_id, state):
    """Write a project's state file, for a later stage that adds to it."""
    path = os.path.join(machine.projects_dir, project_id, STATE_FILE)
    with open(path + '.tmp', 'w') as handle:
        json.dump(state, handle, indent=1)
    os.replace(path + '.tmp', path)


def load_states(machine, entries):
    """Whatever state each project in a plan has on disk."""
    states = {}
    for entry in entries:
        if not entry.get('id'):
            continue
        try:
            with open(os.path.join(machine.projects_dir, entry['id'], STATE_FILE)) as handle:
                states[entry['id']] = json.load(handle)
        except FileNotFoundError:
            pass
    return states


def runnable(plan, site, only=None):
    """Each project in the plan to work on now, as (entry, refusal), logging a header for each.
    A refusal counts as a failure; a skipped project isn't yielded."""
    heads = {p['id'] for p in site.list_projects() if p.get('is_latest_version', True)}
    for entry in plan['projects']:
        if only and entry['name'] not in only and entry.get('id') not in only:
            continue
        log('\n%s\n%s (%s)' % ('=' * 78, entry['name'], entry.get('id')))
        if entry['status'] != plan_module.UPDATE:
            log('  skipped: %s. %s' % (entry['status'], entry.get('note') or ''))
            continue
        if not plan_module.is_head(site, heads, entry['id']):
            yield entry, 'this project has a newer version than the plan. Run `plan` again.'
            continue
        yield entry, None


def record_failure(project, error):
    if not isinstance(error, (ProjectError, SiteError)):
        log(traceback.format_exc())
    project.state['failed'] = str(error)
    project._save_state()
    log('  FAILED: %s' % error)


def run_plan(plan, machine, tools, site, only=None):
    """Work through a plan on this machine, smallest first. One project failing doesn't stop the
    rest. Returns the number that failed."""
    failures = 0
    for entry, refusal in runnable(plan, site, only):
        if refusal:
            log('  FAILED: ' + refusal)
            failures += 1
            continue
        project = ProjectRun(entry, machine, tools, site)
        try:
            project.execute()
        except Exception as error:  # a full run takes many hours, so one project can't end it
            record_failure(project, error)
            failures += 1
    return failures
