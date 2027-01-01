"""Exercise the CLI handoff, publication boundary and metadata provenance."""

import io
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from code_mower import context_command as command, context_packets, context_work_order
from code_mower import context_graph_connection as graph_connection
from code_mower import context_graph_lifecycle as lifecycle
from code_mower.context_contract import ContextError
from code_mower.context_delivery import read_binding
from code_mower.context_review import INPUT_HEADER, marker, parse
from code_mower.context_store import ContextStore
import test_context_delivery as fixtures
import test_context_graph_query as graph_fixtures
from test_context_connections import MemoryVault
from test_context_graph_connection import POLICY as GRAPH_POLICY, RECIPIENTS as GRAPH_RECIPIENTS


@unittest.skipUnless(os.name == 'posix', 'private store requires POSIX')
class ContextCommandTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ContextDeliveryTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        self.spec = {key: f.spec[key] for key in ('repository', 'work_item', 'policy')}
        self.attach_spec = {**self.spec, 'pr': 42, 'packet': f.result['packet_handle']}
        self.events = []
        self.comments = []

    def invoke(self, args, spec=None, *, actor='controller', fail_publication=False):
        f = self.fixture
        def github(method, path, **kwargs):
            self.events.append((method, path, kwargs.get('body')))
            if path == '/user':
                return {'login': actor}
            return {}
        def publish(repo, pr, body, **kwargs):
            self.events.append(('comment', body))
            self.comments.append({'user': {'login': actor}, 'body': body})
            if fail_publication:
                raise RuntimeError('private remote detail')
            return {'id': 123}
        with ExitStack() as stack:
            stdout = stack.enter_context(redirect_stdout(io.StringIO()))
            stderr = stack.enter_context(redirect_stderr(io.StringIO()))
            stack.enter_context(mock.patch.object(command, 'ContextStore', return_value=f.store))
            stack.enter_context(mock.patch.object(context_packets, '_backend', return_value=f.backend))
            stack.enter_context(mock.patch.object(command, '_decision_authorities_for_repo', return_value=('controller',)))
            credentials = stack.enter_context(mock.patch.object(command, '_github', return_value='test-authorization'))
            stack.enter_context(mock.patch.object(command, '_gh_request', side_effect=github))
            stack.enter_context(mock.patch.object(command, 'post_pr_comment', side_effect=publish))
            stack.enter_context(mock.patch.object(command, 'fetch_pull_request', return_value={'head': {'sha': f.head}}))
            stack.enter_context(mock.patch.object(command, 'fetch_issue_comments', return_value=self.comments))
            stack.enter_context(mock.patch.object(command.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(json.dumps(spec).encode()))))
            result = command.context_main(args)
        return result, stdout.getvalue(), stderr.getvalue(), credentials.call_count

    def test_attach_publishes_pending_before_content_free_input_and_delivers_same_packet(self):
        code, out, err, _ = self.invoke(['attach', '--connection', 'example', '--host', 'codex', '--request-stdin'], self.attach_spec)
        self.assertEqual(code, 0, err)
        metadata = json.loads(out)
        self.assertEqual(self.events[1][0], 'POST')
        self.assertEqual(self.events[1][2]['state'], 'pending')
        self.assertEqual(self.events[2][0], 'comment')
        body = self.comments[0]['body']
        self.assertTrue(body.startswith(INPUT_HEADER + '\n'))
        for value in ('one@example.invalid', 'EXAMPLE-1', self.fixture.result['packet_handle'], '"connection"', 'packet_sha256'):
            self.assertNotIn(value, body + out)
        self.assertEqual(parse(body)['revision'], metadata['revision'])
        texts = []
        for recipient in ('codex:builder', 'claude:reviewer'):
            code, text, err, _ = self.invoke(['deliver', '--revision', metadata['revision'], '--recipient', recipient])
            self.assertEqual(code, 0, err)
            texts.append(text)
        self.assertEqual(texts[0], texts[1])
        code, text, err, credentials = self.invoke(['deliver', '--packet', self.fixture.result['packet_handle'],
            '--connection', 'example', '--request-stdin', '--recipient', 'claude:builder'], self.spec)
        self.assertEqual(code, 0, err)
        self.assertEqual(credentials, 0)
        self.assertEqual(text, texts[0])
        self.assertEqual(self.fixture.backend.searches, 1)

    def test_attach_succeeds_for_organization_evidence_from_a_non_git_directory(self):
        """Organization evidence never depends on a code revision (codex:65a17212478a56416b1c)."""
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        code, out, err, _ = self.invoke(['attach', '--connection', 'example', '--host', 'codex',
            '--request-stdin', '--repo-path', outside.name], self.attach_spec)
        self.assertEqual(code, 0, err)
        self.assertIn('"status": "attached"', out)

    def test_explicit_unavailable_input_requires_fresh_review_and_never_reads_provider(self):
        from code_mower import audit_labeler_lib
        spec = {key: value for key, value in self.attach_spec.items() if key != 'packet'}
        previous = self.fixture.backend.searches
        revisions = []
        for required in (False, True):
            spec['policy'] = {**spec['policy'], 'required': required}
            with mock.patch('code_mower.context_audit.required_for_repo', return_value=False), \
                 mock.patch.object(command, 'attach', side_effect=AssertionError('must not read evidence')):
                code, out, err, _ = self.invoke(['attach', '--unavailable', '--connection', 'example',
                    '--host', 'codex', '--request-stdin'], spec)
            self.assertEqual(code, 0, err)
            metadata = parse(self.comments[-1]['body'])
            self.assertEqual(metadata['required'], required)
            self.assertEqual(metadata['state'], 'required_unavailable' if required else 'optional_unavailable')
            revisions.append(metadata['revision'])
            lane = {'done': 'claude-audit-done', 'blocked': 'claude-audit-blocked'}
            review = {'user': {'login': 'reviewer'}, 'body': 'Head SHA: `' + self.fixture.head + '`\n'
                      '<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->\n'}
            kwargs = {'head_sha': self.fixture.head, 'decision_authorities': ('controller',),
                      'trusted_comment_author': lambda *args: True}
            self.assertEqual(audit_labeler_lib.latest_current_audit_verdict(lane,
                [self.comments[-1], review], **kwargs), '')
            review['body'] += marker(metadata, review=True)
            verdict = audit_labeler_lib.latest_current_audit_verdict(lane,
                [self.comments[-1], review], **kwargs)
            self.assertEqual(verdict, '' if required else 'done')
        self.assertNotEqual(*revisions)
        self.assertEqual(self.fixture.backend.searches, previous)

    def test_unavailable_cannot_downgrade_required_base_or_select_another_connection(self):
        spec = {key: value for key, value in self.attach_spec.items() if key != 'packet'}
        spec['policy'] = {**spec['policy'], 'required': False}
        args = ['attach', '--unavailable', '--connection', 'example', '--host', 'claude', '--request-stdin']
        with mock.patch('code_mower.context_audit.required_for_repo', return_value=True):
            code, out, err, _ = self.invoke(args, spec)
        self.assertEqual(code, 0, err)
        self.assertEqual(parse(self.comments[-1]['body'])['state'], 'required_unavailable')
        before = len(self.comments)
        spec['policy'] = {**spec['policy'], 'connection': 'different'}
        code, out, err, _ = self.invoke(args, spec)
        self.assertEqual(code, 1)
        self.assertEqual(len(self.comments), before)

    def test_control_authority_required_before_publication(self):
        code, out, err, _ = self.invoke(['attach', '--connection', 'example', '--host', 'claude', '--request-stdin'],
                                       self.attach_spec, actor='untrusted')
        self.assertEqual(code, 1)
        self.assertEqual(out, '')
        self.assertEqual(len(self.events), 1)
        self.assertFalse(self.comments)
        self.assertIn('control authority', err)

    def test_uncertain_publication_never_enables_local_delivery(self):
        code, out, err, _ = self.invoke(['attach', '--connection', 'example', '--host', 'claude', '--request-stdin'],
                                       self.attach_spec, fail_publication=True)
        self.assertEqual(code, 1)
        self.assertEqual(out, '')
        self.assertNotIn('private remote detail', err)
        current = parse(self.comments[0]['body'])
        with self.assertRaises(ContextError):
            read_binding(self.fixture.store, current['revision'])
        code, out, _, _ = self.invoke(['deliver', '--revision', current['revision'], '--recipient', 'claude:reviewer'])
        self.assertEqual(code, 1)
        self.assertEqual(out, '')

    def test_changed_input_and_missing_feedback_never_expose_evidence(self):
        current = self.fixture.attach()
        self.comments.append({'user': {'login': 'controller'}, 'body': INPUT_HEADER + '\n\n' + marker(current)})
        code, out, _, _ = self.invoke(['feedback', '--revision', current['revision'], '--recipient', 'codex:builder', '--reviewer', 'claude'])
        self.assertEqual((code, out), (1, ''))
        self.comments[0]['body'] = INPUT_HEADER + '\n\n' + marker({**current, 'revision': 'c' * 32})
        code, out, _, _ = self.invoke(['deliver', '--revision', current['revision'], '--recipient', 'codex:builder'])
        self.assertEqual((code, out), (1, ''))

    def test_revision_cannot_silently_ignore_a_different_explicit_connection(self):
        current = self.fixture.attach()
        self.comments.append({'user': {'login': 'controller'}, 'body': INPUT_HEADER + '\n\n' + marker(current)})
        code, out, _, credentials = self.invoke(['deliver', '--revision', current['revision'],
            '--connection', 'second', '--recipient', 'codex:builder'])
        self.assertEqual((code, out, credentials), (1, '', 0))


@unittest.skipUnless(os.name == 'posix', 'private store requires POSIX')
class GraphContextCommandTests(unittest.TestCase):
    """Standalone attached replay must bind repository evidence to the actual
    consuming checkout named by ``--repo-path``, never to the remote PR head
    alone (codex:b7f5dbb1412eb89a3797)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repository = graph_fixtures.make_repository(root)
        private = root / 'private'
        private.mkdir(mode=0o700)
        self.manifest = lifecycle.build_graph(
            self.repository, pin=graph_fixtures.PIN,
            indexer=graph_fixtures.indexer(graph_fixtures.graph_document()), root=private,
        )
        self.store = ContextStore(private, vault=MemoryVault())
        graph_connection.connect(self.store, 'local-graph', {
            'repository_root': str(self.repository), 'repositories': ['owner/repo'],
            'recipients': GRAPH_RECIPIENTS,
        })
        self.head = self.manifest.commit
        self.comments = []

    def invoke(self, args, spec=None, *, actor='controller', remote_head=None):
        def github(method, path, **kwargs):
            if path == '/user':
                return {'login': actor}
            return {}
        def publish(repo, pr, body, **kwargs):
            self.comments.append({'user': {'login': actor}, 'body': body})
            return {'id': 123}
        with ExitStack() as stack:
            stdout = stack.enter_context(redirect_stdout(io.StringIO()))
            stderr = stack.enter_context(redirect_stderr(io.StringIO()))
            stack.enter_context(mock.patch.object(command, 'ContextStore', return_value=self.store))
            stack.enter_context(mock.patch.object(command, '_decision_authorities_for_repo', return_value=('controller',)))
            stack.enter_context(mock.patch.object(command, '_github', return_value='test-authorization'))
            stack.enter_context(mock.patch.object(command, '_gh_request', side_effect=github))
            stack.enter_context(mock.patch.object(command, 'post_pr_comment', side_effect=publish))
            stack.enter_context(mock.patch.object(command, 'fetch_pull_request',
                return_value={'head': {'sha': remote_head if remote_head is not None else self.head}}))
            stack.enter_context(mock.patch.object(command, 'fetch_issue_comments', return_value=self.comments))
            stack.enter_context(mock.patch.object(command.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(json.dumps(spec).encode()))))
            code = command.context_main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def _attach_spec(self, pr=7):
        packet_spec = {'repository': 'owner/repo', 'work_item': 'WORK-1', 'recipient': 'codex:orchestrator',
                       'query': 'parse_config', 'source': 'impact', 'policy': GRAPH_POLICY}
        result = context_packets.fetch(self.store, 'local-graph', packet_spec, revision=self.head)
        return {'repository': 'owner/repo', 'work_item': 'WORK-1', 'pr': pr, 'policy': GRAPH_POLICY,
                'packet': result['packet_handle']}

    def attach(self, *, repo_path=None, remote_head=None):
        spec = self._attach_spec()
        code, out, err = self.invoke(
            ['attach', '--connection', 'local-graph', '--host', 'codex', '--request-stdin',
             '--repo-path', str(repo_path if repo_path is not None else self.repository)],
            spec, remote_head=remote_head)
        self.assertEqual(code, 0, err)
        return json.loads(out)['revision']

    def test_attachment_succeeds_when_the_checkout_matches_the_pr_head(self):
        revision = self.attach()
        self.assertTrue(revision)
        self.assertEqual(len(self.comments), 1)

    def test_attachment_refuses_a_checkout_that_has_moved_before_publication(self):
        """Checkout B must not enable a binding for a PR still reporting head A."""
        spec = self._attach_spec()
        graph_fixtures.git(self.repository, 'commit', '--allow-empty', '-q', '-m', 'checkout moved to B')
        code, out, err = self.invoke(
            ['attach', '--connection', 'local-graph', '--host', 'codex', '--request-stdin',
             '--repo-path', str(self.repository)], spec)
        self.assertEqual((code, out), (1, ''))
        self.assertEqual(self.comments, [])

    def test_attachment_refuses_a_non_git_directory_before_publication(self):
        spec = self._attach_spec()
        outside = self.repository.parent / 'not-a-checkout'
        outside.mkdir()
        code, out, err = self.invoke(
            ['attach', '--connection', 'local-graph', '--host', 'codex', '--request-stdin',
             '--repo-path', str(outside)], spec)
        self.assertEqual((code, out), (1, ''))
        self.assertEqual(self.comments, [])

    def test_attachment_refuses_a_pull_request_head_that_differs_from_the_packet_even_when_the_checkout_matches(self):
        """Packet A versus PR B is refused even though the consuming checkout is A."""
        spec = self._attach_spec()
        code, out, err = self.invoke(
            ['attach', '--connection', 'local-graph', '--host', 'codex', '--request-stdin',
             '--repo-path', str(self.repository)], spec, remote_head='b' * 40)
        self.assertEqual((code, out), (1, ''))
        self.assertEqual(self.comments, [])

    def test_replay_succeeds_from_the_actual_consuming_checkout(self):
        revision = self.attach()
        code, out, err = self.invoke(['deliver', '--revision', revision, '--recipient', 'codex:builder',
            '--repo-path', str(self.repository)])
        self.assertEqual(code, 0, err)
        self.assertIn('Private evidence', out)

    def test_replay_refuses_a_checkout_that_moved_off_the_attachment_head(self):
        """Checkout B must not receive evidence bound to checkout A's head."""
        revision = self.attach()
        graph_fixtures.git(self.repository, 'commit', '--allow-empty', '-q', '-m', 'checkout moved to B')
        code, out, err = self.invoke(['deliver', '--revision', revision, '--recipient', 'codex:builder',
            '--repo-path', str(self.repository)])
        self.assertEqual((code, out), (1, ''))

    def test_replay_refuses_a_non_git_directory(self):
        revision = self.attach()
        outside = self.repository.parent / 'not-a-checkout'
        outside.mkdir()
        code, out, err = self.invoke(['deliver', '--revision', revision, '--recipient', 'codex:builder',
            '--repo-path', str(outside)])
        self.assertEqual((code, out), (1, ''))


class ContextWorkOrderTests(unittest.TestCase):
    def test_work_order_tracks_only_opaque_packet_and_does_not_expand_cloud_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'work-order.md'
            result = context_work_order.draft_work_order(title='Bounded fix', source_text='Fix one regression.',
                repo='owner/repo', role_lenses=['qa'], review_lanes=['claude-audit'], output=output,
                context_packet='a' * 32)
            self.assertEqual(result['context_packet'], 'a' * 32)
            self.assertIn('context deliver', output.read_text())
            self.assertIn('a' * 32, output.read_text())
            event = json.loads(Path(result['cloud_event_path']).read_text())
            self.assertNotIn('context_packet', json.dumps(event))
            invalid = Path(tmp) / 'invalid.md'
            with self.assertRaises(ContextError):
                context_work_order.draft_work_order(title='Bounded fix', source_text='Fix one regression.',
                    repo='owner/repo', role_lenses=['qa'], review_lanes=['claude-audit'], output=invalid,
                    context_packet='../private-packet.json')
            self.assertFalse(invalid.exists())
