# SPDX-License-Identifier: GPL-2.0+
#
# Copyright 2026 Simon Glass <sjg@chromium.org>
#
"""Handle the pull requests on GitHub and merge requests on GitLab

Some patches come to a project as a pull request on GitHub or a merge request
on GitLab, rather than on the list. The [maint] section's 'github' and
'gitlab' settings give the project's repos there.

'patman maint prs' lists the open ones, using 'gh' for GitHub and GitLab's
public API, so that no GitLab token is needed. 'patman maint apply --pr' or
'--mr' applies one (see maint_apply.apply_request()).
"""

from dataclasses import dataclass
import json
from urllib.parse import quote
import urllib.request

from u_boot_pylib import command
from u_boot_pylib import gitutil

from patman import maint

GITLAB_API = 'https://gitlab.com/api/v4'

# What each system calls a request, and the prefix of its number
KINDS = {'github': ('pull request', '#'), 'gitlab': ('merge request', '!')}

# Name of each system
NAMES = {'github': 'GitHub', 'gitlab': 'GitLab'}


@dataclass
class Request:  # pylint: disable=R0902
    """A pull request on GitHub or a merge request on GitLab

    Properties:
        system (str): 'github' or 'gitlab'
        repo (str): Repo, e.g. 'dgibson/dtc'
        num (int): Number of the request
        title (str): Title
        author (str): User name of its author
        updated (str): When it was last updated, e.g. '2026-12-04'
        state (str): 'open', 'closed' or 'merged'
        url (str): Page of the request
    """
    system: str
    repo: str
    num: int
    title: str = ''
    author: str = ''
    updated: str = ''
    state: str = 'open'
    url: str = ''

    @property
    def name(self):
        """str: Short name of the request, e.g. 'dgibson/dtc#206'"""
        return f'{self.repo}{KINDS[self.system][1]}{self.num}'


def link(system, repo, num):
    """Get the page of a request, as a Link: trailer gives it

    Args:
        system (str): 'github' or 'gitlab'
        repo (str): Repo, e.g. 'dgibson/dtc'
        num (int): Number of the request

    Return:
        str: URL, e.g. 'https://github.com/dgibson/dtc/pull/206'
    """
    if system == 'github':
        return f'https://github.com/{repo}/pull/{num}'
    return f'https://gitlab.com/{repo}/-/merge_requests/{num}'


def find(rules, spec=None, pr=None, mr=None):
    """Work out which request is meant

    Args:
        rules (Rules): Rules, whose repos give the places
        spec (str or None): Link to the request, or something else, e.g. the
            Message-ID of a series
        pr (int or None): Number of a pull request in the project's repo on
            GitHub
        mr (int or None): Number of a merge request in its repo on GitLab

    Return:
        tuple or None: (system, repo, num), or None if no request is meant

    Raises:
        ValueError: The project has no repo there, or the link is to a
            request in another repo
    """
    if pr or mr:
        system = 'github' if pr else 'gitlab'
        repos = [repo for sys_name, repo in places(rules)
                 if sys_name == system]
        if not repos:
            raise ValueError(f"No repo on {NAMES[system]}: set '{system}' in "
                             'the [maint] settings')
        return system, repos[0], pr or mr
    match = maint.RE_ISSUE.match((spec or '').strip())
    if not match or match['kind'] == 'issues':
        return None
    if f"{match['host']}/{match['repo']}".lower() not in rules.repos:
        raise ValueError(f"'{spec}' is not in one of the project's repos, "
                         "which the 'github' and 'gitlab' settings give")
    return match['host'].removesuffix('.com'), match['repo'], int(match['num'])


def fetch(system, repo, num, git_dir=None):
    """Fetch the commits of a request

    A remote for the repo is used if there is one, so that its URL and
    credentials are used, else the repo's URL

    Args:
        system (str): 'github' or 'gitlab'
        repo (str): Repo, e.g. 'dgibson/dtc'
        num (int): Number of the request
        git_dir (str or None): Directory of the git repo, or None for the
            current one

    Return:
        str: Hash of the request's last commit
    """
    ref = (f'pull/{num}/head' if system == 'github' else
           f'merge-requests/{num}/head')
    command.run_one('git', 'fetch', '--quiet', fetch_url(system, repo, git_dir),
                    ref, cwd=git_dir, capture=True, capture_stderr=True)
    return command.output('git', 'rev-parse', 'FETCH_HEAD',
                          cwd=git_dir).strip()


def fetch_url(system, repo, git_dir=None):
    """Get where to fetch a request from

    Args:
        system (str): 'github' or 'gitlab'
        repo (str): Repo, e.g. 'dgibson/dtc'
        git_dir (str or None): Directory of the git repo, or None for the
            current one

    Return:
        str: Name of the remote for the repo, if there is one, else its URL
    """
    return (maint.find_remote(f'{system}.com/{repo}', git_dir) or
            f'https://{system}.com/{repo}.git')


def places(rules):
    """Get the repos which take requests for the project

    Args:
        rules (Rules): Rules, whose repos give the places

    Return:
        list of tuple: Each place:
            str: 'github' or 'gitlab'
            str: Repo, e.g. 'dgibson/dtc'
    """
    out = []
    for repo in rules.repos:
        host, path = repo.split('/', 1)
        out.append((host.removesuffix('.com'), path))
    return out


def _from_github(repo, item):
    """Make a Request from GitHub's description of a pull request

    Args:
        repo (str): Repo, e.g. 'dgibson/dtc'
        item (dict): Pull request, from GitHub's API

    Return:
        Request: The request
    """
    state = 'merged' if item.get('merged_at') else item['state']
    return Request('github', repo, item['number'], item['title'],
                   item['user']['login'], item['updated_at'][:10], state,
                   item['html_url'])


def _from_gitlab(repo, item):
    """Make a Request from GitLab's description of a merge request

    Args:
        repo (str): Repo, e.g. 'dgibson/dtc'
        item (dict): Merge request, from GitLab's API

    Return:
        Request: The request
    """
    state = {'opened': 'open', 'locked': 'open'}.get(item['state'],
                                                     item['state'])
    return Request('gitlab', repo, item['iid'], item['title'],
                   item['author']['username'], item['updated_at'][:10], state,
                   item['web_url'])


def _github(path):
    """Read from GitHub's API, using 'gh'

    Args:
        path (str): Path in the API, e.g. 'repos/dgibson/dtc/pulls'

    Return:
        dict or list: What GitHub gave
    """
    return json.loads(command.output('gh', 'api', path))


def _gitlab(path):
    """Read from GitLab's public API

    Args:
        path (str): Path in the API, e.g. 'projects/x%2Fy/merge_requests'

    Return:
        dict or list: What GitLab gave
    """
    with urllib.request.urlopen(f'{GITLAB_API}/{path}', timeout=30) as resp:
        return json.load(resp)


def list_open(system, repo):
    """Get the open requests in a repo, oldest first

    Args:
        system (str): 'github' or 'gitlab'
        repo (str): Repo, e.g. 'dgibson/dtc'

    Return:
        list of Request: The requests
    """
    if system == 'github':
        items = _github(f'repos/{repo}/pulls?state=open&per_page=100')
        reqs = [_from_github(repo, item) for item in items]
    else:
        items = _gitlab(f'projects/{quote(repo, safe="")}/merge_requests'
                        '?state=opened&per_page=100')
        reqs = [_from_gitlab(repo, item) for item in items]
    return sorted(reqs, key=lambda req: req.num)


def get(system, repo, num):
    """Get a request

    Args:
        system (str): 'github' or 'gitlab'
        repo (str): Repo, e.g. 'dgibson/dtc'
        num (int): Number of the request

    Return:
        Request: The request
    """
    if system == 'github':
        return _from_github(repo, _github(f'repos/{repo}/pulls/{num}'))
    return _from_gitlab(repo, _gitlab(
        f'projects/{quote(repo, safe="")}/merge_requests/{num}'))


def queued(rules, git_dir=None):
    """Find the requests which are in the queue, i.e. on the push branch

    Args:
        rules (Rules): Rules to use
        git_dir (str or None): Directory of the git repo, or None for the
            current one

    Return:
        set of str: Links to the requests, as their Link: trailers give them
    """
    branch = rules.push_branch
    if not gitutil.ref_exists(f'refs/heads/{branch}', git_dir):
        return set()
    commits = maint.read_commits(rules.upstream, branch, git_dir)
    return {maint.pr_link(rules, cmt) for cmt in commits} - {None}


def do_list(rules, git_dir=None):
    """List the open requests in each of the project's repos

    Args:
        rules (Rules): Rules to use
        git_dir (str or None): Directory of the git repo, or None for the
            current one

    Return:
        int: 0 if all is well, else 1
    """
    where = places(rules)
    if not where:
        print("No repos to list: set 'github' or 'gitlab' in the [maint] "
              'settings')
        return 1
    in_queue = queued(rules, git_dir)
    for system, repo in where:
        kind = KINDS[system][0]
        reqs = list_open(system, repo)
        print(f'{system}.com/{repo}: '
              f"{len(reqs) or 'no'} open {kind}{'s' if len(reqs) != 1 else ''}")
        for req in reqs:
            note = (f' (on {rules.push_branch})'
                    if link(system, repo, req.num) in in_queue else '')
            print(f'  {KINDS[system][1]}{req.num:<5} {req.updated}  '
                  f'{req.author:<16} {req.title}{note}')
    return 0
