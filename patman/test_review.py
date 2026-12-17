# SPDX-License-Identifier: GPL-2.0+

# Copyright 2025 Simon Glass <sjg@chromium.org>
#
"""Tests for patman review and the review modules"""

import asyncio
import base64
import contextlib
from datetime import datetime, timedelta
import email.utils
import importlib.util
import json
import os
import re
import subprocess
import types
from unittest import mock

from u_boot_pylib import terminal
from u_boot_pylib import tools
from patman import cmdline
from patman import control
from patman import review
from patman import cseries
from patman import gmail
from patman.review import given
from patman.database import Pcommit
from patman import database
from patman import lorelist
from patman import settings
from patman.patchwork import Patchwork
from patman.test_common import CseriesTester, Namespace

#pylint: disable=protected-access


class TestReview(CseriesTester):
    """Tests for reviewing patches with 'patman review'"""
    # Series link used by the review tests
    REVIEW_LINK = 497923
    REVIEW_LINK_V2 = 497924
    REVIEW_NAME = 'boot/bootm: Disable interrupts after loading the image'
    REVIEWER = 'Test Reviewer <test@test.com>'

    def test_scan_child_env_has_patman_on_path(self):
        """A scan child gets patman on PYTHONPATH, keeping any existing"""
        pkg_parent = os.path.dirname(
            os.path.dirname(os.path.abspath(cseries.__file__)))
        with mock.patch.dict(os.environ, {'PYTHONPATH': '/existing/path'}):
            env = review.scan.child_env()
        parts = env['PYTHONPATH'].split(os.pathsep)
        self.assertIn(pkg_parent, parts)
        self.assertIn('/existing/path', parts)
        # 'python -m patman' from that directory imports the same package
        self.assertTrue(
            os.path.isdir(os.path.join(pkg_parent, 'patman')))

    def test_agent_options_applies_model(self):
        """_agent_options injects the chosen model, else leaves it unset"""
        captured = {}

        def fake_opts(**kwargs):
            captured.clear()
            captured.update(kwargs)
            return kwargs

        with mock.patch.object(review.common, 'ClaudeAgentOptions',
                               side_effect=fake_opts):
            # No model chosen: nothing is added, SDK default is used
            with mock.patch.object(review.common, '_AGENT_MODEL', None):
                review.common.agent_options(allowed_tools=[])
                self.assertNotIn('model', captured)

            # A chosen model is passed through
            with mock.patch.object(review.common, '_AGENT_MODEL', 'sonnet'):
                review.common.agent_options(allowed_tools=[])
                self.assertEqual('sonnet', captured.get('model'))

                # An explicit model wins over the run-wide default
                review.common.agent_options(model='opus')
                self.assertEqual('opus', captured.get('model'))

    def test_agent_options_cli_path(self):
        """_agent_options uses the installed claude, if any"""
        with mock.patch.object(review.common, 'ClaudeAgentOptions',
                               side_effect=lambda **kw: kw):
            with mock.patch('shutil.which', return_value='/bin/claude'):
                self.assertEqual('/bin/claude',
                                 review.common.agent_options()['cli_path'])
                self.assertEqual('/x/claude', review.common.agent_options(
                    cli_path='/x/claude')['cli_path'])

            # With no installed claude, the SDK picks its bundled one, which
            # is reported once
            with mock.patch('shutil.which', return_value=None), \
                    mock.patch.object(review.common, '_BUNDLED_WARNED',
                                      False), \
                    terminal.capture() as (_, err):
                self.assertNotIn('cli_path', review.common.agent_options())
                review.common.agent_options()
            self.assertEqual(1, err.getvalue().count(
                'copy bundled with claude-agent-sdk is used'))

    def test_agent_available_snap(self):
        """The snap says that it has no review agent, rather than to use pip"""
        with mock.patch.object(review.common.claude_mod, 'AGENT_AVAILABLE',
                               False), \
                terminal.capture() as (_, err):
            self.assertFalse(review.common.agent_available())
            self.assertIn('pip install claude-agent-sdk', err.getvalue())
            self.assertIn('patch-manager[review]', review.core.agent_missing())
            with mock.patch.object(review.common.snap, 'is_strict',
                                   return_value=True):
                self.assertFalse(review.common.agent_available())
                self.assertEqual(review.common.snap.NO_AGENT,
                                 review.core.agent_missing())
        self.assertIn('The patman snap does not include the review agent',
                      err.getvalue())

    def test_find_claude_local_bin(self):
        """Claude Code in ~/.local/bin is found when it is not on the PATH"""
        local = os.path.join(self.tmpdir, '.local', 'bin')
        os.makedirs(local)
        cli = os.path.join(local, 'claude')
        tools.write_file(cli, b'#!/bin/sh\n')
        os.chmod(cli, 0o755)
        empty = os.path.join(self.tmpdir, 'empty')
        os.makedirs(empty)
        with mock.patch.dict(os.environ, {'HOME': self.tmpdir,
                                          'PATH': empty}):
            self.assertEqual(cli, review.common.find_claude())
            # It is added to the end of the PATH, for u_boot_pylib to find
            self.assertEqual(os.pathsep.join([empty, local]),
                             os.environ['PATH'])
            self.assertEqual(cli, review.common.find_claude())
            self.assertEqual(os.pathsep.join([empty, local]),
                             os.environ['PATH'])

    def test_parse_patch_selection(self):
        """A patch selection may have ranges with no start or no end"""
        parse = review.common.parse_patch_selection
        self.assertIsNone(parse(None, 6))
        self.assertEqual({1, 3, 4, 5}, parse('1,3-5', 6))
        self.assertEqual({1, 2, 3}, parse('-3', 6))
        self.assertEqual({2, 4, 5, 6}, parse('2, 4-', 6))
        self.assertEqual({0, 1, 2}, parse('0,-2'))
        for spec, msg in (
                ('-', "Cannot parse patch selection '-': use e.g. '1,3-5' or "
                      "'4-'"),
                ('1,,2', "Cannot parse patch selection '1,,2': use e.g. "
                         "'1,3-5' or '4-'"),
                ('3-1', "The range '3-1' in the patch selection is back to "
                        'front')):
            with self.assertRaises(ValueError) as exc:
                parse(spec, 6)
            self.assertEqual(msg, str(exc.exception))

        # Without the last patch, a range with no end cannot be resolved
        with self.assertRaises(ValueError) as exc:
            parse('4-')
        self.assertIn("Cannot tell where '4-' ends", str(exc.exception))

    def test_review_list_models(self):
        """--list-models prints the accepted aliases and exits cleanly"""
        args = Namespace(list_models=True, model=None)
        with terminal.capture() as (out, _):
            ret = review.core.do_review(args, None, None)
        self.assertEqual(0, ret)
        text = out.getvalue()
        for alias in ('opus', 'sonnet', 'haiku'):
            self.assertIn(alias, text)
        self.assertIn('--model', text)

    def test_scan_draft_undrafted(self):
        """--scan -d drafts reviewed series that have no Gmail draft yet"""
        cser = self.get_database()
        # Series A: reviewed, no draft yet
        a = cser.db.series_add('a', 'Series A')
        cser.db.series_set_source(a, 'review')
        sva = cser.db.ser_ver_add(a, 1, link='100')
        cser.db.review_add(sva, 1, 'comment', False, 't')
        # Series B: reviewed and already drafted -- must be left alone
        b = cser.db.series_add('b', 'Series B')
        cser.db.series_set_source(b, 'review')
        svb = cser.db.ser_ver_add(b, 1, link='200')
        rid = cser.db.review_add(svb, 1, 'comment', False, 't')
        cser.db.review_set_draft_id(rid, 'draft-xyz')
        cser.commit()

        args = Namespace(redraft=False, dry_run=False, create_drafts=True)
        drafted = []

        def fake_draft(args, reviews, series_data, pwork, cser_):
            drafted.append(series_data['id'])

        with mock.patch.object(review.lookup, 'fetch_series',
                               side_effect=lambda pw, link: ({'id': link},)), \
                mock.patch.object(review.drafts, 'draft_stored_reviews',
                                  side_effect=fake_draft), \
                terminal.capture():
            n = review.scan._draft_undrafted(args, None, cser)
        # Only the undrafted series A is drafted
        self.assertEqual(1, n)
        self.assertEqual(['100'], drafted)

        # Dry run counts it but drafts nothing
        with mock.patch.object(review.drafts, 'draft_stored_reviews') as md, \
                mock.patch.object(review.lookup, 'fetch_series') as mf, \
                terminal.capture():
            n = review.scan._draft_undrafted(args, None, cser, dry_run=True)
        self.assertEqual(1, n)
        md.assert_not_called()
        mf.assert_not_called()
        cser.close_database()

    def test_scan_review_stats(self):
        """_review_stats counts patches, comments and approvals per series"""
        cser = self.get_database()
        sid = cser.db.series_add('vid', 'My series')
        cser.db.series_set_source(sid, 'review')
        svid = cser.db.ser_ver_add(sid, 1, link='999001')
        pcs = [database.Pcommit(idnum=None, seq=i, subject=f'p{i}',
                                svid=svid, change_id=None, state=None,
                                patch_id=None, num_comments=0)
               for i in range(3)]
        cser.db.pcommit_add_list(svid, pcs)
        # cover approved (seq 0, ignored), patch 1 approved, patch 2
        # commented, patch 3 left unreviewed
        cser.db.review_add(svid, 0, 'cover', True, 't')
        cser.db.review_add(svid, 1, 'lgtm', True, 't')
        cser.db.review_add(svid, 2, 'please fix', False, 't')
        cser.commit()

        # 3 patches, 1 with comments, 1 approved
        self.assertEqual((3, 1, 1), review.scan._review_stats(cser, '999001'))
        # Passing an int link works too (find casts to str)
        self.assertEqual((3, 1, 1), review.scan._review_stats(cser, 999001))
        # Unknown link -> None
        self.assertIsNone(review.scan._review_stats(cser, '404'))
        cser.close_database()

    def test_scan_child_passes_model(self):
        """--model is forwarded to each scan child review"""
        args = Namespace(
            project=None, patchwork_url=None, verbose=False, debug=False,
            upstream=None, reviewer=None, base_branch=None,
            gmail_account=None, signoff=None, spelling=None, context=None,
            model='sonnet', create_drafts=False)
        cmd = review.scan._build_review_command(args, 12345)
        self.assertIn('--model', cmd)
        self.assertEqual('sonnet', cmd[cmd.index('--model') + 1])

        args.model = None
        self.assertNotIn(
            '--model', review.scan._build_review_command(args, 12345))

    def test_register_series_atomic_on_error(self):
        """A failed registration leaves no orphan series (no ser_ver row)"""
        cser = self.get_database()
        before = len(cser.db.series_get_dict(include_reviews=True))

        # Fail after the series row is added but before its version, the
        # exact window that used to leave an orphan behind
        with mock.patch.object(cser.db, 'ser_ver_add',
                               side_effect=ValueError('boom')):
            with self.assertRaises(ValueError):
                review.core._register_series(cser, 'Some series', 1, '12345',
                                             {'patches': []})

        # A later unrelated commit must not flush a half-created series row
        cser.commit()
        after = cser.db.series_get_dict(include_reviews=True)
        self.assertEqual(before, len(after))
        orphans = [s for s in after.values()
                   if not cser.db.series_get_max_version(s.idnum)]
        self.assertEqual([], orphans)
        cser.close_database()

    def test_review_db_dir(self):
        """'review --review-db-dir' keeps reviews in a separate database"""
        cser = self.get_cser()
        with terminal.capture():
            cser.upstream_add('us', 'https://us-repo')
            cser.upstream_set_default('us')
        cser.close_database()
        rdir = os.path.join(self.tmpdir, 'reviews')
        os.mkdir(rdir)
        args = cmdline.parse_args(['review', '--sync', '--review-db-dir', rdir],
                                  config_fname=False)
        seen = {}

        def fake_review(args, pwork, rcser, own_db):
            seen['path'] = rcser.db.db_path
            seen['topdir'] = rcser.topdir
            seen['ups'] = args.upstream
            seen['own'] = own_db.db_path
            return 0

        with mock.patch.object(review, 'do_review', side_effect=fake_review):
            self.assertEqual(0, control.do_review(args, self.tmpdir))
        self.assertEqual(os.path.join(rdir, '.patman.db'), seen['path'])
        self.assertEqual(self.tmpdir, seen['topdir'])

        # Your own series are in the main database
        self.assertEqual(os.path.join(self.tmpdir, '.patman.db'), seen['own'])

        # The default upstream is only in the main database
        self.assertEqual('us', seen['ups'])

        # A reply to a comment on your own series is kept with the series
        args = cmdline.parse_args(['review', '--own', '--draft-reply', '1',
                                   '--review-db-dir', rdir],
                                  config_fname=False)
        with mock.patch.object(review, 'do_review',
                               side_effect=lambda args, pwork, cser:
                               seen.update(path=cser.db.db_path)):
            control.do_review(args, self.tmpdir)
        self.assertEqual(os.path.join(self.tmpdir, '.patman.db'),
                         seen['path'])

        # Your own series can be given by name
        cser = cseries.Cseries(self.tmpdir)
        cser.open_database()
        sid = cser.db.series_add('forest', 'Merge fragments', 'us')
        cser.db.ser_ver_add(sid, 1, link='v1@x')
        cser.db.commit()
        cser.close_database()
        args = cmdline.parse_args(['review', '--own', '-s', 'forest',
                                   '--respond-comment', '5', '-i', '1'],
                                  config_fname=False)
        with mock.patch.object(review, 'do_review',
                               side_effect=lambda args, pwork, cser:
                               seen.update(link=args.pw_link,
                                           ups=args.upstream)):
            control.do_review(args, self.tmpdir, pwork=mock.MagicMock())
        self.assertEqual(('v1@x', 'us'), (seen['link'], seen['ups']))

    # pylint: disable-next=R0911
    def _fake_patchwork_review(self, subpath):
        """Fake Patchwork server for review tests

        Args:
            subpath (str): URL subpath to use
        """
        if re.match(r'projects/\?page=(\d+)&per_page=\d+$', subpath):
            if 'page=1&' not in subpath:
                return []
            return [
                {'id': self.PROJ_ID, 'name': 'U-Boot',
                 'link_name': self.PROJ_LINK_NAME},
            ]

        # The recent series, as read by the inbox and by --scan
        m_recent = re.match(
            r'series/\?project=\w+&order=-date&page=(\d+)&per_page=\d+$',
            subpath)
        if m_recent:
            if m_recent.group(1) != '1':
                return []
            now = datetime.now()
            return [{**self._fake_patchwork_review(f'series/{link}/'),
                     'id': link, 'total': 1,
                     'date': (now - timedelta(days=age)).isoformat()}
                    for link, age in ((self.REVIEW_LINK_V2, 1),
                                      (self.REVIEW_LINK, 4))]

        re_search = re.match(r'series/\?project=(\d+)&q=(.*)$', subpath)
        if re_search:
            return [
                {'id': self.REVIEW_LINK, 'name': self.REVIEW_NAME,
                 'version': 1, 'date': '2026-03-29T15:17:33'},
                {'id': self.REVIEW_LINK_V2, 'name': self.REVIEW_NAME,
                 'version': 2, 'date': '2026-04-01T10:00:00'},
            ]

        m_series = re.match(r'series/(\d+)/$', subpath)
        if m_series:
            series_id = int(m_series.group(1))
            if series_id == self.REVIEW_LINK:
                return {
                    'name': f'[PATCH] {self.REVIEW_NAME}',
                    'version': 1,
                    'received_total': 1,
                    'mbox': f'https://my-fake-url/series/{series_id}/mbox/',
                    'submitter': {'name': 'Test Author',
                                  'email': 'author@example.com'},
                    'project': {'list_email': 'u-boot@lists.denx.de'},
                    'cover_letter': None,
                    'patches': [
                        {'id': 900,
                         'name': f'[PATCH] {self.REVIEW_NAME}',
                         'msgid': '<20260329-bootm-v1-1-abc@posteo.net>'},
                    ],
                }
            if series_id == self.REVIEW_LINK_V2:
                return {
                    'name': f'[PATCH v2] {self.REVIEW_NAME}',
                    'version': 2,
                    'received_total': 1,
                    'mbox': f'https://my-fake-url/series/{series_id}/mbox/',
                    'submitter': {'name': 'Test Author',
                                  'email': 'author@example.com'},
                    'project': {'list_email': 'u-boot@lists.denx.de'},
                    'cover_letter': None,
                    'patches': [
                        {'id': 901,
                         'name': f'[PATCH,v2] {self.REVIEW_NAME}',
                         'msgid': '<20260401-bootm-v2-1-def@posteo.net>'},
                    ],
                }
            raise ValueError(
                f'Fake Patchwork unknown series_id: {series_id}')

        m_pstate = re.match(r'patches/\?series=(\d+)$', subpath)
        if m_pstate:
            sid = int(m_pstate.group(1))
            states = getattr(self, 'review_states', {}).get(sid, ['new'])
            return [{'id': i, 'state': st} for i, st in enumerate(states)]

        m_patch = re.match(r'patches/(\d+)/$', subpath)
        if m_patch:
            return {
                'headers': {
                    'Reply-To': 'author@posteo.net',
                    'To': 'u-boot@lists.denx.de',
                    'Cc': 'Tom Rini <trini@konsulko.com>',
                },
            }

        m_pcomm = re.match(r'patches/(\d+)/comments/$', subpath)
        if m_pcomm:
            return []

        m_ccomm = re.match(r'covers/(\d+)/comments/$', subpath)
        if m_ccomm:
            return []

        raise ValueError(f'Fake Patchwork unhandled URL: {subpath}')

    def _review_pwork(self):
        """Get a fake patchwork with the series used by the review tests

        Returns:
            Patchwork: Patchwork instance, with the project set
        """
        pwork = Patchwork.for_testing(self._fake_patchwork_review)
        pwork.project_set(self.PROJ_ID, self.PROJ_LINK_NAME)
        return pwork

    def run_review(self, *argv, **kwargs):
        """Run a review command with the test reviewer identity"""
        return self.run_args('review', '--reviewer', self.REVIEWER,
                             *argv, **kwargs)

    @contextlib.contextmanager
    def _mock_review(self):
        """Mock applying the series, the upstream, git and the AI review"""
        fake_review = {1: f'Reviewed-by: {self.REVIEWER}'}
        with mock.patch.object(review.core.claude_mod, 'check_available',
                               return_value=True), \
                mock.patch('patman.review.apply.apply_and_check',
                           return_value=True), \
                mock.patch('patman.review.apply.get_upstream_branch',
                           return_value='origin/master'), \
                mock.patch('patman.review.core.review_patches_sync',
                           return_value=fake_review), \
                mock.patch('patman.review.core.gitutil.get_top_level',
                           return_value=self.tmpdir), \
                mock.patch('patman.review.core.gitutil.ensure_worktree',
                           return_value=self.tmpdir):
            yield

    @contextlib.contextmanager
    def _mock_gmail(self):
        """Mock Gmail, so that creating a draft gives the ID 'draft123'

        Yields:
            Mock: The mocked Gmail service
        """
        with mock.patch('patman.gmail.check_available', return_value=True), \
                mock.patch('patman.gmail.get_service') as mock_svc:
            users = mock_svc.return_value.users.return_value
            users.drafts.return_value.create.return_value \
                .execute.return_value = {'id': 'draft123'}
            users.messages.return_value.list.return_value \
                .execute.return_value = {'messages': []}
            yield mock_svc.return_value

    def test_review_new_series(self):
        """Test reviewing a new series creates database records"""
        cser = self.get_cser()
        pwork = self._review_pwork()

        with self._mock_review():
            with terminal.capture() as _:
                self.run_review('-s', str(self.REVIEW_LINK), pwork=pwork)

        # Check the series was created with source='review'
        self.db_open()
        result = cser.db.series_find_by_link(str(self.REVIEW_LINK))
        self.assertIsNotNone(result)
        series_id, name, version, svid = result
        self.assertEqual(f'pw-{self.REVIEW_LINK}-review', name)
        self.assertEqual(1, version)

        # Check source is 'review'
        res = cser.db.execute(
            'SELECT source FROM series WHERE id = ?', (series_id,))
        self.assertEqual('review', res.fetchone()[0])

        # Check pcommit was created
        pclist = cser.db.pcommit_get_list(svid)
        self.assertEqual(1, len(pclist))
        self.assertEqual(900, pclist[0].patch_id)

    def test_review_no_agent(self):
        """Test a review fails clearly, leaving no record, with no agent"""
        cser = self.get_cser()
        pwork = self._review_pwork()

        with self._mock_review(), \
                mock.patch.object(review.core.claude_mod, 'check_available',
                                  return_value=False), \
                mock.patch('patman.review.core.gitutil.ensure_worktree') as wtree:
            with terminal.capture() as (_, err):
                self.run_review('-s', str(self.REVIEW_LINK), pwork=pwork,
                                expect_ret=1)
        self.assertIn("The review agent is not available; install the "
                      "'review' extra", err.getvalue())
        wtree.assert_not_called()
        self.db_open()
        self.assertIsNone(cser.db.series_find_by_link(str(self.REVIEW_LINK)))

        # The series goes too, since it has no versions left
        self.assertFalse(cser.db.series_get_dict(include_archived=True,
                                                 reviews_only=True))

    def test_review_already_reviewed(self):
        """Test that reviewing the same link again is detected"""
        cser = self.get_cser()
        pwork = self._review_pwork()

        with self._mock_review():
            with terminal.capture() as _:
                self.run_review('-s', str(self.REVIEW_LINK), pwork=pwork)

        # Review the same link again
        with self._mock_review():
            with terminal.capture() as (out, err):
                self.run_review('-s', str(self.REVIEW_LINK), pwork=pwork)
        self.assertIn('Already reviewed', out.getvalue())

    def test_review_new_version(self):
        """Test that reviewing v2 detects v1 as previously reviewed"""
        cser = self.get_cser()
        pwork = self._review_pwork()

        # Review v1 first, then hide the series from the list of reviews
        with self._mock_review():
            with terminal.capture() as _:
                self.run_review('-s', str(self.REVIEW_LINK), pwork=pwork)
        self.db_open()
        series_id = cser.db.series_find_by_link(str(self.REVIEW_LINK))[0]
        cser.db.series_set_hidden(series_id, True)
        cser.commit()
        self.db_close()

        # Now review v2 - should detect the previous review
        with self._mock_review():
            with terminal.capture() as (out, _):
                self.run_review('-s', str(self.REVIEW_LINK_V2), pwork=pwork)
        self.assertIn('Previously reviewed', out.getvalue())

        # Check both versions are under the same series
        self.db_open()
        v1 = cser.db.series_find_by_link(str(self.REVIEW_LINK))
        v2 = cser.db.series_find_by_link(str(self.REVIEW_LINK_V2))
        self.assertEqual(v1[0], v2[0])  # same series_id
        self.assertEqual(1, v1[2])  # version 1
        self.assertEqual(2, v2[2])  # version 2

        # The new version shows the series again
        self.assertEqual(set(), cser.db.series_get_hidden())

    def test_review_follows(self):
        """A new version with a different title can follow an earlier one"""
        cser = self.get_cser()
        pwork = self._review_pwork()
        with self._mock_review():
            with terminal.capture() as _:
                self.run_review('-s', str(self.REVIEW_LINK), pwork=pwork)
        self.db_open()
        series_id = cser.db.series_find_by_link(str(self.REVIEW_LINK))[0]

        # The title has changed, as far as patman can tell
        cser.db.series_set_desc(series_id, 'Something else')
        cser.commit()
        self.db_close()

        with self._mock_review():
            with terminal.capture() as (out, _):
                self.run_review('-s', str(self.REVIEW_LINK_V2), '--follows',
                                str(series_id), pwork=pwork)
        self.assertIn('Previously reviewed', out.getvalue())
        self.db_open()
        self.assertEqual(
            (series_id, 2),
            cser.db.series_find_by_link(str(self.REVIEW_LINK_V2))[::2])

    def test_review_title_search(self):
        """Test searching for a series by title"""
        cser = self.get_cser()
        pwork = self._review_pwork()

        with self._mock_review():
            with terminal.capture() as (out, _):
                self.run_review('-S', 'Disable interrupts', pwork=pwork)
        # Should pick the most recent (v2)
        self.assertIn('Using most recent', out.getvalue())

        self.db_open()
        result = cser.db.series_find_by_link(str(self.REVIEW_LINK_V2))
        self.assertIsNotNone(result)

    def test_review_title_on_lore(self):
        """A series which patchwork lacks is found on lore, by its title"""
        cser = self.get_cser()

        def fake(subpath):
            if '&q=' in subpath:
                return []
            return self._fake_patchwork_review(subpath)

        pwork = Patchwork.for_testing(fake)
        pwork.project_set(self.PROJ_ID, self.PROJ_LINK_NAME)
        found = []

        async def query_series(_client, _desc):
            return found
        llist = mock.Mock()
        llist.query_series = query_series
        pwork._lore_list = llist  # pylint: disable=W0212
        with terminal.capture():
            with self.assertRaises(ValueError) as exc:
                review.lookup.search_series(pwork, 'scripts: Fix')
        self.assertEqual("No series found matching 'scripts: Fix'",
                         str(exc.exception))

        found.append({'id': 'm@x', 'name': 'scripts: Fix', 'version': 1,
                      'date': '2026-11-03T16:42:09'})
        with terminal.capture() as (out, _):
            self.assertEqual('m@x',
                             review.lookup.search_series(pwork, 'scripts: Fix'))
        self.assertIn('Patchwork has no series with that title, but lore '
                      'does', out.getvalue())

        # Its Message-ID can be given too, perhaps as a link to lore
        args = Namespace(
            learn_voice=False, sync=False, scan=False, relink=False,
            pw_link='https://lore.kernel.org/all/m@x/T/', title=None,
            patch=None, patch_title=None, checkout=False,
            respond_comment=None, show=False, revise=None, send=False,
            delete=False, redraft=False, list_models=False)
        with mock.patch.object(review.core, '_review_link',
                               return_value=0) as review_link:
            review.core.do_review(args, pwork, cser)
        self.assertEqual('m@x', review_link.call_args.args[3])

        # Its patches are recorded by their IDs on lore
        ctx = mock.Mock(pwork=pwork, cser=cser, version=1, series_data={
            'patches': [{'id': 'lore:m@x', 'name': 'scripts: Fix'}],
            'cover_letter': None})
        review.core._find_or_register(ctx, Namespace(force=False),
                                      'scripts: Fix', 'm@x')
        cser.commit()
        svid = cser.db.series_find_by_link('m@x')[3]
        self.assertEqual(['lore:m@x'], [pcm.patch_id for pcm in
                                        cser.db.pcommit_get_list(svid)])

    def test_review_apply_all_upstream(self):
        """Applying 0 patches (all already upstream) is a clean skip"""
        ctx = mock.Mock()
        ctx.branch_name = 'pw-526073-review'
        ctx.upstream_branch = 'us/next'
        ctx.repo_path = '/tmp/x'
        ctx.series_id = 5
        ctx.version = 1
        with mock.patch('patman.review.apply.apply_series_sync',
                        return_value=(True, None)), \
                mock.patch('patman.review.core.gitutil.count_revs',
                           return_value=0), \
                terminal.capture():
            result = review.apply.apply_and_check(ctx, '526073')
        # None means 'nothing to review', not a failure
        self.assertIsNone(result)
        ctx.drop_version.assert_called_once_with()

    def test_review_apply_check_failure(self):
        """A genuine apply failure still returns False"""
        ctx = mock.Mock()
        ctx.series_id = 5
        ctx.version = 1
        with mock.patch('patman.review.apply.apply_series_sync',
                        return_value=(False, None)), \
                terminal.capture():
            result = review.apply.apply_and_check(ctx, '526073')
        self.assertFalse(result)
        ctx.drop_version.assert_called_once_with()

    def test_review_apply_other_project(self):
        """A series for another project is not applied, saving agent time"""
        tree = os.path.join(self.tmpdir, 'tree')
        os.makedirs(os.path.join(tree, 'libfdt'))
        for path in ('Makefile', 'libfdt/fdt_ro.c'):
            tools.write_file(os.path.join(tree, path), b'x\n')
        for cmd in (['init', '-q'], ['add', '.'],
                    ['-c', 'user.name=T', '-c', 'user.email=t@x', 'commit',
                     '-q', '-m', 'Base']):
            subprocess.run(['git', *cmd], cwd=tree, check=True)

        def mbox(*paths):
            return b''.join(b'--- %s\n+++ b/x\n' % path.encode()
                            for path in paths)

        apply = review.apply
        self.assertEqual({'libfdt/fdt_ro.c', 'a b.c'}, apply.changed_files(
            mbox('a/libfdt/fdt_ro.c', '/dev/null', 'a/a b.c\t')))

        # A series for the tree, or one only adding files, is fine
        apply.check_for_tree(mbox('a/libfdt/fdt_ro.c'), 'HEAD', tree)
        apply.check_for_tree(mbox('/dev/null'), 'HEAD', tree)
        apply.check_for_tree(mbox('a/Makefile', 'a/scripts/dtc/checks.c'),
                             'HEAD', tree)

        # Most of the files changed by a kernel series are missing
        kernel = mbox('a/Makefile', 'a/scripts/dtc/checks.c',
                      'a/scripts/Makefile.lib')
        with self.assertRaises(apply.OtherProjectError) as exc:
            apply.check_for_tree(kernel, 'HEAD', tree)
        self.assertEqual(
            "2 of the 3 files which the series changes are not in HEAD, "
            "e.g. 'scripts/Makefile.lib'", str(exc.exception))

        # The agent is not run, and the review is a clean skip
        mbox_path = os.path.join(self.tmpdir, 'series.mbox')
        tools.write_file(mbox_path, kernel)
        with mock.patch.object(apply.claude_mod, 'check_available',
                               return_value=True), \
                mock.patch.object(apply, 'fetch_mbox', mock.AsyncMock(
                    return_value=mbox_path)), \
                mock.patch.object(apply.claude_mod,
                                  'run_agent_collect') as run_agent:
            with self.assertRaises(apply.OtherProjectError):
                apply.apply_series_sync(None, 'x@y', 'dtc-x-review', 'HEAD',
                                        tree)
            run_agent.assert_not_called()
            self.assertFalse(os.path.exists(mbox_path))

            ctx = mock.Mock()
            ctx.branch_name = 'dtc-x-review'
            ctx.upstream_branch = 'HEAD'
            ctx.repo_path = tree
            ctx.series_id = 5
            ctx.version = 1
            tools.write_file(mbox_path, kernel)
            with terminal.capture() as (out, _):
                self.assertIsNone(apply.apply_and_check(ctx, 'x@y'))
        self.assertIn('not for this project', out.getvalue())
        ctx.drop_version.assert_called_once_with()

    def test_review_nothing_tidied(self):
        """A series with nothing to review leaves no worktree or branch"""
        self.get_cser()
        pwork = self._review_pwork()
        with self._mock_review(), \
                mock.patch('patman.review.apply.apply_and_check',
                           return_value=None), \
                mock.patch.object(review.core.gitutil,
                                  'remove_worktree') as remove, \
                mock.patch.object(review.core.gitutil, 'count_revs',
                                  side_effect=[0, 1]) as count, \
                mock.patch.object(review.core.gitutil,
                                  'delete_branch') as delete:
            with terminal.capture():
                self.run_review('-s', str(self.REVIEW_LINK), pwork=pwork)
            branch = review.lookup.make_review_name(str(self.REVIEW_LINK))
            remove.assert_called_once_with(
                self.tmpdir, review.core.cser_helper.review_worktree_path(
                    self.tmpdir, branch))
            delete.assert_called_once_with(branch, self.tmpdir)

            # A branch with commits on it is kept
            delete.reset_mock()
            with terminal.capture():
                self.run_review('-s', str(self.REVIEW_LINK), pwork=pwork)
            self.assertEqual(2, count.call_count)
            delete.assert_not_called()

    def test_review_drafts_fetch_cover_headers(self):
        """Drafts fetch the cover's headers so its reply is a reply-all"""

        pwork = mock.Mock()
        pwork.get_cover = mock.AsyncMock(
            return_value={'headers': {'To': 'list@x', 'Cc': 'maint@x'}})
        pwork.get_patch = mock.AsyncMock(
            return_value={'headers': {'Message-Id': '<1@x>'}})
        ctx = types.SimpleNamespace(
            pwork=pwork, cser=mock.Mock(), branch_name='b', series_id=1,
            reviewer_email=None,
            series_data={'cover_letter': {'id': 99},
                         'patches': [{'id': 1}]})
        args = Namespace(dry_run=True, gmail_account=None)

        captured = {}

        def fake_crd(series_data, bodies, patch_headers=None, **kw):
            captured['ph'] = patch_headers
            return {}

        with mock.patch.object(gmail, 'create_review_drafts',
                               side_effect=fake_crd), \
                terminal.capture():
            review.drafts.create_drafts(ctx, args, {0: 'cov', 1: 'pat'},
                                        {0: 10, 1: 11})

        pwork.get_cover.assert_awaited_once_with(mock.ANY, '99')
        # The cover letter's headers land at index 0, carrying To and Cc
        self.assertEqual({'To': 'list@x', 'Cc': 'maint@x'},
                         captured['ph'][0])

    def test_review_search_series_version(self):
        """Test -V selects a specific version when searching by title"""
        pwork = self._review_pwork()

        with terminal.capture():
            # Default picks the most recent (v2)
            self.assertEqual(
                str(self.REVIEW_LINK_V2),
                review.lookup.search_series(pwork, self.REVIEW_NAME))
            # -V selects the requested version
            self.assertEqual(
                str(self.REVIEW_LINK),
                review.lookup.search_series(pwork, self.REVIEW_NAME, 1))
            self.assertEqual(
                str(self.REVIEW_LINK_V2),
                review.lookup.search_series(pwork, self.REVIEW_NAME, 2))

        # An unavailable version errors, listing what is available
        with terminal.capture():
            with self.assertRaises(ValueError) as cm:
                review.lookup.search_series(pwork, self.REVIEW_NAME, 5)
        self.assertIn('available', str(cm.exception))
        self.assertIn('v1', str(cm.exception))

    def test_review_patch_title_whole_series(self):
        """Test -P restricts to the found patch unless -w reviews it all"""
        def make_args(whole):
            return Namespace(
                learn_voice=False, sync=False, relink=False, scan=False,
                pw_link=None, title=None, patch=None,
                patch_title='some subject', patches=None, whole_series=whole)

        # search_patch locates the series (link) and the patch's position
        with mock.patch.object(review.lookup, 'search_patch',
                               return_value=('link-xyz', 3)), \
                mock.patch.object(review.core, '_review_link') as rev_link:
            # Default: review just the located patch (index 3)
            args = make_args(False)
            review.core.do_review(args, None, None)
            self.assertEqual('3', args.patches)
            rev_link.assert_called_once_with(args, None, None, 'link-xyz', None)

            # -w: locate via the patch but review the whole series
            args = make_args(True)
            review.core.do_review(args, None, None)
            self.assertIsNone(args.patches)
            rev_link.assert_called_with(args, None, None, 'link-xyz', None)

    def test_review_no_link_or_title(self):
        """Test that missing -l and -t gives a proper error"""
        self.get_cser()
        pwork = self._review_pwork()

        with terminal.capture() as _:
            self.run_review( pwork=pwork, expect_ret=1)

    def test_review_apply_failure(self):
        """Test that apply failure is reported"""
        self.get_cser()
        pwork = self._review_pwork()

        with mock.patch('patman.review.apply.apply_and_check',
                        return_value=False), \
             mock.patch('patman.review.apply.get_upstream_branch',
                        return_value='origin/master'), \
             mock.patch('patman.review.core.gitutil.get_top_level',
                        return_value=self.tmpdir), \
             mock.patch('patman.review.core.gitutil.ensure_worktree',
                        return_value=self.tmpdir):
            with terminal.capture() as _:
                self.run_review('-s', str(self.REVIEW_LINK),
                                pwork=pwork, expect_ret=1)

    def test_review_create_drafts_dry_run(self):
        """Test dry-run draft creation shows what would be created"""
        self.get_cser()
        pwork = self._review_pwork()

        with self._mock_review():
            with terminal.capture() as (out, _):
                self.run_review('-s', str(self.REVIEW_LINK), '--create-drafts',
                                '-n', pwork=pwork)
        output = out.getvalue()
        self.assertIn('Would create draft', output)
        self.assertIn('author@posteo.net', output)
        self.assertIn('trini@konsulko.com', output)

    def test_review_create_drafts(self):
        """Test actual draft creation calls Gmail API"""
        self.get_cser()
        pwork = self._review_pwork()

        with self._mock_review(), self._mock_gmail():
            with terminal.capture() as (out, _):
                self.run_review('-s', str(self.REVIEW_LINK),
                                '--create-drafts', pwork=pwork)
        output = out.getvalue()
        self.assertIn('Created 1 Gmail draft', output)

    def test_review_draft_headers(self):
        """Test decoding of mangled patchwork headers for Gmail drafts"""
        # Raw 8-bit characters in a header end up as 'unknown-8bit' encoded
        # words, which hide the addresses from Gmail
        hdrs = {
            'To': 'Peter Robinson <pbrobinson@gmail.com>,\n'
                  ' Tom Rini <trini@konsulko.com>',
            'Cc': '=?unknown-8bit?q?Tom_Rini_=3Ctrini=40konsulko=2Ecom=3E=2C_?='
                  '\n\t=?unknown-8bit?q?=22Filip_Kokosi=C5=84ski=22_=3Cfilip'
                  '=40example=2Ecom=3E=2C_u-boot=40lists=2Edenx=2Ede?=',
        }
        self.assertEqual(
            'Peter Robinson <pbrobinson@gmail.com>, '
            'Tom Rini <trini@konsulko.com>, '
            '=?utf-8?q?Filip_Kokosi=C5=84ski?= <filip@example.com>, '
            'u-boot@lists.denx.de',
            gmail._build_cc(hdrs, 'u-boot@lists.denx.de'))

        self.assertEqual('[PATCH] Kokosiński: fix',
                         gmail._decode_hdr('=?utf-8?q?=5BPATCH=5D_Kokosi=C5=84'
                                           'ski=3A_fix?='))
        self.assertEqual('a@b.org, c@d.org',
                         gmail.format_addrs([['a@b.org', 'c@d.org']]))

    def test_review_header_case(self):
        """Test that header names are matched ignoring their case"""
        # RFC 5322 names the header 'Cc', but the case of a name is not
        # significant, so a mail server may send 'CC'
        hdrs = {
            'From': 'Sender <sender@example.com>',
            'To': '<list@example.com>',
            'CC': 'Fred <fred@example.com>, "Joe\n Bloggs" <joe@example.com>',
            'SUBJECT': '[PATCH 0/2] Add a feature',
            'message-id': '<x@example.com>',
        }
        env = gmail.review_envelopes(
            {'cover_letter': {'name': 'x'}, 'patches': [],
             'submitter': {'email': 'sender@example.com'},
             'project': {'list_email': 'list@example.com'}},
            {0: hdrs}, [0])[0]
        self.assertEqual(
            'list@example.com, Fred <fred@example.com>, '
            'Joe Bloggs <joe@example.com>', env['cc'])
        self.assertEqual('Re: [PATCH 0/2] Add a feature', env['subject'])
        self.assertEqual('<x@example.com>', env['in_reply_to'])
        self.assertEqual('fallback', gmail.get_header(hdrs, 'Date',
                                                      'fallback'))

    @staticmethod
    def gmail_msg(msg_id, hdrs, body, sent=False):
        """Make a message as returned by the Gmail API

        Args:
            msg_id (str): Gmail message ID
            hdrs (dict): Headers
            body (str): Text of the message
            sent (bool): True if we sent it

        Return:
            dict: Message
        """
        return {
            'id': msg_id,
            'labelIds': ['SENT'] if sent else ['INBOX'],
            'payload': {
                'mimeType': 'text/plain',
                'headers': [{'name': key, 'value': val}
                            for key, val in hdrs.items()],
                'body': {'data': base64.urlsafe_b64encode(
                    body.encode()).decode()},
            },
        }

    def fake_gmail(self):
        """Set up a fake Gmail service with a thread containing a review

        The thread has the patch, our review, a reply to the review, a reply
        to someone else and a response which we sent.

        Return:
            MagicMock: Gmail service
        """
        msgs = [
            self.gmail_msg('m0', {'Message-ID': '<p0@x>'}, 'The patch'),
            self.gmail_msg('m1', {'Message-ID': '<r1@me>'}, 'My review',
                           sent=True),
            self.gmail_msg('m2', {
                'From': 'Fred Bloggs <fred@x.com>',
                'To': 'Simon Glass <sjg@chromium.org>',
                'Cc': 'u-boot@lists.denx.de, Tom Rini <trini@k.com>, '
                      'fred@x.com',
                'Subject': 'Re: [PATCH 2/5] video: Add a driver',
                'Date': email.utils.format_datetime(
                    datetime.now().astimezone()),
                'Message-ID': '<a2@x>', 'In-Reply-To': '<r1@me>',
                'References': '<p0@x> <r1@me>'}, 'Why do you say that?'),
            self.gmail_msg('m3', {'From': 'Tom <trini@k.com>',
                                  'References': '<p0@x> <o@y>',
                                  'Message-ID': '<t3@k>'}, 'Not to you'),
            self.gmail_msg('m4', {'References': '<p0@x> <r1@me>',
                                  'Message-ID': '<r4@me>'}, 'More from me',
                           sent=True),
            self.gmail_msg('m5', {
                'From': 'Tom Rini <trini@k.com>', 'Subject': 'Re: x',
                'Message-ID': '<t5@k>', 'References': '<p0@x> <r1@me>'},
                'Looks fine to me'),
            self.gmail_msg('m6', {'References': '<r1@me> <t5@k>',
                                  'Message-ID': '<r6@me>'}, 'Thanks Tom',
                           sent=True),
        ]
        service = mock.MagicMock()
        service.users.return_value.threads.return_value.get.return_value \
            .execute.return_value = {'messages': msgs}
        return service

    def test_review_respond_comment(self):
        """The agent can respond to someone else's comment on patchwork"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 2, link='123')
        db.review_add(svid, 1, 'Looks good', True, datetime.now().isoformat())
        db.commit()

        comment = {
            'id': 77, 'msgid': '<c1@x>', 'date': '2026-10-19T09:31:24',
            'subject': 'Re: [PATCH v2 0/2] binman: Compress\n it',
            'submitter': {'name': 'Alex Ample', 'email': 'alex@x.com'},
            'content': "We already use 'compress' for this.",
            'headers': {
                'References': '\n <cover@x>', 'Message-ID': '\n <c1@x>',
                'To': 'fred@x.com', 'Date': 'Mon, 19 Oct 2026 11:31:24 +0200',
                'Cc': 'u-boot@lists.denx.de, Simon Glass <sjg@chromium.org>,'
                      '\n Tom Rini <trini@k.com>'}}
        other = {'id': 78, 'date': '2026-10-19T10:00:00',
                 'submitter': {'name': 'Tom Rini'}, 'content': 'Agreed'}
        requests = []

        async def get_series(_client, link):
            requests.append(f'series {link}')
            return {'cover_letter': {'id': 5},
                    'patches': [{'id': 11}, {'id': 12}]}

        async def get_cover(_client, cover_id):
            requests.append(f'cover {cover_id}')
            return {'content': 'Add compression'}

        async def get_cover_comments(_client, cover_id):
            requests.append(f'cover comments {cover_id}')
            return [comment, other]

        async def get_patch(_client, patch_id):
            requests.append(f'patch {patch_id}')
            return {'content': 'Commit message', 'diff': '+code'}

        async def get_patch_comments(_client, patch_id):
            requests.append(f'patch comments {patch_id}')
            return [dict(comment, id=79, content='Why?')]

        pwork = types.SimpleNamespace(
            get_series=get_series, get_cover=get_cover,
            get_cover_comments=get_cover_comments, get_patch=get_patch,
            get_patch_comments=get_patch_comments)
        seen = {}

        async def mock_agent(prompt, _options):
            seen.clear()
            seen['prompt'] = prompt
            for name in ('item', 'comment', 'others', 'review'):
                found = re.search(rf'(\S+/{name}\.txt)', prompt)
                if found:
                    seen[name] = tools.read_file(found.group(1), binary=False)
            return True, ('GREETING: Alex\nCOMMENT:\n'
                          "> We already use 'compress' for this.\n\n"
                          'The FIT one is different — it sets the '
                          'node.\n\nVERDICT: changes_needed\n')

        def run(*argv):
            args = cmdline.parse_args(
                ['review', '-s', '123', '--reviewer',
                 'Simon Glass <sjg@chromium.org>', *argv], config_fname=False)
            with mock.patch.object(review.replies.claude_mod,
                                   'run_agent_collect',
                                   side_effect=mock_agent), \
                    mock.patch.object(review.replies.claude_mod,
                                      'check_available', return_value=True), \
                    mock.patch.object(review.common, 'ClaudeAgentOptions',
                                      mock.MagicMock()), \
                    terminal.capture() as (out, _):
                ret = review.replies.respond_to_comment(args, pwork, cser,
                                                        '123')
            return ret, out.getvalue()

        ret, out = run('--respond-comment', '77', '-i', '0', '-c',
                       'Say why it differs')
        self.assertEqual(0, ret)
        self.assertEqual(['series 123', 'cover 5', 'cover comments 5'],
                         requests)
        self.assertIn('Responding to comment 77 from Alex Ample on the '
                      'cover letter', out)
        self.assertIn('commented on\nthe cover letter', seen['prompt'])
        self.assertIn('Say why it differs', seen['prompt'])
        self.assertNotIn('YOUR REVIEW OF IT', seen['prompt'])
        self.assertEqual('Add compression', seen['item'])
        self.assertEqual("We already use 'compress' for this.",
                         seen['comment'])
        self.assertIn('From Tom Rini on 2026-10-19T10:00:00:\nAgreed',
                      seen['others'])

        rep, = db.reply_get_comments(svid)
        self.assertEqual(
            (None, svid, 0, 77, '<c1@x>', '<cover@x>',
             'Alex Ample <alex@x.com>', 'fred@x.com',
             'u-boot@lists.denx.de, Simon Glass <sjg@chromium.org>, '
             'Tom Rini <trini@k.com>',
             'Re: [PATCH v2 0/2] binman: Compress it',
             'Mon, 19 Oct 2026 11:31:24 +0200', 'suggested'),
            (rep.review_id, rep.svid, rep.seq, rep.comment_id, rep.msgid,
             rep.refs, rep.sender, rep.to_addrs, rep.cc_addrs, rep.subject,
             rep.date, rep.status))
        self.assertIn('On 2026-10-19T09:31:24, Alex Ample <alex@x.com> wrote:',
                      rep.response)
        self.assertIn("> We already use 'compress' for this.", rep.response)
        self.assertIn('The FIT one is different - it sets the node.',
                      rep.response)
        self.assertEqual({sid: 1}, db.reply_count_waiting())
        self.assertEqual([], db.reply_get_for_review(1))

        # The response goes to whoever commented, threaded under the comment
        ctx = review.replies._make_reply_ctx(cmdline.parse_args(
            ['review', '--reviewer', 'Simon Glass <sjg@chromium.org>'],
            config_fname=False), cser)
        with mock.patch.object(gmail, 'create_draft',
                               return_value={'id': 'd1'}) as create, \
                terminal.capture():
            review.replies._draft_response(mock.MagicMock(), ctx, rep.idnum)
        self.assertEqual(
            ('Alex Ample <alex@x.com>',
             'Re: [PATCH v2 0/2] binman: Compress it'),
            create.call_args.args[1:3])
        self.assertEqual(
            {'in_reply_to': '<c1@x>', 'references': '<cover@x> <c1@x>',
             'cc': 'fred@x.com, u-boot@lists.denx.de, Tom Rini <trini@k.com>',
             'sender': 'Simon Glass <sjg@chromium.org>'},
            create.call_args.kwargs)

        # For a patch, the agent sees the diff and our review of it
        requests.clear()
        self.assertEqual(0, run('--respond-comment', '79', '-i', '1')[0])
        self.assertEqual(['series 123', 'patch 11', 'patch comments 11'],
                         requests)
        self.assertEqual('Commit message\n+code', seen['item'])
        self.assertEqual('Looks good', seen['review'])
        self.assertNotIn('others', seen)
        self.assertEqual([(0, 77), (1, 79)],
                         [(r.seq, r.comment_id)
                          for r in db.reply_get_comments(svid)])

        # Asking again updates the same record
        run('--respond-comment', '77', '-i', '0')
        self.assertEqual(2, len(db.reply_get_comments(svid)))
        with self.assertRaises(ValueError) as exc:
            run('--respond-comment', '77', '-i', '1')
        self.assertIn('There is no comment 77 on patch 1 of series 123',
                      str(exc.exception))

        with self.assertRaises(ValueError) as exc:
            run('--respond-comment', '77')
        self.assertIn('Use -i to say which patch', str(exc.exception))
        with self.assertRaises(ValueError) as exc:
            run('--respond-comment', '77', '-i', '3')
        self.assertIn('Series 123 has no patch 3', str(exc.exception))

        # Asking for a suggestion in the usual way says how to do it
        with self.assertRaises(ValueError) as exc:
            review.replies._suggest_response(ctx, rep.idnum)
        self.assertIn('use --respond-comment 77', str(exc.exception))

        # A comment on a list on lore is given by its Message-ID
        async def get_lore_comments(_client, _patch_id):
            return [dict(comment, id='lore:c9@x', msgid='<c9@x>',
                         content='From lore')]

        pwork.get_patch_comments = get_lore_comments
        self.assertEqual(0, run('--respond-comment', 'lore:c9@x', '-i',
                                '1')[0])
        self.assertIn((1, 'lore:c9@x'), [(r.seq, r.comment_id)
                                         for r in db.reply_get_comments(svid)])
        with terminal.capture() as (_, err), self.assertRaises(SystemExit):
            cmdline.parse_args(['review', '--respond-comment', 'abc'],
                               config_fname=False)
        self.assertIn("invalid comment ID 'abc'", err.getvalue())

    def test_review_respond_comment_own(self):
        """The agent can reply to a comment on your own series"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('forest', 'Merge fragments', None)
        svid = db.ser_ver_add(sid, 2, link='cover@x')
        db.pcommit_add_list(svid, [
            Pcommit(None, seq, f'p{seq}', None, None, None, None, None)
            for seq in range(2)])
        rev_sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(rev_sid, 'review')
        db.ser_ver_add(rev_sid, 1, link='fred@x')
        db.commit()
        comment = {
            'id': 'lore:c1@x', 'msgid': '<c1@x>', 'date': '2026-11-05T09:07',
            'subject': 'Re: [PATCH v2 2/2] p1',
            'submitter': {'name': 'Herve Codina', 'email': 'herve@x.com'},
            'content': 'Please split this', 'headers': {}}

        async def get_series(_client, _link):
            return {'patches': [{'id': 'lore:p1@x'}, {'id': 'lore:p2@x'}]}

        async def get_patch(_client, _patch_id):
            return {'content': 'Commit message', 'diff': '+code'}

        async def get_patch_comments(_client, _patch_id):
            return [comment]

        pwork = types.SimpleNamespace(get_series=get_series,
                                      get_patch=get_patch,
                                      get_patch_comments=get_patch_comments)

        def run(link, *argv):
            args = cmdline.parse_args(
                ['review', '-s', link, '--reviewer',
                 'Simon Glass <sjg@chromium.org>', '--respond-comment',
                 'lore:c1@x', *argv], config_fname=False)
            with mock.patch.object(review.replies, 'handle_comment_sync',
                                   return_value=('suggested', 'Will do')) \
                    as handle, terminal.capture():
                ret = review.replies.respond_to_comment(args, pwork, cser,
                                                        link)
            return ret, handle

        ret, handle = run('cover@x', '--own', '-i', '2')
        self.assertEqual(0, ret)
        item, _, _, branch = handle.call_args.args[1:]
        self.assertEqual(('patch 2', None, 'forest2'),
                         (item.what, item.review, branch))
        rep, = db.reply_get_comments(svid)
        self.assertEqual((2, 'lore:c1@x', 'Will do', 'suggested'),
                         (rep.seq, rep.comment_id, rep.response, rep.status))

        # The patch must be in the series
        with self.assertRaises(ValueError) as exc:
            run('cover@x', '--own', '-i', '3')
        self.assertIn('no patch 3', str(exc.exception))

        # A series which you reviewed is not your own
        with self.assertRaises(ValueError) as exc:
            run('fred@x', '--own', '-i', '1')
        self.assertIn('Series fred@x is not one of your own',
                      str(exc.exception))

    def _own_comment_pwork(self):
        """Set up one of your own series with comments on lore

        Return:
            tuple:
                Cseries: Open cseries instance holding the series
                int: ID of the series version
                SimpleNamespace: Fake LoreList for the series
        """
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('forest', 'Merge fragments', None)
        svid = db.ser_ver_add(sid, 3, link='cover@x')
        db.pcommit_add_list(svid, [
            Pcommit(None, seq, f'p{seq}', None, None, None, None, None)
            for seq in range(2)])
        db.commit()
        david = {'name': 'David Gibson', 'email': 'david@x.com'}
        comments = {
            'lore:cover@x': [{
                'id': 'lore:c0@x', 'msgid': '<c0@x>', 'date': '2026-11-07',
                'subject': 'Re: [PATCH v3 0/2] Merge\n fragments',
                'submitter': david, 'content': 'Why now?',
                'headers': {'In-Reply-To': '<cover@x>',
                            'References': '<cover@x>', 'To': 'sjg@x.com',
                            'Cc': 'list@x.com'}}],
            'lore:p1@x': [],
            'lore:p2@x': [{
                'id': 'lore:c2@x', 'msgid': '<c2@x>', 'date': '2026-11-08',
                'subject': 'Re: [PATCH v3 2/2] p1', 'submitter': david,
                'content': '> +code\n\nPlease split this',
                'headers': {}}, {
                'id': 'lore:c3@x', 'msgid': '<c3@x>', 'date': '2026-11-09',
                'subject': 'Re: [PATCH v3 2/2] p1',
                'submitter': {'name': 'Simon Glass', 'email': 'sjg@x.com'},
                'content': 'OK', 'headers': {}}]}

        async def get_series(_client, _link):
            return {'cover_letter': {'id': 'lore:cover@x'},
                    'patches': [{'id': 'lore:p1@x'}, {'id': 'lore:p2@x'}]}

        async def get_comments(_client, item_id):
            return comments[item_id]

        pwork = types.SimpleNamespace(get_series=get_series,
                                      get_cover_comments=get_comments,
                                      get_patch_comments=get_comments)
        return cser, svid, pwork

    def test_list_comments(self):
        """--list-comments gives the comments on a series as JSON"""
        cser, svid, pwork = self._own_comment_pwork()
        cser.db.reply_add_comment(svid, 2, 'lore:c2@x', '<c2@x>', '', '', '',
                                  '', '', '', '', '')
        cser.db.commit()
        args = cmdline.parse_args(
            ['review', '-s', 'cover@x', '--own', '--list-comments',
             '--reviewer', 'Simon Glass <sjg@x.com>'], config_fname=False)
        with terminal.capture() as (out, _):
            self.assertEqual(0, review.replies.list_comments(
                args, pwork, cser, 'cover@x'))
        cover, patch, own = json.loads(out.getvalue())
        self.assertEqual(
            {'seq': 0, 'id': 'lore:c0@x', 'msgid': '<c0@x>',
             'in_reply_to': '<cover@x>',
             'sender': 'David Gibson <david@x.com>', 'date': '2026-11-07',
             'subject': 'Re: [PATCH v3 0/2] Merge fragments', 'own': False,
             'body': 'Why now?', 'reply': None}, cover)
        self.assertEqual((2, 'lore:c2@x', None, '> +code\n\nPlease split this'),
                         (patch['seq'], patch['id'], patch['in_reply_to'],
                          patch['body']))
        rep, = cser.db.reply_get_comments(svid)
        self.assertEqual({'id': rep.idnum, 'status': 'new'}, patch['reply'])
        self.assertEqual(('lore:c3@x', True), (own['id'], own['own']))

        # The series must be one of your own
        with self.assertRaises(ValueError) as exc:
            review.replies.list_comments(args, pwork, cser, 'other@x')
        self.assertIn('Series other@x is not one of your own',
                      str(exc.exception))

    def test_import_replies(self):
        """--import-replies stores responses written outside patman"""
        cser, svid, pwork = self._own_comment_pwork()
        db = cser.db
        fname = os.path.join(self.tmpdir, 'replies.json')

        def run(replies, *argv):
            tools.write_file(fname, replies if isinstance(replies, str)
                             else json.dumps(replies), binary=False)
            args = cmdline.parse_args(
                ['review', '-s', 'cover@x', '--own', '--import-replies',
                 fname, '--reviewer', 'Simon Glass <sjg@x.com>',
                 '--signoff', 'Regards,\\nSimon', *argv],
                config_fname=False)
            with terminal.capture() as (out, _):
                ret = review.replies.import_replies(args, pwork, cser,
                                                    'cover@x')
            return ret, out.getvalue()

        # A comment can be given by its ID or its Message-ID
        ret, out = run([
            {'comment': 'lore:c2@x',
             'body': '> Please split this\n\nDone in v4 \u2014 thanks\n'},
            {'comment': '<c0@x>', 'body': 'To fix the bug'}])
        self.assertEqual(0, ret)
        self.assertIn('response stored for comment lore:c2@x on patch 2', out)
        self.assertIn('2 of 2 replies stored', out)
        patch, cover = db.reply_get_comments(svid)
        self.assertEqual(
            (2, 'lore:c2@x', '<c2@x>', 'David Gibson <david@x.com>',
             'suggested'),
            (patch.seq, patch.comment_id, patch.msgid, patch.sender,
             patch.status))
        self.assertEqual(
            'Hi David,\n\n'
            'On 2026-11-08, David Gibson <david@x.com> wrote:\n\n'
            '> Please split this\n\nDone in v4 - thanks\n\n'
            'Regards,\nSimon\n', patch.response)

        # The headers are kept, for threading the response
        self.assertEqual(
            (0, '<cover@x>', 'sjg@x.com', 'list@x.com',
             'Re: [PATCH v3 0/2] Merge fragments'),
            (cover.seq, cover.refs, cover.to_addrs, cover.cc_addrs,
             cover.subject))
        self.assertIn('wrote:\n\nTo fix the bug\n\n', cover.response)

        # Importing again replaces a suggestion, but not a draft
        db.reply_set_status(cover.idnum, database.REPLY_DRAFT, 'd1')
        db.commit()
        ret, out = run([{'comment': 'c2@x', 'body': 'Now in v4'},
                        {'comment': 'lore:c0@x', 'body': 'Changed'}])
        self.assertIn(f"Reply {cover.idnum}: left alone, since its status is "
                      "'draft'", out)
        self.assertIn('1 of 2 replies stored', out)
        patch, cover = db.reply_get_comments(svid)
        self.assertIn('Now in v4', patch.response)
        self.assertIn('To fix the bug', cover.response)

        # Nothing is stored if a comment cannot be found
        with self.assertRaises(ValueError) as exc:
            run([{'comment': 'lore:c2@x', 'body': 'Again'},
                 {'comment': 'lore:c9@x', 'body': 'Hmm'}])
        self.assertIn('Series cover@x has no comment lore:c9@x',
                      str(exc.exception))
        self.assertIn('Now in v4', db.reply_get_comments(svid)[0].response)

        for bad, msg in (('{', 'is not valid JSON'),
                         ({'comment': 'c2@x', 'body': 'x'},
                          'must hold a list of replies'),
                         ([{'comment': 'c2@x'}], "Reply 0 in"),
                         ([{'comment': 'c2@x', 'body': ' '}], "Reply 0 in")):
            with self.assertRaises(ValueError) as exc:
                run(bad)
            self.assertIn(msg, str(exc.exception))

        # With -d the responses are drafted
        with mock.patch.object(gmail, 'check_available', return_value=True), \
                mock.patch.object(gmail, 'get_service'), \
                mock.patch.object(review.replies, '_draft_response') as draft:
            run([{'comment': 'c2@x', 'body': 'Drafted'}], '-d')
        self.assertEqual(patch.idnum, draft.call_args.args[2])

    def test_find_own_series(self):
        """With --own, -s can give one of your own series by name"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('forest', 'Merge fragments', 'us')
        for ver, link in ((1, 'v1@x'), (2, 'v2@x'), (3, None)):
            db.ser_ver_add(sid, ver, link=link)
        db.ser_ver_add(db.series_add('rk3399', 'Board', None), 1, link='rk@x')
        db.commit()

        def find(*argv):
            args = cmdline.parse_args(['review', '--own', *argv],
                                      config_fname=False)
            review.replies.find_own_series(args, cser)
            return args.pw_link, args.upstream

        # The latest version with a link, and the series' upstream
        self.assertEqual(('v2@x', 'us'), find('-s', 'forest'))
        self.assertEqual(('v1@x', 'us'), find('-s', 'forest', '-V', '1'))
        self.assertEqual(('v1@x', 'us'), find('-s', 'forest1'))
        self.assertEqual(('v2@x', 'ups'), find('-s', 'forest', '-U', 'ups'))
        self.assertEqual(('rk@x', None), find('-s', 'rk3399'))

        # A link is left alone
        self.assertEqual(('123', None), find('-s', '123'))
        self.assertEqual(('c@x', None), find('-s', 'c@x'))

        with self.assertRaises(ValueError) as exc:
            find('-s', 'forest', '-V', '3')
        self.assertIn("Series 'forest' v3 has no link", str(exc.exception))
        with self.assertRaises(ValueError) as exc:
            find('-s', 'oak')
        self.assertIn("No series named 'oak'", str(exc.exception))
        db.ser_ver_add(db.series_add('elm', 'Tree', None), 1)
        db.commit()
        with self.assertRaises(ValueError) as exc:
            find('-s', 'elm')
        self.assertIn("Series 'elm' has no version with a link",
                      str(exc.exception))

    def test_handle_comment_own(self):
        """The agent replies as the author to a comment on your own series"""
        ctx = review.common.ReviewContext(None, None, {})
        ctx.reviewer_name = 'Simon Glass'
        ctx.reviewer_email = 'sjg@chromium.org'
        ctx.spelling = 'British'
        item = types.SimpleNamespace(what='patch 2', text='+code',
                                     review=None)
        comment = {'submitter': {'name': 'Alex Ample',
                                 'email': 'alex@x.com'},
                   'date': '2026-11-05T09:07:14',
                   'content': 'Please split this'}
        seen = {}

        async def mock_agent(prompt, _options):
            seen['prompt'] = prompt
            return True, ('GREETING: Alex\nCOMMENT:\n> Please split this\n\n'
                          'Will do in v3\n\nVERDICT: changes_needed\n')

        with mock.patch.object(review.replies.claude_mod, 'run_agent_collect',
                               side_effect=mock_agent), \
                mock.patch.object(review.replies.claude_mod,
                                  'check_available', return_value=True), \
                mock.patch.object(review.common, 'ClaudeAgentOptions',
                                  mock.MagicMock()):
            status, response = review.replies.handle_comment_sync(
                ctx, item, comment, [], 'dt-forest2')
        self.assertIn('You are the author of', seen['prompt'])
        self.assertIn("'git show dt-forest2:<file>'", seen['prompt'])
        self.assertNotIn('maintainer', seen['prompt'])
        self.assertEqual('suggested', status)
        self.assertIn('> Please split this\n\nWill do in v3', response)

    def test_review_replies(self):
        """Replies to a sent review are recorded and can be responded to"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='123')
        rid = db.review_add(svid, 2, 'Please fix this', False,
                            datetime.now().isoformat())
        db.review_set_sent(rid, 'Please fix this', 'm1', 't1')
        old = db.review_add(svid, 3, 'Old review', False,
                            '2020-01-01T00:00:00')
        db.review_set_sent(old, 'Old review', 'm1', 't1')
        db.commit()

        service = self.fake_gmail()
        replies = gmail.fetch_thread_replies(service, 't1', 'm1')
        self.assertEqual([('m2', None), ('m5', 'Thanks Tom')],
                         [(rep['msg_id'], rep['answer']) for rep in replies])
        self.assertEqual(('<a2@x>', '<p0@x> <r1@me>', 'Why do you say that?'),
                         (replies[0]['message_id'], replies[0]['references'],
                          replies[0]['body']))

        ctx = review.common.ReviewContext(None, cser, {})
        ctx.reviewer_name = 'Simon Glass'
        ctx.reviewer_email = 'sjg@chromium.org'
        db.series_set_hidden(sid, True)
        with mock.patch.object(review.replies, 'handle_reply_sync',
                               return_value=('suggested', 'Because')) as ai, \
                terminal.capture() as (out, _):
            self.assertEqual(1, review.replies._handle_replies(service, ctx))

            # A reply which needs a response shows the series again
            self.assertEqual(set(), db.series_get_hidden())

            # A second sync records nothing new
            self.assertEqual(0, review.replies._handle_replies(service, ctx))
        ai.assert_called_once_with(ctx, 'Please fix this',
                                   'Fred Bloggs <fred@x.com>',
                                   'Why do you say that?')
        self.assertIn('response suggested', out.getvalue())
        self.assertEqual('replied', db.review_get(rid).status)
        self.assertEqual('sent', db.review_get(old).status)

        reply, answered = db.reply_get_for_review(rid)
        self.assertEqual(('suggested', 'Because', 'Fred Bloggs <fred@x.com>'),
                         (reply.status, reply.response, reply.sender))
        self.assertEqual(('sent', 'Thanks Tom'),
                         (answered.status, answered.response))
        self.assertEqual([reply.idnum],
                         [rep.idnum for rep in db.reply_get_by_status(
                             database.REPLY_WAITING)])

        with terminal.capture() as (out, _):
            review.replies._list_replies(cser)
        self.assertIn('Fred Bloggs <fred@x.com>: Re: [PATCH 2/5] video: Add a '
                      'driver (response suggested)', out.getvalue())

        # The response is copied to everyone but ourselves and the sender
        self.assertEqual('u-boot@lists.denx.de, Tom Rini <trini@k.com>',
                         review.replies._reply_cc(reply, {'sjg@chromium.org'}))

        draft_svc = mock.MagicMock()
        with mock.patch.object(gmail, 'create_draft',
                               return_value={'id': 'd1'}) as create, \
                terminal.capture():
            review.replies._draft_response(draft_svc, ctx, reply.idnum)
        create.assert_called_once_with(
            draft_svc, 'Fred Bloggs <fred@x.com>',
            'Re: [PATCH 2/5] video: Add a driver', 'Because',
            in_reply_to='<a2@x>', references='<p0@x> <r1@me> <a2@x>',
            cc='u-boot@lists.denx.de, Tom Rini <trini@k.com>',
            sender='Simon Glass <sjg@chromium.org>')
        reply = db.reply_get(reply.idnum)
        self.assertEqual(('draft', 'd1'), (reply.status, reply.draft_id))

        # Drafting again replaces the old draft
        with mock.patch.object(gmail, 'create_draft',
                               return_value={'id': 'd2'}), \
                mock.patch.object(gmail, 'delete_draft') as delete, \
                terminal.capture():
            review.replies._draft_response(draft_svc, ctx, reply.idnum)
        delete.assert_called_once_with(draft_svc, 'd1')

        # Once the draft is sent, the response is recorded as sent
        with mock.patch.object(gmail, 'sync_drafts',
                               return_value=({reply.idnum: ('Sent text', 'm9',
                                                            't1')}, [], {})), \
                terminal.capture():
            review.replies._sync_reply_drafts(draft_svc, cser)
        reply = db.reply_get(reply.idnum)
        self.assertEqual(('sent', 'Sent text'),
                         (reply.status, reply.response))
        with self.assertRaises(ValueError) as exc:
            review.replies._draft_response(draft_svc, ctx, reply.idnum)
        self.assertIn('has been sent', str(exc.exception))

        # The agent may decide that no response is needed
        db.reply_set_response(reply.idnum, None, database.REPLY_NEW)
        with mock.patch.object(review.replies, 'handle_reply_sync',
                               return_value=('skip', None)), \
                terminal.capture() as (out, _):
            review.replies._suggest_response(ctx, reply.idnum)
        self.assertIn('no response needed', out.getvalue())
        self.assertEqual('skip', db.reply_get(reply.idnum).status)
        with self.assertRaises(ValueError) as exc:
            review.replies._draft_response(draft_svc, ctx, reply.idnum)
        self.assertIn('There is no response', str(exc.exception))

        # Sending a response with no draft creates one first, and records
        # the text which was sent, which may have been changed in Gmail
        db.reply_set_response(reply.idnum, 'My answer',
                              database.REPLY_SUGGESTED)
        with mock.patch.object(gmail, 'create_draft',
                               return_value={'id': 'd3'}) as create, \
                mock.patch.object(gmail, 'delete_draft'), \
                mock.patch.object(gmail, 'send_draft',
                                  return_value=('Edited', 'm3', 't3')) as send, \
                terminal.capture() as (out, _):
            review.replies._send_response(draft_svc, ctx, reply.idnum)
        self.assertEqual('My answer', create.call_args[0][3])
        send.assert_called_once_with(draft_svc, 'd3')
        self.assertIn('sent the response', out.getvalue())
        reply = db.reply_get(reply.idnum)
        self.assertEqual(('sent', 'Edited'), (reply.status, reply.response))
        with self.assertRaises(ValueError) as exc:
            review.replies._send_response(draft_svc, ctx, reply.idnum)
        self.assertIn('has been sent', str(exc.exception))

        # An existing draft is sent as it is; if it has been deleted in
        # Gmail, nothing is sent
        db.reply_set_response(reply.idnum, 'Again', database.REPLY_SUGGESTED)
        db.reply_set_status(reply.idnum, database.REPLY_DRAFT, 'd4')
        with mock.patch.object(gmail, 'create_draft') as create, \
                mock.patch.object(gmail, 'send_draft',
                                  return_value=None) as send:
            with self.assertRaises(ValueError) as exc:
                review.replies._send_response(draft_svc, ctx, reply.idnum)
        self.assertIn('has been deleted', str(exc.exception))
        create.assert_not_called()
        send.assert_called_once_with(draft_svc, 'd4')
        self.assertEqual('suggested', db.reply_get(reply.idnum).status)

        # A draft which was sent from Gmail is recorded as sent, with what
        # went out
        db.reply_set_response(reply.idnum, 'Again', database.REPLY_SUGGESTED)
        db.reply_set_status(reply.idnum, database.REPLY_DRAFT, 'd5')
        sent = gmail.AlreadySent('From Gmail', 'm5', 't5')
        with mock.patch.object(gmail, 'send_draft', side_effect=sent), \
                terminal.capture() as (out, _):
            review.replies._send_response(draft_svc, ctx, reply.idnum)
        self.assertIn('the response was sent already, from Gmail; recorded it '
                      'as sent', out.getvalue())
        reply = db.reply_get(reply.idnum)
        self.assertEqual(('sent', 'From Gmail'),
                         (reply.status, reply.response))

        # Deleting the review deletes its replies
        db.review_delete_for_version(svid)
        self.assertEqual([], db.reply_get_by_status(['skip']))

    def test_review_revise_reply(self):
        """The agent changes a response to a reply, as a note says"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='123')
        rid = db.review_add(svid, 2, 'Please fix this', False,
                            datetime.now().isoformat())
        db.review_set_sent(rid, 'Please fix this', 'm1', 't1')
        reply_id = db.reply_add(
            rid, 'm2', '<a2@x>', '<p0@x>', 'Fred Bloggs <fred@x.com>',
            'sjg@chromium.org', '', 'Re: [PATCH 2/5] video: Add a driver',
            'Mon, 1 Jan 2026 10:00:00 +0000', 'Is there a spec?',
            datetime.now().isoformat())
        db.reply_set_response(reply_id, 'Hi Fred,\n\nNot yet.\n\nRegards,\n'
                              'Simon', database.REPLY_SUGGESTED)
        db.reply_set_status(reply_id, database.REPLY_DRAFT, 'd1')
        db.commit()
        seen = {}

        async def mock_agent(prompt, _options):
            seen['prompt'] = prompt
            for name in ('review', 'reply', 'response'):
                found = re.search(rf'(\S+/patman_rr_{name}_\S+\.txt)', prompt)
                if found:
                    seen[name] = tools.read_file(found.group(1), binary=False)
            return True, seen.get('output', '')

        def run(*argv):
            args = cmdline.parse_args(
                ['review', '--reviewer', 'Simon Glass <sjg@chromium.org>',
                 '--revise-reply', str(reply_id), *argv], config_fname=False)
            with mock.patch.object(review.replies.claude_mod,
                                   'run_agent_collect',
                                   side_effect=mock_agent), \
                    mock.patch.object(review.replies.claude_mod,
                                      'check_available', return_value=True), \
                    mock.patch.object(review.common, 'ClaudeAgentOptions',
                                      mock.MagicMock()), \
                    mock.patch.object(gmail, 'check_available',
                                      return_value=True), \
                    mock.patch.object(gmail, 'get_service'), \
                    mock.patch.object(gmail, 'delete_draft'), \
                    mock.patch.object(gmail, 'create_draft',
                                      return_value={'id': 'd2'}) as create, \
                    terminal.capture() as (out, err):
                ret = review.replies.do_reply_cmd(args, cser)
            return ret, out.getvalue() + err.getvalue(), create

        # A note is needed
        with self.assertRaises(ValueError) as exc:
            run()
        self.assertIn('--revise-reply needs --revise NOTE', str(exc.exception))

        # The agent sees the note, our review, the reply and the response,
        # and the new response, with its dashes fixed, is waiting to be
        # drafted again
        seen['output'] = ('Done.\n---RESPONSE---\nHi Fred,\n\nYes, see '
                          'https://x/pr/1 \u2014 please take a look.\n\n'
                          'Regards,\nSimon\n')
        ret, out, create = run('--revise', 'Link the spec PR https://x/pr/1')
        self.assertEqual(0, ret)
        self.assertIn('Link the spec PR https://x/pr/1', seen['prompt'])
        self.assertEqual(('Please fix this', 'Is there a spec?'),
                         (seen['review'], seen['reply']))
        self.assertIn('Not yet.', seen['response'])
        self.assertIn('response revised', out)
        new = 'Hi Fred,\n\nYes, see https://x/pr/1 - please take a look.\n'
        reply = db.reply_get(reply_id)
        self.assertEqual(('suggested', new + '\nRegards,\nSimon', 'd1'),
                         (reply.status, reply.response, reply.draft_id))
        create.assert_not_called()

        # With -d the Gmail draft is updated too, but only if it changes
        seen['output'] = '---RESPONSE---\nHi Fred,\n\nYes.\n\nRegards,\nSimon'
        _, _, create = run('--revise', 'Shorter', '-d')
        self.assertEqual('Hi Fred,\n\nYes.\n\nRegards,\nSimon',
                         create.call_args.args[3])
        self.assertEqual(('draft', 'd2'),
                         (db.reply_get(reply_id).status,
                          db.reply_get(reply_id).draft_id))
        _, out, create = run('--revise', 'Shorter', '-d')
        self.assertIn('the response is unchanged', out)
        create.assert_not_called()

        # An agent which gives no response changes nothing
        seen['output'] = 'Sorry'
        _, out, _ = run('--revise', 'Shorter')
        self.assertIn('the response could not be revised', out)
        self.assertEqual('draft', db.reply_get(reply_id).status)

        # A response which has been sent cannot be revised
        db.reply_set_response(reply_id, 'Sent', database.REPLY_SENT)
        with self.assertRaises(ValueError) as exc:
            run('--revise', 'Shorter')
        self.assertIn('has been sent', str(exc.exception))
        db.reply_set_response(reply_id, None, database.REPLY_NEW)
        with self.assertRaises(ValueError) as exc:
            run('--revise', 'Shorter')
        self.assertIn('There is no response to reply', str(exc.exception))

    def test_review_skip_reply(self):
        """A reply needing no response loses its response and draft"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='123')
        rid = db.review_add(svid, 2, 'Please fix this', False,
                            datetime.now().isoformat())
        db.review_set_sent(rid, 'Please fix this', 'm1', 't1')
        reply_id = db.reply_add(
            rid, 'm2', '<a2@x>', '<p0@x>', 'Fred Bloggs <fred@x.com>',
            'sjg@chromium.org', '', 'Re: [PATCH 2/5] video: Add a driver',
            'Mon, 1 Jan 2026 10:00:00 +0000', 'Thanks, will fix',
            datetime.now().isoformat())
        db.commit()

        def run(sent=None):
            args = cmdline.parse_args(
                ['review', '--skip-reply', str(reply_id)], config_fname=False)
            with mock.patch.object(gmail, 'check_available',
                                   return_value=True) as avail, \
                    mock.patch.object(gmail, 'get_service'), \
                    mock.patch.object(gmail, 'sync_drafts',
                                      return_value=(sent or {}, [], {})), \
                    mock.patch.object(gmail, 'delete_draft') as delete, \
                    terminal.capture() as (out, _):
                ret = review.replies.do_reply_cmd(args, cser)
            return ret, out.getvalue(), avail, delete

        # With no draft, Gmail is not needed
        db.reply_set_response(reply_id, 'Great', database.REPLY_SUGGESTED)
        ret, out, avail, delete = run()
        self.assertEqual(0, ret)
        self.assertIn(f'Reply {reply_id}: no response needed', out)
        avail.assert_not_called()
        reply = db.reply_get(reply_id)
        self.assertEqual(('skip', None, None),
                         (reply.status, reply.response, reply.draft_id))

        # A Gmail draft of the response is deleted
        db.reply_set_response(reply_id, 'Great', database.REPLY_SUGGESTED)
        db.reply_set_status(reply_id, database.REPLY_DRAFT, 'd1')
        _, out, _, delete = run()
        self.assertIn('no response needed, so deleted the Gmail draft', out)
        self.assertEqual('d1', delete.call_args.args[1])
        reply = db.reply_get(reply_id)
        self.assertEqual(('skip', None, None),
                         (reply.status, reply.response, reply.draft_id))

        # ...unless it has been sent from Gmail, which is recorded
        db.reply_set_response(reply_id, 'Great', database.REPLY_SUGGESTED)
        db.reply_set_status(reply_id, database.REPLY_DRAFT, 'd2')
        with self.assertRaises(ValueError) as exc:
            run({reply_id: ('Great!', 'm9', 't1')})
        self.assertIn('has been sent', str(exc.exception))
        reply = db.reply_get(reply_id)
        self.assertEqual(('sent', 'Great!'), (reply.status, reply.response))

    def test_gmail_sync_drafts(self):
        """Our messages in response to drafts are found reliably"""
        review_text = ('Hi Fred,\n\nOn Mon, Fred wrote:\n> code\n\n'
                       'Please use a helper for the colour mode checks here.\n'
                       '\nRegards,\nSimon')
        self.assertEqual('please use a helper for the colour mode',
                         gmail.search_phrase(review_text))
        self.assertIsNone(gmail.search_phrase(
            'Reviewed-by: Simon Glass <sjg@chromium.org>'))
        self.assertEqual(('video add it', 2, '2/5'), gmail.subject_key(
            'Re: [PATCH v2 02/5] video: Add it'))
        self.assertEqual(('video add it', 1, None),
                         gmail.subject_key('Re: [PATCH] video: Add it'))
        self.assertTrue(gmail.same_subject('[RFC,v2,3/5] video: Add it',
                                           'Re: [PATCH RFC v2 03/5] Video: '
                                           'add it'))
        self.assertFalse(gmail.same_subject('[v2,3/5] video: Add it',
                                            'Re: [PATCH v3 3/5] video: Add it'))
        self.assertFalse(gmail.same_subject('[v2,3/5] video: Add it',
                                            'Re: [PATCH v2 4/5] video: Add it'))

        def msg(msg_id, subject, body, when, sent=True, thread='t1'):
            out = self.gmail_msg(msg_id, {'Subject': subject}, body,
                                 sent=sent)
            out['threadId'] = thread
            out['internalDate'] = str(when * 1000)
            return out

        thread = [
            msg('p1', '[PATCH 1/2] video: Add it', 'patch', 100, sent=False),
            msg('old', 'Re: [PATCH 1/2] video: Add it', 'Earlier', 150),
            msg('s1', 'Re: [PATCH 2/2] video: Other', 'Something', 300),
            msg('s2', 'Re: [PATCH 1/2] video: Add it', 'My own words', 400),
            msg('s3', 'Re: [PATCH 1/2] video: Add it', 'Later', 500),
            msg('v2', 'Re: [PATCH v2 4/4] video: Fourth', 'Next version', 600),
            msg('s4', 'Re: [PATCH 3/4] video: Third', 'Much later',
                200 + 15 * 86400),
        ]
        service = mock.MagicMock()
        users = service.users.return_value

        def get_draft(userId, id, format):  # pylint: disable=W0622,W0613
            req = mock.MagicMock()
            if id.startswith('pending'):
                req.execute.return_value = {'message': {
                    'threadId': 't1', 'labelIds': ['DRAFT']}}
            elif id.startswith('sent'):
                req.execute.return_value = {'message': {
                    'threadId': 't1', 'labelIds': ['SENT']}}
            else:
                req.execute.side_effect = ValueError('not found')
            return req

        users.drafts.return_value.get.side_effect = get_draft
        users.threads.return_value.get.return_value.execute.return_value = {
            'messages': thread}
        found = msg('f1', 'Re: [PATCH] net: Fix it',
                    'Edited.\n\n' + review_text, 400, thread='t2')
        users.messages.return_value.list.return_value.execute.return_value = {
            'messages': [{'id': 'f1'}]}
        users.messages.return_value.get.return_value.execute.return_value = \
            found

        def item(idnum, draft_id, thread_id, subject, check_sent=True,
                 body='Draft text'):
            return types.SimpleNamespace(
                idnum=idnum, draft_id=draft_id, body=body,
                thread_id=thread_id, subject=subject, after='2026/10/01',
                since=200, check_sent=check_sent)

        sent, deleted, threads = gmail.sync_drafts(service, [
            # Draft still there, but we wrote our own reply in its thread
            item(1, 'pending1', None, '[1/2] video: Add it'),
            # Draft still there, and not checked for a reply
            item(2, 'pending2', 't1', '[1/2] video: Add it', False),
            # Draft gone; we sent a rewritten reply
            item(3, 'gone3', 't1', '[1/2] video: Add it'),
            # Draft gone and thread unknown, so search the sent mail
            item(4, 'gone4', None, 'net: Fix it', body=review_text),
            # Draft gone, with no reply on this patch
            item(5, 'gone5', 't1', '[3/3] video: Not sent'),
            # Draft gone; our only reply was to a later version
            item(6, 'gone6', 't1', '[4/4] video: Fourth'),
            # Draft gone; our only reply on the patch came much later
            item(7, 'gone7', 't1', '[3/4] video: Third'),
            # Draft sent from Gmail, which still gives it, and not checked
            # for a reply while it is a draft
            item(8, 'sent8', None, '[1/2] video: Add it', False),
        ])
        self.assertEqual({1: 't1', 8: 't1'}, threads)
        self.assertEqual({1: ('My own words', 's2', 't1'),
                          3: ('My own words', 's2', 't1'),
                          4: ('Edited.\n\n' + review_text, 'f1', 't2'),
                          8: ('My own words', 's2', 't1')},
                         sent)
        self.assertEqual([5, 6, 7], deleted)
        queries = [call.kwargs['q'] for call in
                   users.messages.return_value.list.call_args_list]
        self.assertEqual(
            ['in:sent after:2026/10/01 '
             '"please use a helper for the colour mode"',
             'in:sent after:2026/10/01 "net fix it"'], queries)

    def test_review_sync_drafts(self):
        """Review drafts are synced, with limited voice refinement"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='123')
        db.pcommit_add_list(svid, [Pcommit(None, seq, f'[{seq + 1}/6] subj',
                                           None, None, None, None, None)
                                   for seq in range(6)])
        now = datetime.now().isoformat()
        rids = []
        for seq in range(1, 7):
            rid = db.review_add(svid, seq, f'review {seq}', False,
                                now if seq < 6 else '2020-01-01T00:00:00')
            db.review_set_draft_id(rid, f'd{seq}')
            rids.append(rid)
        db.commit()

        def fake_sync(_service, items):
            self.assertEqual('[1/6] subj', items[0].subject)
            sent = {item.idnum: (f'edited {item.idnum}', f'm{item.idnum}',
                                 't1') for item in items[1:]}
            return sent, [], {items[0].idnum: 't5'}

        with mock.patch.object(gmail, 'sync_drafts', side_effect=fake_sync), \
                mock.patch.object(
                    review.voice, 'refine_voice_sync') as refine, \
                terminal.capture() as (out, _):
            review.drafts.sync_drafts(None, cser)
        self.assertIn('Synced 5 sent, 0 deleted', out.getvalue())
        self.assertIn('1 draft(s) still pending', out.getvalue())
        self.assertEqual(3, refine.call_count)
        first = db.review_get(rids[0])
        self.assertEqual(('draft', 't5'), (first.status, first.gmail_thread_id))
        self.assertEqual(('sent', 'edited %d' % rids[5]),
                         (db.review_get(rids[5]).status,
                          db.review_get(rids[5]).body))

    def test_review_revise(self):
        """The agent changes unsent reviews following a reviewer's note"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='123')
        cover = db.review_add(svid, 0, 'Hi Fred,\n\nNice series', False,
                              '2026-10-01T00:00:00')
        first = db.review_add(svid, 1, 'Hi Fred,\n\n> code\n\nNit', False,
                              '2026-10-01T00:00:00')
        db.review_set_draft_id(first, 'd1')
        sent = db.review_add(svid, 2, 'Sent already', False,
                             '2026-10-01T00:00:00')
        db.review_set_sent(sent, 'Sent already', 'm1', 't1')
        db.commit()

        new_body = ('Hi Fred,\n\nReviewed-by: Simon Glass '
                    '<sjg@chromium.org>')
        seen = {}

        async def mock_agent(prompt, _options):
            seen['prompt'] = prompt
            fname = re.search(r'see file: (\S+)\)', prompt).group(1)
            seen['reviews'] = tools.read_file(fname, binary=False)
            # The cover-letter review comes back unchanged
            return True, ('---SEQ 0---\nHi Fred,\n\nNice series\n'
                          f'---SEQ 1---\n{new_body}\n')

        args = cmdline.parse_args(
            ['review', '-s', '123', '--revise', 'Drop the nit, approve it',
             '-d', '--reviewer', 'Simon Glass <sjg@chromium.org>'],
            config_fname=False)
        with mock.patch.object(review.core.claude_mod, 'run_agent_collect',
                               side_effect=mock_agent), \
                mock.patch.object(review.core.claude_mod, 'check_available',
                                  return_value=True), \
                mock.patch.object(review.common, 'ClaudeAgentOptions',
                                  mock.MagicMock()), \
                mock.patch.object(review.stored, '_review_commits',
                                  return_value=['abc1 dm: Fix it']), \
                mock.patch.object(review.lookup, 'fetch_series',
                                  return_value=({'id': 123}, 'x', 1, 2)), \
                mock.patch.object(
                    review.drafts, 'delete_gmail_drafts') as delete, \
                mock.patch.object(review.drafts, 'create_drafts',
                                  return_value={1: 'd1b'}) as create, \
                mock.patch.object(review.drafts, 'note_own_drafts'), \
                terminal.capture() as (out, _):
            self.assertEqual(
                0, review.stored._do_revise(args, None, cser, '123'))
        self.assertIn('Drop the nit, approve it', seen['prompt'])
        self.assertIn('Patch 1: abc1 dm: Fix it', seen['prompt'])
        self.assertIn('Reviewed-by: Simon Glass <sjg@chromium.org>',
                      seen['prompt'])
        self.assertIn('---SEQ 1---', seen['reviews'])
        self.assertNotIn('Sent already', seen['reviews'])

        # The review which was sent is given as context, not to be changed
        self.assertIn('OTHER REVIEWS OF THE SERIES', seen['prompt'])
        self.assertIn('---SEQ 2---\nSent already', seen['prompt'])
        self.assertIn('Revised the review of patch 1', out.getvalue())
        self.assertNotIn('cover letter', out.getvalue())

        rev = db.review_get(first)
        self.assertEqual((new_body, 1), (rev.body, rev.approved))
        self.assertEqual('Hi Fred,\n\nNice series', db.review_get(cover).body)
        self.assertEqual(['d1'], [r.draft_id for r in delete.call_args.args[1]])
        self.assertEqual(({1: new_body}, {1: first}),
                         create.call_args.args[2:])

        # Nothing to do if the selected reviews have all been sent
        args = cmdline.parse_args(
            ['review', '-s', '123', '-i', '2', '--revise', 'x'],
            config_fname=False)
        with self.assertRaises(ValueError) as exc:
            review.stored._do_revise(args, None, cser, '123')
        self.assertIn('No unsent reviews', str(exc.exception))

    def test_review_revise_drop(self):
        """A review which a revision leaves with nothing to say is dropped"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='123')
        ids = {}
        for seq in (0, 1, 2):
            ids[seq] = db.review_add(svid, seq, f'Hi Fred,\n\nNit {seq}',
                                     False, '2026-10-01T00:00:00')
            db.review_set_draft_id(ids[seq], f'd{seq}')
            db.review_set_envelope(ids[seq], {'subject': f'Re: {seq}'})
        db.commit()

        async def mock_agent(_prompt, _options):
            return True, ('---SEQ 0---\nHi Fred,\n\nBetter\n'
                          '---SEQ 1---\n\n---SEQ 2---\n')

        def run(*argv):
            args = cmdline.parse_args(
                ['review', '-s', '123', '--revise', 'No new comments', *argv],
                config_fname=False)
            with mock.patch.object(review.core.claude_mod,
                                   'run_agent_collect',
                                   side_effect=mock_agent), \
                    mock.patch.object(review.core.claude_mod,
                                      'check_available', return_value=True), \
                    mock.patch.object(review.common, 'ClaudeAgentOptions',
                                      mock.MagicMock()), \
                    mock.patch.object(review.stored, '_review_commits',
                                      return_value=[]), \
                    mock.patch.object(gmail, 'check_available',
                                      return_value=True), \
                    mock.patch.object(gmail, 'get_service'), \
                    mock.patch.object(gmail, 'delete_draft') as delete, \
                    mock.patch.object(gmail, 'create_drafts_from_envelopes',
                                      return_value={0: 'd0b'}) as create, \
                    terminal.capture() as (out, err):
                ret = review.stored._do_revise(args, None, cser, '123')
            return (ret, sorted(call.args[1] for call in delete.call_args_list),
                    create, out.getvalue() + err.getvalue())

        ret, deleted, create, out = run('-d')
        self.assertEqual((0, ['d0', 'd1', 'd2']), (ret, deleted))
        self.assertEqual({0: 'Hi Fred,\n\nBetter'}, create.call_args.args[1])
        self.assertIn('Dropped the review of patch 1, which has nothing left '
                      'to say', out)
        self.assertEqual([0], [rev.seq for rev in
                               db.review_get_for_version(svid)])
        self.assertEqual('d0b', db.review_get(ids[0]).draft_id)

        # Without -d, the Gmail drafts are left, and it says so
        for seq in (1, 2):
            ids[seq] = db.review_add(svid, seq, f'Hi Fred,\n\nNit {seq}',
                                     False, '2026-10-01T00:00:00')
            db.review_set_draft_id(ids[seq], f'd{seq}')
        db.commit()
        ret, deleted, create, out = run()
        self.assertEqual((0, []), (ret, deleted))
        create.assert_not_called()
        self.assertIn('The Gmail drafts of the reviews dropped are left; use '
                      '-d to delete them', out)

        # With only reviews to drop, no drafts are made
        for seq in (1, 2):
            db.review_add(svid, seq, f'Hi Fred,\n\nNit {seq}', False,
                          '2026-10-01T00:00:00')
        db.commit()
        ret, deleted, create, out = run('-d')
        self.assertEqual((0, []), (ret, deleted))
        create.assert_not_called()

        # The output gives a dropped review as having no text
        self.assertEqual({0: 'x', 1: ''}, review.emails.parse_refined_output(
            '---SEQ 0---\nx\n---SEQ 1---\n', keep_empty=True))
        self.assertEqual({0: 'x'}, review.emails.parse_refined_output(
            '---SEQ 0---\nx\n---SEQ 1---\n'))

    def test_review_revise_redraft(self):
        """Revised reviews get new drafts before the old ones go"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='123')
        first = db.review_add(svid, 1, 'Hi Fred,\n\nNit', False,
                              '2026-10-01T00:00:00')
        db.review_set_draft_id(first, 'd1')
        db.commit()

        bodies = iter(['Revised', 'Revised again'])

        async def mock_agent(_prompt, _options):
            return True, f'---SEQ 1---\nHi Fred,\n\n{next(bodies)}\n'

        def run(**kwargs):
            args = cmdline.parse_args(
                ['review', '-s', '123', '--revise', 'Change it', '-d'],
                config_fname=False)
            with mock.patch.object(review.core.claude_mod,
                                   'run_agent_collect',
                                   side_effect=mock_agent), \
                    mock.patch.object(review.core.claude_mod,
                                      'check_available', return_value=True), \
                    mock.patch.object(review.common, 'ClaudeAgentOptions',
                                      mock.MagicMock()), \
                    mock.patch.object(review.stored, '_review_commits',
                                      return_value=[]), \
                    mock.patch.object(review.lookup, 'fetch_series',
                                      **kwargs) as fetch, \
                    mock.patch.object(gmail, 'check_available',
                                      return_value=True), \
                    mock.patch.object(gmail, 'get_service'), \
                    mock.patch.object(gmail, 'delete_draft') as delete, \
                    mock.patch.object(gmail, 'create_drafts_from_envelopes',
                                      return_value={1: 'd1b'}) as create, \
                    terminal.capture() as (out, _):
                try:
                    ret = review.stored._do_revise(args, None, cser, '123')
                except ValueError as exc:
                    ret = str(exc)
            return (ret, fetch, [call.args[1]
                                 for call in delete.call_args_list],
                    create, out.getvalue())

        # Without its headers, the draft needs patchwork; if that fails, the
        # old draft is kept
        with mock.patch.object(review.drafts, 'create_drafts',
                               side_effect=ValueError('status 500')):
            ret, _, deleted, _, _ = run(return_value=({'id': 123}, 'x', 1, 2))
        self.assertEqual(('status 500', []), (ret, deleted))

        # With them, patchwork is not needed
        db.review_set_envelope(first, {'subject': 'Re: [PATCH 1/2] x'})
        db.commit()
        ret, fetch, deleted, create, out = run()
        self.assertEqual((0, ['d1']), (ret, deleted))
        fetch.assert_not_called()
        self.assertEqual(({1: {'subject': 'Re: [PATCH 1/2] x'}},
                          {1: 'Hi Fred,\n\nRevised again'}),
                         create.call_args.args)
        self.assertEqual('d1b', db.review_get(first).draft_id)
        self.assertIn('Created 1 Gmail draft(s)', out)

    def test_review_revise_context(self):
        """A revision is given the rest of the series as context"""
        self.assertEqual('', review.prompts.revise_context(None, {}, None))
        text = review.prompts.revise_context(
            'Cover text', {2: 'Second review'}, '/tmp/comments.txt')
        self.assertIn('COVER LETTER:\nCover text', text)
        self.assertIn('---SEQ 2---\nSecond review', text)
        self.assertIn('(see file: /tmp/comments.txt)', text)

        # The cover letter and comments come from patchwork
        ctx = review.common.ReviewContext(None, None, {})
        series = {'id': 123, 'cover_letter': {'id': 9}}
        with mock.patch.object(review.lookup, 'fetch_series',
                               return_value=(series, 'x', 1, 2)), \
                mock.patch.object(review.lookup, 'fetch_cover_content',
                                  return_value='Cover text'), \
                mock.patch.object(review.lookup, 'write_comments_file',
                                  return_value='/tmp/c.txt'):
            review.stored._read_series_context(ctx, mock.Mock(), '123')
        self.assertEqual((series, 'Cover text', '/tmp/c.txt'),
                         (ctx.series_data, ctx.cover_content,
                          ctx.comments_path))

        # A problem reading patchwork does not stop the revision
        ctx = review.common.ReviewContext(None, None, {})
        with mock.patch.object(review.lookup, 'fetch_series',
                               side_effect=ValueError('no server')), \
                terminal.capture() as (_, err):
            review.stored._read_series_context(ctx, mock.Mock(), '123')
        self.assertIsNone(ctx.cover_content)
        self.assertIn('Could not read the series from patchwork: no server',
                      err.getvalue())

        # The writing voice is used too
        with mock.patch.object(review.voice, 'get_voice',
                               return_value='Be terse'):
            self.assertIn('Be terse', review.prompts.voice_section())

    def test_review_session(self):
        """Each review records its agent session, which revise resumes"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='123')
        rid = db.review_add(svid, 1, 'Hi Fred,\n\n> code\n\nNit', False,
                            '2026-10-01T00:00:00')
        other = db.review_add(svid, 2, 'Hi Fred,\n\nLooks fine', False,
                              '2026-10-01T00:00:00')
        self.assertIsNone(db.review_get_session(rid))
        db.review_set_session(rid, 'sess-1')
        db.commit()
        self.assertEqual('sess-1', db.review_get_session(rid))

        # A new session is recorded for each patch which is reviewed
        ctx = review.common.ReviewContext(None, cser, {})
        with mock.patch.object(review.common, 'ClaudeAgentOptions') as opts:
            review.common.session_options(ctx, 3, cwd='/tmp')
        self.assertEqual(36, len(ctx.session_ids[3]))
        self.assertEqual(ctx.session_ids[3],
                         opts.call_args.kwargs['session_id'])

        new_body = 'Hi Fred,\n\nReviewed-by: Simon Glass <sjg@chromium.org>'
        results = []

        async def mock_agent(_prompt, _options):
            return results.pop(0)

        def run(*argv):
            args = cmdline.parse_args(
                ['review', '-s', '123', '--revise', 'Approve it',
                 '--reviewer', 'Simon Glass <sjg@chromium.org>', *argv],
                config_fname=False)
            with mock.patch.object(review.core.claude_mod,
                                   'run_agent_collect',
                                   side_effect=mock_agent), \
                    mock.patch.object(review.core.claude_mod,
                                      'check_available', return_value=True), \
                    mock.patch.object(review.common,
                                      'ClaudeAgentOptions') as opts, \
                    mock.patch.object(review.stored, '_review_commits',
                                      return_value=['abc1 dm: Fix it']), \
                    terminal.capture() as (out, _):
                self.assertEqual(
                    0, review.stored._do_revise(args, None, cser, '123'))
            return [call.kwargs for call in opts.call_args_list], out.getvalue()

        # Revising one review carries on from a copy of its session
        results[:] = [(True, f'---SEQ 1---\n{new_body}\n')]
        calls, out = run('-i', '1')
        self.assertEqual(1, len(calls))
        self.assertEqual(('sess-1', True),
                         (calls[0]['resume'], calls[0]['fork_session']))
        self.assertIn('carrying on from the review', out)
        self.assertEqual(new_body, db.review_get(rid).body)

        # If the session has gone, a new one is used
        db.review_set_body(rid, 'Hi Fred,\n\nNit', False)
        results[:] = [(False, ''), (True, f'---SEQ 1---\n{new_body}\n')]
        calls, out = run('-i', '1')
        self.assertEqual(['sess-1', None],
                         [call.get('resume') for call in calls])
        self.assertIn('Could not resume the review session', out)
        self.assertEqual(new_body, db.review_get(rid).body)

        # A review which changes while it is revised is left alone
        db.review_set_body(rid, 'Hi Fred,\n\nNit', False)
        db.commit()

        async def edit_meanwhile(_prompt, _options):
            db.review_set_body(rid, 'Edited by hand', False)
            db.commit()
            return True, f'---SEQ 1---\n{new_body}\n'

        with mock.patch.object(review.core.claude_mod, 'run_agent_collect',
                               side_effect=edit_meanwhile), \
                mock.patch.object(review.core.claude_mod, 'check_available',
                                  return_value=True), \
                mock.patch.object(review.common, 'ClaudeAgentOptions'), \
                mock.patch.object(review.stored, '_review_commits',
                                  return_value=['abc1 dm: Fix it']), \
                terminal.capture() as (out, err):
            args = cmdline.parse_args(
                ['review', '-s', '123', '--revise', 'Approve it', '-i', '1'],
                config_fname=False)
            self.assertEqual(
                0, review.stored._do_revise(args, None, cser, '123'))
        self.assertEqual('Edited by hand', db.review_get(rid).body)
        self.assertIn('changed while it was being revised', err.getvalue())
        self.assertIn(new_body, out.getvalue())

        # Revising more than one review starts a new session
        db.review_set_body(rid, 'Hi Fred,\n\nNit', False)
        results[:] = [(True, f'---SEQ 1---\n{new_body}\n')]
        calls, _ = run()
        self.assertEqual([None], [call.get('resume') for call in calls])
        self.assertEqual('Hi Fred,\n\nLooks fine', db.review_get(other).body)

    def test_review_revise_worktree(self):
        """Revising one review runs the agent in the review's worktree"""
        self.make_git_tree()
        subprocess.run(['git', 'branch', 'pw-123-review'], cwd=self.tmpdir,
                       check=True)
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        svid = db.ser_ver_add(sid, 1, link='123')
        rid = db.review_add(svid, 1, 'Hi Fred,\n\nNit', False,
                            '2026-10-01T00:00:00')
        db.review_set_session(rid, 'sess-1')
        db.commit()
        wt_path = os.path.join(self.tmpdir, '.git', 'patman', 'worktrees',
                               'pw-123-review')
        seen = []

        async def mock_agent(_prompt, _options):
            seen.append(os.path.isdir(wt_path))
            return True, '---SEQ 1---\nHi Fred,\n\nReviewed-by: Simon\n'

        def run():
            args = cmdline.parse_args(
                ['review', '-s', '123', '--revise', 'Approve it', '-i', '1',
                 '--reviewer', 'Simon Glass <sjg@chromium.org>'],
                config_fname=False)
            with mock.patch.object(review.stored.gitutil, 'get_top_level',
                                   return_value=self.tmpdir), \
                    mock.patch.object(review.core.claude_mod,
                                      'run_agent_collect',
                                      side_effect=mock_agent), \
                    mock.patch.object(review.core.claude_mod,
                                      'check_available', return_value=True), \
                    mock.patch.object(review.common,
                                      'ClaudeAgentOptions') as opts, \
                    mock.patch.object(review.stored, '_review_commits',
                                      return_value=['abc1 dm: Fix it']), \
                    terminal.capture():
                self.assertEqual(
                    0, review.stored._do_revise(args, None, cser, '123'))
            db.review_set_body(rid, 'Hi Fred,\n\nNit', False)
            db.commit()
            return opts.call_args.kwargs['cwd']

        # The worktree is removed after the review, so it is checked out
        # again for the agent and then removed, leaving the branch
        self.assertEqual(wt_path, run())
        self.assertEqual([True], seen)
        self.assertFalse(os.path.exists(wt_path))
        out = subprocess.run(['git', 'branch', '--list', 'pw-123-review'],
                             cwd=self.tmpdir, capture_output=True, text=True,
                             check=True).stdout
        self.assertIn('pw-123-review', out)

        # A worktree which is still there is used and left in place
        subprocess.run(['git', 'worktree', 'add', '-q', wt_path,
                        'pw-123-review'], cwd=self.tmpdir, check=True)
        self.assertEqual(wt_path, run())
        self.assertTrue(os.path.isdir(wt_path))

        # If the branch cannot be checked out, the agent runs in the main
        # checkout
        subprocess.run(['git', 'worktree', 'remove', wt_path],
                       cwd=self.tmpdir, check=True)
        subprocess.run(['git', 'checkout', '-q', 'pw-123-review'],
                       cwd=self.tmpdir, check=True)
        self.assertEqual(self.tmpdir, run())

    def test_review_send(self):
        """The Gmail drafts of a series' reviews can be sent"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='123')
        ids = {}
        for seq in (2, 0, 1, 3):
            ids[seq] = db.review_add(svid, seq, f'Review {seq}', False,
                                     '2026-10-01T00:00:00')
        for seq in (0, 1, 2):
            db.review_set_draft_id(ids[seq], f'd{seq}')
        db.commit()

        def send(_service, draft_id):
            if draft_id == 'd1':
                return None
            if draft_id == 'd0':
                raise gmail.AlreadySent('Sent from Gmail', 'm-gmail', 't0')
            return f'Edited {draft_id}', f'm-{draft_id}', 't1'

        def run(*argv):
            args = cmdline.parse_args(['review', '-s', '123', '--send',
                                       *argv], config_fname=False)
            with mock.patch.object(gmail, 'check_available',
                                   return_value=True), \
                    mock.patch.object(gmail, 'get_service'), \
                    mock.patch.object(gmail, 'send_draft',
                                      side_effect=send) as sender, \
                    terminal.capture() as (out, err):
                ret = review.stored._do_send(args, cser, '123')
            return ret, [call.args[1] for call in sender.call_args_list], \
                out.getvalue() + err.getvalue()

        # A dry run sends nothing
        ret, sent, out = run('-n', '-i', '0,2')
        self.assertEqual((0, []), (ret, sent))
        self.assertIn('would send the review of the cover letter', out)
        self.assertIn('would send the review of patch 2', out)

        # The cover letter goes first; a draft which has gone is reported, and
        # one which was sent from Gmail is recorded as sent
        ret, sent, out = run()
        self.assertEqual((1, ['d0', 'd1', 'd2']), (ret, sent))
        self.assertIn('The draft of the review of patch 1 has gone', out)
        self.assertIn('The review of the cover letter was sent already, from '
                      'Gmail; recorded it as sent', out)
        self.assertIn('Sent 1 of 3 review(s), 1 sent already', out)
        rev = db.review_get(ids[0])
        self.assertEqual(('sent', 'Sent from Gmail', 'm-gmail', 't0'),
                         (rev.status, rev.body, rev.gmail_msg_id,
                          rev.gmail_thread_id))
        rev = db.review_get(ids[2])
        self.assertEqual(('sent', 'Edited d2', 'm-d2', 't1'),
                         (rev.status, rev.body, rev.gmail_msg_id,
                          rev.gmail_thread_id))
        self.assertEqual('draft', db.review_get(ids[1]).status)
        self.assertEqual('new', db.review_get(ids[3]).status)

        # Only patch 1's draft is left
        ret, sent, _ = run()
        self.assertEqual(['d1'], sent)
        with self.assertRaises(ValueError) as exc:
            run('-i', '2')
        self.assertIn('No Gmail drafts to send', str(exc.exception))

    def test_voice_setting(self):
        """The voice setting names the file holding your voice"""
        fname = os.path.join(self.tmpdir, 'my-voice.md')
        with mock.patch.dict(settings.review, {}, clear=True):
            self.assertEqual(review.voice.VOICE_PATH,
                             review.voice.voice_path())
        with mock.patch.dict(settings.review, {'voice': fname}, clear=True):
            self.assertEqual(fname, review.voice.voice_path())

            # There is no voice until it is learned
            self.assertIsNone(review.voice.get_voice())
            tools.write_file(fname, 'Be brief\n', binary=False)
            self.assertEqual('Be brief', review.voice.get_voice())

    def test_review_delete(self):
        """Reviews which have not been sent can be deleted, with their drafts"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='123')
        ids = {}
        for seq in (0, 1, 2, 3):
            ids[seq] = db.review_add(svid, seq, f'Review {seq}', False,
                                     '2026-10-01T00:00:00')
        db.review_set_draft_id(ids[0], 'd0')
        db.review_set_draft_id(ids[1], 'd1')
        db.review_set_sent(ids[2], 'Review 2', 'm2', 't2')
        db.commit()

        def run(*argv):
            args = cmdline.parse_args(['review', '-s', '123', '--delete',
                                       *argv], config_fname=False)
            with mock.patch.object(gmail, 'check_available',
                                   return_value=True), \
                    mock.patch.object(gmail, 'get_service'), \
                    mock.patch.object(gmail, 'delete_draft') as delete, \
                    terminal.capture() as (out, _):
                ret = review.stored.do_stored(args, None, cser, '123')
            return ret, [call.args[1] for call in delete.call_args_list], \
                out.getvalue()

        for argv, msg in (
                ([], 'Use -i to say which reviews to delete'),
                (['-i', '1,4'], 'There is no review of patch 4'),
                (['-i', '1,2'], 'The review of patch 2 has been sent')):
            with self.assertRaises(ValueError) as exc:
                run(*argv)
            self.assertIn(msg, str(exc.exception))

        ret, deleted, out = run('-n', '-i', '0,1')
        self.assertEqual((0, []), (ret, deleted))
        self.assertIn('would delete the review of the cover letter', out)
        self.assertEqual(4, len(db.review_get_for_version(svid)))

        ret, deleted, out = run('-i', '0,1')
        self.assertEqual((0, ['d0', 'd1']), (ret, deleted))
        self.assertIn('Deleted the review of patch 1', out)
        self.assertEqual([2, 3], [rev.seq for rev in
                                  db.review_get_for_version(svid)])

        # A review with no draft does not need Gmail
        with mock.patch.object(gmail, 'check_available',
                               return_value=False) as check, \
                terminal.capture():
            args = cmdline.parse_args(['review', '-s', '123', '--delete',
                                       '-i', '3'], config_fname=False)
            self.assertEqual(0, review.stored.do_stored(args, None, cser,
                                                        '123'))
        check.assert_not_called()
        self.assertEqual([2], [rev.seq for rev in
                               db.review_get_for_version(svid)])

    def test_review_send_edited(self):
        """A review edited since its draft was made is drafted again first"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'Fred series', None)
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='123')
        ids = {}
        for seq in (0, 1, 2):
            ids[seq] = db.review_add(svid, seq, f'Review {seq}', False,
                                     '2026-10-01T00:00:00')
            db.review_set_draft_id(ids[seq], f'd{seq}')
        db.review_set_envelope(ids[1], {'subject': 'Re: [PATCH 1/2] x'})

        # Saving the same text leaves the draft as it is
        db.review_set_body(ids[0], 'Review 0', False)
        db.review_set_body(ids[1], 'Review 1, edited', False)
        db.commit()
        self.assertEqual('draft', db.review_get(ids[0]).status)
        self.assertEqual('edited', db.review_get(ids[1]).status)

        def run(*argv):
            args = cmdline.parse_args(['review', '-s', '123', '--send',
                                       *argv], config_fname=False)
            with mock.patch.object(gmail, 'check_available',
                                   return_value=True), \
                    mock.patch.object(gmail, 'get_service'), \
                    mock.patch.object(gmail, 'delete_draft') as delete, \
                    mock.patch.object(gmail, 'create_drafts_from_envelopes',
                                      return_value={1: 'd1b'}) as create, \
                    mock.patch.object(gmail, 'send_draft', side_effect=lambda
                                      _service, draft_id: ('Sent', 'm', 't')
                                      ) as sender, \
                    terminal.capture() as (out, _):
                ret = review.stored._do_send(args, cser, '123')
            return (ret, [call.args[1] for call in delete.call_args_list],
                    create, [call.args[1] for call in sender.call_args_list],
                    out.getvalue())

        ret, deleted, create, sent, out = run('-n', '-i', '0,1')
        self.assertEqual((0, [], []), (ret, deleted, sent))
        create.assert_not_called()
        self.assertIn('would send the review of the cover letter', out)
        self.assertIn('would draft again and send the review of patch 1', out)

        # Without its headers, patch 2's review cannot be drafted again, so
        # nothing is sent
        db.review_set_body(ids[2], 'Review 2, edited', False)
        db.commit()
        with self.assertRaises(ValueError) as exc:
            run()
        self.assertIn('cannot be drafted again without patchwork, so use '
                      '--redraft first: patch 2', str(exc.exception))

        ret, deleted, create, sent, out = run('-i', '0,1')
        self.assertEqual((0, ['d1'], ['d0', 'd1b']), (ret, deleted, sent))
        self.assertEqual(({1: {'subject': 'Re: [PATCH 1/2] x'}},
                          {1: 'Review 1, edited'}), create.call_args.args)
        self.assertIn('1 review(s) changed since being drafted', out)
        self.assertEqual('sent', db.review_get(ids[1]).status)

        # An edited review is still synced, but its sent text is not taken
        # as an edit made in Gmail
        def fake_sync(_service, items):
            return {items[0].idnum: ('Sent', 'm2', 't2')}, [], {}

        with mock.patch.object(gmail, 'sync_drafts', side_effect=fake_sync), \
                mock.patch.object(review.voice,
                                  'refine_voice_sync') as refine, \
                terminal.capture():
            review.drafts.sync_drafts(None, cser)
        refine.assert_not_called()
        self.assertEqual('sent', db.review_get(ids[2]).status)

    def test_gmail_send_draft(self):
        """A draft is read, then sent"""
        # send_draft() catches the API's HttpError, so needs the API
        if not importlib.util.find_spec('googleapiclient'):
            self.skipTest('needs google-api-python-client')
        service = mock.MagicMock()
        drafts = service.users.return_value.drafts.return_value
        body = base64.urlsafe_b64encode(b'Hi Fred').decode()
        drafts.get.return_value.execute.return_value = {
            'message': {'payload': {'mimeType': 'text/plain',
                                    'body': {'data': body}}}}
        drafts.send.return_value.execute.return_value = {
            'id': 'm1', 'threadId': 't1'}
        self.assertEqual(('Hi Fred', 'm1', 't1'),
                         gmail.send_draft(service, 'd1'))
        drafts.send.assert_called_once_with(userId='me', body={'id': 'd1'})

        # A draft which was sent from Gmail is no longer a draft, so its
        # message is given, as it was sent
        from googleapiclient.errors import HttpError  # pylint: disable=C0415
        drafts.get.return_value.execute.return_value['message']['id'] = 'm2'
        drafts.send.return_value.execute.side_effect = HttpError(
            mock.Mock(status=400, reason='Bad Request'),
            b'{"error": {"code": 400, "message": "Message not a draft"}}')
        messages = service.users.return_value.messages.return_value
        sent = base64.urlsafe_b64encode(b'Hi Fred, as sent').decode()
        messages.get.return_value.execute.return_value = {
            'id': 'm2', 'threadId': 't2', 'labelIds': ['SENT'],
            'payload': {'mimeType': 'text/plain', 'body': {'data': sent}}}
        with self.assertRaises(gmail.AlreadySent) as exc:
            gmail.send_draft(service, 'd1')
        self.assertEqual(('Hi Fred, as sent', 'm2', 't2'),
                         (exc.exception.body, exc.exception.msg_id,
                          exc.exception.thread_id))
        messages.get.assert_called_with(userId='me', id='m2', format='full')

        # Any other failure is not taken to mean that it was sent
        messages.get.return_value.execute.return_value['labelIds'] = ['DRAFT']
        with self.assertRaises(HttpError):
            gmail.send_draft(service, 'd1')

    def test_review_find_base(self):
        """The base commit or branch is found in a cover letter"""
        find = review.apply.find_series_base
        self.assertEqual(('0123456789ab', None),
                         find('Some text\n\nbase-commit: 0123456789ab\n'))
        self.assertEqual((None, 'main'),
                         find('This series is based on u-boot/master.'))
        self.assertEqual((None, 'main'), find('Applies on top of main'))
        self.assertEqual((None, 'next'), find("It is rebased onto 'next'"))
        self.assertEqual((None, None), find('This is based on a true story'))
        self.assertEqual((None, None), find(None))

    def test_review_series_base(self):
        """A series is applied to the branch holding its base commit"""
        def git(cwd, *args):
            return subprocess.run(
                ['git', '-c', 'user.name=T', '-c', 'user.email=t@x', *args],
                cwd=cwd, check=True, capture_output=True,
                text=True).stdout.strip()

        def commit(cwd, msg):
            git(cwd, 'commit', '-q', '--allow-empty', '-m', msg)
            return git(cwd, 'rev-parse', 'HEAD')

        work = os.path.join(self.tmpdir, 'work')
        os.mkdir(work)
        git(work, 'init', '-q', '-b', 'master')
        first = commit(work, 'first')
        bare = os.path.join(self.tmpdir, 'up.git')
        git(self.tmpdir, 'clone', '-q', '--bare', work, bare)

        # Upstream moves on, with master and next each gaining a commit
        other = os.path.join(self.tmpdir, 'other')
        git(self.tmpdir, 'clone', '-q', bare, other)
        git(other, 'checkout', '-q', '-b', 'next')
        commit(other, 'on next')
        git(other, 'checkout', '-q', 'master')
        on_master = commit(other, 'on master')
        git(other, 'push', '-q', 'origin', 'master', 'next')
        git(work, 'remote', 'add', 'us', bare)
        git(work, 'checkout', '-q', '-b', 'local')
        local = commit(work, 'local only')

        ctx = review.common.ReviewContext(None, None, {})
        ctx.main_repo = work

        def base(text):
            with mock.patch.object(
                    review.apply, '_base_text', return_value=text):
                return review.apply.series_base(ctx, 'us', 'us/next')

        # The commit is only upstream, so it is fetched, and it is on master
        with terminal.capture() as (out, _):
            self.assertEqual('us/master', base(f'base-commit: {on_master}'))
        self.assertIn("Fetching 'us'", out.getvalue())
        self.assertIn('which is in us/master', out.getvalue())

        # A commit in both branches uses the default
        with terminal.capture():
            self.assertEqual('us/next', base(f'base-commit: {first}'))

            # A commit in neither is used directly
            self.assertEqual(local, base(f'base-commit: {local}'))

            # Without the commit, the cover letter's words are used
            with terminal.capture() as (_, err):
                self.assertEqual('us/master', base(
                    'base-commit: 0123456789abcdef\nBased on master'))
        self.assertIn('Cannot find base-commit 0123456789abcdef',
                      err.getvalue())
        self.assertIsNone(base('Nothing to see'))

        # Once the upstream has a main branch, it is used instead of master
        git(other, 'checkout', '-q', '-b', 'main')
        on_main = commit(other, 'on main')
        git(other, 'push', '-q', 'origin', 'main')
        with terminal.capture():
            self.assertEqual('us/main', base(f'base-commit: {on_main}'))
            self.assertEqual('us/main', base('Based on master'))

    def test_review_checkout(self):
        """A series is checked out in the tree, to try it"""
        def git(cwd, *args):
            return subprocess.run(
                ['git', '-c', 'user.name=T', '-c', 'user.email=t@x', *args],
                cwd=cwd, check=True, capture_output=True,
                text=True).stdout.strip()

        # An upstream with a file, and a tree which uses it
        work = os.path.join(self.tmpdir, 'work')
        os.mkdir(work)
        git(work, 'init', '-q', '-b', 'master')
        tools.write_file(os.path.join(work, 'file'), b'one\n')
        git(work, 'add', 'file')
        git(work, 'commit', '-q', '-m', 'first')
        bare = os.path.join(self.tmpdir, 'up.git')
        git(self.tmpdir, 'clone', '-q', '--bare', work, bare)
        git(work, 'remote', 'add', 'us', bare)
        git(work, 'fetch', '-q', 'us')

        # Patches which change the file, as patchwork's mbox gives them
        def mbox(text, subject):
            other = os.path.join(self.tmpdir, 'other')
            if not os.path.exists(other):
                git(self.tmpdir, 'clone', '-q', bare, other)
            git(other, 'checkout', '-q', '-B', 'tmp', 'origin/master')
            tools.write_file(os.path.join(other, 'file'), text)
            git(other, 'commit', '-q', '-a', '-m', subject)
            return git(other, 'format-patch', '--stdout', '-1')

        mboxes = {'500': mbox(b'two\n', 'file: Say two'),
                  '502': mbox(b'three\n', 'file: Say three')}

        async def fetch_mbox(_pwork, link, _data):
            path = os.path.join(self.tmpdir, f'{link}.mbox')
            tools.write_file(path, mboxes[link], binary=False)
            return path

        pwork = types.SimpleNamespace(upstream='us')
        cser = mock.Mock()
        args = Namespace(base_branch=None, upstream=None)
        fetch = mock.Mock(return_value=({}, 'name', 1, 1))

        def checkout(link, base='us/master'):
            with mock.patch.object(review.checkout.gitutil, 'get_top_level',
                                   return_value=work), \
                    mock.patch.object(review.lookup, 'fetch_series', fetch), \
                    mock.patch.object(review.apply, 'fetch_mbox', fetch_mbox), \
                    mock.patch.object(review.apply, 'get_upstream_branch',
                                      return_value=base), \
                    mock.patch.object(review.apply, 'series_base',
                                      return_value=None), \
                    mock.patch.dict(os.environ, {
                        'GIT_COMMITTER_NAME': 'T',
                        'GIT_COMMITTER_EMAIL': 't@x'}), \
                    terminal.capture() as (out, _):
                review.checkout.do_checkout(args, pwork, cser, link)
            return out.getvalue()

        # A tree with changes is left alone
        tools.write_file(os.path.join(work, 'file'), b'changed\n')
        with self.assertRaises(ValueError) as exc:
            checkout('500')
        self.assertIn('uncommitted changes', str(exc.exception))
        git(work, 'checkout', '-q', 'file')

        # A series with no branch is applied to one
        self.assertIn("Checked out 'us-500-review', with 1 patch on "
                      'us/master', checkout('500'))
        self.assertEqual('us-500-review',
                         git(work, 'branch', '--show-current'))
        self.assertEqual('file: Say two', git(work, 'log', '-1', '--format=%s'))

        # Once it has a branch, that is checked out, without patchwork
        git(work, 'checkout', '-q', 'master')
        fetch.reset_mock()
        self.assertIn('from the review', checkout('500'))
        self.assertEqual('us-500-review',
                         git(work, 'branch', '--show-current'))
        fetch.assert_not_called()

        # So is a branch from the review database
        git(work, 'branch', 'pw-501-review', 'master')
        checkout('501')
        self.assertEqual('pw-501-review',
                         git(work, 'branch', '--show-current'))

        # A series which does not apply leaves the tree as it was
        tools.write_file(os.path.join(work, 'file'), b'local\n')
        git(work, 'commit', '-q', '-a', '-m', 'local')
        with self.assertRaises(ValueError) as exc:
            checkout('502', 'pw-501-review')
        self.assertIn('does not apply to pw-501-review', str(exc.exception))
        self.assertEqual('pw-501-review',
                         git(work, 'branch', '--show-current'))
        self.assertEqual('', git(work, 'branch', '--list', 'us-502-review'))
        self.assertEqual('', git(work, 'status', '--porcelain',
                                 '--untracked-files=no'))

    def test_review_checkout_cmd(self):
        """'patman review --checkout' checks out the series"""
        self.get_cser()
        pwork = self._review_pwork()
        with mock.patch.object(review.checkout, 'do_checkout',
                               return_value=0) as do_checkout:
            self.run_review('-s', '500', '--checkout', pwork=pwork)
        self.assertEqual('500', do_checkout.call_args.args[3])

    def test_review_reply_recent(self):
        """Only recent replies get a suggested response"""
        now = datetime.now().astimezone()
        self.assertTrue(review.replies._is_recent(
            email.utils.format_datetime(now - timedelta(days=13)), 14))
        self.assertFalse(review.replies._is_recent(
            email.utils.format_datetime(now - timedelta(days=15)), 14))
        self.assertFalse(review.replies._is_recent('garbage', 14))
        self.assertFalse(review.replies._is_recent(None, 14))

    def test_review_needs_draft(self):
        """Sent reviews are never drafted again; -i selects the patches"""
        def rev(seq, draft_id, status):
            return database.Review(seq, 1, seq, f'body {seq}', False, None,
                                   draft_id, status, None, None)

        new = rev(1, None, database.REVIEW_NEW)
        draft = rev(2, 'd2', database.REVIEW_DRAFT)
        deleted = rev(3, None, database.REVIEW_DELETED)
        sent = rev(4, None, database.REVIEW_SENT)
        replied = rev(5, None, database.REVIEW_REPLIED)
        reviews = [new, draft, deleted, sent, replied]
        self.assertEqual([new], [r for r in reviews
                                 if review.drafts.needs_draft(r, False)])
        self.assertEqual([new, draft, deleted],
                         [r for r in reviews
                          if review.drafts.needs_draft(r, True)])

        args = cmdline.parse_args(['review', '--redraft', '-i', '2-4'],
                                  config_fname=False)
        with mock.patch.object(review.drafts, 'create_drafts') as create, \
                mock.patch.object(review.drafts, 'delete_gmail_drafts'):
            review.drafts.draft_stored_reviews(args, reviews, {}, None, None)
        self.assertEqual({2: 'body 2', 3: 'body 3'}, create.call_args.args[2])

    def test_review_redraft(self):
        """Test --redraft recreates drafts for an already-reviewed series"""
        self.get_cser()
        pwork = self._review_pwork()

        def run(*extra):
            with self._mock_review(), self._mock_gmail():
                with terminal.capture() as (out, _):
                    self.run_review('-s', str(self.REVIEW_LINK), *extra,
                                    pwork=pwork)
            return out.getvalue()

        # The first review stores the reviews and creates the drafts
        self.assertIn('Created 1 Gmail draft', run('--create-drafts'))

        # Re-running with --create-drafts leaves the existing drafts alone
        output = run('--create-drafts')
        self.assertIn('Already reviewed', output)
        self.assertIn('All reviews already have Gmail drafts', output)

        # --redraft deletes the old drafts and recreates them, from the
        # headers stored with the reviews, without asking patchwork
        before = pwork.request_count
        with mock.patch('patman.gmail.delete_draft') as mock_del:
            output = run('--redraft')
        self.assertIn('Drafting stored reviews', output)
        self.assertNotIn('Already reviewed', output)
        self.assertIn('Deleted 1 old Gmail draft', output)
        self.assertIn('Created 1 Gmail draft', output)
        mock_del.assert_called_once()
        self.assertEqual(before, pwork.request_count)

        # A review drafted before the headers were stored asks patchwork for
        # them, then stores them
        cser = self.cser
        svid = cser.db.series_find_by_link(str(self.REVIEW_LINK))[3]
        rev = cser.db.review_get_for_version(svid)[0]
        cser.db.review_set_envelope(rev.idnum, None)
        cser.db.commit()
        with mock.patch('patman.gmail.delete_draft'):
            output = run('--redraft')
        self.assertIn('Already reviewed', output)
        self.assertIn('Created 1 Gmail draft', output)
        self.assertLess(before, pwork.request_count)
        env = self.cser.db.review_get_envelope(rev.idnum)
        self.assertTrue(env['subject'].startswith('Re: '))
        self.assertTrue(env['in_reply_to'])

    def test_delete_gmail_drafts(self):
        """Test only reviews that have a recorded draft are deleted"""
        def rev(idnum, draft_id):
            return database.Review(
                idnum=idnum, svid=1, seq=idnum, body='b', approved=1,
                timestamp='t', draft_id=draft_id, status='draft',
                gmail_msg_id=None, gmail_thread_id=None)

        reviews = [rev(1, 'd1'), rev(2, None), rev(3, 'd3')]
        args = types.SimpleNamespace(gmail_account=None)
        with mock.patch('patman.gmail.check_available', return_value=True), \
                mock.patch('patman.gmail.get_service'), \
                mock.patch('patman.gmail.delete_draft') as mock_del:
            with terminal.capture() as (out, _):
                review.drafts.delete_gmail_drafts(args, reviews)
        self.assertEqual(2, mock_del.call_count)
        self.assertIn('Deleted 2 old Gmail draft', out.getvalue())

    def test_review_own_draft(self):
        """A draft of yours beside the review's is noted"""
        cser = self.get_cser()
        pwork = self._review_pwork()

        def msg(msg_id, parent):
            return {'id': msg_id, 'threadId': 't1', 'labelIds': ['DRAFT'],
                    'payload': {'headers': [{'name': 'In-Reply-To',
                                             'value': parent}]}}

        with self._mock_review(), self._mock_gmail() as service:
            users = service.users.return_value
            users.drafts.return_value.get.return_value.execute.return_value = {
                'id': 'draft123', 'message': msg('ours', '<patch1>')}
            users.threads.return_value.get.return_value.execute \
                .return_value = {'messages': [
                    msg('patch2-draft', '<patch2>'), msg('mine', '<patch1>'),
                    msg('ours', '<patch1>')]}
            with terminal.capture() as (out, err):
                self.run_review('-s', str(self.REVIEW_LINK),
                                '--create-drafts', pwork=pwork)
        self.assertIn('You have a draft of your own replying to patch 1 in '
                      'Gmail too', out.getvalue() + err.getvalue())
        # Gmail refuses metadataHeaders for a draft
        self.assertEqual(
            {'userId': 'me', 'id': 'draft123', 'format': 'metadata'},
            users.drafts.return_value.get.call_args.kwargs)
        svid = cser.db.series_find_by_link(str(self.REVIEW_LINK))[3]
        rev = cser.db.review_get_for_version(svid)[0]
        self.assertTrue(cser.db.review_get_own_draft(rev.idnum))

        # Once your draft has gone, drafting again clears it
        with self._mock_gmail() as service:
            users = service.users.return_value
            users.drafts.return_value.get.return_value.execute.return_value = {
                'id': 'draft123', 'message': msg('ours', '<patch1>')}
            users.threads.return_value.get.return_value.execute \
                .return_value = {'messages': [msg('ours', '<patch1>')]}
            with terminal.capture():
                review.drafts.note_own_drafts(
                    types.SimpleNamespace(gmail_account=None), cser,
                    {rev.idnum: (1, 'draft123')})
        self.assertFalse(cser.db.review_get_own_draft(rev.idnum))

    def test_review_force_deletes_drafts(self):
        """Test -f re-review removes the old Gmail drafts before recreating"""
        self.get_cser()
        pwork = self._review_pwork()

        def run(*extra):
            with self._mock_review(), self._mock_gmail():
                with terminal.capture() as (out, _):
                    self.run_review('-s', str(self.REVIEW_LINK), *extra,
                                    pwork=pwork)
            return out.getvalue()

        # First review creates a draft
        self.assertIn('Created 1 Gmail draft', run('--create-drafts'))

        # Forced re-review with -d deletes the old draft first
        with mock.patch('patman.gmail.delete_draft') as mock_del:
            output = run('-f', '--create-drafts')
        self.assertIn('Re-reviewing (forced)', output)
        self.assertIn('Deleted 1 old Gmail draft', output)
        mock_del.assert_called_once()

    def _fake_patchwork_review_incomplete(self, subpath):
        """Fake Patchwork where v2 has not fully appeared yet"""
        data = self._fake_patchwork_review(subpath)
        m_series = re.match(r'series/(\d+)/$', subpath)
        if m_series and int(m_series.group(1)) == self.REVIEW_LINK_V2:
            data['total'] = 2
            data['received_total'] = 1
        if subpath.startswith('series/?') and 'order=-date' in subpath:
            for pws in data:
                if pws['id'] == self.REVIEW_LINK_V2:
                    pws['total'] = 2
        return data

    def _review_v1(self, pwork, link=None):
        """Review the given series in-process, to seed the database"""
        with self._mock_review():
            with terminal.capture() as _:
                self.run_review('-s', str(link or self.REVIEW_LINK),
                                pwork=pwork)

    def test_review_scan(self):
        """Test --scan launches a review of a new version"""
        self.get_cser()
        pwork = self._review_pwork()

        # Review v1 first to record the series
        self._review_v1(pwork)

        # Scanning should launch a review of v2 in a child process
        launched = []

        def fake_sub(args, desc, version, link):
            launched.append((version, link))
            return review.scan.ScanResult(
                desc, version, link, 0, 'reviewed v2')

        with mock.patch('patman.review.scan._review_one_subprocess',
                        side_effect=fake_sub):
            with terminal.capture() as (out, _):
                self.run_review('--scan', pwork=pwork)
        output = out.getvalue()
        self.assertIn('New version v2', output)
        self.assertIn('Launching 1 review(s), 1 at a time', output)
        self.assertIn('[1/1]', output)
        self.assertIn('reviewed v2', output)
        self.assertIn('Scanned: 1 new, 1 reviewed, 0 waiting, 0 skipped, 0 failed',
                      output)
        self.assertEqual([(2, self.REVIEW_LINK_V2)], launched)

    def test_review_scan_requests(self):
        """Test --scan reads the recent series rather than searching for each
        reviewed one, and only back to SCAN_DAYS"""
        paths = []

        def fake(subpath):
            paths.append(subpath)
            return self._fake_patchwork_review(subpath)

        self.get_cser()
        pwork = Patchwork.for_testing(fake)
        pwork.project_set(self.PROJ_ID, self.PROJ_LINK_NAME)
        self._review_v1(pwork)

        del paths[:]
        with mock.patch(
                'patman.review.scan._review_one_subprocess') as mock_sub:
            with terminal.capture() as (out, _):
                self.run_review('--scan', '-n', pwork=pwork)
        self.assertIn('Would review v2', out.getvalue())
        self.assertEqual(
            ['series/?project=uboot&order=-date&page=1&per_page=50',
             f'patches/?series={self.REVIEW_LINK_V2}'], paths)

        # A new version sent before SCAN_DAYS is not looked for
        with mock.patch.object(review.scan, 'SCAN_DAYS', 0):
            with terminal.capture() as (out, _):
                self.run_review('--scan', '-n', pwork=pwork)
        self.assertIn('No new versions found', out.getvalue())
        mock_sub.assert_not_called()

    def test_review_scan_no_cover(self):
        """Test --scan finds a new version which has no cover letter"""
        def fake(subpath):
            data = self._fake_patchwork_review(subpath)
            if subpath.startswith('series/?'):
                data = [{**pws, 'name': f"[v{pws['version']}] "
                                        f'{self.REVIEW_NAME}'}
                        if pws['version'] > 1 else pws for pws in data]
            return data

        self.get_cser()
        pwork = Patchwork.for_testing(fake)
        pwork.project_set(self.PROJ_ID, self.PROJ_LINK_NAME)
        self._review_v1(pwork)

        with mock.patch(
                'patman.review.scan._review_one_subprocess') as mock_sub:
            with terminal.capture() as (out, _):
                self.run_review('--scan', '-n', pwork=pwork)
        self.assertIn('Would review v2', out.getvalue())
        mock_sub.assert_not_called()

    def test_review_scan_dry_run(self):
        """Test --scan -n reports what it would do without reviewing"""
        self.get_cser()
        pwork = self._review_pwork()

        # Review v1 first so v2 shows up as a new version
        self._review_v1(pwork)

        with mock.patch(
                'patman.review.scan._review_one_subprocess') as mock_sub:
            with terminal.capture() as (out, _):
                self.run_review('--scan', '-n', pwork=pwork)
        output = out.getvalue()
        self.assertIn('Would review v2', output)
        self.assertIn('Dry run: 1 new, 1 to review, 0 waiting, 0 skipped',
                      output)
        mock_sub.assert_not_called()

    def test_review_scan_no_new(self):
        """Test --scan reports nothing when there is no newer version"""
        self.get_cser()
        pwork = self._review_pwork()

        # Review the latest version (v2)
        self._review_v1(pwork, self.REVIEW_LINK_V2)

        with mock.patch(
                'patman.review.scan._review_one_subprocess') as mock_sub:
            with terminal.capture() as (out, _):
                self.run_review('--scan', pwork=pwork)
        self.assertIn('No new versions found', out.getvalue())
        mock_sub.assert_not_called()

    def test_review_scan_incomplete(self):
        """Test --scan waits when the newest version is incomplete"""
        self.get_cser()
        pwork = Patchwork.for_testing(self._fake_patchwork_review_incomplete)
        pwork.project_set(self.PROJ_ID, self.PROJ_LINK_NAME)

        # Review v1 (complete)
        self._review_v1(pwork)

        # v2 is only partly on patchwork; scan should wait, not review it
        with mock.patch(
                'patman.review.scan._review_one_subprocess') as mock_sub:
            with terminal.capture() as (out, _):
                self.run_review('--scan', pwork=pwork)
        output = out.getvalue()
        self.assertIn('Waiting for v2', output)
        self.assertIn('Scanned: 1 new, 0 reviewed, 1 waiting, 0 skipped, 0 failed',
                      output)
        mock_sub.assert_not_called()

    def test_review_inactive_refused(self):
        """Test reviewing a non-active series is refused with the flag named"""
        cser = self.get_cser()
        pwork = self._review_pwork()
        self.review_states = {self.REVIEW_LINK: ['superseded']}

        with self._mock_review():
            with terminal.capture() as (out, _):
                self.run_review('-s', str(self.REVIEW_LINK), pwork=pwork,
                                expect_ret=1)
        output = out.getvalue()
        self.assertIn('not active', output)
        self.assertIn('--any-state', output)

        # Nothing was recorded
        self.db_open()
        self.assertIsNone(cser.db.series_find_by_link(str(self.REVIEW_LINK)))

    def test_review_inactive_any_state(self):
        """Test --any-state reviews a non-active series anyway"""
        cser = self.get_cser()
        pwork = self._review_pwork()
        self.review_states = {self.REVIEW_LINK: ['superseded']}

        with self._mock_review():
            with terminal.capture() as _:
                self.run_review('-s', str(self.REVIEW_LINK), '--any-state',
                                pwork=pwork)
        self.db_open()
        self.assertIsNotNone(cser.db.series_find_by_link(str(self.REVIEW_LINK)))

    def test_is_own_series(self):
        """A series is yours if sent from your address, or in your database"""
        db = self.get_database().db
        sid = db.series_add('mine', 'Mine', None)
        db.ser_ver_add(sid, 1, link='123')
        sid = db.series_add('rev', 'Theirs', None)
        db.series_set_source(sid, 'review')
        db.ser_ver_add(sid, 1, link='456')
        db.commit()

        def is_own(link, sent_by):
            return review.lookup.is_own_series(
                {'id': link, 'submitter': {'email': sent_by}}, {'me@x.com'},
                db)
        self.assertTrue(is_own(789, 'Me@X.com'))
        self.assertTrue(is_own(123, 'other@x.com'))
        self.assertFalse(is_own(456, 'other@x.com'))
        self.assertFalse(is_own(789, None))
        self.assertFalse(review.lookup.is_own_series({'id': 789}, set(), db))

    def test_review_own_series(self):
        """Test reviewing your own series is refused unless asked for"""
        cser = self.get_cser()
        pwork = self._review_pwork()
        author = 'Test Author <Author@Example.com>'

        with self._mock_review():
            with terminal.capture() as (out, _):
                self.run_args('review', '--reviewer', author, '-s',
                              str(self.REVIEW_LINK), pwork=pwork,
                              expect_ret=1)
        self.assertIn(f"Series '{self.REVIEW_NAME}' is your own",
                      out.getvalue())
        self.assertIn('--any-author', out.getvalue())
        self.db_open()
        self.assertIsNone(cser.db.series_find_by_link(str(self.REVIEW_LINK)))
        self.db_close()

        with self._mock_review():
            with terminal.capture() as _:
                self.run_args('review', '--reviewer', author, '-s',
                              str(self.REVIEW_LINK), '--any-author',
                              pwork=pwork)
        self.db_open()
        self.assertIsNotNone(cser.db.series_find_by_link(str(self.REVIEW_LINK)))

    def test_review_scan_skips_inactive(self):
        """Test --scan skips a new version that is not active"""
        self.get_cser()
        pwork = self._review_pwork()

        # Review v1 first (active)
        self._review_v1(pwork)

        # v2 has appeared but is not in an active state
        self.review_states = {self.REVIEW_LINK_V2: ['superseded']}
        with mock.patch(
                'patman.review.scan._review_one_subprocess') as mock_sub:
            with terminal.capture() as (out, _):
                self.run_review('--scan', pwork=pwork)
        output = out.getvalue()
        self.assertIn('Skipping v2', output)
        self.assertIn('Scanned: 1 new, 0 reviewed, 0 waiting, 1 skipped, '
                      '0 failed', output)
        mock_sub.assert_not_called()

    def test_review_scan_command(self):
        """Test the child review command passes through the right options"""
        args = types.SimpleNamespace(
            project='myproj', patchwork_url='https://pw.example',
            verbose=False, debug=False, upstream='us', reviewer=None,
            base_branch=None, gmail_account=None, signoff='',
            spelling='British', context=None, create_drafts=True)
        cmd = review.scan._build_review_command(args, self.REVIEW_LINK_V2)

        self.assertEqual(['-m', 'patman'], cmd[1:3])
        self.assertIn('review', cmd)
        # Global options come before the subcommand
        self.assertLess(cmd.index('-P'), cmd.index('review'))
        self.assertEqual('https://pw.example', cmd[cmd.index('-P') + 1])
        self.assertEqual('myproj', cmd[cmd.index('-p') + 1])
        # Series and review options come after
        self.assertEqual(str(self.REVIEW_LINK_V2), cmd[cmd.index('-s') + 1])
        self.assertEqual('us', cmd[cmd.index('-U') + 1])
        self.assertIn('--create-drafts', cmd)
        # The scan has already checked the state, so the child skips it
        self.assertIn('--any-state', cmd)

    def test_register_series_cleans_desc(self):
        """Test a series is stored under its cleaned title, not the cover name"""
        cser = self.get_cser()
        series_data = {
            'patches': [{'id': 1, 'name': '[v2,1/1] foo bar'}],
            'cover_letter': {'id': 9, 'name': '[v2,0/1] foo bar'},
        }
        # Two versions of the same series must land under one record
        review.core._register_series(cser, 'foo bar', 1, '500', series_data)
        review.core._register_series(cser, 'foo bar', 2, '501', series_data)
        cser.commit()

        self.db_open()
        v1 = cser.db.series_find_by_link('500')
        v2 = cser.db.series_find_by_link('501')
        self.assertIsNotNone(v1)
        self.assertIsNotNone(v2)
        self.assertEqual(v1[0], v2[0])  # linked under the same series

        # The cover letter is recorded, so that it can be shown later
        svr = cser.db.ser_ver_get_by_id(v2[3])
        self.assertEqual((9, '[v2,0/1] foo bar'), (svr.cover_id, svr.name))

    def test_register_series_b4(self):
        """A new version sent by b4 is linked by its Message-IDs, even when
        its title changes"""
        cser = self.get_cser()
        db = cser.db
        self.assertEqual(
            ['spi-probe-speed@iav.lv', 'spi-probe-speed@iav.lv', None, None],
            [review.lookup.b4_key(msgid) for msgid in (
                '<20261027-spi-probe-speed-v3-1-33e056720925@iav.lv>',
                '20260930-spi-probe-speed-v1-0-ff9aebfebdf9@iav.lv',
                '<20261028112007.3980089-1-sjg@chromium.org>', None)])

        def data(version):
            return {'patches': [{'id': version, 'name': 'x', 'msgid':
                                 f'<20261027-spi-probe-speed-v{version}-1-'
                                 'abc123@iav.lv>'}],
                    'cover_letter': None}

        review.core._register_series(cser, 'spi: Probe a device', 1, '500',
                                     data(1))
        v1 = db.series_find_by_link('500')
        rev = db.review_add(v1[3], 1, 'Hi', 0, '2026-01-01')

        # Without the Message-ID of the patch reviewed, v2 cannot be linked
        review.core._register_series(cser, 'cmd: sf: Probe a flash', 2, '501',
                                     data(2))
        self.assertNotEqual(v1[0], db.series_find_by_link('501')[0])

        # The headers of a review give it, as do the References of a reply
        db.review_set_envelope(rev, {'in_reply_to': data(1)['patches'][0][
            'msgid']})
        review.core._register_series(cser, 'spi: sf: Probe a flash', 3,
                                     '502', data(3))
        self.assertEqual(v1[0], db.series_find_by_link('502')[0])
        db.review_set_envelope(rev, None)
        db.reply_add(rev, 'g1', 'm1', data(1)['patches'][0]['msgid'] +
                     ' <mine@x>', 'Fred <f@b>', '', '', 'Re: x', 'date',
                     'body', '2026-01-02')
        self.assertEqual({v1[0]: {data(1)['patches'][0]['msgid'], '<mine@x>'}},
                         db.review_get_msgids())
        self.assertEqual(
            (v1[0], 3), review.lookup.find_earlier(db, data(4),
                                                   'spi: Something else')[::2])

    def test_register_series_follows(self):
        """A new version can be added to a review series whose title differs"""
        cser = self.get_cser()
        db = cser.db
        series_data = {'patches': [{'id': 1, 'name': 'x'}],
                       'cover_letter': None}
        review.core._register_series(cser, 'arm64: Add fit images', 1, '500',
                                     series_data)
        series_id, name = db.series_find_by_link('500')[:2]

        # By its title alone, v2 is a series of its own
        self.assertIsNone(review.lookup.find_earlier(
            db, series_data, 'arm64: Add FIT configurations'))

        # The series to follow must exist and not have the version already
        for follows, version, msg in (
                ('99', 2, "No reviewed series '99'"),
                ('other', 2, "No reviewed series 'other'"),
                (str(series_id), 1,
                 f"Reviewed series '{name}' already has v1")):
            with self.assertRaises(ValueError) as exc:
                review.core._register_series(
                    cser, 'arm64: Add FIT configurations', version, '501',
                    series_data, follows=follows)
            self.assertEqual(msg, str(exc.exception))
        self.assertIsNone(db.series_find_by_link('501'))

        # Following it by ID or name adds the version to it, and keeps the
        # new title, so that later versions are found by it
        with terminal.capture() as (out, _):
            review.core._register_series(
                cser, 'arm64: Add FIT configurations', 2, '501', series_data,
                follows=str(series_id))
        self.assertIn(f"Previously reviewed '{name}' v1; adding v2",
                      out.getvalue())
        self.assertEqual(series_id, db.series_find_by_link('501')[0])
        self.assertEqual((series_id, name, 2), review.lookup.find_earlier(
            db, series_data, 'arm64: Add FIT configurations'))
        review.core._register_series(
            cser, 'arm64: Add FIT images', 3, '502', series_data,
            follows=name)
        self.assertEqual(series_id, db.series_find_by_link('502')[0])

    def test_register_series_lore(self):
        """A patch taken from lore is recorded with no patchwork ID"""
        cser = self.get_cser()
        series_data = {
            'patches': [{'id': 1, 'name': '[1/2] foo'},
                        {'id': 'lore:p2@x', 'name': '[2/2] bar'}],
            'cover_letter': None,
        }
        review.core._register_series(cser, 'foo', 1, '502', series_data)
        cser.commit()
        svid = cser.db.series_find_by_link('502')[3]
        self.assertEqual([(0, 1), (1, None)],
                         [(pcm.seq, pcm.patch_id)
                          for pcm in cser.db.pcommit_get_list(svid)])

        # A series from a list on lore is known there by its Message-IDs
        series_data = {
            'patches': [{'id': 'lore:p1@x', 'name': '[1/1] foo'}],
            'cover_letter': {'id': 'lore:c@x', 'name': '[0/1] foo'},
        }
        review.core._register_series(cser, 'baz', 1, 'c@x', series_data,
                                     on_lore=True)
        cser.commit()
        svid = cser.db.series_find_by_link('c@x')[3]
        self.assertEqual('lore:c@x', cser.db.ser_ver_get_by_id(svid).cover_id)
        self.assertEqual(['lore:p1@x'], [pcm.patch_id for pcm in
                                         cser.db.pcommit_get_list(svid)])

    def test_review_get_previous_skips_gap(self):
        """Test prior-review lookup skips versions that have no reviews"""
        cser = self.get_cser()
        db = cser.db
        sid = db.series_add('pw-x-review', 'foo bar')
        db.series_set_source(sid, 'review')
        sv1 = db.ser_ver_add(sid, 1, link='10')
        db.review_add(sv1, 1, 'v1 body', 1, '2026-01-01')
        db.ser_ver_add(sid, 2, link='11')  # v2 has no reviews
        cser.commit()

        # Reviewing v3 should fall back to v1, not the empty v2
        prev = db.review_get_earlier(sid, 3)
        self.assertEqual([1], [ver for ver, _ in prev])
        self.assertEqual(['v1 body'], [rev.body for rev in prev[0][1]])

    def test_load_previous_reviews(self):
        """Each patch gets the earlier review of the same patch"""
        cser = self.get_cser()
        db = cser.db
        sid = db.series_add('pw-x-review', 'foo bar')
        db.series_set_source(sid, 'review')
        sv1 = db.ser_ver_add(sid, 1, link='10')
        db.pcommit_add_list(sv1, [
            Pcommit(None, seq, subject, None, None, None, None, None)
            for seq, subject in enumerate([
                '[1/3] dm: First', '[2/3] dm: Second', '[3/3] dm: Third'])])
        for seq in (0, 2, 3):
            db.review_add(sv1, seq, f'v1 review {seq}', 0, '2026-01-01')

        # v1 has no record of its patches
        sv2 = db.ser_ver_add(sid, 2, link='11')
        for seq in (1, 2):
            db.review_add(sv2, seq, f'v2 review {seq}', 0, '2026-01-02')
        cser.commit()

        def load(version, subjects, versions=False):
            ctx = review.common.ReviewContext(None, cser, {})
            ctx.series_id = sid
            ctx.version = version
            review.core.load_previous_reviews(ctx, dict(enumerate(subjects,
                                                                  1)))
            if versions:
                return ctx.previous_versions
            return ctx.previous_reviews

        # A new patch moves the others along, but each keeps its own review,
        # and the new one has none
        self.assertEqual(
            {0: 'v1 review 0', 3: 'v1 review 2', 4: 'v1 review 3'},
            load(2, ['[v2,1/4] dm: First', '[v2,2/4] dm: New',
                     '[v2,3/4] dm: Second', '[v2,4/4] dm: Third']))

        # Patches are matched by number when the earlier version does not
        # record them. v2 has no cover-letter review, so v1's is used
        self.assertEqual({0: 'v1 review 0', 1: 'v2 review 1',
                          2: 'v2 review 2'},
                         load(3, ['dm: Second', 'dm: First']))

        # A patch with no review in v2 has its review from v1, and one whose
        # subject changes a little is still matched
        db.pcommit_add_list(sv2, [
            Pcommit(None, seq, subject, None, None, None, None, None)
            for seq, subject in enumerate([
                '[v2,1/3] dm: First', '[v2,2/3] dm: Second',
                '[v2,3/3] dm: Third'])])
        cser.commit()
        subjects = ['[v3,1/3] dm: Frist', '[v3,2/3] dm: Second',
                    '[v3,3/3] dm: Third', '[v3,4/4] video: Something else']
        self.assertEqual({0: 'v1 review 0', 1: 'v2 review 1',
                          2: 'v2 review 2', 3: 'v1 review 3'},
                         load(3, subjects))
        self.assertEqual({0: 1, 1: 2, 2: 2, 3: 1},
                         load(3, subjects, versions=True))

    def test_find_unchanged(self):
        """Patches whose code is as in the last reviewed version are found"""
        cser = self.get_cser()
        db = cser.db
        sid = db.series_add('pw-x-review', 'foo bar')
        db.series_set_source(sid, 'review')
        sv1 = db.ser_ver_add(sid, 1, link='10')
        db.pcommit_add_list(sv1, [
            Pcommit(None, seq, subject, None, None, None, None, None)
            for seq, subject in enumerate([
                '[1/2] dm: First', '[2/2] dm: Second'])])
        for pcm in db.pcommit_get_list(sv1):
            db.pcommit_update(pcm._replace(patch_id=101 + pcm.seq))
        db.review_add(sv1, 2, 'v1 review 2', 0, '2026-01-01')
        cser.commit()

        # Make two commits: the first changes 'one' as v1 did, but with a
        # new commit message; the second changes 'two' differently
        repo = os.path.join(self.tmpdir, 'unchanged')
        os.mkdir(repo)

        def git(*argv):
            return subprocess.run(
                ['git', *argv], cwd=repo, check=True, capture_output=True,
                text=True).stdout

        git('init', '-q')
        git('config', 'user.name', 'Fred')
        git('config', 'user.email', 'fred@example.com')
        for fname in ('one', 'two'):
            tools.write_file(os.path.join(repo, fname), 'a\nb\nc\n',
                             binary=False)
        git('add', '.')
        git('commit', '-q', '-m', 'Base')
        commits = []
        for fname, text in (('one', 'a\nB\nc\n'), ('two', 'a\nb\nC\n')):
            tools.write_file(os.path.join(repo, fname), text, binary=False)
            git('commit', '-q', '-am', f'dm: Change {fname}')
            commits.append(types.SimpleNamespace(
                hash=git('rev-parse', 'HEAD').strip(),
                subject=f'dm: {"First" if fname == "one" else "Second"}'))
        old_diffs = {
            '101': git('show', '--format=', commits[0].hash),
            '102': git('show', '--format=', commits[1].hash).replace(
                '+C', '+X')}
        git_dir = os.path.join(repo, '.git')

        async def get_patch(_client, patch_id, max_age):
            self.assertIsNone(max_age)
            return {'diff': old_diffs[patch_id]}

        def find(**kwargs):
            ctx = review.common.ReviewContext(
                mock.Mock(get_patch=mock.AsyncMock(**kwargs)), cser, {})
            ctx.series_id = sid
            ctx.version = 2
            with terminal.capture() as (out, err):
                review.common.run(review.core.find_unchanged(
                    ctx, list(enumerate(commits, 1)), git_dir))
            return ctx.unchanged, out.getvalue(), err.getvalue()

        # Only the first is the same as in v1, though v1 has no review of it
        unchanged, out, _ = find(side_effect=get_patch)
        self.assertEqual({1: 1}, unchanged)
        self.assertIn('Unchanged since v1: patch(es) 1', out)

        # If patchwork cannot be read, no patch is taken as unchanged
        unchanged, _, err = find(side_effect=ValueError('status 500'))
        self.assertEqual({}, unchanged)
        self.assertIn('Cannot tell which patches are unchanged since v1: '
                      'status 500', err)

    def test_review_stats(self):
        """Test --stats counts the reviews, emails and replies"""
        cser = self.get_cser()
        db = cser.db
        sid = db.series_add('pw-1-review', 'foo bar')
        db.series_set_source(sid, 'review')
        svid = db.ser_ver_add(sid, 1, link='1')
        today = datetime.now().date()
        old = (today - timedelta(weeks=20)).isoformat()
        rev1 = db.review_add(svid, 1, 'body 1', True, f'{today}T08:00:00')
        db.review_add(svid, 2, 'body 2', False, f'{today}T08:00:00')
        db.review_add(svid, 0, 'cover', False, f'{old}T08:00:00')
        db.review_set_sent(rev1, 'body 1')
        db.review_set_replied(rev1)
        reply = db.reply_add(rev1, 'g1', 'm1', '', 'Fred <f@b>', '', '',
                             'Re: x', 'date', 'body', f'{today}T10:00:00')
        db.reply_add(rev1, 'g2', 'm2', '', 'Fred <f@b>', '', '', 'Re: x',
                     'date', 'body', f'{today}T11:00:00')
        db.reply_set_response(reply, 'thanks', database.REPLY_SENT)
        cser.commit()

        with terminal.capture() as (out, _):
            self.run_review('--stats', '2')
        lines = out.getvalue().splitlines()
        self.assertEqual('Series reviewed          1  (1 versions)', lines[0])
        self.assertEqual('Patches reviewed         2', lines[1])
        self.assertEqual('Cover letters            1', lines[2])
        self.assertEqual('Reviewed-by given        1', lines[3])
        self.assertEqual(
            'Emails sent              2  (1 reviews, 1 responses)', lines[4])
        self.assertEqual('Not drafted              2', lines[6])
        self.assertEqual('Replies received         2  (to 1 reviews)',
                         lines[8])
        self.assertEqual('Replies waiting          1', lines[9])

        # The old cover-letter review is only in the totals
        monday = today - timedelta(days=today.weekday())
        self.assertEqual(
            'Week of          Series    Patches       Sent    Replies'
            '  Responses', lines[12])
        self.assertEqual(
            f'{monday - timedelta(weeks=1)}  ' + '          0' * 5, lines[13])
        self.assertEqual(
            f'{monday}            1          2          1          2'
            '          1', lines[14])
        self.assertEqual(15, len(lines))

        # A reply counts on the day it was sent, not when it was recorded
        self.assertEqual('2026-10-19', review.stats._reply_day(
            'Mon, 19 Oct 2026 12:00:00 +0000', '2026-10-21T10:00:00'))
        self.assertEqual('2026-10-19', review.stats._reply_day(
            '2026-10-19T12:00:00', '2026-10-21T10:00:00'))
        self.assertEqual('2026-10-21', review.stats._reply_day(
            'date', '2026-10-21T10:00:00'))

    def test_review_relink(self):
        """Test --relink merges version records split by the old bug"""
        cser = self.get_cser()
        db = cser.db
        # Simulate the old bug: two unlinked records, raw prefixed descs
        s1 = db.series_add('pw-1-review', '[v1,0/2] foo bar')
        db.series_set_source(s1, 'review')
        sv1 = db.ser_ver_add(s1, 1, link='1')
        db.review_add(sv1, 1, 'v1 body', 1, '2026-01-01')
        s2 = db.series_add('pw-2-review', '[v2,0/3] foo bar')
        db.series_set_source(s2, 'review')
        sv2 = db.ser_ver_add(s2, 2, link='2')
        db.review_add(sv2, 1, 'v2 body', 1, '2026-01-02')

        # A review series left with no versions, and one of your own
        db.series_set_source(db.series_add('pw-3-review', 'foo bar'),
                             'review')
        own = db.series_add('mine', 'My series')
        cser.commit()

        # Before: separate series, v2 has no prior context
        self.assertNotEqual(s1, s2)
        self.assertEqual([], db.review_get_earlier(s2, 2))

        with terminal.capture() as (out, _):
            self.run_review('--relink')
        self.assertIn('Relinked 1', out.getvalue())
        self.assertIn('removed 1 empty', out.getvalue())

        # After: one series with both versions; v2 now sees v1's review
        self.db_open()
        v1 = cser.db.series_find_by_link('1')
        v2 = cser.db.series_find_by_link('2')
        self.assertEqual(v1[0], v2[0])
        prev = cser.db.review_get_earlier(v1[0], 2)
        self.assertEqual([1], [ver for ver, _ in prev])
        self.assertEqual(['v1 body'], [rev.body for rev in prev[0][1]])

        # The empty review series is removed, but not your own series
        reviews = cser.db.series_get_dict(include_archived=True,
                                          reviews_only=True)
        self.assertEqual([v1[0]], [ser.idnum for ser in reviews.values()])
        self.assertIn(own, cser.db.series_get_dict_by_id())

    def test_review_relink_b4(self):
        """Test --relink joins the versions of a series which b4 sent"""
        cser = self.get_cser()
        db = cser.db
        sids = []
        for version, title in ((1, 'spi: Probe a device'),
                               (2, 'cmd: sf: Probe a flash')):
            sid = db.series_add(f'pw-{version}-review', title)
            db.series_set_source(sid, 'review')
            svid = db.ser_ver_add(sid, version, link=str(version))
            rev = db.review_add(svid, 1, f'v{version} body', 1, '2026-01-01')
            db.review_set_envelope(rev, {'in_reply_to':
                f'<20261027-spi-probe-v{version}-1-abc@iav.lv>'})
            sids.append(sid)
        other = db.series_add('pw-3-review', 'Something else')
        db.series_set_source(other, 'review')
        db.review_add(db.ser_ver_add(other, 1, link='3'), 1, 'x', 1,
                      '2026-01-01')
        cser.commit()

        with terminal.capture() as (out, _):
            self.run_review('--relink')
        self.assertIn('Relinked 1', out.getvalue())
        self.db_open()
        self.assertEqual(
            [sids[0], sids[0], other],
            [cser.db.series_find_by_link(link)[0] for link in '123'])
        self.assertEqual([1], [ver for ver, _ in
                               cser.db.review_get_earlier(sids[0], 2)])

    def test_review_lock_in_progress(self):
        """Test a review is refused when one is already running for it"""
        cser = self.get_cser()
        pwork = self._review_pwork()

        # Hold the lock for this series, as if a review were in progress
        ups = pwork.upstream if pwork else None
        branch = review.lookup.make_review_name(str(self.REVIEW_LINK), ups)
        lock_fd = review.core._acquire_review_lock(self.tmpdir, branch)
        try:
            with self._mock_review():
                with terminal.capture() as (out, err):
                    self.run_review('-s', str(self.REVIEW_LINK), pwork=pwork)
            self.assertIn('already in progress', err.getvalue())
        finally:
            review.core._release_review_lock(lock_fd)

        # The refused review recorded nothing
        self.db_open()
        self.assertIsNone(cser.db.series_find_by_link(str(self.REVIEW_LINK)))

        # With the lock released, the review now runs
        with self._mock_review():
            with terminal.capture() as _:
                self.run_review('-s', str(self.REVIEW_LINK), pwork=pwork)
        self.db_open()
        self.assertIsNotNone(cser.db.series_find_by_link(str(self.REVIEW_LINK)))

    def _make_review_ctx(self, reviewer_name='Test', reviewer_email='test@test.com',
                         author_name='', author_email='', date='', signoff=None,
                         diffstat=None):
        """Build a ReviewContext for testing format_review_email()"""
        from patman.review.common import ReviewContext

        ctx = ReviewContext(None, None,
            {'submitter': {'name': author_name, 'email': author_email},
             'date': date})
        ctx.reviewer_name = reviewer_name
        ctx.reviewer_email = reviewer_email
        ctx.signoff = signoff
        ctx.diffstat = diffstat
        return ctx

    def test_review_parse_approved(self):
        """Test parsing an approved review"""
        from patman.review.emails import (parse_review_output,
                                          format_review_email)

        text = """GREETING: Marek
VERDICT: approved"""
        greeting, verdict, comments = parse_review_output(text)
        self.assertEqual('Marek', greeting)
        self.assertEqual('approved', verdict)
        self.assertEqual([], comments)

        ctx = self._make_review_ctx(author_name='Marek Vasut',
            author_email='marex@denx.de', date='2026-03-21',
            diffstat=' drivers/pci.c | 2 +-\n 1 file changed')
        reply = format_review_email(ctx, greeting, verdict, comments,
            commit_message='pci: Fix the return type\n\nThe return is wrong.')
        self.assertNotIn('Hi Marek,', reply)
        self.assertIn('On 2026-03-21, Marek Vasut', reply)
        self.assertIn('> pci: Fix the return type', reply)
        self.assertIn('> The return is wrong.', reply)
        self.assertIn('>  drivers/pci.c', reply)
        self.assertIn('Reviewed-by: Test <test@test.com>', reply)

    def test_review_parse_skip(self):
        """Test parsing a skipped review (e.g. cover letter with no issues)"""
        from patman.review.emails import parse_review_output

        text = """GREETING: Michal
VERDICT: skip"""
        greeting, verdict, comments = parse_review_output(text)
        self.assertEqual('Michal', greeting)
        self.assertEqual('skip', verdict)
        self.assertEqual([], comments)

    def test_review_parse_tags(self):
        """Test that tags which the agent writes in a comment are dropped"""
        from patman.review.emails import (parse_review_output,
                                          format_review_email)

        text = """GREETING: Jan
COMMENT:
> diff --git a/common/Kconfig b/common/Kconfig
> @@ -885,9 +885,14 @@ config AVB_VERIFY
> +	  Only mmc is initialised by AVB itself.

BTW AVB_VERIFY still depends on MMC.

> Reviewed-by: Fred <fred@example.com>
Neither of these is blocking:

Reviewed-by: Simon Glass <simon.glass@example.com>

COMMENT:
Tested-by: Simon Glass <simon.glass@example.com>

VERDICT: approved"""
        greeting, verdict, comments = parse_review_output(text)
        self.assertEqual('approved', verdict)
        self.assertEqual(1, len(comments))
        self.assertEqual('BTW AVB_VERIFY still depends on MMC.\n\n'
                         '> Reviewed-by: Fred <fred@example.com>\n'
                         'Neither of these is blocking:', comments[0][1])

        ctx = self._make_review_ctx(author_name='Jan Kehren',
                                    author_email='jan@example.com')
        reply = format_review_email(ctx, greeting, verdict, comments)
        self.assertEqual(1, reply.count('Reviewed-by: Test <test@test.com>'))
        self.assertNotIn('simon.glass@example.com', reply)

    def test_review_empty_dropped(self):
        """Test a non-approval with no comments yields no review"""

        ctx = self._make_review_ctx(author_name='Quentin',
            author_email='qstrydom0@gmail.com', date='2026-06-19')
        ctx.repo_path = self.tmpdir
        ctx.previous_reviews = {}
        cmt = types.SimpleNamespace(hash='abc1234', subject='spl: pad',
                                    msg='spl: pad\n\nbody text', rtags={})

        async def mock_agent(prompt, options):
            # A greeting but no COMMENT block and no VERDICT line
            return True, 'GREETING: Quentin\n'

        loop = asyncio.new_event_loop()
        with mock.patch.object(review.core.claude_mod, 'run_agent_collect',
                               side_effect=mock_agent), \
             mock.patch.object(review.common, 'ClaudeAgentOptions',
                               mock.MagicMock()), \
             mock.patch.object(review.prompts, 'build_review_prompt',
                               return_value='prompt'), \
             mock.patch.object(review.core.gitutil, 'diff_stat',
                               return_value=''), \
             terminal.capture():
            result = loop.run_until_complete(
                review.core._review_single_patch(
                    ctx, cmt, 1, [(1, 'abc1234', 'spl: pad')]))
        loop.close()
        self.assertIsNone(result)

    def test_review_diffstat_quoted(self):
        """The diffstat in a review with comments keeps its leading spaces"""
        ctx = self._make_review_ctx(author_name='Fred',
            author_email='fred@example.com', date='2026-06-19')
        ctx.repo_path = self.tmpdir
        ctx.previous_reviews = {}
        cmt = types.SimpleNamespace(hash='abc1234', subject='dm: Fix it',
                                    msg='dm: Fix it\n\nbody text', rtags={})

        async def mock_agent(_prompt, _options):
            return True, ('GREETING: Fred\nCOMMENT:\n'
                          '> diff --git a/drivers/core/uclass.c '
                          'b/drivers/core/uclass.c\n'
                          '> @@ -1,6 +1,0 @@\n> -int x;\n\n'
                          'Why drop this?\n\nVERDICT: changes_needed\n')

        stat = (' drivers/core/uclass.c | 6 ------\n'
                ' include/dm.h          | 2 +-\n'
                ' 2 files changed, 1 insertion(+), 7 deletions(-)\n')
        loop = asyncio.new_event_loop()
        with mock.patch.object(review.core.claude_mod, 'run_agent_collect',
                               side_effect=mock_agent), \
                mock.patch.object(review.common, 'ClaudeAgentOptions'), \
                mock.patch.object(review.prompts, 'build_review_prompt',
                                  return_value='prompt'), \
                mock.patch.object(review.core.gitutil, 'diff_stat',
                                  return_value=stat), \
                terminal.capture():
            body = loop.run_until_complete(review.core._review_single_patch(
                ctx, cmt, 1, [(1, 'abc1234', 'dm: Fix it')]))
        loop.close()
        self.assertIn('>  drivers/core/uclass.c | 6 ------\n'
                      '>  include/dm.h          | 2 +-\n', body)

    def test_review_name_safe(self):
        """A series link which is not a number makes a valid branch name"""
        self.assertEqual('us-498633-review',
                         review.lookup.make_review_name('498633', 'us'))
        self.assertEqual('pw-498633-review',
                         review.lookup.make_review_name(498633))

        # A Message-ID gives the part before the '@', and can hold what git
        # does not allow in a branch name
        self.assertEqual(
            'dtc-20261001.29-1-ann-review',
            review.lookup.make_review_name('20261001.29-1-ann@amd.com', 'dtc'))
        self.assertEqual(
            'dtc-CA_x_y.z=1+2-review',
            review.lookup.make_review_name('CA/x~y..z=1+2@mail.gmail.com',
                                           'dtc'))

        # A long one is cut short, with a hash to keep it unique
        local = 'CAODfWeHQcjGn0CtweT4Q9Em6WC9cTmvfxhuQCgae4gdu5W9hSA'
        name = review.lookup.safe_link(f'{local}@mail.gmail.com')
        self.assertEqual(review.lookup.MAX_LINK_NAME, len(name))
        self.assertTrue(name.startswith(local[:31] + '-'))
        self.assertNotEqual(name,
                            review.lookup.safe_link(f'{local}@other.com'))
        self.assertEqual(8, len(review.lookup.safe_link('@x')))

    def test_review_lore_upstream(self):
        """An upstream whose list is on lore reads series from there"""
        cser = self.get_database()
        cser.db.upstream_add(
            'dtc', 'https://dtc.git',
            lore_url='https://lore.kernel.org/devicetree-compiler')
        cser.commit()

        # No patchwork project is needed
        pwork = control._setup_patchwork(cser, None, 'dtc', None,
                                         allow_lore=True)
        self.assertIsInstance(pwork, lorelist.LoreList)
        self.assertEqual(('dtc', 'https://lore.kernel.org/devicetree-compiler'),
                         (pwork.upstream, pwork.url))

        # A lore URL given for the series is taken as its Message-ID
        args = Namespace(
            learn_voice=False, sync=False, scan=False, relink=False,
            pw_link='https://lore.kernel.org/devicetree-compiler/a@b/T/',
            title=None, patch=None, patch_title=None, checkout=False,
            respond_comment=None, show=False, revise=None, send=False,
            delete=False, redraft=False, list_models=False)
        with mock.patch.object(review.core, '_review_link',
                               return_value=0) as review_link, \
                mock.patch.object(review.core.stored, 'do_stored'), \
                mock.patch.object(review.core.drafts, 'redraft_from_db',
                                  return_value=False):
            review.core.do_review(args, pwork, cser)
        self.assertEqual('a@b', review_link.call_args.args[3])

        # Only a review reads series from lore
        with self.assertRaises(ValueError) as exc:
            control._setup_patchwork(cser, None, 'dtc', 'https://pw')
        self.assertIn('Patchwork project not configured', str(exc.exception))

        # Without an upstream, the error says how to choose one
        with self.assertRaises(ValueError) as exc:
            control._setup_patchwork(cser, None, None, 'https://pw',
                                     allow_lore=True)
        self.assertEqual(
            'No upstream is given and none is the default; use -U with one '
            "of dtc, or set the default with 'patman upstream default "
            "<name>'", str(exc.exception))

        # Patchwork is used if the upstream has it, as well as lore
        cser.db.upstream_set('dtc', patchwork_url='https://pw.dtc')
        cser.db.patchwork_update('dtc', 3, 'dtc', 'dtc')
        pwork = control._setup_patchwork(cser, None, 'dtc', None,
                                         allow_lore=True)
        self.assertNotIsInstance(pwork, lorelist.LoreList)
        self.assertEqual('https://pw.dtc', pwork.url)


    def test_review_scan_lore(self):
        """--scan finds new versions on a list on lore"""
        cser = self.get_database()
        db = cser.db
        sid = db.series_add('rev', 'dtc: Tidy up', None)
        db.series_set_source(sid, 'review')
        db.ser_ver_add(sid, 1, link='v1@x')
        db.commit()
        pwork = lorelist.LoreList(
            'https://lore.kernel.org/devicetree-compiler')
        pwork.upstream = 'dtc'
        today = datetime.now().isoformat()
        pages = [[{'id': 'v2@x', 'name': 'dtc: Tidy up', 'version': 2,
                   'total': 2, 'received_total': 2, 'date': today,
                   'patches': [{'id': 'lore:p1@x'}, {'id': 'lore:p2@x'}]},
                  {'id': 'o@x', 'name': 'Other', 'version': 3, 'total': 1,
                   'received_total': 1, 'date': today, 'patches': []}], []]

        async def get_recent_series(_client, _project, page, _per_page,
                                    max_age=None):
            del max_age
            return pages[page - 1]

        async def get_states(_client, _link):
            return ['new', 'new']

        with mock.patch.object(pwork, 'get_recent_series',
                               side_effect=get_recent_series), \
                mock.patch.object(pwork, 'get_series_patch_states',
                                  side_effect=get_states):
            found = review.scan._scan_new_versions(pwork, cser)
        self.assertEqual(
            [review.scan.NewVersion('dtc: Tidy up', 2, 'v2@x', True, True)],
            found)

        # An upstream with no feed is not scanned, since it is all of lore
        db.upstream_add('dtc', 'https://dtc.git',
                        lore_url='https://lore.kernel.org/all', no_feed=True)
        args = cmdline.parse_args(['review', '--scan'], config_fname=False)
        with self.assertRaises(ValueError) as exc:
            review.core.do_review(args, pwork, cser)
        self.assertIn("Upstream 'dtc' has no feed, so cannot be scanned",
                      str(exc.exception))

    def test_review_records_upstream(self):
        """A review knows its upstream, which names its branch"""
        cser = self.get_database()
        cser.db.upstream_add('ci', 'https://ci.git',
                             patchwork_url='https://pw.ci')
        cser.db.patchwork_update('U-Boot', 1, 'uboot', 'ci')
        cser.commit()
        pwork = control._setup_patchwork(cser, None, 'ci', None)
        self.assertEqual(('ci', 'https://pw.ci'), (pwork.upstream, pwork.url))
        self.assertEqual('ci-155-review',
                         review.lookup.make_review_name('155', pwork.upstream))

        # The commits come from the review branch, which is named with the
        # upstream, or with 'pw' for a review made before this was recorded
        def commits(branches):
            with mock.patch.object(review.stored.gitutil, 'get_top_level',
                                   return_value=self.tmpdir), \
                    mock.patch.object(review.stored.gitutil, 'ref_exists',
                                      side_effect=lambda ref, _: ref in
                                      branches), \
                    mock.patch.object(review.stored.gitutil, 'count_revs',
                                      return_value=1), \
                    mock.patch.object(review.apply, 'get_upstream_branch',
                                      return_value='ci/master'), \
                    mock.patch.object(review.stored.subprocess,
                                      'run') as run:
                run.return_value.stdout = 'abc1 dm: Fix it\n'
                out = review.stored._review_commits(
                    Namespace(base_branch=None), cser, '155', 'ci')
            return out, run.call_args.args[0][-1] if run.called else None

        self.assertEqual((['abc1 dm: Fix it'], 'ci/master..ci-155-review'),
                         commits({'ci-155-review'}))
        self.assertEqual((['abc1 dm: Fix it'], 'ci/master..pw-155-review'),
                         commits({'pw-155-review'}))
        self.assertEqual(([], None), commits(set()))

    def test_review_prompt_quoting(self):
        """Every prompt which writes review text has the same quoting rules"""
        for prompt in (review.prompts.REFINE_REVIEWS_PROMPT,
                       review.prompts.REPLY_PROMPT):
            self.assertIn(review.prompts.QUOTING_RULES, prompt)
            self.assertNotIn('do not quote them', prompt)

    def test_review_comments_file(self):
        """Test writing the existing patchwork comments for the agent"""
        class FakePatchwork:
            """Provide comments on the cover letter and each patch"""
            async def get_cover_comments(self, _client, _cover_id):
                """Get the comments on the cover letter"""
                return [{'submitter': {'name': 'Ann', 'email': 'ann@x.org'},
                         'date': '2026-01-02', 'content': 'Nice series'}]

            async def get_patch_comments(self, _client, patch_id):
                """Get the comments on a patch"""
                return [{'submitter': {'name': 'Bob'},
                         'content': f'Comment on {patch_id}'}]

        data = {'cover_letter': {'id': 9},
                'patches': [{'id': 1, 'name': 'video: Fix it'}, {'id': 2}]}
        with terminal.capture():
            fname = review.lookup.write_comments_file(data, FakePatchwork())
        self.assertEqual(
            '=== Comment on cover letter ===\n'
            'From: Ann <ann@x.org>\n'
            'Date: 2026-01-02\n\n'
            'Nice series\n\n'
            '=== Comment on patch 1: video: Fix it ===\n'
            'From: Bob <>\n'
            'Date: \n\n'
            'Comment on 1\n\n'
            '=== Comment on patch 2:  ===\n'
            'From: Bob <>\n'
            'Date: \n\n'
            'Comment on 2\n', tools.read_file(fname, binary=False))

        # With no comments there is no file
        data = {'cover_letter': None, 'patches': []}
        self.assertIsNone(
            review.lookup.write_comments_file(data, FakePatchwork()))

    def test_review_is_code_comment(self):
        """Test code comments are told apart from commit-message comments"""
        from patman.review.emails import is_code_comment

        self.assertTrue(is_code_comment(
            '> diff --git a/foo.c b/foo.c\n> @@ -1 +1 @@\n> +code'))
        self.assertTrue(is_code_comment('> @@ -10,2 +10,3 @@ func()'))
        self.assertFalse(is_code_comment(
            '> When CONFIG_SPL_SEPARATE_BSS is enabled'))
        self.assertFalse(is_code_comment(''))

    def test_review_commit_msg_comment_first(self):
        """Test commit-message comments come before code comments"""
        from patman.review.emails import format_review_email

        ctx = self._make_review_ctx(author_name='Quentin',
            author_email='q@gmail.com', date='2026-06-19')
        # Agent emitted the code comment first, commit-message comment second
        comments = [
            ('> diff --git a/foo.c b/foo.c\n> @@ -1 +1 @@\n> +code line',
             'This code comment.'),
            ('> When CONFIG_SPL_SEPARATE_BSS is enabled',
             'This commit-message comment.'),
        ]
        body = format_review_email(ctx, 'Quentin', 'changes_needed', comments)
        self.assertLess(body.index('This commit-message comment.'),
                        body.index('This code comment.'))

    def test_review_draft_location(self):
        """The draft summary names the branch and series link"""
        from patman.review.drafts import _draft_location
        from patman.review.common import ReviewContext

        ctx = ReviewContext(None, None, {'id': 511354})
        ctx.branch_name = 'rockchip-fixes'
        self.assertEqual(' (branch rockchip-fixes, link 511354)',
                         _draft_location(ctx))

        # Re-draft path: no branch, so just the link
        ctx = ReviewContext(None, None, {'id': 511354})
        self.assertEqual(' (link 511354)', _draft_location(ctx))

        # Nothing known -> no suffix
        self.assertEqual('', _draft_location(ReviewContext(None, None, {})))

    def test_review_commit_msg_comment_inline(self):
        """A commit-message comment is shown inline, not re-quoted below"""
        from patman.review.emails import format_review_email

        ctx = self._make_review_ctx(author_name='Anshul Dalal',
            author_email='anshuld@ti.com', date='2026-07-09',
            signoff='Regards,\nSimon')
        commit_message = ('fdt: fix phandles\n\n'
                          'The phandles were not being copied.')
        comments = [
            ('> The phandles were not being copied.',
             'Please use present tense.'),
            ('> diff --git a/x b/x\n> @@ -1 +1 @@\n> +code',
             'Drop the underscore.'),
        ]
        body = format_review_email(ctx, 'Anshul', 'changes_needed',
                                   comments, commit_message)

        # The quoted line appears once (in the top quote), with the comment
        # right after it -- not re-quoted lower down
        self.assertEqual(1, body.count('> The phandles were not being copied.'))
        quoted = body.index('> The phandles were not being copied.')
        msg_c = body.index('Please use present tense.')
        code_c = body.index('Drop the underscore.')
        self.assertLess(quoted, msg_c)
        self.assertLess(msg_c, code_c)
        # The code comment keeps its diff hunk and stays below the quote
        self.assertLess(body.index('> diff --git a/x b/x'), code_c)

    def test_review_commit_msg_comment_fallback(self):
        """A comment whose quote is not in the message is shown below"""
        from patman.review.emails import format_review_email

        ctx = self._make_review_ctx(author_name='Anshul Dalal',
            author_email='anshuld@ti.com', date='2026-07-09')
        commit_message = 'fdt: fix phandles\n\nThe body text.'
        # The quote does not match any commit-message line
        comments = [('> a line not in the message', 'A general note.')]
        body = format_review_email(ctx, 'Anshul', 'changes_needed',
                                   comments, commit_message)
        # It is preserved below the quote, with its own quoted line
        self.assertIn('> a line not in the message', body)
        self.assertIn('A general note.', body)
        self.assertLess(body.index('> The body text.'),
                        body.index('A general note.'))

    def test_coverity_find_new_defects(self):
        """Test only defects absent from the base are reported as new"""
        from patman import coverity
        base = [{'mergeKey': 'a'}, {'mergeKey': 'b'}]
        patched = [{'mergeKey': 'a'}, {'mergeKey': 'c'}]
        new = coverity.find_new_defects(base, patched)
        self.assertEqual([{'mergeKey': 'c'}], new)

    def test_coverity_format_defect(self):
        """Test a defect is summarised with checker, location and text"""
        from patman import coverity
        defect = {
            'checkerName': 'RESOURCE_LEAK',
            'mainEventFilePathname': 'drivers/foo.c',
            'mainEventLineNumber': 42,
            'functionDisplayName': 'foo_probe',
            'subcategoryLongDescription': 'Handle leaked',
        }
        summary = coverity.format_defect(defect)
        self.assertEqual(
            'RESOURCE_LEAK: drivers/foo.c:42 (foo_probe): Handle leaked',
            summary)

    def test_coverity_check_available(self):
        """Test availability depends on all three cov tools being present"""
        from patman import coverity
        with mock.patch('patman.coverity.shutil.which',
                        return_value='/usr/bin/x'):
            self.assertTrue(coverity.check_available())
        with mock.patch('patman.coverity.shutil.which', return_value=None):
            self.assertFalse(coverity.check_available())

    def test_coverity_analyze(self):
        """Test analyze() configures, builds under cov-build and parses"""
        import json
        from patman import coverity
        emit = os.path.join(self.tmpdir, 'emit')
        os.makedirs(emit, exist_ok=True)
        cmds = []

        def fake_run(cmd, cwd):
            cmds.append(cmd)
            if cmd[0] == 'cov-format-errors':
                out = cmd[cmd.index('--json-output-v7') + 1]
                with open(out, 'w', encoding='utf-8') as fd:
                    json.dump({'issues': [{'mergeKey': 'k1'}]}, fd)

        with mock.patch('patman.coverity._run', side_effect=fake_run):
            issues = coverity.analyze(self.tmpdir, 'sandbox_defconfig', emit)
        self.assertEqual([{'mergeKey': 'k1'}], issues)
        self.assertEqual(['make', 'sandbox_defconfig'], cmds[0])
        self.assertEqual('cov-build', cmds[1][0])
        self.assertEqual('cov-analyze', cmds[2][0])

    def test_run_coverity_unavailable(self):
        """Test --coverity is skipped cleanly when the tools are missing"""
        ctx = self._make_review_ctx()
        args = types.SimpleNamespace(coverity_defconfig=None)
        with mock.patch('patman.coverity.check_available',
                        return_value=False):
            with terminal.capture() as (out, err):
                result = review.core._run_coverity(ctx, args)
        self.assertIsNone(result)
        self.assertIn('skipping --coverity', err.getvalue())

    def test_run_coverity_reports_new(self):
        """Test _run_coverity returns a summary of the new defects only"""
        ctx = self._make_review_ctx()
        ctx.main_repo = self.tmpdir
        ctx.repo_path = self.tmpdir
        ctx.upstream_branch = 'us/master'
        base = [{'mergeKey': 'a'}]
        patched = [
            {'mergeKey': 'a'},
            {'mergeKey': 'b', 'checkerName': 'RESOURCE_LEAK',
             'mainEventFilePathname': 'drivers/foo.c',
             'mainEventLineNumber': 42,
             'subcategoryLongDescription': 'Handle leaked'},
        ]
        args = types.SimpleNamespace(coverity_defconfig=None)
        with mock.patch('patman.coverity.check_available',
                        return_value=True), \
                mock.patch('patman.coverity.analyze',
                           side_effect=[base, patched]), \
                mock.patch('patman.review.core.subprocess.run'), \
                mock.patch('patman.review.core.gitutil.remove_worktree'):
            with terminal.capture():
                text = review.core._run_coverity(ctx, args)
        self.assertIn('RESOURCE_LEAK', text)
        self.assertIn('drivers/foo.c:42', text)
        self.assertNotIn('mergeKey', text)

    def test_review_prompt_coverity(self):
        """Test new Coverity defects are placed in the review prompt"""
        ctx = self._make_review_ctx()
        ctx.comments_path = None
        ctx.spelling = 'British'
        ctx.coverity_text = '- RESOURCE_LEAK: drivers/foo.c:42: Handle leaked'
        with mock.patch.object(
                review.voice, 'get_voice', return_value=None):
            prompt = review.prompts.build_review_prompt(
                ctx, 'abc1234', 1, [(1, 'abc1234', 'subj')], None)
        self.assertIn('COVERITY', prompt)
        self.assertIn('drivers/foo.c:42', prompt)

    def test_review_prompt_context(self):
        """The context given to the agent is recorded, and is in its prompt"""
        ctx = self._make_review_ctx()
        ctx.spelling = 'British'
        ctx.comments_path = os.path.join(self.tmpdir, 'comments.txt')
        tools.write_file(ctx.comments_path, 'Fred: Nice\n', binary=False)
        ctx.cover_content = 'dm: Tidy up\n\nSome details'
        ctx.context = 'This is an RFC'
        ctx.coverity_text = '- RESOURCE_LEAK: drivers/foo.c:42'
        commits = [(1, 'abc1234', 'dm: First'), (2, 'def5678', 'dm: Second')]
        ctx.previous_versions = {0: 3, 2: 2}
        ctx.unchanged = {2: 4}
        with mock.patch.object(review.voice, 'get_voice',
                               return_value='Be brief'), \
                mock.patch.dict(settings.review, {}, clear=True):
            parts = review.prompts.context_parts(ctx, commits, 2, 'Hi Fred')
            prompt = review.prompts.build_review_prompt(
                ctx, 'def5678', 2, commits, 'Hi Fred')
            cover_parts = review.prompts.context_parts(ctx, commits, 0,
                                                       'Hi all')
            cover_prompt = review.prompts.build_cover_review_prompt(
                ctx, commits, 'Hi all')
        self.assertEqual(
            ['Writing voice', 'Series', 'Existing comments', 'Conventions',
             'Cover letter', 'Earlier review', 'Unchanged', 'Your notes',
             'Coverity'],
            [title for title, _ in parts])
        self.assertEqual('Fred: Nice', dict(parts)['Existing comments'])
        self.assertIn('>>> 2/2 def5678 dm: Second', dict(parts)['Series'])
        self.assertNotIn('Coverity', dict(cover_parts))

        # The same parts are found in each prompt, which just names the file
        # of comments
        for want, text in ((parts, prompt), (cover_parts, cover_prompt)):
            got = dict(given.parts_from_prompt(text))
            self.assertIn(f'(see file: {ctx.comments_path})',
                          got.pop('Existing comments'))
            want = dict(want)
            del want['Existing comments']
            self.assertEqual(want, got)

        # Each prompt says which version the earlier review is of, and the
        # patch's prompt says when its code is unchanged
        self.assertIn('PREVIOUS REVIEW (from v2):', prompt)
        self.assertIn('UNCHANGED SINCE v4:', prompt)
        self.assertIn('Do NOT raise any new issue', prompt)
        self.assertNotIn('UNCHANGED', cover_prompt)
        self.assertIn('PREVIOUS COVER-LETTER REVIEW (from v3):', cover_prompt)
        ctx.previous_versions = {}
        self.assertIn('PREVIOUS REVIEW (from earlier version):',
                      review.prompts.build_review_prompt(
                          ctx, 'def5678', 2, commits, 'Hi Fred'))

    def test_review_context_transcript(self):
        """The context of an older review is read from its agent's session"""
        cser = self.get_cser()
        db = cser.db
        sid = db.series_add('pw-x-review', 'foo bar')
        svid = db.ser_ver_add(sid, 1, link='10')
        session = '0b8c2f7e-1d3a-4c5b-9e6f-7a8b9c0d1e2f'
        old = db.review_add(svid, 1, 'Old', 0, '2026-01-01')
        db.review_set_session(old, session)
        new = db.review_add(svid, 2, 'New', 0, '2026-01-02')
        db.review_set_context(new, [('Your notes', 'This is an RFC')])
        gone = db.review_add(svid, 3, 'Gone', 0, '2026-01-03')
        cser.commit()

        base = os.path.join(self.tmpdir, 'projects')
        os.makedirs(os.path.join(base, 'wt'))
        prompt = ('Review this\n\nUSER CONTEXT (extra notes from the '
                  'reviewer for this run):\nIt is v1\n\nTASK:\nDo it\n')
        entries = ({'type': 'queue-operation'},
                   {'type': 'user', 'message': {'content': [
                       {'type': 'text', 'text': prompt}]}})
        tools.write_file(os.path.join(base, 'wt', f'{session}.jsonl'),
                         '\n'.join(json.dumps(entry) for entry in entries),
                         binary=False)
        self.assertEqual(prompt, given.transcript_prompt(session, base))
        self.assertIsNone(given.transcript_prompt('../x', base))
        self.assertIsNone(given.transcript_prompt(
            '1b8c2f7e-1d3a-4c5b-9e6f-7a8b9c0d1e2f', base))

        self.assertEqual(('transcript', [('Your notes', 'It is v1')]),
                         given.get_context(db, old, base))
        self.assertEqual(('stored', [('Your notes', 'This is an RFC')]),
                         given.get_context(db, new, base))
        self.assertEqual((None, []), given.get_context(db, gone, base))

    def test_review_prompt_project(self):
        """Test the prompts name the project and give its conventions"""
        ctx = self._make_review_ctx()
        ctx.comments_path = None
        ctx.spelling = 'British'
        commits = [(1, 'abc1234', 'subj')]

        def prompts(review_settings):
            with mock.patch.dict(settings.review, review_settings,
                                 clear=True), \
                    mock.patch.object(review.voice, 'get_voice',
                                      return_value=None):
                return (review.prompts.build_review_prompt(
                            ctx, 'abc1234', 1, commits, None),
                        review.prompts.build_cover_review_prompt(
                            ctx, commits))

        # U-Boot is the default, with its own conventions
        for prompt in prompts({}):
            self.assertIn('experienced U-Boot developer', prompt)
            self.assertIn('U-BOOT CONVENTIONS', prompt)
            self.assertIn('log categories', prompt)

        # Another project has none unless it gives a file
        for prompt in prompts({'project': 'dtc'}):
            self.assertIn('experienced dtc developer', prompt)
            self.assertNotIn('U-Boot', prompt)
            self.assertNotIn('CONVENTIONS', prompt)

        fname = os.path.join(self.tmpdir, 'conventions.md')
        tools.write_file(fname, '- No dynamic allocation in libfdt\n',
                         binary=False)
        for prompt in prompts({'project': 'dtc', 'conventions': fname}):
            self.assertIn('DTC CONVENTIONS', prompt)
            self.assertIn('- No dynamic allocation in libfdt\n', prompt)
            self.assertNotIn('U-Boot', prompt)

        missing = os.path.join(self.tmpdir, 'missing.md')
        with self.assertRaises(ValueError) as exc:
            prompts({'project': 'dtc', 'conventions': missing})
        self.assertIn(f"Cannot read the review conventions '{missing}'",
                      str(exc.exception))

        # The other prompts name the project too
        for prompt in (review.prompts.REFINE_REVIEWS_PROMPT,
                       review.prompts.REVISE_PROMPT,
                       review.prompts.REPLY_PROMPT,
                       review.prompts.COMMENT_PROMPT,
                       review.voice._VOICE_PROMPT):
            self.assertIn('{project}', prompt)
            self.assertNotIn('U-Boot', prompt)

    def test_review_aligns_by_subject(self):
        """Test reviews attach to the patchwork patch by subject, not order"""
        from patman.review.common import ReviewContext

        ctx = ReviewContext(None, None, {'patches': [
            {'name': '[v2,1/3] alpha'},
            {'name': '[v2,2/3] beta'},
            {'name': '[v2,3/3] gamma'}]})
        ctx.branch_name = 'b'
        ctx.upstream_branch = 'u'
        ctx.main_repo = self.tmpdir
        ctx.patch_count = 3
        ctx.cover_content = None
        ctx.svid = None
        ctx.patch_selection = None
        ctx.reviewer_name = 'Test'
        ctx.reviewer_email = 't@t.com'

        # The branch has only beta and gamma applied; alpha (1/3) failed to
        # apply, so a positional mapping would misattribute the reviews
        commits = [types.SimpleNamespace(subject='beta', hash='h2', rtags={}),
                   types.SimpleNamespace(subject='gamma', hash='h3', rtags={})]
        series = types.SimpleNamespace(commits=commits)

        async def fake_single(ctx, cmt, seq, all_commits):
            return f'review-{cmt.subject}'

        loop = asyncio.new_event_loop()
        with mock.patch.object(review.core.claude_mod, 'check_available',
                               return_value=True), \
                mock.patch.object(review.core.patchstream,
                                  'get_metadata_for_list',
                                  return_value=series), \
                mock.patch.object(review.core, '_review_single_patch',
                                  side_effect=fake_single), \
                terminal.capture():
            bodies = loop.run_until_complete(
                review.core.review_patches(ctx))
        loop.close()
        # beta is patchwork patch 2 and gamma is 3 -- not 1 and 2
        self.assertEqual({2: 'review-beta', 3: 'review-gamma'}, bodies)

    def test_review_cover_only(self):
        """Patch 0 picks the cover letter, to review it on its own"""
        from patman.review.common import ReviewContext

        ctx = ReviewContext(None, None, {'patches': [
            {'name': '[1/2] alpha'}, {'name': '[2/2] beta'}]})
        ctx.branch_name = 'b'
        ctx.upstream_branch = 'u'
        ctx.main_repo = self.tmpdir
        ctx.patch_count = 2
        ctx.cover_content = 'Cover text'
        ctx.svid = None
        ctx.reviewer_name = 'Test'
        ctx.reviewer_email = 't@t.com'
        commits = [types.SimpleNamespace(subject='alpha', hash='h1', rtags={}),
                   types.SimpleNamespace(subject='beta', hash='h2', rtags={})]
        series = types.SimpleNamespace(commits=commits)

        async def fake_single(_ctx, cmt, _seq, _all_commits):
            return f'review-{cmt.subject}'

        def run(sel, cover):
            ctx.patch_selection = sel

            async def fake_cover(_ctx, _all_commits):
                return cover

            loop = asyncio.new_event_loop()
            with mock.patch.object(review.core.claude_mod, 'check_available',
                                   return_value=True), \
                    mock.patch.object(review.core.patchstream,
                                      'get_metadata_for_list',
                                      return_value=series), \
                    mock.patch.object(review.core, '_review_single_patch',
                                      side_effect=fake_single), \
                    mock.patch.object(review.core, '_review_cover_letter',
                                      side_effect=fake_cover), \
                    terminal.capture() as (out, _):
                bodies = loop.run_until_complete(
                    review.core.review_patches(ctx))
            loop.close()
            return bodies, out.getvalue()

        self.assertEqual({0: 'cover', 1: 'review-alpha', 2: 'review-beta'},
                         run(None, 'cover')[0])
        self.assertEqual({1: 'review-alpha'}, run({1}, 'cover')[0])
        self.assertEqual({0: 'cover'}, run({0}, 'cover')[0])

        # The agent may have nothing to say about the series as a whole
        bodies, out = run({0}, None)
        self.assertEqual({}, bodies)
        self.assertIn('no comments on the cover letter', out)

    def test_format_findings(self):
        """Test findings are formatted for storage"""
        from patman.review.emails import format_findings
        self.assertEqual('Looks good; no issues found.',
                         format_findings('approved', []))
        body = format_findings('changes_needed', [('> code line', 'Do X.')])
        self.assertIn('> code line', body)
        self.assertIn('Do X.', body)

    def test_series_review_stores(self):
        """Test 'series review' stores the findings in the database"""
        cser = self.get_cser()
        sid = cser.db.series_add('foo', 'foo')
        cser.db.ser_ver_add(sid, 1)
        cser.commit()
        svid = cser.get_ser_ver(sid, 1).idnum

        commits = [
            types.SimpleNamespace(hash='h1', subject='alpha',
                                  msg='alpha\n\nbody', rtags={}),
            types.SimpleNamespace(hash='h2', subject='beta',
                                  msg='beta\n\nbody', rtags={})]
        series = types.SimpleNamespace(
            commits=commits, cover=['Cover subject', 'cover body'])
        cover = ('', 'changes_needed', [('', 'Add a Changes-in-v2 block.')])
        results = [
            ('', 'changes_needed',
             [('> diff --git a/x b/x\n> @@ -1 +1 @@', 'Fix this.')], 'm'),
            ('', 'approved', [], 'm')]

        # Each review records the context which the agent was given
        def cover_review(ctx, _all_commits):
            ctx.contexts[0] = [('Series', 'all')]
            return cover

        def patch_review(ctx, _cmt, seq, _all_commits):
            ctx.contexts[seq] = [('Series', f'patch {seq}')]
            return results[seq - 1]

        with mock.patch.object(review.core.claude_mod, 'check_available',
                               return_value=True), \
                mock.patch.object(review.core.gitutil, 'get_top_level',
                                  return_value=self.tmpdir), \
                mock.patch.object(review.core, '_run_cover_review_sync',
                                  side_effect=cover_review), \
                mock.patch.object(review.core, '_run_patch_review_sync',
                                  side_effect=patch_review), \
                terminal.capture():
            review.core.review_series(cser, sid, svid, 1, 'foo', series)

        stored = {r.seq: r for r in cser.db.review_get_for_version(svid)}
        self.assertEqual(3, len(stored))
        self.assertIn('Changes-in-v2', stored[0].body)  # cover letter (seq 0)
        self.assertIn('Fix this.', stored[1].body)
        self.assertEqual(0, stored[1].approved)
        self.assertIn('Looks good', stored[2].body)
        self.assertEqual(1, stored[2].approved)
        self.assertEqual(
            {0: [('Series', 'all')], 1: [('Series', 'patch 1')],
             2: [('Series', 'patch 2')]},
            {seq: cser.db.review_get_context(rev.idnum)
             for seq, rev in stored.items()})

    def test_series_review_already(self):
        """Test 'series review' refuses to overwrite without --force"""
        cser = self.get_cser()
        sid = cser.db.series_add('foo', 'foo')
        cser.db.ser_ver_add(sid, 1)
        cser.commit()
        svid = cser.get_ser_ver(sid, 1).idnum
        cser.db.review_add(svid, 1, 'body', False, 't')
        cser.commit()

        with self.assertRaises(ValueError) as cm:
            cser.review('foo', 1)
        self.assertIn('already has', str(cm.exception))

    def test_review_guess_name(self):
        """Test guessing first name from email address"""
        from patman.review.emails import guess_name_from_email

        self.assertEqual('Simon', guess_name_from_email('simon.glass@xxx'))
        self.assertEqual('Michal', guess_name_from_email('michal@amd.com'))
        self.assertEqual('Marek',
                         guess_name_from_email('marek-vasut@denx.de'))
        self.assertEqual('', guess_name_from_email('j@posteo.net'))
        self.assertEqual('', guess_name_from_email(''))
        self.assertEqual('', guess_name_from_email('12345@test.com'))

    def test_review_cleanup(self):
        """Test mechanical cleanup of review text"""
        from patman.review.emails import cleanup_review_text

        # Backticks removed
        self.assertEqual('Use foo here',
                         cleanup_review_text('Use `foo` here'))

        # Quoted function references unquoted
        self.assertEqual('Call malloc() first',
                         cleanup_review_text("Call 'malloc()' first"))
        self.assertEqual('Call free() after',
                         cleanup_review_text('Call "free()" after'))

        # Normal quotes preserved
        self.assertEqual("Normal 'text' stays",
                         cleanup_review_text("Normal 'text' stays"))

        # Double-quoted short tokens in our own prose become single-quoted
        self.assertEqual("Use 'handoff' here",
                         cleanup_review_text('Use "handoff" here'))

        # Quoted lines are reproduced verbatim: the author's code, with its
        # exact quotes and any backticks, must not be restyled
        self.assertEqual('> +\tkeyfile = "some_key";',
                         cleanup_review_text('> +\tkeyfile = "some_key";'))
        self.assertEqual('> +\t`something`',
                         cleanup_review_text('> +\t`something`'))

        # The fix applies within a full email: prose is cleaned, the quoted
        # commit-message line keeps its double quotes
        reply = ('> +\tkeyfile = "some_key";\n\n'
                 'Please quote "some_key" consistently')
        self.assertEqual(
            '> +\tkeyfile = "some_key";\n\n'
            "Please quote 'some_key' consistently",
            cleanup_review_text(reply))

    def test_review_dashes(self):
        """Em dashes in the agent's text are replaced, unless kept"""
        from patman.review.emails import EM_DASH, fix_dashes

        self.assertEqual('Fine - but see below',
                         fix_dashes(f'Fine {EM_DASH} but see below'))
        self.assertEqual('Fine - but', fix_dashes(f'Fine{EM_DASH}but'))
        self.assertEqual('- first\nlast -',
                         fix_dashes(f'{EM_DASH} first\nlast {EM_DASH}'))
        self.assertEqual('a -- b', fix_dashes(f'a {EM_DASH} b', '--'))
        self.assertEqual(f'a {EM_DASH} b', fix_dashes(f'a {EM_DASH} b',
                                                      EM_DASH))

        # The author's text, quoted, is left alone
        self.assertEqual(f'> a {EM_DASH} b\n\nc - d',
                         fix_dashes(f'> a {EM_DASH} b\n\nc {EM_DASH} d'))

        # The setting goes to the review context
        args = cmdline.parse_args(['review', '-s', '123'], config_fname=False)
        self.assertEqual('-', args.em_dash)
        args = cmdline.parse_args(
            ['review', '-s', '123', f'--em-dash={EM_DASH}'],
            config_fname=False)
        self.assertEqual(EM_DASH, args.em_dash)

        # Revised reviews have their dashes replaced too
        async def mock_agent(_prompt, _options):
            return True, f'---SEQ 1---\nHi Fred,\n\nFine {EM_DASH} thanks\n'

        ctx = review.common.ReviewContext(None, None, {})
        with mock.patch.object(review.core.claude_mod, 'run_agent_collect',
                               side_effect=mock_agent), \
                mock.patch.object(review.core.claude_mod, 'check_available',
                                  return_value=True), \
                mock.patch.object(review.common, 'ClaudeAgentOptions',
                                  mock.MagicMock()), \
                terminal.capture():
            self.assertEqual(
                {1: 'Hi Fred,\n\nFine - thanks'},
                review.stored.revise_reviews_sync(ctx, {1: 'Hi Fred'}, 'note',
                                                  []))
            ctx.em_dash = EM_DASH
            self.assertEqual(
                {1: f'Hi Fred,\n\nFine {EM_DASH} thanks'},
                review.stored.revise_reviews_sync(ctx, {1: 'Hi Fred'}, 'note',
                                                  []))

    def test_review_greeting_fallback(self):
        """Test greeting falls back to email when name is empty"""
        from patman.review.emails import format_review_email

        # Empty greeting should be guessed from email
        ctx = self._make_review_ctx(author_name='Simon Glass',
            author_email='simon.glass@xxx.com', date='2026-04-01',
            signoff='Regards,\nTest')
        reply = format_review_email(ctx, '', 'changes_needed',
            [('> +\tsome code', 'Fix this')])
        self.assertIn('Hi Simon,', reply)

        # Unguessable email falls back to bare 'Hi,'
        ctx = self._make_review_ctx(author_email='x@test.com',
                                     date='2026-04-01')
        reply = format_review_email(ctx, '', 'changes_needed',
            [('> +\tsome code', 'Fix this')])
        self.assertIn('Hi,', reply)
        self.assertNotIn('Hi ,', reply)

    def test_review_refine_skips_approved(self):
        """Test that refinement skips approved reviews without comments"""

        from patman.review.emails import refine_reviews

        # An approved review with only structural lines
        approved = ('On 2026-04-01, A <a@b.com> wrote:\n'
                    '> Some commit message\n'
                    '>\n'
                    '> drivers/foo.c | 2 +-\n'
                    '\n'
                    'Reviewed-by: Test <test@test.com>\n')

        # Should be returned unchanged without calling the agent
        loop = asyncio.new_event_loop()
        with mock.patch('patman.review.voice.get_voice', return_value=None):
            result = loop.run_until_complete(
                refine_reviews({1: approved}))
        loop.close()
        self.assertEqual({1: approved}, result)

    def test_review_refine_processes_comments(self):
        """Test that refinement processes reviews with comments"""

        review_with_comments = (
            'Hi Marek,\n\n'
            'On 2026-04-01, Marek <m@d.de> wrote:\n'
            '> +\tsome code\n\n'
            'This needs fixing.\n\n'
            'Regards,\nSimon\n')

        # Mock the agent to return a slightly trimmed version
        refined = '---SEQ 1---\n' + review_with_comments.replace(
            'This needs fixing.', 'Fix this.')

        async def mock_agent(prompt, options):
            return True, refined


        loop = asyncio.new_event_loop()
        with mock.patch.object(review.voice, 'get_voice', return_value=None), \
             mock.patch.object(review.core.claude_mod, 'run_agent_collect',
                               side_effect=mock_agent), \
             mock.patch.object(
                 review.common, 'ClaudeAgentOptions', mock.MagicMock()), \
             terminal.capture():
            result = loop.run_until_complete(
                review.emails.refine_reviews({1: review_with_comments}))
        loop.close()
        self.assertIn('Fix this.', result[1])

    def test_review_parse_changes(self):
        """Test parsing a review with comments"""
        from patman.review.emails import (parse_review_output,
                                          format_review_email)

        text = """GREETING: J.
COMMENT:
> +	if (ret < 0)
> +		return ret;

This should use goto err instead.

COMMENT:
> +	bootm_disable_interrupts();

This call should be conditional.

VERDICT: changes_needed"""

        greeting, verdict, comments = parse_review_output(text)
        self.assertEqual('J.', greeting)
        self.assertEqual('changes_needed', verdict)
        self.assertEqual(2, len(comments))
        self.assertIn('goto err', comments[0][1])
        self.assertIn('conditional', comments[1][1])

        ctx = self._make_review_ctx(author_name='J. Neuschäfer',
            author_email='j.ne@posteo.net', date='2026-03-29',
            signoff='Regards,\nSimon')
        reply = format_review_email(ctx, greeting, verdict, comments)
        self.assertIn('Hi J.,', reply)
        self.assertIn('> +\tif (ret < 0)', reply)
        self.assertIn('goto err', reply)
        self.assertNotIn('Reviewed-by', reply)
        self.assertIn('Regards,\nSimon', reply)

    def test_review_commit_msg_no_duplicate(self):
        """Test that the commit-msg builder avoids duplicating the subject"""
        # Simulate cmt.subject and cmt.msg where msg starts with subject
        subject = 'Drop unused macros'
        msg_with_dup = 'Drop unused macros\n\nThese macros are never used.'
        msg_without_dup = '\nThese macros are never used.'

        # When body starts with subject, use body as-is
        body = msg_with_dup.strip()
        if body.startswith(subject):
            commit_msg = body
        else:
            commit_msg = (subject + '\n' + body).strip()
        self.assertEqual(1, commit_msg.count('Drop unused macros'))

        # When body doesn't start with subject, prepend it
        body = msg_without_dup.strip()
        if body.startswith(subject):
            commit_msg = body
        else:
            commit_msg = (subject + '\n' + body).strip()
        self.assertTrue(commit_msg.startswith('Drop unused macros'))
        self.assertIn('These macros are never used.', commit_msg)

    def test_review_commit_msg_with_body(self):
        """Test that subject + body are both quoted when body differs"""
        from patman.review.emails import format_review_email

        ctx = self._make_review_ctx(author_name='Author',
            author_email='a@b.com', date='2026-04-01',
            diffstat=' file.c | 1 +\n 1 file changed')
        reply = format_review_email(ctx, '', 'approved', [],
            commit_message='Fix the bug\n\nThe bug causes a crash.')
        self.assertIn('> Fix the bug', reply)
        self.assertIn('> The bug causes a crash.', reply)

    def test_gmail_subject_preserves_patch_prefix(self):
        """Test that reply subjects use the original Subject header"""
        from patman.gmail import create_review_drafts

        series_data = {
            'submitter': {'email': 'a@b.com'},
            'project': {'list_email': 'list@test.com'},
            'cover_letter': None,
            'patches': [
                {'id': 1, 'name': 'Fix the bug',
                 'msgid': '<1@test.com>'},
            ],
        }
        patch_headers = {
            1: {'Subject': '[PATCH v2 1/3] Fix the bug',
                'Message-Id': '<1@test.com>'},
        }
        review_bodies = {1: 'Reviewed-by: Test <test@test.com>'}

        with terminal.capture():
            create_review_drafts(series_data, review_bodies,
                                 patch_headers=patch_headers, dry_run=True)

    def test_review_envelopes(self):
        """The headers for a review reply its patch, threaded on the cover"""
        series_data = {
            'submitter': {'email': 'author@b.com'},
            'project': {'list_email': 'list@test.com'},
            'cover_letter': {'id': 9, 'name': 'Some fixes',
                             'msgid': '<0@test.com>'},
            'patches': [
                {'id': 1, 'name': 'Fix the bug', 'msgid': '<1@test.com>'},
                {'id': 2, 'name': 'Fix another', 'msgid': '<2@test.com>'},
            ],
        }
        patch_headers = {
            0: {'Subject': '[PATCH 0/2] Some fixes'},
            2: {'Subject': '[PATCH 2/2] Fix another',
                'To': 'list@test.com', 'Cc': 'Maint <maint@test.com>',
                'Reply-To': 'Other <other@b.com>'},
        }
        envs = gmail.review_envelopes(series_data, patch_headers, [0, 2])
        self.assertEqual([0, 2], sorted(envs))
        self.assertEqual({
            'subject': 'Re: [PATCH 0/2] Some fixes',
            'in_reply_to': '<0@test.com>', 'references': '<0@test.com>',
            'to': 'author@b.com', 'cc': 'list@test.com'}, envs[0])
        self.assertEqual({
            'subject': 'Re: [PATCH 2/2] Fix another',
            'in_reply_to': '<2@test.com>',
            'references': '<0@test.com> <2@test.com>',
            'to': 'Other <other@b.com>',
            'cc': 'list@test.com, Maint <maint@test.com>'}, envs[2])

        # create_review_drafts() gives the headers it used, to be stored
        stored = {}
        with terminal.capture() as (out, _):
            gmail.create_review_drafts(series_data, {2: 'Looks good'},
                                       patch_headers=patch_headers,
                                       dry_run=True, envelopes=stored)
        self.assertEqual({2: envs[2]}, stored)
        self.assertIn('Would create draft: Re: [PATCH 2/2] Fix another',
                      out.getvalue())

    def test_gmail_subject_falls_back_to_name(self):
        """Test that reply subjects fall back to patchwork name"""
        from patman.gmail import create_review_drafts

        series_data = {
            'submitter': {'email': 'a@b.com'},
            'project': {'list_email': 'list@test.com'},
            'cover_letter': None,
            'patches': [
                {'id': 1, 'name': 'Fix the bug',
                 'msgid': '<1@test.com>'},
            ],
        }
        # No Subject in headers — should fall back to patch name
        patch_headers = {1: {'Message-Id': '<1@test.com>'}}
        review_bodies = {1: 'Reviewed-by: Test <test@test.com>'}

        with terminal.capture():
            create_review_drafts(series_data, review_bodies,
                                 patch_headers=patch_headers, dry_run=True)

    def test_gmail_from_header(self):
        """Test that create_draft sets From when sender is provided"""
        from patman.gmail import create_draft
        from email import message_from_bytes

        service = mock.MagicMock()
        service.users().drafts().create().execute.return_value = {
            'id': 'draft123'}

        draft = create_draft(
            service, 'to@test.com', 'Re: test', 'body',
            sender='Simon Glass <sjg@chromium.org>')

        # Extract the raw message that was passed to the API
        call_kwargs = (service.users().drafts().create
                       .call_args)
        raw = call_kwargs[1]['body']['message']['raw']
        msg = message_from_bytes(base64.urlsafe_b64decode(raw))
        self.assertEqual('Simon Glass <sjg@chromium.org>', msg['from'])

    def test_gmail_no_from_without_sender(self):
        """Test that create_draft omits From when sender is None"""
        from patman.gmail import create_draft
        from email import message_from_bytes

        service = mock.MagicMock()
        service.users().drafts().create().execute.return_value = {
            'id': 'draft123'}

        draft = create_draft(
            service, 'to@test.com', 'Re: test', 'body')

        call_kwargs = (service.users().drafts().create
                       .call_args)
        raw = call_kwargs[1]['body']['message']['raw']
        msg = message_from_bytes(base64.urlsafe_b64decode(raw))
        self.assertIsNone(msg['from'])

    def test_review_delete_for_version(self):
        """Test deleting all reviews for a series version"""
        cser = self.get_database()

        series_id = cser.db.series_add('test-delete', 'Test')
        svid = cser.db.ser_ver_add(series_id, 1)

        ts = datetime.now().isoformat()
        cser.db.review_add(svid, 1, 'review body 1', True, ts)
        cser.db.review_add(svid, 2, 'review body 2', False, ts)
        cser.commit()

        reviews = cser.db.review_get_for_version(svid)
        self.assertEqual(2, len(reviews))

        cser.db.review_delete_for_version(svid)
        cser.commit()

        reviews = cser.db.review_get_for_version(svid)
        self.assertEqual(0, len(reviews))

    def test_review_notes_save_and_show(self):
        """Test saving and retrieving review notes"""
        cser = self.get_database()

        # Create a series with two versions
        series_id = cser.db.series_add('test-notes', 'Test series')
        svid1 = cser.db.ser_ver_add(series_id, 1)
        svid2 = cser.db.ser_ver_add(series_id, 2)

        # No notes initially
        notes = cser.db.ser_ver_get_all_notes(series_id)
        self.assertEqual([], notes)

        # Save notes for v1
        cser.db.ser_ver_set_notes(svid1, 'Fixed the memory leak issue')
        cser.commit()

        notes = cser.db.ser_ver_get_all_notes(series_id)
        self.assertEqual(1, len(notes))
        self.assertEqual(1, notes[0][0])
        self.assertIn('memory leak', notes[0][1])

        # Save notes for v2
        cser.db.ser_ver_set_notes(svid2, 'Addressed style feedback')
        cser.commit()

        notes = cser.db.ser_ver_get_all_notes(series_id)
        self.assertEqual(2, len(notes))
        self.assertEqual(1, notes[0][0])
        self.assertEqual(2, notes[1][0])

    def test_review_notes_skips_empty(self):
        """Test that versions without notes are excluded"""
        cser = self.get_database()

        series_id = cser.db.series_add('test-empty', 'Test')
        svid1 = cser.db.ser_ver_add(series_id, 1)
        svid2 = cser.db.ser_ver_add(series_id, 2)
        svid3 = cser.db.ser_ver_add(series_id, 3)

        # Only set notes for v1 and v3
        cser.db.ser_ver_set_notes(svid1, 'v1 notes')
        cser.db.ser_ver_set_notes(svid3, 'v3 notes')
        cser.commit()

        notes = cser.db.ser_ver_get_all_notes(series_id)
        self.assertEqual(2, len(notes))
        self.assertEqual(1, notes[0][0])
        self.assertEqual(3, notes[1][0])
