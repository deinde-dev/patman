# SPDX-License-Identifier: GPL-2.0+
#
# Copyright 2026 Simon Glass <sjg@chromium.org>
#
"""Tests for handling pull requests and merge requests as a maintainer"""

import os
from unittest import mock

from u_boot_pylib import terminal

from patman import control
from patman import maint
from patman import maint_apply
from patman import maint_pr
from patman.test_common import Namespace
from patman.test_maint import DTC, FRED, ME, RepoTestCase

PR_URL = 'https://github.com/dgibson/dtc/pull/206'


def github_pr(num, title, state='open', merged=False):
    """Make GitHub's description of a pull request

    Args:
        num (int): Number of the request
        title (str): Title
        state (str): 'open' or 'closed'
        merged (bool): True if it was merged

    Return:
        dict: Pull request, as GitHub's API gives it
    """
    return {'number': num, 'title': title, 'state': state,
            'merged_at': '2026-12-01T00:00:00Z' if merged else None,
            'user': {'login': 'fred'}, 'updated_at': '2026-12-04T10:00:00Z',
            'html_url': f'https://github.com/dgibson/dtc/pull/{num}'}


class TestMaintPr(RepoTestCase):
    """Test handling pull requests and merge requests"""
    def test_link(self):
        """A request's page is what its Link: trailer gives"""
        self.assertEqual('https://github.com/dgibson/dtc/pull/206',
                         maint_pr.link('github', 'dgibson/dtc', 206))
        self.assertEqual(
            'https://gitlab.com/dgibson/dtc/-/merge_requests/3',
            maint_pr.link('gitlab', 'dgibson/dtc', 3))
        self.assertEqual([('github', 'dgibson/dtc'), ('gitlab', 'dgibson/dtc')],
                         maint_pr.places(self.rules()))

    def test_list(self):
        """The open requests are listed, noting those in the queue"""
        mrs = [{'iid': 4, 'title': 'Tidy the build', 'state': 'opened',
                'author': {'username': 'ann'},
                'updated_at': '2026-11-02T10:00:00Z',
                'web_url': 'https://gitlab.com/dgibson/dtc/-/merge_requests/4'}]
        prs = [github_pr(206, 'README: Add openSUSE'),
               github_pr(43, 'libfdt: Export a function')]
        self.git('branch', 'main-push')
        self.git('checkout', '-q', 'main-push')
        self.commit('libfdt: Export a function', FRED, [
            f'Signed-off-by: {FRED}',
            'Link: https://github.com/dgibson/dtc/pull/43'])
        self.git('checkout', '-q', 'main')

        with mock.patch.object(maint_pr, '_github', return_value=prs) as ghub, \
                mock.patch.object(maint_pr, '_gitlab', return_value=mrs) as glab:
            with terminal.capture() as (out, _):
                self.assertEqual(0, maint_pr.do_list(self.rules(), self.repo))
        ghub.assert_called_once_with(
            'repos/dgibson/dtc/pulls?state=open&per_page=100')
        glab.assert_called_once_with(
            'projects/dgibson%2Fdtc/merge_requests?state=opened&per_page=100')
        self.assertEqual(
            'github.com/dgibson/dtc: 2 open pull requests\n'
            '  #43    2026-12-04  fred             libfdt: Export a function '
            '(on main-push)\n'
            '  #206   2026-12-04  fred             README: Add openSUSE\n'
            'gitlab.com/dgibson/dtc: 1 open merge request\n'
            '  !4     2026-11-02  ann              Tidy the build\n',
            out.getvalue())

        with mock.patch.object(maint_pr, '_github', return_value=[]), \
                mock.patch.object(maint_pr, '_gitlab', return_value=[]):
            with terminal.capture() as (out, _):
                maint_pr.do_list(self.rules(gitlab=''), self.repo)
        self.assertEqual('github.com/dgibson/dtc: no open pull requests\n',
                         out.getvalue())

        with terminal.capture() as (out, _):
            self.assertEqual(1, maint_pr.do_list(
                self.rules(github='', gitlab=''), self.repo))
        self.assertIn("set 'github' or 'gitlab'", out.getvalue())

    def test_get(self):
        """A request's state says whether it was merged"""
        with mock.patch.object(maint_pr, '_github', return_value=github_pr(
                7, 'x', 'closed', merged=True)) as ghub:
            req = maint_pr.get('github', 'dgibson/dtc', 7)
        ghub.assert_called_once_with('repos/dgibson/dtc/pulls/7')
        self.assertEqual(('merged', 'dgibson/dtc#7'), (req.state, req.name))
        with mock.patch.object(maint_pr, '_gitlab', return_value={
                'iid': 4, 'title': 'y', 'state': 'closed',
                'author': {'username': 'ann'}, 'updated_at': '2026-11-02',
                'web_url': 'u'}):
            req = maint_pr.get('gitlab', 'dgibson/dtc', 4)
        self.assertEqual(('closed', 'dgibson/dtc!4'), (req.state, req.name))

    def test_find(self):
        """A request is given by its number or its link"""
        rules = self.rules()
        self.assertEqual(('github', 'dgibson/dtc', 206),
                         maint_pr.find(rules, pr=206))
        self.assertEqual(('gitlab', 'dgibson/dtc', 4),
                         maint_pr.find(rules, mr=4))
        self.assertEqual(('github', 'dgibson/dtc', 206),
                         maint_pr.find(rules, f'{PR_URL}/'))
        self.assertEqual(('gitlab', 'dgibson/dtc', 4), maint_pr.find(
            rules, 'https://gitlab.com/dgibson/dtc/-/merge_requests/4'))
        for spec in (None, 'fred-0@x.org', 'my-series',
                     'https://github.com/dgibson/dtc/issues/83'):
            self.assertIsNone(maint_pr.find(rules, spec), spec)
        with self.assertRaises(ValueError) as exc:
            maint_pr.find(rules, 'https://github.com/other/dtc/pull/1')
        self.assertIn("is not in one of the project's repos",
                      str(exc.exception))
        with self.assertRaises(ValueError) as exc:
            maint_pr.find(self.rules(gitlab=''), mr=4)
        self.assertEqual("No repo on GitLab: set 'gitlab' in the [maint] "
                         'settings', str(exc.exception))

        # The remote for the repo is used to fetch, if there is one
        self.assertEqual('david', maint_pr.fetch_url('github', 'dgibson/dtc',
                                                     self.repo))
        self.assertEqual('https://gitlab.com/dgibson/dtc.git',
                         maint_pr.fetch_url('gitlab', 'dgibson/dtc', self.repo))

    def make_request(self, num=206, author=FRED, merge=False):
        """Make a pull request on a fake GitHub, which is a local repo

        Args:
            num (int): Number of the request
            author (str): Who wrote its commits
            merge (bool): True to put a merge commit in it

        Return:
            str: Directory of the fake GitHub's repo
        """
        forge = os.path.join(self.tmpdir, 'forge')
        if not os.path.exists(forge):
            self.git('clone', '-q', '--bare', self.repo, forge)
        self.git('checkout', '-q', '-b', 'pr')
        for subject, line in (('README: Add a distro', 'one'),
                              ('README: Add another distro', 'two')):
            with open(os.path.join(self.repo, 'README'), 'a',
                      encoding='utf-8') as outf:
                outf.write(f'{line}\n')
            self.git('add', 'README')
            self.commit(subject, author, [f'Signed-off-by: {author}'])
        if merge:
            self.git('checkout', '-q', '-b', 'side', 'main')
            self.commit('Side', author, [f'Signed-off-by: {author}'])
            self.git('checkout', '-q', 'pr')
            self.git('merge', '-q', '--no-edit', 'side')
        self.git('push', '-q', forge, f'pr:refs/pull/{num}/head')
        self.git('checkout', '-q', 'main')
        self.git('branch', '-q', '-D', 'pr')
        if merge:
            self.git('branch', '-q', '-D', 'side')
        return forge

    def apply(self, num=206, state='open', **kwargs):
        """Apply a pull request with the dtc rules, from the fake GitHub

        Return:
            tuple: (exit code, output)
        """
        forge = os.path.join(self.tmpdir, 'forge')
        with mock.patch.object(maint_pr, 'fetch_url', return_value=forge), \
                mock.patch.object(maint_pr, '_github', return_value=github_pr(
                    num, 'README: Add distros', state)):
            with terminal.capture() as (out, _):
                ret = maint_apply.apply_request(
                    kwargs.pop('rules', None) or self.rules(),
                    ('github', 'dgibson/dtc', num), git_dir=self.repo,
                    fetch=False, **kwargs)
        return ret, out.getvalue()

    def test_apply(self):
        """A pull request is applied with a sign-off on each commit, and a
        Link: to it on the last"""
        self.make_request()
        ret, out = self.apply(dry_run=True)
        self.assertEqual(0, ret)
        self.assertEqual(
            'dgibson/dtc#206: README: Add distros\n'
            '   1 README: Add a distro\n'
            f'       + Signed-off-by: {ME}\n'
            '   2 README: Add another distro\n'
            f'       + Link: {PR_URL}\n'
            f'       + Signed-off-by: {ME}\n'
            'Would apply 2 commits to main-push\n', out)
        self.assertEqual('', self.git('branch', '--list', 'main-push'))

        ret, out = self.apply()
        self.assertEqual(0, ret, out)
        self.assertIn('2 commits applied to main-push', out)
        self.assertNotIn('FAIL', out)
        self.assertEqual(
            [f'README: Add a distro\n\nDo it\n\nSigned-off-by: {FRED}\n'
             f'Signed-off-by: {ME}',
             f'README: Add another distro\n\nDo it\n\nSigned-off-by: {FRED}\n'
             f'Link: {PR_URL}\nSigned-off-by: {ME}'],
            [self.git('log', '-1', '--format=%B', f'main-push~{idx}').strip()
             for idx in (1, 0)])
        self.assertEqual(FRED, self.git('log', '-1', '--format=%an <%ae>',
                                        'main-push').strip())

        # It is not applied twice, unless asked
        ret, out = self.apply()
        self.assertEqual(0, ret)
        self.assertIn('It is on main-push already; use -R', out)
        ret, out = self.apply(redo=True)
        self.assertEqual(0, ret, out)
        self.assertEqual(2, int(self.git('rev-list', '--count',
                                         'main..main-push')))

        # Nor once it is upstream
        self.git('update-ref', 'refs/remotes/us/main', 'main-push')
        ret, out = self.apply()
        self.assertEqual((0, 'It is in us/main already'),
                         (ret, out.splitlines()[-1]))

    def test_apply_refused(self):
        """A request which is not open, or has a merge, is not applied"""
        self.make_request(merge=True)
        ret, out = self.apply(state='closed')
        self.assertEqual(1, ret)
        self.assertIn('It is closed: use -f to apply it anyway', out)
        ret, out = self.apply(state='closed', force=True)
        self.assertEqual(1, ret)
        self.assertIn('It has a merge commit', out)
        self.assertEqual('', self.git('branch', '--list', 'main-push'))

    def test_apply_own(self):
        """Your own commits in a request have no sign-off added, by dtc's
        rules"""
        self.make_request(author=ME)
        ret, out = self.apply()
        self.assertEqual(0, ret, out)
        self.assertEqual(f'Signed-off-by: {ME}\nLink: {PR_URL}',
                         self.git('log', '-1', '--format=%(trailers)',
                                  'main-push').strip())

    def test_apply_command(self):
        """'patman maint apply --pr' applies a pull request"""
        forge = self.make_request()
        args = Namespace(subcmd='apply', link=None, pr=206, mr=None,
                         patches=None, force=False, dry_run=True, redo=False)
        orig = os.getcwd()
        os.chdir(self.repo)
        try:
            with mock.patch.object(maint.settings, 'maint', DTC), \
                    mock.patch.object(maint, 'fetch', return_value=True), \
                    mock.patch.object(maint_pr, 'fetch_url',
                                      return_value=forge), \
                    mock.patch.object(maint_pr, '_github', return_value=(
                        github_pr(206, 'README: Add distros'))):
                with terminal.capture() as (out, _):
                    self.assertEqual(0, control.do_maint(args))
                args.patches = '1'
                with self.assertRaises(ValueError) as exc:
                    control.do_maint(args)
        finally:
            os.chdir(orig)
        self.assertIn('Would apply 2 commits to main-push', out.getvalue())
        self.assertEqual('-P applies only to a series from the list',
                         str(exc.exception))
