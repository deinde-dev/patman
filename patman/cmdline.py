# SPDX-License-Identifier: GPL-2.0+
#
# Copyright 2023 Google LLC
#

"""Handles parsing of buildman arguments

This creates the argument parser and uses it to parse the arguments passed in
"""

import argparse
import os
import pathlib
import sys

from u_boot_pylib import gitutil
from patman import project
from patman import settings

PATMAN_DIR = pathlib.Path(__file__).parent
HAS_TESTS = os.path.exists(PATMAN_DIR / "func_test.py")

# Aliases for subcommands
ALIASES = {
    'database': ['db'],
    'series': ['s', 'ser'],
    'status': ['st'],
    'patchwork': ['pw'],
    'review': ['r', 'rev'],
    'upstream': ['us'],
    'workflow': ['wf'],

    # Subcommand aliases
    'archive': ['ar'],
    'autolink': ['au'],
    'gather': ['g'],
    'ls': ['list'],
    'open': ['o'],
    'progress': ['p', 'pr', 'prog'],
    'rm-version': ['rmv'],
    'todo-list': ['tl'],
    'workflow-list': ['wl'],
    'unarchive': ['unar'],
    }


class ErrorCatchingArgumentParser(argparse.ArgumentParser):
    """An argument parser which can record errors rather than exiting

    With catch_error set, an error is stored in 'message' and an exit sets
    'exit_state', so that the tests can check them.
    """
    def __init__(self, **kwargs):
        self.exit_state = None
        self.catch_error = False
        super().__init__(**kwargs)

    def error(self, message):
        if self.catch_error:
            self.message = message
        else:
            super().error(message)

    def exit(self, status=0, message=None):
        if self.catch_error:
            self.exit_state = True
        else:
            super().exit(status, message)


def add_send_args(par):
    """Add arguments for the 'send' command

    Arguments:
        par (ArgumentParser): Parser to add to
    """
    par.add_argument(
        '-c', '--count', dest='count', type=int, default=-1,
        help='Automatically create patches from top n commits')
    par.add_argument(
        '-e', '--end', type=int, default=0,
        help='Commits to skip at end of patch list')
    par.add_argument(
        '-i', '--ignore-errors', action='store_true',
        dest='ignore_errors', default=False,
        help='Send patches email even if patch errors are found')
    par.add_argument(
        '-l', '--limit-cc', dest='limit', type=int, default=None,
        help='Limit the cc list to LIMIT entries [default: %(default)s]')
    par.add_argument(
        '-m', '--no-maintainers', action='store_false',
        dest='add_maintainers', default=True,
        help="Don't cc the file maintainers automatically")
    default_arg = None
    top_level = gitutil.get_top_level()
    if top_level:
        default_arg = os.path.join(top_level, 'scripts',
                                   'get_maintainer.pl') + ' --norolestats'
    par.add_argument(
        '--get-maintainer-script', dest='get_maintainer_script', type=str,
        action='store',
        default=default_arg,
        help='File name of the get_maintainer.pl (or compatible) script.')
    par.add_argument(
        '-r', '--in-reply-to', type=str, action='store',
        help="Message ID that this series is in reply to")
    par.add_argument(
        '-s', '--start', dest='start', type=int, default=0,
        help='Commit to start creating patches from (0 = HEAD)')
    par.add_argument(
        '-t', '--ignore-bad-tags', action='store_true', default=False,
        help='Ignore bad tags / aliases (default=warn)')
    par.add_argument(
        '--no-binary', action='store_true', dest='ignore_binary',
        default=False,
        help="Do not output contents of changes in binary files")
    par.add_argument(
        '--no-check', action='store_false', dest='check_patch', default=True,
        help="Don't check for patch compliance")
    par.add_argument(
        '--tree', dest='check_patch_use_tree', default=False,
        action='store_true',
        help=("Set `tree` to True. If `tree` is False then we'll pass "
              "'--no-tree' to checkpatch (default: tree=%(default)s)"))
    par.add_argument(
        '--no-tree', dest='check_patch_use_tree', action='store_false',
        help="Set `tree` to False")
    par.add_argument(
        '--no-tags', action='store_false', dest='process_tags', default=True,
        help="Don't process subject tags as aliases")
    par.add_argument(
        '--no-signoff', action='store_false', dest='add_signoff',
        default=True, help="Don't add Signed-off-by to patches")
    par.add_argument(
        '--smtp-server', type=str,
        help="Specify the SMTP server to 'git send-email'")
    par.add_argument(
        '-I', '--identity', type=str, default=None,
        help='Git send-email identity to use -- the [sendemail '
             '"<identity>"] config section, e.g. \'chromium\'. Overrides '
             "the upstream's configured identity; ignored when sending via "
             'a web relay')
    par.add_argument(
        '--send-endpoint-web', dest='send_endpoint_web', type=str,
        default=None,
        help='Web submission endpoint to relay patches through instead of '
             "git send-email (needs patatt; can be set as 'send_endpoint_web' "
             'in .patman)')
    par.add_argument(
        '--reflect', action='store_true',
        help='With a web relay, reflect the series back to yourself only '
             '(a safe test) instead of sending it')
    par.add_argument(
        '--no-relay', action='store_true', dest='no_relay', default=False,
        help='Send with git send-email even if a web relay '
             '(send_endpoint_web) is configured')
    par.add_argument(
        '--web-auth-new', action='store_true',
        help='Register your identity and signing key with the web endpoint '
             '(one-time), then exit')
    par.add_argument(
        '--web-auth-verify', type=str, default=None, metavar='CHALLENGE',
        help='Complete web-endpoint registration using the emailed '
             'challenge, then exit')
    par.add_argument(
        '--keep-change-id', action='store_true',
        help='Preserve Change-Id tags in patches to send.')
    par.add_argument(
        '--keep-assist-tags', action='store_true',
        help="Keep the tags which a coding assistant adds, such as "
             "'Co-developed-by: ... <noreply@...>', in the patches to send, "
             "for projects which want them (or set 'keep_assist_tags')")
    par.add_argument(
        '--no-base-commit', action='store_false', dest='insert_base_commit',
        default=True,
        help="Don't add 'base-commit'/'branch' trailers to the patches or "
             "cover letter (useful when the base commit is a local/downstream "
             "sha that does not exist upstream)")


def _add_show_comments(parser):
    parser.add_argument('-c', '--show-comments', action='store_true',
                        help='Show comments from each patch')


def _add_show_cover_comments(parser):
    parser.add_argument('-C', '--show-cover-comments', action='store_true',
                        help='Show comments from the cover letter')


def _add_archived(parser):
    parser.add_argument('-A', '--include-archived', action='store_true',
                        help='Show archived series as well')


def add_patchwork_subparser(subparsers):
    """Add the 'patchwork' subparser

    Args:
        subparsers (argparse action): Subparser parent

    Return:
        ArgumentParser: patchwork subparser
    """
    patchwork = subparsers.add_parser(
        'patchwork', aliases=ALIASES['patchwork'],
        help='Manage patchwork connection')
    patchwork.defaults_cmds = [
        ['set-project', 'U-Boot', 'us'],
    ]
    patchwork_subparsers = patchwork.add_subparsers(dest='subcmd')
    patchwork_subparsers.add_parser(
        'cache',
        help='Show what the patchwork cache holds and how much it saves')
    gproj = patchwork_subparsers.add_parser(
        'get-project', help='Show the patchwork project for a remote')
    gproj.add_argument(
        'remote', nargs='?',
        help='Remote to get the project for (default: the one the current '
        'branch tracks, or the only remote)')
    uset = patchwork_subparsers.add_parser(
        'set-project', help='Set the patchwork project for a remote')
    uset.add_argument(
        'project_name', help="Patchwork project name, e.g. 'U-Boot'")
    uset.add_argument(
        'remote', nargs='?',
        help='Remote to associate with this project (default: the one the '
        'current branch tracks, or the only remote)')
    pdel = patchwork_subparsers.add_parser(
        'rm', help='Remove the patchwork project for a remote')
    pdel.add_argument(
        'remote', nargs='?',
        help='Remote to delete the project for, or omit for the default')
    patchwork_subparsers.add_parser(
        'ls', aliases=['list'], help='List the patchwork projects')
    return patchwork


def add_series_subparser(subparsers):
    """Add the 'series' subparser

    Args:
        subparsers (argparse action): Subparser parent

    Return:
        ArgumentParser: series subparser
    """
    def _add_allow_unmarked(parser):
        parser.add_argument('-M', '--allow-unmarked', action='store_true',
                            default=False,
                            help="Don't require commits to be marked")

    def _add_mark(parser):
        parser.add_argument(
            '-m', '--mark', action='store_true',
            help='Mark unmarked commits with a Change-Id field')

    def _add_update(parser):
        parser.add_argument('-u', '--update', action='store_true',
                            help='Update the branch commit')

    def _add_wait(parser, default_s):
        """Add a -w option to a parser

        Args:
            parser (ArgumentParser): Parser to adjust
            default_s (int): Default value to use, in seconds
        """
        parser.add_argument(
            '-w', '--autolink-wait', type=int, default=default_s,
            help='Seconds to wait for patchwork to get a sent series')

    def _upstream_add(parser):
        parser.add_argument('-U', '--upstream', help='Commit to end before')

    def _add_gather(parser):
        parser.add_argument(
            '-G', '--no-gather-tags', dest='gather_tags', default=True,
            action='store_false',
            help="Don't gather review/test tags / update local series")

    series = subparsers.add_parser('series', aliases=ALIASES['series'],
                                   help='Manage series of patches')
    series.defaults_cmds = [
        ['set-link', 'fred'],
        ['find', 'dummy'],
        ['changes', 'dummy'],
    ]
    series.add_argument(
        '-n', '--dry-run', action='store_true', dest='dry_run', default=False,
        help="Do a dry run (create but don't email patches)")
    series.add_argument('-s', '--series', help='Name of series')
    series.add_argument('-V', '--version', type=int,
                        help='Version number to link')
    series_subparsers = series.add_subparsers(dest='subcmd')

    # This causes problem at present, perhaps due to the 'defaults' handling in
    # settings
    # series_subparsers.required = True

    add = series_subparsers.add_parser(
        'add', help='Add a series, or a new version of one, from its branch')
    add.add_argument('-D', '--desc',
                     help='Series description / cover-letter title')
    add.add_argument(
        '-1', '--use-first-commit', action='store_true',
        help="Use the first commit's subject as series description if needed")
    add.add_argument(
        '-f', '--force-version', action='store_true',
        help='Change the Series-version on a series to match its branch')
    add.add_argument('-S', '--set-upstream',
                     help='Set the upstream for this series')
    _add_mark(add)
    _add_allow_unmarked(add)
    _upstream_add(add)

    series_subparsers.add_parser(
        'archive', aliases=ALIASES['archive'],
        help='Archive a finished series, keeping its branches as tags')

    auto = series_subparsers.add_parser(
        'autolink', aliases=ALIASES['autolink'],
        help='Find the patchwork link for a series')
    auto.add_argument('-u', '--update', action='store_true', default=True,
                      help='Update the branch commit (default)')
    auto.add_argument('--no-update', action='store_false', dest='update',
                      help='Do not update the branch commit')
    _add_wait(auto, 0)

    aall = series_subparsers.add_parser(
        'autolink-all', help='Find the patchwork links for all series')
    aall.add_argument('-a', '--link-all-versions', action='store_true',
                      help='Link all series versions, not just the latest')
    aall.add_argument('-r', '--replace-existing', action='store_true',
                      help='Replace existing links')
    aall.add_argument('-u', '--update', action='store_true', default=True,
                      help='Update the branch commits (default)')
    aall.add_argument('--no-update', action='store_false', dest='update',
                      help='Do not update the branch commits')

    chg = series_subparsers.add_parser(
        'changes',
        help='Add a Series-changes / Cover-changes bullet to the HEAD '
             'commit and amend it')
    chg.add_argument('text', help='Bullet text')
    chg.add_argument('-c', '--cover', action='store_true',
                     help='Use Cover-changes (cover-letter only) instead '
                          'of Series-changes')

    series_subparsers.add_parser(
        'dec', help='Remove the latest version of a series, and its branch')

    gat = series_subparsers.add_parser(
        'gather', aliases=ALIASES['gather'],
        help='Collect review tags and patch states from patchwork')
    _add_gather(gat)
    _add_show_comments(gat)
    _add_show_cover_comments(gat)

    sall = series_subparsers.add_parser(
        'gather-all',
        help='Collect review tags and patch states for all series')
    sall.add_argument(
        '-a', '--gather-all-versions', action='store_true',
        help='Gather tags from all series versions, not just the latest')
    _add_gather(sall)
    _add_show_comments(sall)
    _add_show_cover_comments(sall)

    find = series_subparsers.add_parser(
        'find', help='Search for series by subject fragment')
    find.add_argument('query', help='Text to search for')
    _add_archived(find)

    series_subparsers.add_parser(
        'get-link', help='Show the patchwork link for a series')
    series_subparsers.add_parser(
        'inc', help='Start the next version of a series, in a new branch')
    info = series_subparsers.add_parser(
        'info', help='Show a series, with its versions and patches')
    info.add_argument('-r', '--reviews', nargs='*', type=int, default=None,
                      help='Show review text (optionally for specific patches)')
    ls = series_subparsers.add_parser(
        'ls', aliases=['list'], help='List the series in the database')
    _add_archived(ls)
    ls.add_argument('-r', '--reviews', action='store_true',
                    help='Show only review series')

    mar = series_subparsers.add_parser(
        'mark', help='Add Change-Id tags to the commits of a series')
    mar.add_argument('-m', '--allow-marked', action='store_true',
                     default=False,
                     help="Don't require commits to be unmarked")

    series_subparsers.add_parser(
        'open', aliases=ALIASES['open'],
        help='Open a series in patchwork, in a web browser')
    pat = series_subparsers.add_parser(
        'patches', epilog='Show a list of patches and optional details',
        help='Show the patches in a series')
    pat.add_argument('-t', '--commit', action='store_true',
                     help='Show the commit and diffstat')
    pat.add_argument('-p', '--patch', action='store_true',
                     help='Show the patch body')

    prog = series_subparsers.add_parser(
        'progress', aliases=ALIASES['progress'],
        help='Show the upstream progress of one or all series')
    prog.add_argument('-a', '--show-all-versions', action='store_true',
                      help='Show all series versions, not just the latest')
    prog.add_argument('-l', '--list-patches', action='store_true',
                      help='List patch subject and status')
    _add_archived(prog)

    ren = series_subparsers.add_parser(
        'rename', help='Rename a series')
    ren.add_argument('-N', '--new-name', help='New name for the series')

    rev = series_subparsers.add_parser(
        'review', help='Draft a review of the series and store it')
    rev.add_argument('-f', '--force', action='store_true',
                     help='Re-review even if reviews are already stored')
    rev.add_argument('--spelling', type=str, default='British',
                     help='Spelling convention for review comments')
    rev.add_argument('--em-dash', type=str, default='-', metavar='TEXT',
                     help='Text to use in place of each em dash in review '
                          "comments; use '\u2014' to keep them")
    rev.add_argument('-c', '--context', type=str, default=None,
                     help="Extra context for the review agent, or '@path' "
                          'to read it from a file')

    series_subparsers.add_parser(
        'rm', help='Remove a series, with all its versions')

    snotes = series_subparsers.add_parser(
        'save-notes', help='Store review-handling notes for a series')
    snotes.add_argument(
        'notes_file', nargs='?', default='review-notes.txt',
        help='Path to the review notes file (default: review-notes.txt)')

    series_subparsers.add_parser(
        'show-notes',
        help='Show the stored review-handling notes for a series')

    sup = series_subparsers.add_parser(
        'set-upstream', help='Set the upstream for a series')
    sup.add_argument('upstream_name', nargs='?',
                     help='Name of the upstream for this series')
    series_subparsers.add_parser(
        'rm-version', aliases=ALIASES['rm-version'],
        help='Remove one version of a series')

    scan = series_subparsers.add_parser(
        'scan', help="Update the database from a series' branch")
    _add_mark(scan)
    _add_allow_unmarked(scan)
    _upstream_add(scan)

    ssend = series_subparsers.add_parser(
        'send', help='Send a series, then find its patchwork link')
    add_send_args(ssend)
    ssend.add_argument(
        '--no-autolink', action='store_false', default=True, dest='autolink',
        help="Don't wait for the series to appear in patchwork after sending, "
        'so it is not autolinked')
    _add_wait(ssend, 120)

    setl = series_subparsers.add_parser(
        'set-link', help='Set the patchwork link for a series')
    _add_update(setl)

    setl.add_argument(
        'link', help='Link to use, i.e. patchwork series number (e.g. 452329)')
    stat = series_subparsers.add_parser(
        'status', aliases=ALIASES['status'],
        help='Show review tags and comments from patchwork')
    _add_show_comments(stat)
    _add_show_cover_comments(stat)

    series_subparsers.add_parser(
        'summary', help='Show a summary of the state of each series')

    series_subparsers.add_parser(
        'unarchive', aliases=ALIASES['unarchive'],
        help='Restore an archived series and its branches')

    unm = series_subparsers.add_parser(
        'unmark', help='Remove Change-Id tags from the commits of a series')
    _add_allow_unmarked(unm)

    ver = series_subparsers.add_parser(
        'version-change', help='Change a version to a different version')
    ver.add_argument('--new-version', type=int,
                     help='New version number to change this one too')

    return series


def add_send_subparser(subparsers):
    """Add the 'send' subparser

    Args:
        subparsers (argparse action): Subparser parent

    Return:
        ArgumentParser: send subparser
    """
    send = subparsers.add_parser(
        'send', help='Format, check and email patches (default command)')
    send.add_argument(
        '-b', '--branch', type=str,
        help="Branch to process (by default, the current branch)")
    send.add_argument(
        '-n', '--dry-run', action='store_true', dest='dry_run',
        default=False, help="Do a dry run (create but don't email patches)")
    send.add_argument(
        '--cc-cmd', dest='cc_cmd', type=str, action='store',
        default=None, help='Output cc list for patch file (used by git)')
    add_send_args(send)
    send.add_argument(
        'patchfiles', nargs='*',
        help='With --cc-cmd, the patch to list the Cc addresses for (used '
        'when git send-email runs patman)')
    return send


def add_status_subparser(subparsers):
    """Add the 'status' subparser

    Args:
        subparsers (argparse action): Subparser parent

    Return:
        ArgumentParser: status subparser
    """
    status = subparsers.add_parser('status', aliases=ALIASES['status'],
                                   help='Check status of patches in patchwork')
    _add_show_comments(status)
    _add_show_cover_comments(status)
    status.add_argument(
        '-d', '--dest-branch', type=str,
        help='Name of branch to create with collected responses')
    status.add_argument('-f', '--force', action='store_true',
                        help='Force overwriting an existing branch')
    status.add_argument('-T', '--single-thread', action='store_true',
                        help='Disable multithreading when reading patchwork')
    return status


def add_upstream_subparser(subparsers):
    """Add the 'status' subparser

    Args:
        subparsers (argparse action): Subparser parent

    Return:
        ArgumentParser: status subparser
    """
    upstream = subparsers.add_parser('upstream', aliases=ALIASES['upstream'],
                                     help='Manage upstream destinations')
    upstream.defaults_cmds = [
        ['add', 'us', 'http://fred', '-p', 'http://pw', 'U-Boot'],
        ['delete', 'us'],
        ['set', 'us'],
    ]
    upstream_subparsers = upstream.add_subparsers(dest='subcmd')
    uadd = upstream_subparsers.add_parser(
        'add', help='Add an upstream')
    uadd.add_argument('remote_name',
                      help="Git remote name used for this upstream, e.g. 'us'")
    uadd.add_argument(
        'url', help='URL to use for this upstream, e.g. '
                    "'https://gitlab.denx.de/u-boot/u-boot.git'")
    # This has its own dest, so that the patchwork_url setting, which is the
    # default for -P, does not give every new upstream that URL
    uadd.add_argument(
        '-p', '--patchwork-url', dest='ups_patchwork_url',
        help='URL of patchwork server for this upstream, e.g. '
             "'https://patchwork.ozlabs.org'")
    uadd.add_argument(
        '-l', '--lore-url',
        help='URL of the mailing list on lore, for an upstream with no '
             "patchwork project, e.g. "
             "'https://lore.kernel.org/devicetree-compiler'")
    uadd.add_argument(
        '-I', '--identity',
        help="Git sendemail identity to use, e.g. 'chromium'")
    uadd.add_argument(
        '-t', '--series-to',
        help="Patman alias for the To address, e.g. 'u-boot'")
    uadd.add_argument(
        '-m', '--no-maintainers', action='store_true', default=False,
        help='Skip get_maintainer.pl for this upstream')
    uadd.add_argument(
        '--no-tags', action='store_true', default=False,
        help='Skip subject-tag alias processing for this upstream')
    uadd.add_argument(
        '--no-feed', action='store_true', default=False,
        help='List only the series you add in the inbox of patman serve, '
             'not the newest ones, e.g. for a list as busy as Linux')
    uadd.add_argument(
        'project_name', nargs='?',
        help="Patchwork project name, e.g. 'U-Boot'")
    udel = upstream_subparsers.add_parser(
        'delete', help='Remove an upstream')
    udel.add_argument(
        'remote_name',
        help="Git remote name used for this upstream, e.g. 'us'")
    upstream_subparsers.add_parser(
        'ls', aliases=['list'], help='List the upstreams')
    uset = upstream_subparsers.add_parser(
        'set', help='Change the settings of an upstream')
    uset.add_argument('remote_name',
                      help="Git remote name used for this upstream, e.g. 'us'")
    uset.add_argument(
        '-p', '--patchwork-url', dest='ups_patchwork_url',
        help='URL of patchwork server for this upstream')
    uset.add_argument(
        '-l', '--lore-url',
        help='URL of the mailing list on lore, for an upstream with no '
             'patchwork project')
    uset.add_argument(
        '-I', '--identity',
        help="Git sendemail identity to use, e.g. 'chromium'")
    uset.add_argument(
        '-t', '--series-to',
        help="Patman alias for the To address, e.g. 'u-boot'")
    uset.add_argument(
        '-m', '--no-maintainers', action='store_true', default=None,
        help='Skip get_maintainer.pl for this upstream')
    uset.add_argument(
        '--maintainers', action='store_true', default=None,
        help='Enable get_maintainer.pl for this upstream')
    uset.add_argument(
        '--no-tags', action='store_true', default=None,
        help='Skip subject-tag alias processing for this upstream')
    uset.add_argument(
        '--tags', action='store_true', default=None,
        help='Enable subject-tag alias processing for this upstream')
    uset.add_argument(
        '--no-feed', action='store_true', default=None,
        help='List only the series you add in the inbox of patman serve')
    uset.add_argument(
        '--feed', action='store_true', default=None,
        help='List the newest series in the inbox of patman serve, as well '
             'as those you add')
    udef = upstream_subparsers.add_parser(
        'default', help='Show, set or unset the default upstream')
    udef.add_argument('-u', '--unset', action='store_true',
                      help='Unset the default upstream')
    udef.add_argument('remote_name', nargs='?',
                      help="Git remote name used for this upstream, e.g. 'us'")
    return upstream


def add_maint_subparser(subparsers):
    """Add the 'maint' subparser

    Args:
        subparsers (argparse action): Subparser parent

    Return:
        ArgumentParser: maint subparser
    """
    maint = subparsers.add_parser(
        'maint', help="Apply and check patches as a project's maintainer",
        description='The numbered steps are in the order you take them for '
                    'each series, which is also alphabetical. The others are '
                    'needed only now and then.')
    maint_subparsers = maint.add_subparsers(dest='subcmd', metavar='step')
    apply = maint_subparsers.add_parser(
        'apply', help='1. Apply a series from the list to the push branch',
        description='Apply a series from the list to the push branch')
    apply.add_argument(
        'link', nargs='?',
        help='Message-ID of the cover letter or first patch, a link to it on '
             "lore, the name of one of your series (default: the current "
             "branch's series), or a link to a pull or merge request")
    apply.add_argument(
        '--pr', type=int, metavar='NUM',
        help="Apply this pull request from the project's repo on GitHub")
    apply.add_argument(
        '--mr', type=int, metavar='NUM',
        help="Apply this merge request from the project's repo on GitLab")
    apply.add_argument(
        '-P', '--patches',
        help="Patches to apply, counting from 1, e.g. '1-3,5' or '4-' "
             '(default: all)')
    apply.add_argument(
        '-f', '--force', action='store_true',
        help='Apply the series even if it is not complete, or there is a '
             'newer version, or the request even if it is not open')
    apply.add_argument(
        '-n', '--dry-run', action='store_true',
        help='Show what would be applied, without applying it')
    apply.add_argument(
        '-R', '--redo', action='store_true',
        help='Start the push branch again from upstream first, dropping what '
             'is on it, e.g. to apply a series again')

    check = maint_subparsers.add_parser(
        'check', aliases=['test'],
        help="2. Run the project's tests on the push branch",
        description="Run the project's tests on the push branch")
    check.add_argument(
        '-b', '--branch',
        help='Branch to test (default: the push branch)')

    cip = maint_subparsers.add_parser(
        'ci', help='3. Audit the commits, push them to run CI and wait for it',
        description='Audit the commits on the push branch, push them to run '
                    'CI and wait for it')
    cip.add_argument(
        '-b', '--branch',
        help='Branch to push (default: the push branch)')
    cip.add_argument(
        '-n', '--dry-run', action='store_true',
        help='Say where the branch would be pushed, without pushing it')
    cip.add_argument(
        '-W', '--no-wait', action='store_false', dest='wait',
        help='Push without waiting for CI to finish')

    pub = maint_subparsers.add_parser(
        'publish', help='4. Push the commits upstream, once CI has passed',
        description='Audit the commits on the push branch, push them to the '
                    'remotes once CI has passed on them, and draft the thanks')
    pub.add_argument(
        '-b', '--branch',
        help='Branch to publish (default: the push branch)')
    pub.add_argument(
        '-n', '--dry-run', action='store_true',
        help='Say where the branch would be pushed, without pushing it')
    pub.add_argument(
        '-f', '--force', action='store_true',
        help='Publish even if CI has not passed, e.g. if it fails for a '
             'reason which does not matter here')
    pub.add_argument(
        '-y', '--yes', action='store_true',
        help='Push without asking first')

    tidy = maint_subparsers.add_parser(
        'tidy', aliases=['done'],
        help='5. Tidy up a series once it is upstream and thanked',
        description='Check that a series is upstream and its thanks were '
                    'sent, delete any drafts of the thanks left in Gmail and '
                    'archive the series if it is yours')
    tidy.add_argument(
        'what', nargs='?', metavar='series',
        help="Series, by its Message-ID, link or name (default: the current "
             "branch's series if patman sent it, else each series which is "
             'thanked but not finished with)')
    tidy.add_argument(
        '-f', '--force', action='store_true',
        help='Finish with it even if it is not all upstream, or the thanks '
             'were not sent')
    tidy.add_argument(
        '-n', '--dry-run', action='store_true',
        help='Say what would be done, without doing it')
    tidy.add_argument(
        '-y', '--yes', action='store_true',
        help='Archive your series without asking first')

    audit = maint_subparsers.add_parser(
        'audit',
        help='Check the commits against the rules; apply and ci do this too',
        description='Check the commits against the [maint] rules')
    audit.add_argument(
        '-b', '--branch',
        help='Branch holding the commits to check (default: the one checked '
             'out)')
    audit.add_argument(
        '--allow-merge', action='store_true',
        help="Allow merge commits, when the 'history' setting is "
             "'prefer-linear'")

    maint_subparsers.add_parser(
        'prs', help='List the open pull and merge requests',
        description="List the open pull requests on GitHub and merge requests "
                    "on GitLab, in the repos which the 'github' and 'gitlab' "
                    'settings give')

    thanks = maint_subparsers.add_parser(
        'thanks', help='Draft the thanks for a series; publish does this too',
        description='Draft the thanks for series which went upstream')
    thanks.add_argument(
        'what', nargs='?', metavar='series|range',
        help="Series to thank, by its Message-ID, link or name, or commits "
             "to thank, e.g. 'us/main~3..us/main' (default: the current "
             "branch's series if patman sent it, else the commits which went "
             'upstream since the thanks were last drafted)')
    thanks.add_argument(
        '-n', '--dry-run', action='store_true',
        help='Show the thanks, without drafting them')
    thanks.add_argument(
        '--redraft', action='store_true',
        help='Draft the thanks again for series thanked already, deleting '
             'the drafts made before')

    # Show each step by its name only, leaving out the old names which
    # still work: 'test' and 'done' (0.7.0 and earlier). Leave a blank line
    # before the steps which are needed only now and then.
    actions = maint_subparsers._choices_actions  # pylint: disable=W0212
    for action in actions:
        action.metavar = action.dest
    gap = type(actions[0])('', [], '')
    gap.metavar = ''
    actions.insert([act.dest for act in actions].index('audit'), gap)
    return maint


def add_workflow_subparser(subparsers):
    """Add the 'workflow' subparser

    Args:
        subparsers (argparse action): Subparser parent

    Return:
        ArgumentParser: workflow subparser
    """
    workflow = subparsers.add_parser('workflow', aliases=ALIASES['workflow'],
                                     help='Manage workflow items')
    workflow_subparsers = workflow.add_subparsers(dest='subcmd')
    todo = workflow_subparsers.add_parser(
        'todo', help='Mark a series to come back to in some days')
    todo.add_argument('-s', '--series', help='Name of series')
    todo.add_argument('days', nargs='?', type=int, default=14,
                      help='Number of days until due (default: 14)')
    todo.add_argument('--clear', action='store_true',
                      help='Clear the todo marker instead of setting it')

    tlist = workflow_subparsers.add_parser(
        'todo-list', aliases=ALIASES['todo-list'],
        help='List the series marked as todo')
    tlist.add_argument('--all', action='store_true', dest='show_all',
                       help='Show all scheduled todos, not just due ones')

    wlist = workflow_subparsers.add_parser(
        'list', aliases=[*ALIASES['workflow-list'], 'ls'],
        help='List workflow entries, such as when each series was sent')
    wlist.add_argument('-a', '--all', action='store_true', dest='show_all',
                       help='Include archived entries')
    return workflow


def comment_id(text):
    """Parse the ID of a comment to respond to

    Args:
        text (str): ID on patchwork, or 'lore:<msgid>' for a list on lore

    Returns:
        int or str: The ID

    Raises:
        argparse.ArgumentTypeError: The ID is not valid

    >>> comment_id('123'), comment_id('lore:a@b')
    (123, 'lore:a@b')
    """
    if text.isdigit() and int(text):
        return int(text)
    if text.startswith('lore:') and len(text) > len('lore:'):
        return text
    raise argparse.ArgumentTypeError(
        f"invalid comment ID '{text}': give a number or 'lore:<msgid>'")


def _add_reply_args(review):
    """Add the arguments for handling replies to reviews

    Args:
        review (ArgumentParser): Parser for the review command
    """
    review.add_argument(
        '--replies', action='store_true', dest='list_replies',
        help='List replies to your reviews which still need a response')
    review.add_argument(
        '--suggest-reply', type=int, metavar='ID',
        help='Ask the agent to suggest a response to a reply (see --replies)')
    review.add_argument(
        '--revise-reply', type=int, metavar='ID',
        help='Ask the agent to change the response to a reply as the '
             '--revise note says (with -d, update its Gmail draft)')
    review.add_argument(
        '--skip-reply', type=int, metavar='ID',
        help='Note that a reply needs no response, dropping any response to '
             'it and deleting its Gmail draft')
    review.add_argument(
        '--discuss-reply', type=int, metavar='ID',
        help='Start a Claude session with Remote Control to talk through the '
             'response to a reply, which stores the response once agreed')
    review.add_argument(
        '--end-discussion', type=int, metavar='ID',
        help='End the discussion of a reply')
    review.add_argument(
        '--set-response', type=int, metavar='ID',
        help='Store the response to a reply, read from --file')
    review.add_argument(
        '--file', type=str, metavar='FILE',
        help="File holding the response for --set-response, or '-' for stdin")
    review.add_argument(
        '--draft-reply', type=int, metavar='ID',
        help='Create a Gmail draft of the response to a reply, threaded as a '
             'reply to it')
    review.add_argument(
        '--respond-comment', type=comment_id, metavar='ID',
        help='Ask the agent to suggest a response to a comment about a '
             'reviewed series, given by its ID on patchwork, or as '
             "'lore:<msgid>' for a list on lore; use -i to say which patch "
             'it is about, with 0 for the cover letter')
    review.add_argument(
        '--list-comments', action='store_true',
        help='List the comments on a series, with their IDs for '
             '--respond-comment, as JSON')
    review.add_argument(
        '--import-replies', type=str, metavar='FILE',
        help='Store responses to comments on a series, as written in FILE '
             "(JSON), or '-' for stdin, without asking the agent; with -d, "
             'draft them too')
    review.add_argument(
        '--own', action='store_true',
        help='The comment is on one of your own series: with '
             '--respond-comment, reply as its author; the reply is kept in '
             'the main database rather than the review database, so give '
             '--own with the other reply options too')
    review.add_argument(
        '--send-reply', type=int, metavar='ID',
        help='Send the response to a reply, creating its Gmail draft first if '
             'needed')


def add_review_subparser(subparsers):
    """Add the 'review' subparser

    Args:
        subparsers (argparse action): Subparser parent

    Return:
        ArgumentParser: review subparser
    """
    review = subparsers.add_parser(
        'review', aliases=ALIASES['review'],
        help='Draft reviews of a patchwork series using an agent')
    review.add_argument(
        '-s', '--series', type=str, dest='pw_link',
        help='Patchwork series link/ID number, or the Message-ID of a '
             'series on lore; with --own, also the name of the series')
    review.add_argument(
        '-S', '--series-title', type=str, dest='title',
        help='Search for a series by cover-letter title, on patchwork or '
             'else on lore')
    review.add_argument(
        '-V', '--version', type=int, default=None,
        help='Series version to review when searching by title (-S), or '
             'of your own series given by name with --own; defaults to the '
             'most recent')
    review.add_argument(
        '-p', '--patch', type=int,
        help='Patchwork patch ID (finds the series and reviews just '
        'that patch, or the whole series with -w)')
    review.add_argument(
        '-P', '--patch-title', type=str,
        help='Search for a patch by title (finds its series and reviews '
        'just that patch, or the whole series with -w)')
    review.add_argument(
        '-w', '--whole-series', action='store_true',
        help='With -p/-P, review the whole series the patch belongs to, '
        'rather than just that patch')
    review.add_argument(
        '-i', '--index', type=str, dest='patches',
        help='Review only specific patches by index (e.g. 3 or 1,3,5 '
        'or 2-7, with -3 for 1-3 and 4- for 4 onwards), with 0 for the cover '
        'letter')
    review.add_argument(
        '-n', '--dry-run', action='store_true', dest='dry_run',
        default=False,
        help='Show what would be done without creating drafts')
    review.add_argument(
        '-d', '--create-drafts', action='store_true',
        help='Create Gmail draft emails for each review')
    review.add_argument(
        '--redraft', action='store_true',
        help='Recreate Gmail drafts from the stored reviews even when a '
             'draft already exists, to recover after an error')
    review.add_argument(
        '--send', action='store_true',
        help='Send the Gmail drafts of the reviews of the series (with -i, '
             'only those patches; with -n, just show what would be sent)')
    review.add_argument(
        '--delete', action='store_true',
        help='Delete the stored reviews of the patches given with -i (0 for '
             'the cover letter), with their Gmail drafts, if they have not '
             'been sent')
    review.add_argument(
        '--revise', type=str, metavar='NOTE',
        help='Ask the agent to change the stored reviews of the series as '
             'the note says, e.g. "Drop the comments about style" (with '
             '-i, only those patches; with -d, update the Gmail drafts)')
    review.add_argument(
        '--review-db-dir', type=str, default=None, metavar='DIR',
        help='Directory holding a separate database for reviews (the '
             "'review_db_dir' setting); upstreams are still read from the "
             'main database')
    review.add_argument(
        '--gmail-account', type=str, default=None,
        help='Gmail account to create drafts in (e.g. user@gmail.com)')
    review.add_argument(
        '--no-cover', action='store_true',
        help='Skip reviewing the cover letter')
    review.add_argument(
        '--reviewer', type=str, default=None,
        help="Override reviewer identity (format: 'Name <email>')")
    review.add_argument(
        '-U', '--upstream', type=str, default=None,
        help='Upstream name (for patchwork URL lookup)')
    review.add_argument(
        '-b', '--base-branch', type=str, default=None,
        help="Base branch to apply review patches onto (e.g. 'us/main', "
             "'us/next'). If unset, uses the series' base-commit, or the "
             "branch its cover letter says it is based on, else picks the "
             "upstream's '/next' branch when it has commits ahead of "
             "'/main' (or '/master'), otherwise '/main'.")
    review.add_argument(
        '--apply-only', action='store_true',
        help='Only download and apply patches, skip the review')
    review.add_argument(
        '--checkout', action='store_true',
        help='Check out the series in this tree, to try it: its review '
             'branch if it has one, else apply it with git am to a new '
             'branch (needs a clean tree)')
    review.add_argument(
        '--coverity', action='store_true',
        help='Run Coverity on the base and the series, and feed the new '
             'defects into the review (needs the cov-* tools on PATH)')
    review.add_argument(
        '--coverity-defconfig', type=str, default=None,
        help='Board defconfig to build for --coverity '
             '(default: sandbox_defconfig)')
    review.add_argument(
        '--signoff', type=str, default='',
        help="Sign-off for reviews with comments (from .patman settings)")
    review.add_argument(
        '--spelling', type=str, default='British',
        help="Spelling convention for review comments (from .patman "
             "settings)")
    review.add_argument(
        '--em-dash', type=str, default='-', metavar='TEXT',
        help="Text to use in place of each em dash in reviews and responses "
             "(from .patman settings); use '\u2014' to keep them "
             '[default: %(default)s]')
    review.add_argument(
        '--learn-voice', type=str, nargs='?', const='gmail',
        choices=['gmail', 'patchwork'],
        help="Analyse past reviews to build a voice profile "
             "(from 'gmail' or 'patchwork', default: gmail)")
    review.add_argument(
        '--voice-count', type=int, default=20,
        help='Number of review emails/comments to collect for '
             '--learn-voice (default: 20)')
    _add_reply_args(review)
    review.add_argument(
        '--sync', action='store_true',
        help='Check if review drafts have been sent and record the '
             'final email content')
    review.add_argument(
        '--scan', action='store_true',
        help='Scan patchwork for new versions of already-reviewed series '
             'and review the latest version once it has fully appeared')
    review.add_argument(
        '--relink', action='store_true',
        help='Repair the database by merging review series that were split '
             'across versions, so follow-up reviews see earlier feedback, '
             'and removing those with no versions')
    review.add_argument(
        '--stats', type=int, nargs='?', const=8, default=0, metavar='WEEKS',
        help='Show the number of reviews written, emails sent and replies '
             'received, in all and for each of the last WEEKS weeks '
             '(default: 8)')
    review.add_argument(
        '--suggest', action='store_true',
        help='Suggest recent series to review, best first, with the reasons '
             'for each, by your rules in the [suggest] settings, or else '
             'small ones and those like the series you reviewed before')
    review.add_argument(
        '--explain', type=str, metavar='SERIES',
        help='Show how your rules for suggesting series score a series, '
             'given as for -s, with what each test saw')
    review.add_argument(
        '--json', action='store_true',
        help='With --suggest or --explain, write the result as JSON, for '
             "'patman serve'")
    review.add_argument(
        '--limit', type=int, metavar='N',
        help="With --suggest, suggest at most N series, rather than the "
             "'limit' setting")
    review.add_argument(
        '--suggest-rules', action='store_true',
        help='Check your rules for suggesting series to review, from the '
             '[suggest] settings, and show them as understood')
    review.add_argument(
        '-j', '--jobs', type=int, default=4,
        help='Number of series to review in parallel with --scan '
             '(default: 4)')
    review.add_argument(
        '-f', '--force', action='store_true',
        help='Force re-review even if the series was already reviewed')
    review.add_argument(
        '--follows', type=str, metavar='SERIES',
        help='Add the series as a new version of this reviewed series, given '
             'by its ID or name, e.g. when its title has changed')
    review.add_argument(
        '--any-author', action='store_true',
        help='Review the series even if you sent it')
    review.add_argument(
        '--any-state', action='store_true',
        help='Review the series even if no patch is in an active state '
             '(new, RFC, under-review, changes-requested or '
             'needs-review-ack)')
    review.add_argument(
        '-c', '--context', type=str, default=None,
        help="Extra context for the review agent — e.g. 'this is RFC, "
             "ignore whitespace'. Use '@path' to read from a file.")
    review.add_argument(
        '--model', type=str, default=None,
        help="Claude model to review with (e.g. 'sonnet', 'opus' or a full "
             "model id). Overrides your global Claude default; set 'model' "
             "in .patman to pin it. Defaults to your Claude default.")
    review.add_argument(
        '--list-models', action='store_true',
        help='List the model aliases that --model accepts, then exit')
    return review


def add_database_subparser(subparsers):
    """Add the 'database' subparser

    Args:
        subparsers (argparse action): Subparser parent

    Return:
        ArgumentParser: database subparser
    """
    dbp = subparsers.add_parser(
        'database', aliases=ALIASES['database'],
        help='Copy series between databases, e.g. to keep reviews apart')
    dbp.add_argument(
        '-n', '--dry-run', action='store_true', dest='dry_run', default=False,
        help='Show what would be done, without changing anything')
    dbp.add_argument(
        '--review-db-dir', type=str, default=None, metavar='DIR',
        help='Directory holding a separate database for reviews (the '
             "'review_db_dir' setting)")
    dbp.defaults_cmds = [
        ['merge', 'dummy'],
    ]
    db_subparsers = dbp.add_subparsers(dest='subcmd')

    merge = db_subparsers.add_parser(
        'merge', help='Copy series from another database into this one')
    merge.add_argument(
        'source',
        help='Directory holding the .patman.db to copy from, or the file')
    kind = merge.add_mutually_exclusive_group()
    kind.add_argument('--own', action='store_true',
                      help='Copy only your own series, not reviews')
    kind.add_argument('--reviews', action='store_true',
                      help='Copy only reviews, not your own series')
    merge.add_argument(
        '-R', '--to-review-db', action='store_true',
        help='Copy into the review database rather than the main one')

    db_subparsers.add_parser(
        'split', help='Move reviews from the main database to the review '
        "database (see 'review_db_dir')")
    db_subparsers.add_parser(
        'join', help='Move reviews from the review database back to the main '
        'database')
    return dbp


def add_serve_subparser(subparsers):
    """Add the 'serve' subparser

    Args:
        subparsers (argparse action): Subparser parent

    Return:
        ArgumentParser: serve subparser
    """
    serve = subparsers.add_parser(
        'serve', help='Serve series status and reviews to a web browser')
    serve.add_argument(
        '--host', default='127.0.0.1',
        help='Address to listen on (default: %(default)s)')
    serve.add_argument(
        '--port', type=int, default=8040,
        help='Port to listen on (default: %(default)s)')
    serve.add_argument(
        '-s', '--sync', type=int, nargs='?', const=60, default=0,
        dest='sync_interval', metavar='MINUTES',
        help="Run 'series gather-all -G' every MINUTES minutes (default 60 "
             'if no value is given), to keep the patch status up to date')
    serve.add_argument(
        '-r', '--review-sync', action='store_true',
        help="Also run 'review --sync' each time, to track sent review "
             'drafts and replies (needs Gmail)')
    serve.add_argument(
        '--review-db-dir', type=str, default=None, metavar='DIR',
        help='Directory holding a separate database for reviews (the '
             "'review_db_dir' setting)")
    serve.add_argument(
        '--max-reviews', type=int, default=5, metavar='N',
        help='Maximum number of reviews to run at once (the '
             "'max_reviews' setting) [default: %(default)s]")
    serve.add_argument(
        '-t', '--token', default=None,
        help='Token which clients must provide to use the API; use this '
             'when listening on a non-loopback address')
    return serve


def setup_parser():
    """Set up command-line parser

    Returns:
        argparse.Parser object
    """
    epilog = '''Create patches from commits in a branch, check them and email
        them as specified by tags you place in the commits. Use -n to do a dry
        run first.'''

    # Use the same name however patman is started, e.g. 'python -m patman'
    parser = ErrorCatchingArgumentParser(prog='patman', epilog=epilog)
    parser.add_argument(
        '-D', '--debug', action='store_true',
        help='Enabling debugging (provides a full traceback on error)')
    parser.add_argument(
        '-N', '--no-capture', action='store_true',
        help='Disable capturing of console output in tests')
    parser.add_argument('-p', '--project', default=project.detect_project(),
                        help="Project name; affects default option values and "
                        "aliases [default: %(default)s]")
    parser.add_argument('-P', '--patchwork-url',
                        default='https://patchwork.ozlabs.org',
                        help='URL of patchwork server [default: %(default)s]')
    parser.add_argument(
        '--patchwork-timeout', type=int, default=30, metavar='SECS',
        help='Seconds to wait for each patchwork request before trying '
             "again (the 'patchwork_timeout' setting) [default: %(default)s]")
    parser.add_argument(
        '--lore', choices=('hint', 'use', 'off'), default='hint',
        help="How a sync uses lore.kernel.org, which gives the replies to a "
             "series in one request (the 'lore' setting): 'hint' reads the "
             'comments on a patch from patchwork only if lore shows new '
             "replies, or after a week; 'use' reads the comments from lore; "
             "'off' reads them all from patchwork [default: %(default)s]")
    parser.add_argument(
        '--no-lore', action='store_const', const='off', dest='lore',
        help="Do not use lore.kernel.org, the same as '--lore off'")
    parser.add_argument(
        '--no-cache', action='store_true',
        help='Do not use the patchwork cache, but read everything from '
             'patchwork, the same as setting PATMAN_PWCACHE=off')
    parser.add_argument(
        '-T', '--thread', action='store_true', dest='thread',
        default=False, help='Create patches as a single thread')
    parser.add_argument(
        '-v', '--verbose', action='store_true', dest='verbose', default=False,
        help='Verbose output of errors and warnings')
    parser.add_argument(
        '-X', '--test-preserve-dirs', action='store_true',
        help='Preserve and display test-created directories')
    parser.add_argument(
        '-H', '--full-help', action='store_true', dest='full_help',
        default=False, help='Display the full manual')

    subparsers = parser.add_subparsers(dest='cmd')
    add_send_subparser(subparsers)
    database = add_database_subparser(subparsers)
    patchwork = add_patchwork_subparser(subparsers)
    review = add_review_subparser(subparsers)
    series = add_series_subparser(subparsers)
    add_serve_subparser(subparsers)
    maint = add_maint_subparser(subparsers)
    add_status_subparser(subparsers)
    upstream = add_upstream_subparser(subparsers)
    workflow = add_workflow_subparser(subparsers)

    # Only add the 'test' action if the test data files are available.
    if HAS_TESTS:
        test_parser = subparsers.add_parser('test', help='Run tests')
        test_parser.add_argument('testname', type=str, default=None, nargs='?',
                                 help="Specify the test to run")

    parsers = {
        'main': parser,
        'database': database,
        'maint': maint,
        'review': review,
        'series': series,
        'patchwork': patchwork,
        'upstream': upstream,
        'workflow': workflow,
        }
    return parsers


def parse_args(argv=None, config_fname=None, parsers=None):
    """Parse command line arguments from sys.argv[]

    Args:
        argv (str or None): Arguments to process, or None to use sys.argv[1:]
        config_fname (str): Config file to read, or None for default, or False
            for an empty config

    Returns:
        tuple containing:
            options: command line options
            args: command lin arguments
    """
    if not parsers:
        parsers = setup_parser()
    parser = parsers['main']

    # Parse options twice: first to get the project and second to handle
    # defaults properly (which depends on project)
    # Use parse_known_args() in case 'cmd' is omitted
    if not argv:
        argv = sys.argv[1:]

    args, rest = parser.parse_known_args(argv)
    if hasattr(args, 'project'):
        settings.Setup(parser, args.project, argv, config_fname)
        args, rest = parser.parse_known_args(argv)

    # If we have a command, it is safe to parse all arguments
    if args.cmd:
        args = parser.parse_args(argv)
    elif not args.full_help:
        # No command, so insert it after the known arguments and before the ones
        # that presumably relate to the 'send' subcommand
        nargs = len(rest)
        argv = argv[:-nargs] + ['send'] + rest
        args = parser.parse_args(argv)

    # Resolve aliases
    for full, aliases in ALIASES.items():
        if args.cmd in aliases:
            args.cmd = full
        if 'subcmd' in args and args.subcmd in aliases:
            args.subcmd = full
    if args.cmd in ['database', 'maint', 'series', 'upstream', 'patchwork',
                    'workflow'] and not args.subcmd:
        parser.parse_args([args.cmd, '--help'])

    return args
