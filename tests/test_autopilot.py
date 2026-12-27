import io
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from kikiops import autonomy, autopilot, correction
from kikiops.local_validation import digest
from kikiops.merge_broker import GhMergeTransport, bridge_request
from tests import test_autonomy as fixtures

NOW = lambda _=None: None


class AutopilotTests(fixtures.Fixture, unittest.TestCase):
    """The Mac-side command: hand-offs, clean-up, base updates and failure isolation."""

    def closable(self):
        real = self.github.request
        def request(method, path, payload=None):
            if method == 'PATCH':self.github.writes.append('PATCH');self.github.closed = True;return {}
            return real(method, path, payload)
        self.github.request = request

    def commit(self, name='other.txt', repo=None):
        """Someone else merges to the published branch."""
        self.upstream = self.root/'upstream'
        if not self.upstream.exists():subprocess.run(['git', 'clone', '-q', str(self.repo), str(self.upstream)], check=True, capture_output=True)
        (self.upstream/name).write_text('new\n')
        for args in (('config', 'user.name', 'Fixture'), ('config', 'user.email', 'fixture@example.invalid'), ('add', '.'), ('commit', '-qm', 'Other work')):
            self.git(*args, cwd=self.upstream)
        return self.git('rev-parse', 'HEAD', cwd=self.upstream)

    def upstream_fetch(self, path, repository, revisions, *, borrow=None):
        self.assertEqual(repository, 'example/example')
        subprocess.run(['git', 'clone', '-q', '--bare', str(self.upstream), str(path)], check=True, capture_output=True)

    def sync(self, tamper=lambda data: data):
        if not hasattr(self, 'github'):self.head = self.candidate = None;self.github = fixtures.continuation.RepositoryRemote(self)
        self.github.base = self.remote_base
        send = lambda old, new, pack:autopilot.accept_base(self.q, self.cfg, self.project, old, new, io.BytesIO(tamper(pack.read())))
        with patch('kikiops.revisions.fetch_exact', side_effect=self.upstream_fetch):
            return autopilot.sync_base(self.broker(), self.repo, self.root, send)

    def prepare_remote(self):
        self.tree = self.head = self.candidate = None;self.remote_base = self.commit()

    def test_new_code_reaches_the_vm_without_touching_its_files(self):
        self.prepare_remote();files = {p.name: p.read_bytes() for p in self.repo.iterdir() if p.is_file()};index = (self.repo/'.git/index').read_bytes()
        self.assertTrue(self.sync());self.assertEqual(self.git('rev-parse', 'refs/heads/main'), self.remote_base)
        self.assertEqual({p.name: p.read_bytes() for p in self.repo.iterdir() if p.is_file()}, files);self.assertEqual((self.repo/'.git/index').read_bytes(), index)
        self.assertFalse(self.sync())

    def test_damaged_oversized_or_unrelated_base_updates_are_refused(self):
        self.prepare_remote();before = self.git('rev-parse', 'refs/heads/main')
        with self.assertRaises(ValueError):self.sync(lambda data: data[:-25]+bytes(25))
        with patch.object(autopilot, 'MAX_BASE_PACK', 10), self.assertRaises(ValueError):self.sync()
        rewritten = self.git('commit-tree', self.git('rev-parse', 'HEAD^{tree}', cwd=self.upstream), '-m', 'Rewritten', cwd=self.upstream)
        self.git('update-ref', 'refs/heads/main', rewritten, cwd=self.upstream);self.remote_base = rewritten
        with self.assertRaises(ValueError):self.sync()
        self.assertEqual(self.git('rev-parse', 'refs/heads/main'), before)

    def moved(self, name='other.txt'):
        """Someone merges to the project while a fix is in progress."""
        self.remote_base = self.commit(name);self.assertTrue(self.sync());self.assertEqual(self.git('rev-parse', 'refs/heads/main'), self.remote_base)

    def finish(self):
        """From a finished red/green check to the merge, with nothing sent for an older base."""
        self.publish(13);self.closable();self.assertEqual(self.base, self.git('rev-parse', 'refs/heads/main'))
        self.assertTrue(autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW));self.work()
        self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW));self.work()
        self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('merged', 0, 0)]);self.assertIn('Merged PR #13', self.log()[0])

    def carried(self, drafts=True, finals=1):
        """The patch and its first review survive. Its test, full checks and final review run again."""
        self.moved();self.assertEqual(self.findings()[0]['status'], 'fixing')
        self.assertEqual(self.q.db.execute("SELECT count(*) FROM merge_train WHERE status IN ('queued','reserved')").fetchone()[0], 0)
        self.assertIsNone(bridge_request(self.q, self.cfg, self.project, {'action': 'next'}))
        self.assertEqual((autonomy.abandoned(self.q, self.project) or {}).get('pr'), 12 if drafts else None)
        self.work();self.finish();self.assertEqual([self.calls.count(k) for k in ('discovery', 'author', 'review', 'final')], [1, 1, 1, finals])

    def replanned(self, finals):
        """The operator changes the checks. The patch and its first review stay, and nothing counts as an attempt."""
        self.style_check(broken=False);self.work();self.assertEqual(autonomy.abandoned(self.q, self.project)['pr'], 12)
        self.finish();self.assertEqual([self.calls.count(k) for k in ('discovery', 'author', 'review', 'final')], [1, 1, 1, finals])
        # The merged candidate passed the new checks.
        checks = [json.loads(r[0])['local_validation']['checks'] for r in self.q.db.execute("SELECT result FROM tasks WHERE json_extract(payload,'$.candidate')=?", (self.candidate,))]
        self.assertEqual([[c['name'] for c in run] for run in checks], [['regression', 'style']])

    def test_changed_checks_after_publication_keep_the_fix(self):self.work();self.publish();self.replanned(1)

    def test_changed_checks_during_full_checks_keep_the_fix(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.replanned(1)

    def test_changed_checks_after_the_final_review_keep_the_fix_but_not_that_review(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work();self.replanned(2)

    def full_run(self, **plan):
        """A fix that passed its quick checks, up to the full run on its merge candidate."""
        self.write_plan(quick_checks=['regression'], **plan);self.work();self.publish();self.assertEqual({tuple(names) for kind, names in self.ran()}, {('regression',)})
        self.assertTrue(autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW));self.closable()

    def test_quick_checks_come_first_and_every_check_runs_on_the_merge_candidate(self):
        self.style_check(broken=False);self.full_run();self.work()
        self.assertEqual(json.loads(self.q.db.execute('SELECT result FROM correction_publications').fetchone()[0])['bundle']['plan']['quick_checks'], ['regression'])
        self.assertEqual(self.ran(), [('fix', ['regression']), ('fix', ['regression']), ('merge', ['regression', 'style'])])
        self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW));self.work();self.assertEqual(self.findings()[0]['status'], 'merged')

    def test_a_fix_merges_when_its_checks_run_side_by_side(self):
        self.style_check(broken=False);self.full_run(parallel={'checks': 2, 'cpus': 2, 'memory_mb': 1024});self.work();self.assertEqual(self.ran()[-1], ('merge', ['regression', 'style']))
        self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW));self.work();self.assertEqual(self.findings()[0]['status'], 'merged')

    def land(self, number):
        """Everything between a finished red/green proof and the merged code reaching the VM."""
        self.publish(number);self.closable();self.assertTrue(autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW));self.work()
        self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW));self.work()
        if not hasattr(self, 'upstream'):self.commit()
        self.remote('update-ref', 'refs/heads/landed', self.candidate);self.git('fetch', '-q', str(self.remote_repo), 'landed', cwd=self.upstream)
        self.git('reset', '-q', '--hard', 'FETCH_HEAD', cwd=self.upstream);self.remote_base = self.candidate;self.assertTrue(self.sync())

    def test_a_broken_base_is_repaired_first_and_then_the_waiting_fix_merges(self):
        self.style_check(broken=True);self.repair = {'style.txt': 'fine\n'};self.work();ticket = self.tickets()[0]
        self.assertEqual((ticket['title'], ticket['severity'], ticket['status'], ticket['data']['checks']), ('The main branch fails style', 'P0', 'fixing', ['style']))
        self.assertIn('style.txt', ticket['data']['evidence']['observed']);self.assertIn('style.txt', ticket['data']['paths'])
        self.assertEqual([self.calls.count(k) for k in ('author', 'repair', 'review')], [1, 1, 2]);repair = [p for p in self.prompts if 'Never delete, empty, skip or weaken a test' in p];self.assertEqual(len(repair), 2)
        self.land(20);self.assertEqual(self.tickets()[0]['status'], 'merged');self.assertIn('Never delete, empty, skip or weaken a test', self.prompts[-1])
        self.assertIn('The main branch failed style before and passes now', '\n'.join(self.log()));self.work();self.finish();self.work()
        self.assertEqual([f['status'] for f in self.findings()], ['merged']);self.assertEqual([self.calls.count(k) for k in ('author', 'repair', 'final')], [1, 1, 2]);self.assertEqual(len(self.tickets()), 1)

    def test_a_waiting_fix_with_the_same_files_never_blocks_a_repair_and_returns_uncounted(self):
        self.style_check(broken=True);self.originals = {**self.originals, 'style.txt': 'BROKEN\n'};self.found = [fixtures.candidate(paths=['core.py', 'test_core.py', 'style.txt'])]
        self.repair = {'style.txt': 'fine\n'};self.work();self.assertEqual((self.findings()[0]['status'], self.tickets()[0]['status']), ('fixing', 'fixing'))
        self.land(20);row = self.findings()[0];self.assertEqual((row['status'], row['attempts'], row['restarts']), ('open', 0, 0))
        # The repair does not use up the day's one ordinary fix.
        self.q.db.execute("UPDATE tasks SET created=created-200000 WHERE json_extract(payload,'$.defect.evidence.evidence_type')!='failing_checks'");self.work()
        self.assertEqual((self.findings()[0]['status'], self.calls.count('author')), ('fixing', 2))

    def test_a_persons_push_that_repairs_the_base_closes_the_ticket(self):
        for repair in ({}, {'style.txt': 'fine\n'}):
            with self.subTest(repair=repair):
                self.setUp();self.style_check(broken=True);self.repair = repair;self.work();self.assertEqual(self.tickets()[0]['status'], 'fixing' if repair else 'dropped')
                if repair:self.publish(20);self.closable()
                self.moved('style.txt');self.work();self.assertEqual({t['status'] for t in self.tickets()}, {'dropped'});self.assertEqual({t['attempts'] for t in self.tickets()}, {0 if repair else 1})
                if repair:self.assertEqual(autonomy.abandoned(self.q, self.project)['pr'], 20);self.assertTrue(any('Closed the ticket' in t for t in self.log()))
                self.finish();self.assertEqual(self.findings()[0]['status'], 'merged')

    def test_newer_code_can_arrive_after_a_restart_of_the_machine(self):
        self.crash('agent')
        with self.boot('first'):self.work()
        self.remote_base = self.commit()
        with self.boot('first'), self.assertRaisesRegex(ValueError, 'must be inspected'):self.sync()
        with self.boot('second'):self.assertTrue(self.sync());self.assertEqual(self.q.control('paused'), '0')

    def test_only_reads_are_repeated_when_github_cannot_be_reached(self):
        from kikiops.github import Unreachable
        class Line:
            """A connection that is down for the first few requests."""
            def __init__(self, down, error=Unreachable('offline')):self.down, self.error, self.sent = down, error, []
            def request(self, method, path, payload=None):
                self.sent.append(method)
                if len(self.sent) <= self.down:raise self.error
                return {'path': path}
        waits = [];line = Line(3);reads = autopilot.PatientReads(line, waits.append);self.assertEqual(reads.request('GET', 'x'), {'path': 'x'});self.assertEqual((len(line.sent), waits), (4, [5, 15, 30]))
        for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            line = Line(9)
            with self.subTest(method=method), self.assertRaises(Unreachable):autopilot.PatientReads(line, self.fail).request(method, 'x', {})
            self.assertEqual(line.sent, [method])
        # About two minutes in all, not for every further read. One that works starts the count again.
        waits = [];line = Line(7);reads = autopilot.PatientReads(line, waits.append)
        for expected in (110, 110, 110):
            with self.assertRaises(Unreachable):reads.request('GET', 'x')
            self.assertEqual(sum(waits), expected)
        reads.request('GET', 'x');line.down = 99
        with self.assertRaises(Unreachable):reads.request('GET', 'x')
        self.assertEqual(sum(waits), 220)
        # An answer from GitHub is an answer.
        with self.assertRaises(RuntimeError):autopilot.PatientReads(Line(1, RuntimeError('refused')), self.fail).request('GET', 'x')

    def test_both_connections_tell_a_refusal_from_no_answer(self):
        from kikiops.github import Unreachable
        from kikiops.publisher import GhTransport
        for transport in (GhMergeTransport(), GhTransport()):
            for stderr, lost in ((b'gh: Not Found (HTTP 404)', False), (b'gh: Bad credentials (HTTP 401)', False), (b'error connecting to api.github.com', True), (b'gh: Server Error (HTTP 502)', True)):
                with self.subTest(transport=type(transport).__name__, stderr=stderr), patch('subprocess.run', return_value=subprocess.CompletedProcess([], 1, b'', stderr)), self.assertRaises(RuntimeError) as raised:transport.request('GET', 'user')
                self.assertEqual(isinstance(raised.exception, Unreachable), lost)
            with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('gh', 60)), self.assertRaises(Unreachable):transport.request('GET', 'user')

    def test_one_full_run_covers_a_whole_group(self):
        self.found = [fixtures.candidate(), fixtures.candidate(title='The value is also printed wrong')];self.style_check(broken=False);self.full_run();self.work()
        self.assertEqual([names for kind, names in self.ran() if kind == 'merge'], [['regression', 'style']])
        self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW));self.work()
        self.assertEqual([f['status'] for f in self.findings()], ['merged', 'merged']);self.assertEqual(self.calls.count('author'), 1)

    def test_a_fix_that_breaks_a_later_check_is_sent_back_with_the_real_reason(self):
        self.fix = {**fixtures.FIX, 'core.py': 'value = 2  # BROKEN\n'};self.style_check(broken=False);self.full_run();self.work();row = self.findings()[0]
        self.assertEqual((row['status'], row['attempts'], self.calls.count('final')), ('open', 1, 0));self.assertIn('fail with this change and pass without it: style', row['note'])
        self.assertEqual(self.base_runs(), [[('style', 'passed')]]);self.assertEqual(autonomy.abandoned(self.q, self.project)['pr'], 12)
        self.assertEqual(self.q.db.execute("SELECT count(*) FROM merge_train WHERE status IN ('queued','reserved')").fetchone()[0], 0)

    def test_a_later_check_the_base_fails_too_holds_the_fix_until_a_push_repairs_it(self):
        self.style_check(broken=True);self.full_run();self.work();self.work();state = lambda:[(f['status'], f['attempts'], f['restarts']) for f in self.findings()]
        self.assertEqual(state(), [('fixing', 0, 0)]);self.assertEqual(self.base_runs(), [[('style', 'failed')]]);self.assertEqual(autonomy.abandoned(self.q, self.project)['pr'], 12)
        self.assertTrue(any('fail on the main branch even without this fix: style' in t for t in self.log()));self.assertIsNone(self.publish())
        self.assertEqual(self.q.db.execute("SELECT count(*) FROM merge_train WHERE status IN ('queued','reserved')").fetchone()[0], 0)
        self.moved('style.txt');self.work();self.finish();self.assertEqual([self.calls.count(k) for k in ('author', 'review', 'final')], [1, 1, 1])

    def test_a_later_check_that_failed_in_passing_only_delays_the_fix(self):
        flag = self.slow_check();self.full_run();self.work();self.assertEqual(self.findings()[0]['status'], 'fixing');flag.unlink();self.next_day();self.work();self.finish()
        self.assertEqual([self.calls.count(k) for k in ('author', 'review', 'final')], [1, 1, 1])

    def test_judging_a_later_check_survives_a_crash_at_any_point(self):
        for name in ('enqueue_validation', '_start_over'):
            for late in (False, True):
                with self.subTest(name=name, late=late):
                    self.setUp();flag = self.slow_check();self.full_run();owner = autonomy if name == '_start_over' else __import__('kikiops.validation_queue', fromlist=['x']);real = getattr(owner, name);hit = []
                    def crash(*args, **options):
                        # The controller asks the base only once the full run has failed.
                        if hit or name == 'enqueue_validation' and options.get('checks') != ['slow']:return real(*args, **options)
                        hit.append(1)
                        if late:real(*args, **options)
                        raise KeyboardInterrupt
                    with patch.object(owner, name, crash), self.assertRaises(KeyboardInterrupt):self.work()
                    self.restart();self.work();self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('fixing', 0, 0)])
                    self.assertEqual(self.base_runs(), [[('slow', 'failed')]]);flag.unlink();self.next_day();self.work();self.finish()

    def asked(self):
        """The full run failed, and the session ends before the base has answered."""
        real = self.run_task
        def stop(task):
            payload = json.loads(task['payload'])
            if payload['candidate'] == payload['base']:raise KeyboardInterrupt
            return real(task)
        self.run_task = stop
        with self.assertRaises(KeyboardInterrupt):self.work()
        self.run_task = real

    def test_newer_code_and_changed_checks_keep_a_fix_whose_later_check_is_still_judged(self):
        for change in (lambda:self.moved(), lambda:self.write_plan(cache_hours=23)):
            self.setUp();flag = self.slow_check();self.full_run();self.asked();flag.unlink();change();self.work();self.finish()
            self.assertEqual([self.calls.count(k) for k in ('author', 'review', 'final')], [1, 1, 1])

    def test_a_base_question_cut_short_is_asked_again(self):
        self.slow_check();self.full_run();self.asked();self.work();self.assertEqual(self.base_runs(), [[('slow', 'failed')]])
        self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('fixing', 0, 0)])

    def test_a_base_that_cannot_answer_never_counts_against_the_fix(self):
        self.slow_check();self.full_run();real = self.run_task
        def cut(task):
            payload = json.loads(task['payload'])
            if payload['candidate'] == payload['base']:raise ValueError('Local executor unavailable')
            return real(task)
        self.run_task = cut;self.work();row = self.findings()[0];self.assertEqual((row['status'], row['attempts'], row['restarts']), ('open', 0, 1));self.assertIn('could not be established', row['note'])

    def test_quick_results_never_stand_in_for_the_full_run(self):
        from kikiops import integration
        from kikiops.validation_queue import enqueue_validation
        for swap in ('quick', 'forged'):
            with self.subTest(swap=swap):
                self.setUp();self.style_check(broken=False);self.full_run()
                task, _ = enqueue_validation(self.q, self.cfg, 'fixture', self.candidate, self.base, digest(self.plan), checks=['regression'])
                row = self.q.db.execute('SELECT * FROM correction_integrations').fetchone();full = json.loads(row['result'])['validation_task']
                self.q.db.execute("UPDATE tasks SET status='superseded' WHERE id=?", (full,));self.q.db.execute('UPDATE correction_integrations SET status=?', ('held',))
                self.work();done = json.loads(self.q.db.execute('SELECT result FROM tasks WHERE id=?', (task,)).fetchone()[0]);self.assertEqual(done['local_validation']['status'], 'targeted_passed')
                if swap == 'forged':
                    done['local_validation'].update(status='full_passed', mode='full');self.q.db.execute('UPDATE tasks SET result=? WHERE id=?', (json.dumps(done), task))
                evidence = dict(pr=12, head=self.head, base=self.base, candidate=self.candidate)
                with self.assertRaisesRegex(ValueError, 'Full current candidate validation'):integration.enqueue_review(self.q, self.cfg, self.project, row['author_task'], **evidence)
                self.q.db.execute('UPDATE correction_integrations SET status=?,result=?', ('validating', json.dumps({**json.loads(row['result']), 'validation_task': task})))
                self.work();self.assertEqual(self.calls.count('final'), 0);self.assertIsNone(bridge_request(self.q, self.cfg, self.project, {'action': 'next'}))
                self.assertNotEqual(self.findings()[0]['status'], 'merged');self.assertEqual(self.github.writes.count('PUT'), 0)

    def test_an_approved_merge_is_refused_once_a_later_checks_result_is_gone(self):
        from kikiops import integration
        self.style_check(broken=False);self.full_run();real = integration.prepare_operation
        def prepare(*args, **options):
            # Only the quick result is left when the operation for the host is written.
            for path in (self.q.state/'validation').glob('*.json'):
                record = json.loads(path.read_text())
                if record.get('candidate') == self.candidate and record.get('check') == 'style':path.unlink()
            return real(*args, **options)
        with patch.object(integration, 'prepare_operation', prepare):self.work()
        self.assertEqual(self.calls.count('final'), 1);self.assertIsNone(bridge_request(self.q, self.cfg, self.project, {'action': 'next'}))
        self.assertEqual(self.q.db.execute('SELECT count(*) FROM merge_operations').fetchone()[0], 0)

    def test_adding_quick_checks_continues_a_fix_whose_correction_check_was_interrupted(self):
        for retries in (0, autonomy.MAX_RETRIES):
            with self.subTest(retries=retries):
                self.setUp();self.style_check(broken=False);real = self.run_task
                def cut(task):
                    payload = json.loads(task['payload'])
                    if payload['correction']['variant'] == 'correction':raise KeyboardInterrupt
                    return real(task)
                for _ in range(retries+1):
                    self.run_task = cut
                    with self.assertRaises(KeyboardInterrupt):self.work()
                    self.run_task = real;self.restart()
                self.assertEqual(self.q.db.execute("SELECT status FROM tasks WHERE json_extract(payload,'$.correction.variant')='correction'").fetchone()[0], 'interrupted')
                self.write_plan(quick_checks=['regression']);self.work();self.finish()
                self.assertEqual([self.calls.count(k) for k in ('author', 'review', 'final')], [1, 1, 1]);self.assertEqual(self.ran()[-1], ('merge', ['regression', 'style']))

    def test_adding_or_dropping_quick_checks_restarts_a_published_fix(self):
        self.style_check(broken=False);self.work();self.publish();self.write_plan(quick_checks=['regression']);self.work();self.publish(13);self.closable()
        self.plan.pop('quick_checks');self.write_plan();self.work();self.assertEqual({autonomy.abandoned(self.q, self.project)['pr'] for _ in range(2)}, {12, 13})
        self.publish(14);self.assertTrue(autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW));self.work();self.assertEqual([self.calls.count(k) for k in ('author', 'review', 'final')], [1, 1, 1])
        self.assertEqual(self.ran()[-1], ('merge', ['regression', 'style']))

    def test_changed_checks_wait_until_the_host_settled_what_it_may_have_sent(self):
        self.work();first = self.q.db.execute('SELECT approval,result FROM correction_publications').fetchone();self.style_check(broken=False);self.work()
        self.assertEqual(self.q.db.execute('SELECT status FROM correction_publications').fetchone()[0], 'ready')
        request = bridge_request(self.q, self.cfg, self.project, {'action': 'next_publication'});self.assertIs(request.pop('withdrawn'), True)
        bridge_request(self.q, self.cfg, self.project, {'action': 'publication_unsent', **request});self.work()
        again = self.q.db.execute('SELECT approval,result FROM correction_publications').fetchone();branch = lambda row:json.loads(row['result'])['bundle']['plan']['branch']
        self.assertNotEqual(first['approval'], again['approval']);self.assertNotEqual(branch(first), branch(again));self.finish()

    def test_checks_changed_back_run_again_under_a_new_approval(self):
        plan = self.plan;self.work();first = self.q.db.execute('SELECT approval FROM correction_publications').fetchone()[0];self.publish()
        self.style_check(broken=False);self.work();self.publish(14);runs = len(self.runs());self.write_plan(checks=plan['checks']);self.work()
        self.assertEqual(len(self.runs())-runs, 2);self.assertNotEqual(self.q.db.execute('SELECT approval FROM correction_publications').fetchone()[0], first);self.finish()

    def runs(self):return self.q.db.execute("SELECT 1 FROM local_usage").fetchall()

    def test_starting_over_survives_a_crash_at_any_point(self):
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp();self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work();self.style_check(broken=False);real = autonomy.record
                def crash(queue, project, text, **options):
                    if late:real(queue, project, text, **options)
                    if 'checks were changed' in text:raise KeyboardInterrupt
                with patch.object(autonomy, 'record', side_effect=crash), self.assertRaises(KeyboardInterrupt):self.work()
                self.restart();self.work();self.finish();self.assertEqual((self.calls.count('author'), self.calls.count('review')), (1, 1))

    def lacking(self):
        self.final = {'decision': 'checks_needed', 'findings': ['The device build did not run']};self.work();self.publish()
        autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW)

    def test_a_fix_that_lacks_checks_continues_once_they_exist_and_waits_again_if_they_are_not_enough(self):
        self.lacking();self.work();self.work();self.assertEqual(self.calls.count('final'), 1)
        self.style_check(broken=False);self.work();self.publish(14);autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work();self.work()
        self.assertEqual(self.calls.count('final'), 2);self.assertEqual(self.q.db.execute('SELECT status FROM correction_continuations ORDER BY updated DESC').fetchone()[0], 'waiting_checks')
        self.final = {};self.write_plan(cache_hours=23);self.work();self.finish();self.assertEqual([self.calls.count(k) for k in ('author', 'review', 'final')], [1, 1, 3])

    def test_an_old_wish_for_checks_is_never_the_reason_for_a_later_failure(self):
        self.lacking();self.work();flag = self.slow_check();flag.unlink();self.fix = None;self.work();self.publish(14)
        autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);flag.write_text('');self.work()
        row = self.findings()[0];self.assertEqual((row['status'], row['attempts']), ('open', 1));self.assertNotIn('device build', row['note'])

    def test_newer_code_neither_ends_the_wait_for_checks_nor_loses_the_fix(self):
        self.lacking();self.work();self.moved();self.work()
        self.assertEqual((self.calls.count('final'), self.q.db.execute('SELECT count(*) FROM correction_publications').fetchone()[0]), (1, 0))
        self.final = {};self.style_check(broken=False);self.work();self.finish();self.assertIn('It changed 1 files, none of them in this change (names are untrusted, at most 100 shown): ["other.txt"]', self.prompts[-1])

    def test_newer_code_in_the_same_files_ends_the_wait_uncounted(self):
        self.lacking();self.work();self.moved('core.py');row = self.findings()[0];self.assertEqual((row['status'], row['attempts'], row['restarts']), ('open', 0, 0))

    def test_checks_asked_for_just_before_a_crash_and_newer_code_still_only_wait(self):
        self.lacking();real = correction.advance_integrations
        def killed(queue, config):
            if 'final' in self.calls:raise KeyboardInterrupt
            return real(queue, config)
        with patch('kikiops.correction.advance_integrations', side_effect=killed), self.assertRaises(KeyboardInterrupt):self.work()
        self.moved();self.work();self.assertEqual((self.calls.count('final'), self.findings()[0]['attempts']), (1, 0))
        self.final = {};self.style_check(broken=False);self.work();self.finish()

    def unjudged(self):
        """The session ends before anything acts on what just happened."""
        with patch.object(autonomy, '_track', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):self.work()

    def test_changed_checks_never_reopen_work_a_person_took_over(self):
        self.work();self.publish();self.github.closed = True;autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW)
        self.assertIn('taken', self.q.db.execute('SELECT result FROM correction_integrations').fetchone()[0])
        self.style_check(broken=False);self.work();self.assertEqual(self.findings()[0]['status'], 'dropped');self.assertIn('it is theirs now', self.log()[0])

    def test_changed_checks_never_hide_that_a_merge_landed_another_way(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work()
        self.q.db.execute("UPDATE merge_operations SET status='acknowledged',outcome=?", (json.dumps({'status': 'refused', 'reason': 'merged_differently'}),))
        self.style_check(broken=False);self.unjudged();self.work();self.assertEqual(self.findings()[0]['status'], 'merged');self.assertIn('not exactly as KikiOps checked it', self.log()[0])

    def test_changed_checks_give_no_second_chance_to_a_fix_that_broke_one(self):
        before = self.plan['checks'];self.style_check(broken=False);self.fix = {**fixtures.FIX, 'core.py': 'value = 2  # BROKEN\n'}
        with patch.object(autonomy, '_judge_checks', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):self.work()
        self.write_plan(checks=before);self.work();row = self.findings()[0];self.assertEqual((row['status'], row['attempts']), ('open', 1));self.assertIn('pass without it: style', row['note'])

    def test_changed_checks_give_no_second_chance_after_the_full_checks_failed(self):
        flag = self.slow_check();flag.unlink();self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);flag.write_text('');real = correction.advance_integrations
        def killed(queue, config):
            if queue.db.execute("SELECT 1 FROM tasks WHERE status='waiting_owner' AND json_extract(payload,'$.candidate')=?", (self.candidate,)).fetchone():raise KeyboardInterrupt
            return real(queue, config)
        with patch('kikiops.correction.advance_integrations', side_effect=killed), self.assertRaises(KeyboardInterrupt):self.work()
        self.write_plan(cache_hours=23);self.work();row = self.findings()[0];self.assertEqual((row['status'], row['attempts']), ('open', 1))

    def test_changed_checks_and_newer_code_in_the_same_files_cost_nothing(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.style_check(broken=False)
        # A check queued with the old plan is refused when it is its turn, and that ends the integration.
        self.q.db.execute("UPDATE tasks SET status='failed',result='{}' WHERE json_extract(payload,'$.candidate')=?", (self.candidate,));self.unjudged()
        self.assertEqual(self.q.db.execute('SELECT status FROM correction_integrations').fetchone()[0], 'blocked')
        self.moved('core.py');self.work();row = self.findings()[0];self.assertEqual((row['status'], row['attempts'], row['restarts']), ('open', 0, 0))

    def test_checks_changed_while_a_fix_is_judged_cost_nothing(self):
        real = autonomy._judge_checks
        def changed(*args):self.write_plan(cache_hours=23);raise ValueError('Approve the exact private plan digest from a fresh preview')
        with patch.object(autonomy, '_judge_checks', side_effect=lambda *a:changed(*a) if self.plan['cache_hours'] != 23 else real(*a)):self.work()
        self.assertEqual([self.findings()[0][k] for k in ('attempts', 'restarts')], [0, 0]);self.finish()

    def test_a_moved_publication_from_an_older_version_still_merges(self):
        self.work();self.publish();self.moved();self.work();row = self.q.db.execute('SELECT approval FROM correction_publications').fetchone();old = json.loads(row[0]);del old['started_over']
        self.q.db.execute('UPDATE correction_publications SET approval=?', (json.dumps(old),));self.q.db.execute('DELETE FROM correction_integrations');self.work();self.finish()

    def test_changed_checks_wait_for_an_unsettled_merge(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work()
        self.q.db.execute("UPDATE merge_operations SET status='claimed',claim_id='x'");self.style_check(broken=False);self.work()
        self.assertEqual(self.q.db.execute('SELECT status FROM correction_integrations').fetchone()[0], 'exported');self.assertEqual(self.findings()[0]['status'], 'fixing')

    def test_other_commits_before_publication_keep_the_fix(self):
        self.work();row = self.q.db.execute("SELECT author_task,approval FROM correction_publications WHERE status='ready'").fetchone()
        correction.block_unsent(self.q, self.project, row[0], correction.proposal.digest(correction.canonical(json.loads(row[1]))));self.carried(drafts=False)

    def test_other_commits_after_publication_keep_the_fix(self):self.work();self.publish();self.carried()

    def test_other_commits_during_full_checks_keep_the_fix(self):
        self.work();self.publish();self.assertTrue(autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW));self.carried()

    def test_other_commits_after_the_final_review_keep_the_fix_but_not_that_review(self):
        self.work();self.publish();self.assertTrue(autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW));self.work()
        self.assertEqual(self.q.db.execute('SELECT status FROM correction_integrations').fetchone()[0], 'exported');self.carried(finals=2)

    def test_several_commits_in_a_row_are_followed(self):
        self.work();self.publish();self.moved('one.txt');self.work();self.publish(14);self.moved('two.txt');self.moved('three.txt');self.work();self.finish()
        self.assertEqual(self.calls.count('author'), 1)
        closing = [autonomy.abandoned(self.q, self.project)['pr'] for _ in range(2)];self.assertEqual(sorted(closing), [12, 14])

    def test_commits_to_the_same_files_win_and_the_fix_is_redone(self):
        self.work();self.publish();self.remote_base = self.commit('core.py');self.assertTrue(self.sync())
        self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('open', 0, 0)])
        self.assertIn('newer code changed the same files', self.log()[0]);self.assertEqual(autonomy.abandoned(self.q, self.project)['pr'], 12)
        self.assertEqual((self.repo/'core.py').read_text(), 'value = 1\n')

    def test_unfinished_author_starts_over_on_the_new_code(self):
        self.limited('author');self.work();self.q.resume();self.moved()
        self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('open', 0, 0)])
        # One fix starts per daily cycle, so this one waits for the next.
        self.work();self.assertEqual(self.calls, ['discovery']);self.next_day();self.work()
        self.assertEqual((self.findings()[0]['status'], self.calls.count('author')), ('fixing', 1));self.finish()

    def test_refused_fix_gets_no_second_chance_from_newer_code(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW)
        self.final = {'decision': 'changes_requested', 'findings': ['Wrong']}
        with patch.object(autonomy, '_track', return_value=False):self.work()
        self.moved();self.work();self.assertEqual((self.findings()[0]['status'], self.findings()[0]['attempts']), ('open', 1))

    def test_a_base_that_fails_its_own_checks_holds_other_work_until_it_passes(self):
        self.style_check(broken=True);self.work();self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('fixing', 0, 0)])
        self.assertTrue(any('The main branch fails its own checks (style)' in t for t in self.log()));self.assertEqual(self.base_runs(), [[('style', 'failed')]])
        self.assertIsNone(bridge_request(self.q, self.cfg, self.project, {'action': 'next_publication'}))
        before = self.calls[:], self.q.local_usage_count(), self.log()
        for _ in range(3):self.work()
        self.assertEqual((self.calls, self.q.local_usage_count(), self.log()), before);self.set_rules(max_open_fixes=3, areas=[f'a{i}' for i in range(9)])
        for day in range(3):
            # An unrelated push every day. The new code is asked and gets its own repair attempt, and nothing else happens.
            self.next_day();self.moved(f'n{day}.md');self.found = [fixtures.candidate(title='More', severity='P0')];self.work()
            self.assertEqual(([c for c in self.calls if c != 'repair'], self.calls.count('repair'), sum('its own checks' in t for t in self.log()), [(f['status'], f['attempts']) for f in self.findings()]), (['discovery', 'author', 'review'], day+2, 1, [('fixing', 0)]))
        self.next_day();self.moved('style.txt');self.work();self.assertEqual(sum('passes the checks it failed before' in t for t in self.log()), 1);self.assertEqual([self.calls.count(k) for k in ('discovery', 'author')], [2, 1])
        self.publish(13);self.assertEqual(self.base, self.git('rev-parse', 'refs/heads/main'))

    def test_newer_code_before_anyone_knows_who_broke_a_check_keeps_the_fix(self):
        self.style_check(broken=True)
        with patch.object(autonomy, '_track', return_value=False):self.work()
        self.moved('style.txt');self.work();self.finish();self.assertEqual(self.calls.count('author'), 1)

    def test_a_base_question_cancelled_by_a_half_finished_move_costs_nothing(self):
        self.style_check(broken=True);real = self.q.claim;git = correction._git
        def claim(*args, **options):
            asked = self.q.db.execute("SELECT 1 FROM tasks WHERE status='ready' AND json_extract(payload,'$.checks') IS NOT NULL").fetchone()
            return None if asked else real(*args, **options)
        with patch.object(self.q, 'claim', side_effect=claim):self.work()
        self.remote_base = self.commit()
        def crash(path, *args, **options):
            if args[0] == 'update-ref' and str(path) == str(self.project.path):raise KeyboardInterrupt
            return git(path, *args, **options)
        with patch('kikiops.correction._git', side_effect=crash), self.assertRaises(KeyboardInterrupt):self.sync()
        self.work();self.work();self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('fixing', 0, 0)])
        self.assertTrue(any('fails its own checks (style)' in t for t in self.log()))

    def test_an_answer_about_the_base_is_not_lost_when_the_session_ends_and_newer_code_arrives(self):
        self.style_check(broken=True);self.work(fixtures.replace(self.cfg, max_jobs=6));self.assertEqual(self.base_runs(), [[('style', 'failed')]]);self.assertFalse(any('fails its own' in t for t in self.log()))
        self.moved('a.md');self.send_back();self.next_day();self.q.resume();self.work()
        self.assertEqual((len(self.base_runs()), self.calls.count('author'), self.calls.count('discovery')), (2, 1, 1));self.assertTrue(any('fails its own checks (style)' in t for t in self.log()))

    def test_newer_code_that_repairs_the_base_lets_ordinary_work_go_on_the_same_day(self):
        self.style_check(broken=True);self.work();self.send_back();self.moved('style.txt');self.next_day();self.set_rules(areas=['src', 'lib']);self.work()
        self.assertEqual((self.base_runs()[-1], self.findings()[0]['status'], self.calls.count('discovery')), ([('style', 'passed')], 'fixing', 2))

    def test_a_question_about_an_old_base_is_not_run_after_newer_code(self):
        self.style_check(broken=True);self.work();self.send_back();self.moved('a.md');self.next_day()
        with patch.object(self.q, 'claim', return_value=None):self.work()
        self.moved('b.md');self.work()
        rows = self.q.db.execute("SELECT status FROM tasks WHERE json_extract(payload,'$.checks') IS NOT NULL ORDER BY id").fetchall();self.assertEqual([r[0] for r in rows], ['waiting_owner', 'superseded', 'waiting_owner'])

    def test_newer_code_right_after_the_base_recovers_keeps_the_waiting_fix(self):
        flag = self.slow_check();self.work();flag.unlink();self.next_day();real = fixtures.Queue.recheck_locked
        def crash(queue, ids):
            if len(ids) > 1:raise KeyboardInterrupt
            real(queue, ids)
        # The base passes again, but the run ends before the fix's own old results are replaced.
        with patch.object(fixtures.Queue, 'recheck_locked', crash), self.assertRaises(KeyboardInterrupt):self.work()
        self.moved();self.work();self.finish();self.assertEqual(self.calls.count('author'), 1)

    def test_newer_code_gives_no_second_chance_to_a_fix_that_broke_a_check(self):
        self.style_check(broken=False);self.fix = {**self.fix, 'core.py': 'value = 2  # BROKEN\n'}
        with patch.object(autonomy, '_track', return_value=False):self.work()
        self.moved();self.work();self.assertEqual((self.findings()[0]['status'], self.findings()[0]['attempts']), ('open', 1))
        self.assertFalse(any('checked again' in t for t in self.log()))

    def test_a_copy_still_in_use_survives_any_base_change(self):
        self.work();kept = self.copies();self.remote_base = self.commit();real = correction._git
        def crash(path, *args, **options):
            if args[0] == 'update-ref' and str(path) == str(self.project.path):raise KeyboardInterrupt
            return real(path, *args, **options)
        # Someone moves the VM's base by hand, so nothing carried this fix over.
        self.git('commit', '--allow-empty', '-qm', 'By hand');correction.remove_old_copies(self.q, self.cfg);self.assertEqual(self.copies(), kept)
        self.git('update-ref', 'refs/heads/main', 'HEAD^')
        # Or a move stops halfway: the fix has let go of its copy, but still belongs to the same base.
        row = self.q.db.execute('SELECT author_task,approval FROM correction_publications').fetchone()
        correction.block_unsent(self.q, self.project, row[0], correction.proposal.digest(correction.canonical(json.loads(row[1]))))
        with patch('kikiops.correction._git', side_effect=crash), self.assertRaises(KeyboardInterrupt):self.sync()
        correction.remove_old_copies(self.q, self.cfg);self.assertEqual(self.copies(), kept)

    def test_only_the_copy_in_use_stays_on_disk_until_the_merge(self):
        self.work();first = self.copies();self.publish();self.moved();self.work();second = self.copies()
        self.assertEqual([len(first), len(second)], [1, 1]);self.assertNotEqual(first, second)
        self.finish();self.assertEqual(self.copies(), [])

    def test_interrupted_base_move_is_safe_to_repeat(self):
        self.work();self.publish();self.remote_base = self.commit();real = correction._git
        def crash(path, *args, **options):
            if args[0] == 'update-ref' and str(path) == str(self.project.path):raise KeyboardInterrupt
            return real(path, *args, **options)
        with patch('kikiops.correction._git', side_effect=crash), self.assertRaises(KeyboardInterrupt):self.sync()
        self.assertTrue(self.sync());self.work();self.finish();self.assertEqual(self.calls.count('author'), 1)

    def test_crash_halfway_through_a_move_never_costs_an_attempt(self):
        """Stopped after the lane was freed but before the fix was moved."""
        self.work();self.publish();self.assertTrue(autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW));self.remote_base = self.commit()
        with patch.object(autonomy, '_note_draft', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):self.sync()
        self.assertEqual(self.q.db.execute('SELECT status FROM correction_integrations').fetchone()[0], 'blocked')
        self.assertTrue(self.sync());self.work();self.finish();self.assertEqual(self.calls.count('author'), 1)

    def test_session_between_two_halves_of_a_second_move_keeps_the_fix(self):
        self.work();self.publish();self.moved('one.txt');self.remote_base = self.commit('two.txt');real = correction._git
        def crash(path, *args, **options):
            if args[0] == 'update-ref' and str(path) == str(self.project.path):raise KeyboardInterrupt
            return real(path, *args, **options)
        with patch('kikiops.correction._git', side_effect=crash), self.assertRaises(KeyboardInterrupt):self.sync()
        self.work();self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('fixing', 0, 0)])
        row = self.q.db.execute("SELECT author_task,approval FROM correction_publications WHERE status='ready'").fetchone()
        correction.block_unsent(self.q, self.project, row[0], correction.proposal.digest(correction.canonical(json.loads(row[1]))))
        self.assertTrue(self.sync());self.work();self.finish();self.assertEqual(self.calls.count('author'), 1)

    def test_patch_is_accepted_only_on_its_own_base_or_after_a_move_that_fits(self):
        self.work();author = self.findings()[0]['author_task'];manifest = json.loads(self.q.db.execute('SELECT result FROM tasks WHERE id=?', (author,)).fetchone()[0])['proposal']
        allowed = lambda base:correction.base_allowed(self.q, self.project, author, manifest, base)
        old = manifest['head'];fits = self.commit();self.git('fetch', '-q', str(self.upstream), 'HEAD')
        self.assertTrue(allowed(old));self.assertFalse(allowed(fits))
        self.q.db.execute('INSERT INTO moved_fixes VALUES(?,?,0)', (author, fits));self.assertTrue(allowed(fits))
        changed = self.commit('core.py');self.git('fetch', '-q', str(self.upstream), 'HEAD');self.assertFalse(allowed(changed))
        unrelated = self.git('commit-tree', self.git('rev-parse', old+'^{tree}'), '-m', 'Rewritten');self.assertFalse(allowed(unrelated))

    def command(self, sessions):
        """Every step wired together, with only GitHub, the VM connection and agent runs simulated."""
        from kikiops import merge_broker, publisher
        test = self
        private = self.root/'private';private.mkdir(mode=0o700);state = self.root/'broker';folder = self.root/'pubs'
        for path in (state, folder):path.mkdir(mode=0o700)
        def save(name, value):
            path = private/name;path.write_text(json.dumps(value));path.chmod(0o600);return path
        broker = save('broker.json', {'schema': 1, 'state': str(state), 'limactl': '/usr/bin/limactl', 'vm': 'fixture', 'source': '/home/x/kikiops', 'config': '/home/x/config.json',
                                      'project': 'fixture', 'enrollment': self.enrollment, 'ready_events': 'push_pull_request_only'})
        main = save('autopilot.json', {'schema': 1, 'broker_config': str(broker), 'publication_state': str(folder), 'checkout': str(self.repo), 'log': str(self.root/'out.md')})
        bridge = self.bridge();bridge.start_session = lambda:sessions.append(self.git('rev-parse', 'refs/heads/main')) or {'started': False}
        bridge.accept_base = lambda old, new, pack:autopilot.accept_base(test.q, test.cfg, test.project, old, new, io.BytesIO(pack.read()))
        self.head = self.candidate = None;github = fixtures.continuation.RepositoryRemote(self);github.base = self.remote_base
        self.live = github
        with patch.object(merge_broker, 'LimaBridge', return_value=bridge), patch.object(merge_broker, 'GhMergeTransport', return_value=github), \
                patch.object(publisher, 'GhTransport', return_value=github), patch('kikiops.revisions.fetch_exact', side_effect=self.upstream_fetch):
            return autopilot.run(main), github

    def test_whole_mac_command_follows_newer_code_and_writes_the_log(self):
        self.work();self.remote_base = self.commit();sessions = [];result, github = self.command(sessions)
        self.assertEqual((result['status'], result['problems'], github.writes), ('finished', [], []));self.assertTrue(sessions)
        self.assertEqual(self.git('rev-parse', 'refs/heads/main'), self.remote_base);self.assertIn('checked again on top of it', (self.root/'out.md').read_text())
        self.assertEqual(self.q.db.execute('SELECT count(*) FROM correction_publications').fetchone()[0], 0);self.assertIsNotNone(self.q.control('editing:fixture'))
        self.work();self.finish();self.assertEqual(self.calls.count('author'), 1)

    def test_moved_fix_is_a_separate_publication_with_its_own_branch_and_approval(self):
        def outbox():
            row = self.q.db.execute("SELECT approval,result FROM correction_publications").fetchone();plan = json.loads(row['result'])['bundle']['plan']
            return row['approval'], plan['branch'], plan['base_sha']
        self.work();first = outbox();self.publish();self.moved();self.work();second = outbox()
        self.assertRegex(second[1], f"^{first[1].rpartition('-')[0]}-{self.remote_base[:12]}-[0-9]{{10}}$");self.assertEqual(second[2], self.remote_base)
        self.assertNotEqual(json.loads(first[0])['base'], json.loads(second[0])['base'])

    def test_candidate_for_an_older_base_waits_for_the_move(self):
        self.work();self.publish();self.github.base = self.commit();real = self.broker();seen = []
        with patch.object(type(real), 'candidate', side_effect=lambda *a:seen.append(a)):self.assertFalse(autopilot.observe_candidate(real, self.fetch, sleep=NOW))
        self.assertEqual((seen, self.q.db.execute('SELECT status FROM correction_integrations').fetchone()[0]), ([], 'enrolled'))

    def test_final_no_that_was_not_acted_on_yet_survives_newer_code(self):
        """The session dies right after the reviewer answered. Newer code must not buy a second opinion."""
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);real = correction.advance_integrations
        self.final = {'decision': 'escalate', 'risk': 'HIGH', 'product_change': True, 'findings': ['Changes what customers pay']}
        def killed(queue, config):
            if self.q.db.execute("SELECT 1 FROM tasks WHERE json_extract(payload,'$.kind')='integration_review' AND status NOT IN ('ready','running')").fetchone():raise KeyboardInterrupt
            return real(queue, config)
        with patch('kikiops.correction.advance_integrations', side_effect=killed), self.assertRaises(KeyboardInterrupt):self.work()
        self.final = {};self.moved();self.work();self.assertEqual((self.findings()[0]['status'], self.calls.count('final')), ('owner', 1))
        self.assertIn('Changes what customers pay', self.log()[0])

    def test_remarks_on_an_approval_are_not_a_refusal(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.final = {'findings': ['Nice to have: a comment']};self.work()
        if self.q.db.execute('SELECT status FROM correction_integrations').fetchone()[0] == 'exported':
            self.assertFalse(autonomy._refused(self.q, self.findings()[0]['author_task']))

    def test_reviewed_fix_whose_approval_expires_is_not_a_failed_attempt(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work();real = time.time
        with patch('time.time', side_effect=lambda:real()+2*86400), patch.object(autonomy, '_start_fix'):self.work()
        self.assertEqual([(f['attempts'], f['restarts']) for f in self.findings()], [(0, 1)])

    def test_pr_a_person_closes_or_pushes_to_is_left_to_them(self):
        self.work();self.publish();self.github.head = 'c'*40;self.assertTrue(autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW));self.work()
        self.assertEqual(self.findings()[0]['status'], 'dropped');self.assertIn('it is theirs now', self.log()[0]);self.closable()
        autopilot.close_abandoned(self.broker());self.assertEqual(self.github.writes, [])

    def test_unconfirmed_publication_a_person_took_over_ends_without_blocking_the_base(self):
        from kikiops.publisher import TakenOver
        self.work();folder = self.root/'publications';folder.mkdir(mode=0o700)
        with patch('kikiops.publisher.publish_next', side_effect=TakenOver(12)):self.assertTrue(autopilot.publish(self.bridge(), self.enrollment, folder, None))
        self.moved();self.work();self.assertEqual(self.findings()[0]['status'], 'dropped');self.assertIn('PR #12', self.log()[0])

    def test_push_to_a_pr_with_an_unconfirmed_merge_frees_the_lane(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work();real = self.github.request
        def dropped(method, path, payload=None):
            if method == 'PUT':self.github.writes.append('PUT');raise RuntimeError('Outcome uncertain')
            return real(method, path, payload)
        self.github.request = dropped
        with self.assertRaises(RuntimeError):autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW)
        self.github.head = 'c'*40;self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW))
        self.assertEqual(self.github.writes.count('PUT'), 1);self.moved();self.work();self.assertEqual(self.findings()[0]['status'], 'dropped')

    def test_draft_a_person_merged_by_hand_is_recorded_as_merged(self):
        self.work();self.publish();self.commit()
        self.remote('update-ref', 'refs/heads/hand', self.candidate)
        self.git('fetch', '-q', str(self.remote_repo), 'hand', cwd=self.upstream);self.git('reset', '-q', '--hard', 'FETCH_HEAD', cwd=self.upstream)
        self.remote_base = self.candidate;self.assertTrue(self.sync());self.assertEqual(self.findings()[0]['status'], 'merged')
        self.assertIn('Someone merged it by hand', self.log()[0]);self.assertIsNone(correction.integration_request(self.q, self.project));self.assertIsNone(autonomy.abandoned(self.q, self.project));self.work();self.assertEqual(self.calls.count('author'), 1)

    def merge_by_hand(self, head, remote=None):
        """The owner merges one of KikiOps' own PRs, on top of whatever else was merged."""
        if not hasattr(self, 'upstream'):self.commit()
        self.git('fetch', '-q', str(remote or self.remote_repo), head, cwd=self.upstream)
        self.git('-c', 'user.name=F', '-c', 'user.email=f@example.invalid', 'merge', '-q', '--no-ff', '-m', 'Merge by hand', head, cwd=self.upstream)
        self.remote_base = self.git('rev-parse', 'HEAD', cwd=self.upstream);self.assertTrue(self.sync())
        self.assertEqual(self.findings()[0]['status'], 'merged');self.assertIn('PR #12 is merged', self.log()[0])
        self.work();self.assertEqual((self.calls.count('author'), self.findings()[0]['status']), (1, 'merged'))

    def test_a_waiting_fix_the_owner_merges_by_hand_is_not_written_again(self):self.lacking();self.work();self.merge_by_hand(self.head)

    def test_a_fix_merged_by_hand_before_its_missing_checks_were_noted_is_not_written_again(self):
        self.lacking();real = correction.advance_integrations
        def killed(queue, config):
            if 'final' in self.calls:raise KeyboardInterrupt
            return real(queue, config)
        with patch('kikiops.correction.advance_integrations', side_effect=killed), self.assertRaises(KeyboardInterrupt):self.work()
        self.merge_by_hand(self.head)

    def test_an_older_draft_merged_by_hand_ends_the_fix_and_its_newer_draft(self):
        self.work();self.publish();old = self.head, self.remote_repo;self.moved();self.work();self.publish(14);self.merge_by_hand(*old)
        self.assertEqual({autonomy.abandoned(self.q, self.project)['pr'] for _ in range(2)}, {12, 14})

    def put_back(self, name, step):
        """The operator edits the plan just before one step of the controller, and puts it back right after."""
        real = getattr(correction, name);text = self.plan_path.read_text();done = []
        def advance(queue, config):
            if done or not step():return real(queue, config)
            done.append(1);self.plan_path.write_text(json.dumps({**self.plan, 'cache_hours': 23}));real(queue, config);self.plan_path.write_text(text)
        with patch.object(correction, name, side_effect=advance):self.work()
        self.assertTrue(done)

    def unharmed(self):
        self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('fixing', 0, 0)])
        self.finish();self.assertEqual((self.calls.count('author'), self.calls.count('review')), (1, 1))

    def test_checks_edited_and_put_back_while_the_new_test_runs_cost_nothing(self):
        self.put_back('advance_continuations', lambda:self.q.db.execute("SELECT 1 FROM correction_continuations WHERE status='validating'").fetchone()
                      and not self.q.db.execute("SELECT 1 FROM tasks WHERE status IN ('ready','running')").fetchone())
        self.unharmed()

    def test_checks_edited_and_put_back_during_full_checks_cost_nothing(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW)
        self.put_back('advance_integrations', lambda:self.q.db.execute("SELECT 1 FROM tasks WHERE status='complete' AND json_extract(payload,'$.candidate')=?", (self.candidate,)).fetchone())
        self.unharmed()

    def test_checks_edited_and_put_back_never_excuse_a_fix_that_failed_them(self):
        flag = self.slow_check();flag.unlink();self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);flag.write_text('')
        self.put_back('advance_integrations', lambda:self.q.db.execute(
            "SELECT 1 FROM tasks WHERE status='waiting_owner' AND json_extract(payload,'$.candidate')=?", (self.candidate,)).fetchone())
        row = self.findings()[0];self.assertEqual((row['status'], row['attempts']), ('open', 1))

    def test_very_long_path_never_hides_other_edited_files(self):
        folder = self.repo/('a'*200)/('b'*200)/('c'*200);folder.mkdir(parents=True);(folder/'x').write_text('1');(self.repo/'core.py').write_text('edited\n')
        autopilot.report_editing(self.bridge(), self.repo, self.git('rev-parse', 'HEAD'))
        self.assertEqual(json.loads(self.q.control('editing:fixture')), ['a'*200+'/'+'b'*200, 'core.py'])

    def test_rewritten_base_stops_agent_runs_and_says_why(self):
        self.commit();rewritten = self.git('commit-tree', self.git('rev-parse', 'HEAD^{tree}', cwd=self.upstream), '-m', 'Rewritten', cwd=self.upstream)
        self.git('update-ref', 'refs/heads/main', rewritten, cwd=self.upstream);self.remote_base = rewritten;sessions = [];result, _ = self.command(sessions)
        self.assertEqual((sessions, result['status']), ([], 'attention'));self.assertIn('was rewritten on GitHub', (self.root/'out.md').read_text())

    def test_push_during_the_run_is_brought_in_before_agents_start(self):
        self.commit();sessions = [];first = self.git('rev-parse', 'refs/heads/main');self.remote_base = first;real = autopilot.report_editing
        def pushed(*args):
            self.live.base = self.remote_base = self.git('rev-parse', 'HEAD', cwd=self.upstream);return real(*args)
        with patch.object(autopilot, 'report_editing', side_effect=pushed):result, _ = self.command(sessions)
        self.assertEqual((result['problems'], set(sessions)), ([], {self.remote_base}));self.assertNotEqual(self.remote_base, first)
        self.assertEqual(self.git('rev-parse', 'refs/heads/main'), self.remote_base)

    def test_push_while_a_pull_request_is_being_prepared_does_not_end_the_run(self):
        from kikiops import publisher
        self.work();self.remote_base = self.git('rev-parse', 'refs/heads/main');sessions = [];tries = []
        def overtaken(*args, **kwargs):
            tries.append(1)
            if len(tries) == 1:self.live.base = self.remote_base = self.commit()
            raise ValueError('Remote base changed')
        with patch.object(publisher, 'publish_next', side_effect=overtaken):result, _ = self.command(sessions)
        self.assertEqual(set(sessions), {self.remote_base});self.assertEqual(self.git('rev-parse', 'refs/heads/main'), self.remote_base)
        self.assertFalse(any('No agent ran' in n or n.startswith('update') for n in result['problems']))

    def test_crash_while_ending_taken_over_work_still_remembers_whose_it_is(self):
        self.work();self.publish();self.observed()
        row = self.q.db.execute('SELECT * FROM correction_publications').fetchone();result = json.loads(row['result'])
        self.q.db.execute("UPDATE correction_publications SET status='blocked',result=?", (json.dumps({**result, 'taken': 12}),))
        with patch.object(autonomy, '_release', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):self.work()
        self.assertEqual(self.findings()[0]['status'], 'fixing');self.restart();self.work()
        self.assertEqual(self.findings()[0]['status'], 'dropped');self.assertIn('it is theirs now', self.log()[0])

    def test_ended_work_never_asks_the_host_again(self):
        """Whether newer code replaced it or a person merged it, its PR is no longer checked."""
        self.work();self.publish();self.assertIsNotNone(correction.integration_request(self.q, self.project))
        self.remote_base = self.commit('core.py');self.assertTrue(self.sync());self.assertIsNone(correction.integration_request(self.q, self.project))
        self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('open', 0, 0)])

    def test_waiting_candidate_never_hides_the_next_one(self):
        rows = [{'author_task': 1, 'base': 'a'*40}, {'author_task': 2, 'base': 'b'*40}, {'author_task': 3, 'base': 'b'*40}];seen = []
        class Host:
            vm = type('VM', (), {'next_candidate': lambda _:rows.append(rows.pop(0)) or rows[-1]})()
            def candidate(self, request, fetch):
                seen.append(request['author_task'])
                if request['author_task'] == 2:raise ValueError('unreadable')
                return {'status': 'validating'}
        with patch.object(autopilot, 'remote_base', return_value='b'*40):self.assertTrue(autopilot.observe_candidate(Host(), None, sleep=NOW))
        self.assertEqual(seen, [2, 3])

    def test_base_waits_while_a_merge_or_publication_is_with_github(self):
        self.work();before = self.git('rev-parse', 'refs/heads/main');self.remote_base = self.commit()
        with self.assertRaisesRegex(ValueError, 'must settle'):self.sync()
        self.publish();self.remote_base = before;autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work()
        self.q.db.execute("UPDATE merge_operations SET status='claimed'");self.remote_base = self.git('rev-parse', 'HEAD', cwd=self.upstream)
        with self.assertRaisesRegex(ValueError, 'must settle'):self.sync()
        self.assertEqual((self.git('rev-parse', 'refs/heads/main'), self.findings()[0]['status']), (before, 'fixing'))

    def test_files_being_edited_are_left_alone_until_finished(self):
        for name in ('core.py', 'new folder/é.txt'):
            path = self.repo/name;path.parent.mkdir(exist_ok=True);path.write_text('edited\n')
        index = (self.repo/'.git/index').read_bytes();base = self.git('rev-parse', 'HEAD')
        autopilot.report_editing(self.bridge(), self.repo, base);self.assertEqual((self.repo/'.git/index').read_bytes(), index)
        self.assertEqual(json.loads(self.q.control('editing:fixture')), ['core.py', 'new folder/é.txt'])
        self.work();self.assertEqual(self.calls, ['discovery']);text = autonomy.markdown(self.q)
        self.assertIn('Waiting until you finish editing', text);self.assertIn('- The value is one instead of two', text)
        # Committed but not merged still counts as being worked on, with or without the newest base here.
        self.git('checkout', '-qb', 'mine');self.git('add', 'core.py');self.git('commit', '-qm', 'Mine')
        for known in (base, 'f'*40):autopilot.report_editing(self.bridge(), self.repo, known);self.assertIn('core.py', json.loads(self.q.control('editing:fixture')))
        self.git('checkout', '-q', '-');autopilot.report_editing(self.bridge(), self.repo, base);self.work();self.assertEqual(self.calls, ['discovery', 'author', 'review'])
        with self.assertRaises(ValueError):autopilot.report_editing(self.bridge(), self.root/'missing', base)
        self.assertNotEqual(self.q.control('editing:fixture'), '[]')

    def test_very_many_edited_files_become_folders(self):
        folder = self.repo/'deep/er';folder.mkdir(parents=True)
        for n in range(900):(folder/f'long-file-name-{n}.txt').touch()
        autopilot.report_editing(self.bridge(), self.repo, self.git('rev-parse', 'HEAD'));self.assertEqual(json.loads(self.q.control('editing:fixture')), ['deep/er'])
        self.assertTrue(autonomy._editing(self.q, 'fixture', ['deep/er/x.py']));self.assertFalse(autonomy._editing(self.q, 'fixture', ['deep/error.py']))

    def test_sent_back_draft_is_closed_once(self):
        self.work();self.publish();self.closable();self.send_back()
        self.assertTrue(autopilot.close_abandoned(self.broker()));self.assertFalse(autopilot.close_abandoned(self.broker()))
        self.assertEqual(self.github.writes, ['PATCH'])

    def test_the_branch_of_a_closed_draft_is_deleted_once(self):
        self.work();self.publish();self.closable();self.assertFalse(autopilot.remove_branches(self.broker()));self.send_back()
        autopilot.close_abandoned(self.broker());self.assertTrue(autopilot.remove_branches(self.broker()));self.assertIsNone(self.github.at)
        self.assertFalse(autopilot.remove_branches(self.broker()));self.assertEqual(self.github.writes, ['PATCH', 'DELETE'])

    def test_the_branch_of_a_merged_fix_is_deleted_too(self):
        self.work();self.publish();self.observed();self.work()
        self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW));self.assertTrue(autopilot.remove_branches(self.broker()))
        self.assertIsNone(self.github.at);self.assertEqual(self.github.writes[-1], 'DELETE')

    def test_a_branch_that_is_not_exactly_what_was_published_is_never_deleted(self):
        def other(github):github.at = 'c'*40
        def renamed(github):github.branch = 'feature/mine'
        def foreign(github):github.branch = 'kikiops/proposal-999-'+'a'*16
        def reopened(github):github.closed = False
        for change in (other, renamed, foreign, reopened):
            with self.subTest(change=change.__name__):
                self.setUp();self.work();self.publish();self.closable();self.send_back();autopilot.close_abandoned(self.broker());change(self.github)
                autopilot.remove_branches(self.broker());autopilot.remove_branches(self.broker());self.assertEqual(self.github.writes, ['PATCH'])

    def test_an_uncertain_branch_deletion_is_settled_by_reading(self):
        self.work();self.publish();self.closable();self.send_back();autopilot.close_abandoned(self.broker());later = [time.time()]
        remove = lambda:autopilot.remove_branches(self.broker(), now=lambda:later[0])
        # The request never arrived. It is not sent again until a look some time later still finds the branch.
        self.github.lost = 'request';self.assertFalse(remove());self.assertFalse(remove());self.assertEqual(self.github.writes, ['PATCH', 'DELETE'])
        for sends in (2, 3, 3):
            later[0] += 700
            try:remove()
            except ValueError as error:self.assertIn('Delete it by hand', str(error))
            self.assertEqual(self.github.writes.count('DELETE'), sends)
        # Only the answer got lost: reading shows that it is gone.
        self.setUp();self.work();self.publish();self.closable();self.send_back();autopilot.close_abandoned(self.broker());self.github.lost = 'answer'
        self.assertTrue(remove());self.assertFalse(remove());self.assertEqual(self.github.writes, ['PATCH', 'DELETE'])

    def test_the_transport_deletes_nothing_but_a_branch_kikiops_named(self):
        good = 'repos/example/example/git/refs/heads/kikiops/proposal-12-'+'a'*16+'-'+'b'*12+'-1766750000'
        for path, payload in (('repos/example/example/git/refs/heads/main', None), (good+'/../main', None), (good.replace('refs/heads', 'refs/tags'), None), ('repos/example/example', None), (good, {})):
            with patch('subprocess.run') as run, self.assertRaises(ValueError):GhMergeTransport().request('DELETE', path, payload)
            run.assert_not_called()
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, b'', b'')) as run:self.assertEqual(GhMergeTransport().request('DELETE', good), {})
        self.assertEqual(run.call_args.args[0][-1], good)

    def test_draft_someone_took_over_is_left_alone(self):
        self.work();self.publish();self.closable();self.send_back();self.github.head = 'c'*40
        self.assertTrue(autopilot.close_abandoned(self.broker()));self.assertEqual(self.github.writes, [])

    def test_retargeted_draft_is_left_alone_and_logged_truthfully(self):
        self.work();self.publish();self.closable();self.send_back();self.github.target = 'other'
        self.assertTrue(autopilot.close_abandoned(self.broker()));self.assertEqual(self.github.writes, []);self.assertIn('Left PR #12 alone', self.log()[0])

    def test_foreign_account_never_closes_anything(self):
        self.work();self.publish();self.closable();self.send_back();self.github.account = 5
        with self.assertRaises(ValueError):autopilot.close_abandoned(self.broker())
        self.assertEqual(self.github.writes, [])

    def test_unsendable_merge_is_given_back_and_frees_the_lane(self):
        self.work();self.publish();self.assertTrue(autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW));self.work()
        self.github.base = 'd'*40
        self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW))
        self.assertIsNone(autopilot.unresolved(self.host));self.assertNotIn('PUT', self.github.writes);self.work()
        self.assertEqual(self.findings()[0]['status'], 'open');self.assertFalse(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW))

    def test_uncertain_merge_is_kept_and_never_sent_twice(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work()
        real = self.github.request
        def lost(method, path, payload=None):
            value = real(method, path, payload)
            if method == 'PUT':raise RuntimeError('Lost response')
            return value
        self.github.request = lost
        with self.assertRaises(RuntimeError):autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW)
        self.assertEqual(autopilot.unresolved(self.host)['status'], 'sent')
        with self.assertRaisesRegex(ValueError, 'must settle'):autonomy.move_fixes(self.q, self.cfg, self.project, 'e'*40)
        self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW));self.assertEqual(self.github.writes.count('PUT'), 1)

    def test_merge_that_never_arrived_is_reported_every_run_until_a_person_closes_it(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work()
        real = self.github.request
        def dropped(method, path, payload=None):
            if method == 'PUT':self.github.writes.append('PUT');raise RuntimeError('Outcome uncertain')
            return real(method, path, payload)
        self.github.request = dropped
        for _ in range(3):
            with self.assertRaises(RuntimeError):autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW)
        self.assertEqual(self.github.writes.count('PUT'), 1);self.github.closed = True
        self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW));self.work()
        # Closing it was that person's answer, so it is not proposed again.
        self.assertEqual(self.findings()[0]['status'], 'dropped')

    def test_merge_overtaken_by_other_work_is_cancelled_at_once_and_continues(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work();self.remote_base = self.commit()
        self.github.base = self.remote_base;waits = []
        self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=waits.append));self.assertEqual((waits, self.github.writes), ([], []))
        self.assertTrue(self.sync());self.work();self.finish();self.assertEqual(self.calls.count('author'), 1)

    def test_base_never_moves_after_unconfirmed_cleanup(self):
        before = self.git('rev-parse', 'refs/heads/main');new = self.commit()
        with patch('kikiops.correction._git', side_effect=correction.GitCleanupUnconfirmed('cleanup')), self.assertRaises(ValueError):
            autopilot.accept_base(self.q, self.cfg, self.project, before, new, io.BytesIO(b''))
        self.assertEqual(self.q.control('recovery_pending'), '1')
        with self.assertRaisesRegex(ValueError, 'inspected'):autopilot.accept_base(self.q, self.cfg, self.project, before, new, io.BytesIO(b''))

    def publishing(self, transport, later=0):
        """One host publication attempt, with the clock moved on by some seconds."""
        folder = self.root/'publications';folder.mkdir(mode=0o700, exist_ok=True);real = time.time;export = correction.publication_export
        with patch('time.time', side_effect=lambda:real()+later), patch('kikiops.correction.publication_export', side_effect=lambda q, c, a, **_:export(q, c, a, local=self.local)):
            return autopilot.publish(self.bridge(), self.enrollment, folder, transport)

    def test_publication_github_never_received_ends_after_its_approval_expires(self):
        class Down:
            def request(self, *_):raise RuntimeError('GitHub unavailable')
        self.work()
        for _ in range(2):
            with self.assertRaises(RuntimeError):self.publishing(Down())
        self.assertEqual(self.findings()[0]['status'], 'fixing');self.assertTrue(self.publishing(Down(), later=90000));self.work()
        self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('open', 0, 1)]);self.assertFalse(self.publishing(Down()))

    def test_lost_pull_request_response_is_ended_only_with_proof_that_none_exists(self):
        from kikiops import publisher
        enrollment = {'repository_id': 100};plan = {'repository': 'example/example', 'branch': 'kikiops/x', 'expires_at': 100}
        saved = self.root/'pubs';saved.mkdir(mode=0o700);name = saved/(publisher.digest(publisher.canonical(enrollment))+'.export.json')
        name.write_text(json.dumps({'bundle': {'plan_sha256': '1'*64}}));name.chmod(0o600);found = []
        class Lookup:
            def request(self, *_):return found
        def ended(steps, now, withdrawn=False):
            with patch.object(publisher, '_enrolled_export', return_value=plan), patch.object(publisher, '_journal', return_value=steps and {'steps': steps}):
                return publisher.never_requested(enrollment, saved, withdrawn=withdrawn, transport=Lookup(), now=now)
        lost = {'state': 'intent', 'identity': None};seen = {'state': 'observed', 'identity': 'x'}
        self.assertFalse(ended(None, 50));self.assertTrue(ended(None, 50, True));self.assertTrue(ended({'tree': lost}, 50));self.assertFalse(ended({'tree': seen}, 50))
        self.assertFalse(ended({'tree': seen, 'pr': lost}, 50, True));self.assertFalse(ended({'pr': lost}, 200));self.assertTrue(ended({'pr': lost}, 4000));self.assertFalse(ended({'pr': seen}, 4000))
        found.append({'number': 12, 'state': 'open', 'merged_at': None});self.assertFalse(ended({'pr': lost}, 4000))
        found[0]['state'] = 'closed';self.assertTrue(ended({'pr': lost}, 4000));found[0]['merged_at'] = 'x';self.assertFalse(ended({'pr': lost}, 4000))

    def test_unsettled_publication_never_hides_the_next_one(self):
        rows = [{'author_task': n, 'approval_digest': '1'*64, 'withdrawn': False} for n in (1, 2)];seen = []
        class Bridge:
            def call(self, request):rows.append(rows.pop(0));return dict(rows[-1])
        def one(bridge, enrollment, folder, transport, request, moved):
            seen.append(request['author_task'])
            if request['author_task'] == 1:raise ValueError('stuck')
            return True
        with patch.object(autopilot, '_publish_one', side_effect=one):self.assertTrue(autopilot.publish(Bridge(), {}, None, None));self.assertEqual(seen, [1, 2])
        with patch.object(autopilot, '_publish_one', side_effect=ValueError('stuck')), self.assertRaisesRegex(ValueError, 'stuck'):autopilot.publish(Bridge(), {}, None, None)

    def test_export_that_expired_before_the_host_saved_it_is_not_a_failed_attempt(self):
        self.work();row = self.q.db.execute("SELECT author_task FROM correction_publications").fetchone()[0];real = time.time
        with patch('time.time', side_effect=lambda:real()+90000), self.assertRaises(ValueError):correction.publication_export(self.q, self.cfg, row, local=self.local)
        self.work();self.assertEqual([(f['status'], f['attempts'], f['restarts']) for f in self.findings()], [('open', 0, 1)])

    def test_merge_that_landed_another_way_frees_the_lane_and_is_reported_truthfully(self):
        self.work();self.publish();autopilot.observe_candidate(self.broker(), self.fetch, sleep=NOW);self.work()
        newer = self.commit();real = self.github.request
        def raced(method, path, payload=None):
            if method != 'PUT':return real(method, path, payload)
            # Someone else's merge lands between the last check and GitHub handling this one.
            self.github.writes.append('PUT');self.remote('fetch', '-q', str(self.upstream), 'HEAD')
            self.github.merged = self.remote('commit-tree', self.tree, '-p', newer, '-p', self.head, '-m', 'Raced');self.github.base = self.github.merged
            return {'status': 'merged', 'details': {'sha': self.github.merged}}
        self.github.request = raced
        self.assertTrue(autopilot.integrate(self.broker(), 'push_pull_request_only', sleep=NOW));self.assertIsNone(autopilot.unresolved(self.host))
        autonomy.move_fixes(self.q, self.cfg, self.project, newer);self.assertEqual(self.findings()[0]['status'], 'fixing')
        self.work();self.assertEqual(self.findings()[0]['status'], 'merged');self.assertIn('not exactly as KikiOps checked it', self.log()[0]);self.assertIn('was not tested', self.log()[0])
        self.assertEqual(self.q.db.execute("SELECT count(*) FROM merge_train WHERE status IN ('queued','reserved')").fetchone()[0], 0);self.assertIsNone(autonomy.abandoned(self.q, self.project))

    def test_stuck_step_never_blocks_the_others_and_the_cycle_ends(self):
        ran = [];notes = [];left = [True, True, False]
        def stuck():raise RuntimeError('GitHub unavailable')
        autopilot.cycle([('merge', stuck), ('publish', lambda:bool(ran.append(1)))], lambda:left.pop(0), notes.append)
        self.assertEqual((len(ran), left, set(notes)), (3, [], {'merge: GitHub unavailable'}))

    def test_session_waits_for_detached_work_and_reports_progress(self):
        seen = [{'running': False, 'progress': 1}, {'running': True, 'progress': 2}, {'running': False, 'progress': 3}]
        class Bridge:
            def call(self, request):return seen.pop(0)
        self.assertTrue(autopilot.session(Bridge(), lambda:{'started': True}, sleep=NOW));self.assertEqual(seen, [])
        seen[:] = [{'running': False, 'progress': 1}];self.assertFalse(autopilot.session(Bridge(), lambda:{'started': False}, sleep=NOW))

    def test_session_starts_detached_only_when_live_unpaused_and_free(self):
        from dataclasses import replace
        from kikiops.store import controller_lock
        config = replace(self.cfg, live_analysis=True, allow_existing_chatgpt_usage=True)
        with patch('kikiops.config.live_providers_authorized', return_value=True), patch.object(autopilot.subprocess, 'Popen') as popen:
            self.assertEqual(autopilot.start_session(self.q, config, Path('/private/config.json')), {'started': True})
            self.assertTrue(popen.call_args.kwargs['start_new_session']);self.assertEqual(popen.call_args.args[0][-2:], ['run', '--live'])
            with controller_lock(self.q.state):self.assertEqual(autopilot.start_session(self.q, config, Path('/x')), {'started': False})
            self.q.pause('Operator requested pause after active task', operator=True);self.assertEqual(autopilot.start_session(self.q, config, Path('/x')), {'started': False})
            self.assertEqual(popen.call_count, 1)
        with patch('kikiops.config.live_providers_authorized', return_value=False), self.assertRaises(ValueError):autopilot.start_session(self.q, config, Path('/x'))

    def test_transport_can_close_a_pull_request_but_change_nothing_else_about_it(self):
        for path, payload in (('repos/a/b/pulls/1', {'state': 'open'}), ('repos/a/b/pulls/1', {'state': 'closed', 'title': 'x'}), ('repos/a/b', {'state': 'closed'}), ('repos/a/b/pulls/1/merge', {'state': 'closed'})):
            with patch('subprocess.run') as run, self.assertRaises(ValueError):GhMergeTransport().request('PATCH', path, payload)
            run.assert_not_called()

    def test_log_is_replaced_privately(self):
        path = self.root/'log.md';autopilot.save_log(path, 'one');autopilot.save_log(path, 'two')
        self.assertEqual((path.read_text(), path.stat().st_mode & 0o777, len(list(self.root.glob('.log.md*')))), ('two', 0o600, 0))


if __name__ == '__main__':unittest.main()
