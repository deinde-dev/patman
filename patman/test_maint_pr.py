# SPDX-License-Identifier: GPL-2.0+
#
# Copyright 2026 Simon Glass <sjg@chromium.org>
#
"""Tests for handling pull requests and merge requests as a maintainer"""

from unittest import mock

from u_boot_pylib import terminal

from patman import maint_pr
from patman.test_maint import FRED, RepoTestCase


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
