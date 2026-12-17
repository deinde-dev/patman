# SPDX-License-Identifier: GPL-2.0+
#
# Copyright 2025 Canonical Ltd.
# Written by Simon Glass <simon.glass@canonical.com>
#

# pylint: disable=R0914

"""The main flow of 'patman review' and 'patman series review'

This finds a series on patchwork, applies it to a local branch, has a Claude
agent review each patch and the cover letter, and stores the reviews,
optionally as Gmail drafts. It also reviews a local series, and passes the
other review commands on to the modules which handle them.
"""

from datetime import datetime
import difflib
import fcntl
import os
import shutil
import subprocess
import tempfile

import aiohttp

from u_boot_pylib import claude as claude_mod
from u_boot_pylib import gitutil
from u_boot_pylib import terminal
from u_boot_pylib import tout

from patman import coverity
from patman import cser_helper
from patman import database
from patman import lorelist
from patman import patchstream
from patman import patchwork
from patman import snap
from patman import workflow
from patman.review import apply
from patman.review import checkout
from patman.review import common
from patman.review import drafts
from patman.review import emails
from patman.review import explain
from patman.review import lookup
from patman.review import prompts
from patman.review import replies
from patman.review import scan
from patman.review import stats
from patman.review import stored
from patman.review import suggest
from patman.review import suggest_rules
from patman.review import voice


# Reported when the Claude Agent SDK, which runs the agents, is not installed
AGENT_MISSING = ("The review agent is not available; install the 'review' "
                 'extra (pip install patch-manager[review])')


def agent_missing():
    """Say why the agent cannot run

    Returns:
        str: Message to report
    """
    return snap.NO_AGENT if snap.is_strict() else AGENT_MISSING


def _bare_subject(subject):
    """Get the subject of a patch without its prefix

    Args:
        subject (str): Subject, e.g. '[v9,5/8] misc: Add a driver'

    Returns:
        str: Subject without the prefix, e.g. 'misc: Add a driver'
    """
    patch = patchwork.Patch(0)
    patch.parse_subject(subject)
    return patch.subject


# Smallest similarity between the subjects of a patch in two versions for
# them to be taken as the same patch, when no subject is identical
MIN_SUBJECT_MATCH = 0.8


def match_patches(subjects, old_subjects):
    """Match each patch to the same patch in an earlier version

    Patches may be added, dropped or moved between versions, so each is
    matched by its subject, not its number. A patch's subject may also
    change, e.g. to fix a typo which a reviewer pointed out, so a patch with
    no identical subject is matched to the closest one which is left, if it
    is close enough.

    Args:
        subjects (dict): Subject of each patch in this version
            key (int): Patch number, from 1
            value (str): Subject, with or without its prefix
        old_subjects (dict): Subject of each patch in the earlier version,
            in the same form

    Returns:
        dict: Patch number in the earlier version, for each patch which is
            in it
    """
    bare = {seq: _bare_subject(subj) for seq, subj in subjects.items()}
    left = {_bare_subject(subj): seq for seq, subj in old_subjects.items()}
    found = {}
    for seq, subj in bare.items():
        if subj in left:
            found[seq] = left.pop(subj)
    for seq, subj in bare.items():
        if seq in found or not left:
            continue
        best = max(left, key=lambda old, subj=subj: difflib.SequenceMatcher(
            None, subj, old).ratio())
        if difflib.SequenceMatcher(None, subj, best).ratio() >= \
                MIN_SUBJECT_MATCH:
            found[seq] = left.pop(best)
    return found


def load_previous_reviews(ctx, subjects):
    """Give each patch the review of the same patch in an earlier version

    Each patch has its review from the latest earlier version which has
    one, since a reviewer may have nothing more to say about a patch in a
    later version, or may not look at it again. Patches are matched as
    match_patches() does, so a patch which is not in an earlier version has
    no review from it. The cover letter has the latest earlier cover-letter
    review. If an earlier version has no record of its patches, they are
    matched by number.

    Args:
        ctx (ReviewContext): Review context, with cser, series_id and
            version; previous_reviews and previous_versions are filled in
        subjects (dict): Subject of each patch in this version
            key (int): Patch number, from 1
            value (str): Subject, with or without its prefix
    """
    for version, prev in ctx.cser.db.review_get_earlier(ctx.series_id,
                                                        ctx.version):
        bodies = {rev.seq: rev.body for rev in prev}
        pcommits = ctx.cser.db.pcommit_get_list(prev[0].svid)
        if pcommits:
            old_seq = match_patches(subjects, {pcm.seq + 1: pcm.subject
                                               for pcm in pcommits})
        else:
            old_seq = {seq: seq for seq in subjects}
        old_seq[0] = 0
        for seq, old in old_seq.items():
            if old in bodies and seq not in ctx.previous_reviews:
                ctx.previous_reviews[seq] = bodies[old]
                ctx.previous_versions[seq] = version


def _patch_id(diff, git_dir):
    """Get the ID of a patch, which is the same for any patch making the
    same change, whatever its commit message and line numbers

    Args:
        diff (str): Patch, or just its diff
        git_dir (str): Git directory to run in

    Returns:
        str or None: Patch ID, or None if the text has no diff
    """
    result = subprocess.run(
        ['git', '--git-dir', git_dir, 'patch-id', '--stable'], input=diff,
        capture_output=True, text=True, check=False)
    words = result.stdout.split()
    return words[0] if words else None


async def find_unchanged(ctx, numbered, git_dir):
    """Find the patches whose code is the same as in the last reviewed version

    The agent was given every patch of that version, so a patch whose code
    is the same was reviewed, even if the review found nothing to say about
    it and so left no record. Each patch of that version is read from
    patchwork, using a copy kept from earlier if there is one, since the
    text of a patch never changes. If they cannot be read, no patch is
    taken as unchanged.

    Args:
        ctx (ReviewContext): Review context (uses cser, series_id, version
            and pwork); unchanged is filled in
        numbered (list of tuple): Each patch of this version:
            int: Patch number, from 1
            Commit: Its commit, with hash and subject
        git_dir (str): Git directory holding the commits
    """
    if not ctx.pwork or not ctx.cser or not ctx.series_id:
        return
    earlier = ctx.cser.db.review_get_earlier(ctx.series_id, ctx.version)
    if not earlier:
        return
    version, prev = earlier[0]
    old_ids = {pcm.seq + 1: (pcm.subject, pcm.patch_id)
               for pcm in ctx.cser.db.pcommit_get_list(prev[0].svid)
               if pcm.patch_id}
    old_seq = match_patches({seq: cmt.subject for seq, cmt in numbered},
                            {seq: subj for seq, (subj, _) in old_ids.items()})
    try:
        async with aiohttp.ClientSession() as client:
            for seq, cmt in numbered:
                if seq not in old_seq:
                    continue
                data = await ctx.pwork.get_patch(
                    client, str(old_ids[old_seq[seq]][1]), max_age=None)
                old_id = _patch_id(data.get('diff') or '', git_dir)
                diff = subprocess.run(
                    ['git', '--git-dir', git_dir, 'show', '--format=',
                     cmt.hash], capture_output=True, text=True,
                    check=True).stdout
                if old_id and old_id == _patch_id(diff, git_dir):
                    ctx.unchanged[seq] = version
    except (ValueError, aiohttp.ClientError, OSError,
            subprocess.CalledProcessError) as exc:
        tout.warning(f'Cannot tell which patches are unchanged since '
                     f'v{version}: {exc}')
        ctx.unchanged.clear()
        return
    if ctx.unchanged:
        tout.notice(f'Unchanged since v{version}: patch(es) '
                    f'{", ".join(str(seq) for seq in sorted(ctx.unchanged))}')


async def _run_cover_review(ctx, all_commits):
    """Run the review agent on the cover letter and parse its output

    Args:
        ctx (ReviewContext): Review context (uses cover_content etc.)
        all_commits (list): (seq, hash, subject) tuples

    Returns:
        tuple or None: (greeting, verdict, comments), or None if the agent
            failed or chose to skip
    """
    tout.notice('Reviewing series (cover letter)...')
    prompt = prompts.build_cover_review_prompt(
        ctx, all_commits, previous_review=ctx.previous_reviews.get(0))
    ctx.contexts[0] = prompts.context_parts(ctx, all_commits, 0,
                                            ctx.previous_reviews.get(0))
    options = common.session_options(
        ctx, 0, allowed_tools=['Bash', 'Read', 'Grep'], cwd=ctx.repo_path,
        max_buffer_size=claude_mod.MAX_BUFFER_SIZE)
    success, log = await claude_mod.run_agent_collect(prompt, options)
    if not success or not log.strip():
        return None
    greeting, verdict, comments = emails.parse_review_output(log)
    if verdict == 'skip':
        return None
    return greeting, verdict, comments


async def _review_cover_letter(ctx, all_commits):
    """Review the cover letter / series as a whole

    Args:
        ctx (ReviewContext): Review context (uses cover_content etc.)
        all_commits (list): (seq, hash, subject) tuples

    Returns:
        str or None: Review body, or None if skipped
    """
    result = await _run_cover_review(ctx, all_commits)
    if result is None:
        return None
    greeting, verdict, comments = result
    return emails.format_review_email(ctx, greeting, verdict, comments)


async def _run_patch_review(ctx, cmt, seq, all_commits):
    """Run the review agent on one patch and parse its output

    Args:
        ctx (ReviewContext): Review context
        cmt: Commit object with hash, subject, msg, rtags
        seq (int): Patch sequence number (1-based)
        all_commits (list): (seq, hash, subject) tuples

    Returns:
        tuple or None: (greeting, verdict, comments, commit_msg), or None
            if the agent failed
    """
    body = cmt.msg.strip()
    if body.startswith(cmt.subject):
        commit_msg = body
    else:
        commit_msg = (cmt.subject + '\n' + body).strip()
    # Keep the leading space of each line, so the quoted lines line up
    ctx.diffstat = gitutil.diff_stat(f'{cmt.hash}~..{cmt.hash}',
                                     ctx.repo_path).strip('\n')

    previous_review = ctx.previous_reviews.get(seq)
    prompt = prompts.build_review_prompt(ctx, cmt.hash, seq, all_commits,
                                         previous_review)
    ctx.contexts[seq] = prompts.context_parts(ctx, all_commits, seq,
                                              previous_review)
    options = common.session_options(
        ctx, seq, allowed_tools=['Bash', 'Read', 'Grep'], cwd=ctx.repo_path,
        max_buffer_size=claude_mod.MAX_BUFFER_SIZE)
    success, log = await claude_mod.run_agent_collect(prompt, options)
    if not success or not log.strip():
        return None
    greeting, verdict, comments = emails.parse_review_output(log)
    return greeting, verdict, comments, commit_msg


async def _review_single_patch(ctx, cmt, seq, all_commits):
    """Review a single patch

    Args:
        ctx (ReviewContext): Review context
        cmt: Commit object with hash, subject, msg, rtags
        seq (int): Patch sequence number (1-based)
        all_commits (list): (seq, hash, subject) tuples

    Returns:
        str or None: Review body text, or None if there is nothing to say
    """
    result = await _run_patch_review(ctx, cmt, seq, all_commits)
    if result is None:
        return '(Review failed - please review manually)'
    greeting, verdict, comments, commit_msg = result
    # A non-approval with no comments has nothing to say (just a greeting
    # and the quoted commit message); drop it rather than sending an empty
    # review
    if verdict != 'approved' and not comments:
        return None
    return emails.format_review_email(
        ctx, greeting, verdict, comments, commit_msg)


def _number_commits(ctx, commits):
    """Give each commit on the applied branch its patchwork patch number

    Each commit is matched by subject. The applied branch may hold fewer
    commits than the series has patches (e.g. one failed to apply), so a
    positional index would attach a review to the wrong patchwork patch.

    Args:
        ctx (ReviewContext): Review context (uses series_data)
        commits (list of Commit): Commits on the applied branch

    Returns:
        list of tuple: Each commit, in order:
            int: Patch number, from 1
            Commit: The commit
    """
    seq_by_subject = {}
    for i, patch in enumerate(ctx.series_data.get('patches', [])):
        subject = lookup.clean_series_name(patch.get('name', ''))
        seq_by_subject.setdefault(subject, i + 1)

    numbered = []
    for i, cmt in enumerate(commits):
        seq = seq_by_subject.get(cmt.subject)
        if seq is None:
            tout.warning(f"Commit '{cmt.subject}' matches no patchwork "
                         'patch; attaching by position')
            seq = i + 1
        numbered.append((seq, cmt))
    return numbered


async def review_patches(ctx):
    """Run AI review on each patch in the applied branch

    Args:
        ctx (ReviewContext): Review context (uses branch_name,
            upstream_branch, patch_count, cover_content,
            previous_reviews, repo_path, patch_selection, etc.)

    Returns:
        dict: Map of patch index (1-based) to review body
    """
    if not common.agent_available():
        return {}

    commit_range = f'{ctx.upstream_branch}..{ctx.branch_name}'
    # The branch is a shared ref, so use the main repo's .git directory
    # — the worktree's .git is a pointer file, not a real git_dir
    git_dir = os.path.join(ctx.main_repo, '.git')
    series = patchstream.get_metadata_for_list(commit_range, git_dir=git_dir)
    all_commits = [(i + 1, cmt.hash, cmt.subject)
                   for i, cmt in enumerate(series.commits)]
    commits = [c[1] for c in all_commits]

    if len(commits) != ctx.patch_count:
        tout.warning(f'Expected {ctx.patch_count} patches but found '
                     f'{len(commits)} commits on {ctx.branch_name}')

    review_bodies = {}

    patch_sel = getattr(ctx, 'patch_selection', None)

    # Check which patches already have stored reviews
    existing_reviews = set()
    if hasattr(ctx, 'svid') and ctx.svid:
        for rev in ctx.cser.db.review_get_for_version(ctx.svid):
            existing_reviews.add(rev.seq)

    # The cover letter is reviewed along with the whole series, or on its
    # own when chosen as patch 0
    if (ctx.cover_content and ctx.patch_count > 1 and
            (not patch_sel or 0 in patch_sel) and 0 not in existing_reviews):
        body = await _review_cover_letter(ctx, all_commits)
        if body:
            review_bodies[0] = body
        elif patch_sel:
            tout.notice('The agent has no comments on the cover letter')

    numbered = _number_commits(ctx, series.commits)
    await find_unchanged(ctx, numbered, git_dir)

    total = ctx.patch_count or len(commits)
    reviewer_tag = ctx.reviewer_tag
    for seq, cmt in numbered:
        if patch_sel and seq not in patch_sel:
            continue

        if seq in existing_reviews:
            tout.notice(f'Skipping patch {seq}/{total}'
                        ' (already in database)')
            continue

        if (reviewer_tag in cmt.rtags.get('Reviewed-by', set()) or
                reviewer_tag in cmt.rtags.get('Tested-by', set())):
            tout.notice(f'Skipping patch {seq}/{total}'
                        ' (already reviewed)')
            continue

        tout.notice(f'Reviewing patch {seq}/{total}...')

        body = await _review_single_patch(ctx, cmt, seq, all_commits)
        if body:
            review_bodies[seq] = body
        else:
            tout.notice(f'  Nothing to say on patch {seq}; skipping')

    return review_bodies


def review_patches_sync(ctx):
    """Synchronous wrapper for review_patches()

    Returns:
        dict: Map of patch index (1-based) to review body text
    """
    return common.run(review_patches(ctx))


def _run_patch_review_sync(ctx, cmt, seq, all_commits):
    """Synchronous wrapper for _run_patch_review()"""
    return common.run(_run_patch_review(ctx, cmt, seq, all_commits))


def _run_cover_review_sync(ctx, all_commits):
    """Synchronous wrapper for _run_cover_review()"""
    return common.run(_run_cover_review(ctx, all_commits))


def _store_finding(ctx, seq, subject, verdict, comments, timestamp):
    """Store and show the findings of a quick review of one part of a series

    Commit-message comments are put before code comments.

    Args:
        ctx (ReviewContext): Review context (uses cser, svid, patch_count)
        seq (int): Patch number, or 0 for the cover letter
        subject (str): Subject of the patch, or 'cover letter'
        verdict (str): Verdict from the agent, e.g. 'approved'
        comments (list of tuple): (quote, comment) for each comment
        timestamp (str): Time of the review

    Returns:
        int: Number of comments
    """
    comments = sorted(comments, key=lambda hc: emails.is_code_comment(hc[0]))
    body = emails.fix_dashes(emails.cleanup_review_text(
        emails.format_findings(verdict, comments)), ctx.em_dash)
    rid = ctx.cser.db.review_add(ctx.svid, seq, body, verdict == 'approved',
                                 timestamp)
    ctx.cser.db.review_set_session(rid, ctx.session_ids.get(seq))
    ctx.cser.db.review_set_context(rid, ctx.contexts.get(seq))
    emails.print_finding(seq, ctx.patch_count, subject, verdict, comments)
    return len(comments)


def review_series(cser, series_id, svid, version, branch, series,
                  spelling='British', context=None):
    """AI-review a local series' commits and store the reviews

    Reviews each commit on the branch in place (no worktree, since the
    branch is already checked out) and stores the findings in the
    database, keyed by the ser_ver id, so they can be viewed later with
    'patman series info -r'. Reviews from the previous version, if any,
    are provided as context.

    Args:
        cser (Cseries): Open cseries instance
        series_id (int): Series ID
        svid (int): ser_ver id to attach the reviews to
        version (int): Series version number
        branch (str): Branch holding the series
        series (Series): Series object with a .commits list
        spelling (str): Spelling convention for comments
        context (str or None): Extra context for the review agent
    """
    if not common.agent_available():
        raise ValueError(agent_missing())

    commits = series.commits
    if not commits:
        tout.notice('No commits to review')
        return

    repo = gitutil.get_top_level()
    ctx = common.ReviewContext(None, cser, {})
    ctx.main_repo = repo
    ctx.repo_path = repo
    ctx.branch_name = branch
    ctx.upstream_branch = f'{branch}~{len(commits)}'
    ctx.patch_count = len(commits)
    ctx.series_id = series_id
    ctx.svid = svid
    ctx.version = version
    ctx.spelling = spelling
    ctx.context = common.read_context(context) if context else None
    if series.cover:
        ctx.cover_content = '\n'.join(series.cover)
    load_previous_reviews(
        ctx, {i + 1: cmt.subject for i, cmt in enumerate(commits)})

    all_commits = [(i + 1, cmt.hash, cmt.subject)
                   for i, cmt in enumerate(commits)]
    timestamp = datetime.now().isoformat()
    total = len(commits)
    n_comments = 0

    if ctx.cover_content and total > 1:
        result = _run_cover_review_sync(ctx, all_commits)
        if result is not None:
            _, verdict, comments = result
            n_comments += _store_finding(ctx, 0, 'cover letter', verdict,
                                         comments, timestamp)

    for i, cmt in enumerate(commits):
        seq = i + 1
        tout.notice(f'Reviewing patch {seq}/{total}...')
        result = _run_patch_review_sync(ctx, cmt, seq, all_commits)
        if result is None:
            tout.warning(f'  Review failed for patch {seq}')
            continue
        _, verdict, comments, _ = result
        n_comments += _store_finding(ctx, seq, cmt.subject, verdict,
                                     comments, timestamp)
    cser.commit()

    tout.notice('')
    tout.notice(f"Stored review of '{branch}' v{version}: {total} patch(es), "
                f"{n_comments} comment(s). View with 'patman series info -r'")


def _show_reviews(reviews, series_data):
    """Display review bodies

    Args:
        reviews: Either an iterable of Review records (with seq, body,
            approved attributes) or a dict mapping seq to body text
        series_data (dict): Series data from patchwork
    """
    patches = series_data.get('patches', [])
    cover = series_data.get('cover_letter')

    if isinstance(reviews, dict):
        items = [(seq, body, 'Reviewed-by:' in body)
                 for seq, body in sorted(reviews.items())]
    else:
        items = [(rev.seq, rev.body, rev.approved)
                 for rev in reviews]

    for seq, body, approved in items:
        if seq == 0:
            label = 'Cover letter'
            name = cover.get('name', '') if cover else 'Cover'
        elif seq <= len(patches):
            label = f'Patch {seq}/{len(patches)}'
            name = patches[seq - 1].get('name', '')
        else:
            label = f'Patch {seq}'
            name = ''
        colour = (terminal.Color.GREEN if approved else
                  terminal.Color.YELLOW)
        terminal.tprint(f'\n--- {label}: {name} ---', colour=colour)
        print('---email start---')
        print(body)
        print('---email end---')
        print()


# pylint: disable-next=R0913
def _register_series(cser, clean_name, version, link, series_data,
                     upstream=None, on_lore=False, follows=None):
    """Register a series in the database for review

    Creates or finds the series record, adds a ser_ver entry and pcommit
    records for each patch.

    Args:
        cser (Cseries): Open cseries instance
        clean_name (str): Cleaned series name
        version (int): Series version number
        link (str): Patchwork series link/ID
        series_data (dict): Series data from patchwork
        upstream (str or None): Upstream name for branch naming
        on_lore (bool): True if the series comes from a list on lore, so
            its patches and cover letter are known by 'lore:<msgid>'
        follows (str or None): ID or name of the review series to add this
            version to, or None to find it by the series' title

    Returns:
        tuple or None: (series_id, svid) or None if already reviewed

    Raises:
        ValueError: The series to follow does not exist, or already has
            this version
    """
    existing = cser.db.series_find_by_link(link)
    if existing:
        return None

    # Adding the series row, its version and its patches must be atomic.
    # These are all uncommitted until the commit() below, so if anything
    # in between raises we roll back; otherwise a freshly-added series row
    # would linger uncommitted and be flushed by the next unrelated
    # commit() as an orphan -- a series with no ser_ver row
    try:
        if follows:
            prev = lookup.find_follows(cser.db, follows, version)

            # Later versions are likely to keep the new title, so use it to
            # find them
            cser.db.series_set_desc(prev[0], clean_name)
        else:
            prev = lookup.find_earlier(cser.db, series_data, clean_name)
        if prev:
            series_id, db_name, prev_version = prev
            tout.notice(f"Previously reviewed '{db_name}' v{prev_version};"
                        f" adding v{version}")
        else:
            branch_name = lookup.make_review_name(link, upstream)
            series_id = cser.db.series_find_by_name(
                branch_name, include_archived=True)
            if not series_id:
                # Store the cleaned title (stable across versions) as the
                # desc, not the raw '[vN,0/M] ...' cover-letter subject, so
                # later versions link via series_find_review_by_name()
                series_id = cser.db.series_add(branch_name, clean_name,
                                               ups=upstream)
            cser.db.series_set_source(series_id, 'review')

        svid = cser.db.ser_ver_add(series_id, version, link=str(link))
        # A new version needs looking at, even if the series was hidden
        cser.db.series_set_hidden(series_id, False)
        def pw_id(item):
            # A patch taken from lore to fill a gap on patchwork has no ID
            # there, but one from a list on lore is known by its Message-ID
            pid = item.get('id')
            if isinstance(pid, int) or (on_lore and isinstance(pid, str)):
                return pid
            return None

        cover = series_data.get('cover_letter')
        if cover and pw_id(cover):
            cser.db.ser_ver_set_info(database.SerVer(
                svid, None, None, None, pw_id(cover), 0, cover.get('name'),
                None, None, None))

        patches = series_data.get('patches', [])

        pcommits = []
        for i, patch in enumerate(patches):
            pcommits.append(database.Pcommit(idnum=None, seq=i,
                subject=patch.get('name', ''), svid=svid, change_id=None,
                state=None, patch_id=pw_id(patch), num_comments=0))
        if pcommits:
            cser.db.pcommit_add_list(svid, pcommits)

            # pcommit_add_list only stores seq/subject/change_id; update
            # patch_id from the patchwork data
            pclist = cser.db.pcommit_get_list(svid)
            for pcm, patch in zip(pclist, patches):
                patch_id = pw_id(patch)
                if patch_id:
                    cser.db.pcommit_update(database.Pcommit(
                        idnum=pcm.idnum, seq=pcm.seq, subject=pcm.subject,
                        svid=svid, change_id=pcm.change_id, state=pcm.state,
                        patch_id=patch_id, num_comments=pcm.num_comments))

        cser.commit()
    except Exception:
        cser.rollback()
        raise
    tout.notice(f"Added series '{clean_name}' v{version} to database")
    return series_id, svid


def _run_coverity(ctx, args):
    """Analyse the series with Coverity and summarise the new defects

    Builds and analyses the base branch and the patched branch, then
    returns a bullet-list summary of the defects the series introduces,
    for use as review context.

    Args:
        ctx (ReviewContext): Review context (uses main_repo, repo_path,
            upstream_branch)
        args (Namespace): Command-line arguments (coverity_defconfig)

    Returns:
        str or None: Summary of new defects, or None if Coverity is
            unavailable or finds nothing new
    """
    if not coverity.check_available():
        tout.warning('Coverity tools (cov-build/cov-analyze) not found on '
                     'PATH; skipping --coverity')
        return None

    defconfig = getattr(args, 'coverity_defconfig', None) or \
        coverity.DEFAULT_DEFCONFIG
    tout.notice(f'Running Coverity ({defconfig}) on the base and the '
                'series; this builds twice and may take a while...')
    with tempfile.TemporaryDirectory() as tmp:
        base_wt = os.path.join(tmp, 'base')
        # Check out the base detached in its own worktree so the build
        # does not disturb the review worktree
        subprocess.run(
            ['git', '-C', ctx.main_repo, 'worktree', 'add', '--detach',
             base_wt, ctx.upstream_branch],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True)
        try:
            base = coverity.analyze(base_wt, defconfig,
                                    os.path.join(tmp, 'cov-base'))
            patched = coverity.analyze(ctx.repo_path, defconfig,
                                       os.path.join(tmp, 'cov-patched'))
        finally:
            gitutil.remove_worktree(ctx.main_repo, base_wt)

    new = coverity.find_new_defects(base, patched)
    if not new:
        tout.notice('Coverity: no new defects introduced by the series')
        return None
    tout.notice(f'Coverity: {len(new)} new defect(s) introduced by the '
                'series')
    return coverity.format_defects(new)


def _run_and_store_reviews(ctx, args):
    """Run AI review, refine, store and display results

    Args:
        ctx (ReviewContext): Review context with all fields populated
        args (Namespace): Command-line arguments (for create_drafts flag)
    """
    load_previous_reviews(ctx, {
        i + 1: patch.get('name', '')
        for i, patch in enumerate(ctx.series_data.get('patches', []))})

    if ctx.cover_content is None:
        ctx.cover_content = lookup.fetch_cover_content(
            ctx.pwork, ctx.series_data)

    review_bodies = review_patches_sync(ctx)

    if ctx.comments_path and os.path.exists(ctx.comments_path):
        os.unlink(ctx.comments_path)

    for seq in review_bodies:
        review_bodies[seq] = emails.cleanup_review_text(review_bodies[seq])
    review_bodies = emails.refine_reviews_sync(review_bodies, ctx.spelling)
    review_bodies = {seq: emails.fix_dashes(body, ctx.em_dash)
                     for seq, body in review_bodies.items()}

    timestamp = datetime.now().isoformat()
    review_ids = {}
    for seq, body in review_bodies.items():
        approved = 'Reviewed-by:' in body
        review_ids[seq] = ctx.cser.db.review_add(ctx.svid, seq, body, approved,
                                                 timestamp)
        ctx.cser.db.review_set_session(review_ids[seq],
                                       ctx.session_ids.get(seq))
        ctx.cser.db.review_set_context(review_ids[seq], ctx.contexts.get(seq))
    ctx.cser.commit()

    _show_reviews(review_bodies, ctx.series_data)

    if args.create_drafts:
        drafts.create_drafts(ctx, args, review_bodies, review_ids)
    else:
        tout.notice('Use --create-drafts to create Gmail review drafts.')


def _find_or_register(ctx, args, clean_name, link):
    """Register a series, handling existing reviews

    If the series was already reviewed, shows the stored reviews and
    optionally creates drafts. With --force, deletes old reviews and
    re-registers.

    Args:
        ctx (ReviewContext): Review context (uses pwork, cser, series_data,
            version)
        args (Namespace): Command-line arguments
        clean_name (str): Cleaned series name
        link (str): Patchwork series link/ID

    Returns:
        tuple or None: (series_id, svid) or None if already reviewed and
            not forcing
    """
    ups = ctx.pwork.upstream if ctx.pwork else None
    result = _register_series(
        ctx.cser, clean_name, ctx.version, link, ctx.series_data,
        upstream=ups, on_lore=(isinstance(ctx.pwork, lorelist.LoreList) or
                               '@' in str(link)),
        follows=getattr(args, 'follows', None))
    if result is not None:
        return result

    existing = ctx.cser.db.series_find_by_link(link)
    if not existing:
        return None

    series_id, _, _, svid = existing
    reviews = ctx.cser.db.review_get_for_version(svid)

    if not reviews:
        # Interrupted previous attempt — resume with existing record
        tout.notice('Resuming incomplete review')
        return series_id, svid

    # When reviewing specific patches, allow adding to existing reviews
    patch_sel = ctx.patch_selection
    if patch_sel:
        reviewed_seqs = {r.seq for r in reviews}
        new_seqs = patch_sel - reviewed_seqs
        if new_seqs:
            tout.notice(f'Adding review for patch(es) '
                        f'{", ".join(str(s) for s in sorted(new_seqs))}')
            return series_id, svid

    if not args.force:
        _, db_name, db_version, _ = existing
        tout.notice(f"Already reviewed: '{db_name}' v{db_version}")
        _show_reviews(reviews, ctx.series_data)
        if args.create_drafts or args.redraft:
            drafts.draft_stored_reviews(args, reviews, ctx.series_data,
                                        ctx.pwork, ctx.cser)
        return None

    if args.create_drafts:
        # The old drafts would otherwise be orphaned in Gmail when the
        # review records that track them are deleted below
        drafts.delete_gmail_drafts(args, reviews)
    ctx.cser.db.review_delete_for_version(svid)
    ctx.cser.commit()
    tout.notice('Re-reviewing (forced)')
    return series_id, svid


class ReviewInProgressError(Exception):
    """Raised when another review of the same series is already running"""


def _acquire_review_lock(repo, branch_name):
    """Take an exclusive lock for a series review

    The lock is a file locked with flock(), so the kernel releases it
    automatically when patman exits or crashes, leaving no stale locks.
    It stops two reviews of the same series running at once, whether from
    --scan, parallel workers or a separate patman invocation.

    Args:
        repo (str): Top-level dir of the main checkout
        branch_name (str): Review branch name, identifying the series

    Returns:
        int: Open file descriptor holding the lock; pass it to
            _release_review_lock() when done

    Raises:
        ReviewInProgressError: if the lock is already held
    """
    path = os.path.join(repo, '.git', 'patman', 'locks',
                        f'{branch_name}.lock')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise ReviewInProgressError(branch_name) from exc
    return fd


def _release_review_lock(fd):
    """Release a review lock taken with _acquire_review_lock()

    Args:
        fd (int): File descriptor returned by _acquire_review_lock()
    """
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def _own_emails(args):
    """Get the email addresses which the reviewer sends from

    Args:
        args (Namespace): Command-line arguments

    Returns:
        set of str: The reviewer's address, in lower case, or an empty set
            if it is not known
    """
    try:
        _, email = common.parse_reviewer(args)
    except ValueError:
        return set()
    return {email.lower()}


def _check_wanted(args, ctx, link, clean_name, own_db):
    """Check that a series is one to review

    Args:
        args (Namespace): Command-line arguments
        ctx (ReviewContext): Review context (uses pwork and series_data)
        link (str): Patchwork series link/ID
        clean_name (str): Name of the series
        own_db (Database): Database holding your own series

    Raises:
        ValueError: if no patch is in an active state, or the series is
            yours, and the option to review it anyway is not given
    """
    if not getattr(args, 'any_state', False):
        states = lookup.get_patch_states(ctx.pwork, link)
        if not any(state in lookup.ACTIVE_STATES for state in states):
            shown = ', '.join(sorted({s for s in states if s})) or 'none'
            raise ValueError(
                f"Series '{clean_name}' is not active on patchwork "
                f'(patch states: {shown}); use --any-state to review it '
                'anyway')

    if not getattr(args, 'any_author', False) and lookup.is_own_series(
            ctx.series_data, _own_emails(args), own_db):
        raise ValueError(
            f"Series '{clean_name}' is your own; use 'patman series "
            "review' to review it before sending, or --any-author to "
            'review it anyway')


def _remove_empty_branch(ctx, wt_path):
    """Remove the worktree and branch of a series with nothing to review

    The branch is only deleted if it has nothing on top of the upstream
    branch, so that no commits are lost.

    Args:
        ctx (ReviewContext): Review context (uses main_repo, branch_name
            and upstream_branch)
        wt_path (str): Path of the review worktree
    """
    gitutil.remove_worktree(ctx.main_repo, wt_path)
    if gitutil.count_revs(ctx.main_repo,
                          f'{ctx.upstream_branch}..{ctx.branch_name}') == 0:
        gitutil.delete_branch(ctx.branch_name, ctx.main_repo)


def _review_link(args, pwork, cser, link, own_db=None):
    """Run the main review flow for a single patchwork series

    Fetches the series, registers it (detecting an already-reviewed series
    or a new version), applies the patches in a worktree and reviews them.
    The series is locked for the duration so a concurrent review of the
    same series is refused rather than corrupting its worktree or records.

    Args:
        args (Namespace): Command-line arguments
        pwork (Patchwork): Configured patchwork instance
        cser (Cseries): Open cseries instance
        link (str): Patchwork series link/ID
        own_db (Database or None): Database holding your own series, or
            None if it is the one in cser

    Returns:
        int: 0 on success, 1 if applying the patches failed

    Raises:
        ValueError: if the series is incomplete (not all patches present)
    """
    ups = pwork.upstream if pwork else None
    branch_name = lookup.make_review_name(link, ups)
    main_repo = gitutil.get_top_level()
    try:
        lock_fd = _acquire_review_lock(main_repo, branch_name)
    except ReviewInProgressError:
        tout.warning(
            f"A review of '{branch_name}' is already in progress; skipping")
        return 0

    try:
        series_data, clean_name, version, patch_count = \
            lookup.fetch_series(pwork, link)

        ctx = common.ReviewContext(pwork, cser, series_data)
        _check_wanted(args, ctx, link, clean_name, own_db or cser.db)
        ctx.version = version
        ctx.patch_count = patch_count
        ctx.patch_selection = common.parse_patch_selection(args.patches,
                                                           patch_count)

        result = _find_or_register(ctx, args, clean_name, link)
        if result is None:
            return 0
        ctx.series_id, ctx.svid = result

        # The agent applies and reviews the patches, so check for it before
        # making the worktree, leaving no record of a review not done
        if not common.agent_available():
            ctx.drop_version()
            raise ValueError(agent_missing())

        ctx.upstream_branch = apply.get_upstream_branch(args, cser)
        ctx.main_repo = main_repo
        if not args.base_branch:
            ctx.upstream_branch = apply.series_base(
                ctx, args.upstream or cser.db.upstream_get_default(),
                ctx.upstream_branch) or ctx.upstream_branch
        ctx.branch_name = branch_name
        wt_path = cser_helper.review_worktree_path(ctx.main_repo,
                                                   ctx.branch_name)
        tout.notice(f'Using review worktree {wt_path}')
        ctx.repo_path = gitutil.ensure_worktree(
            ctx.main_repo, wt_path, ctx.branch_name, ctx.upstream_branch)

        apply_ok = apply.apply_and_check(ctx, link)
        if apply_ok is None:
            # Every patch is already upstream, or the series is for another
            # project; nothing to review
            _remove_empty_branch(ctx, wt_path)
            return 0
        if not apply_ok:
            return 1

        if args.apply_only:
            tout.notice('Apply-only mode; skipping review')
            return 0

        ctx.reviewer_name, ctx.reviewer_email = common.parse_reviewer(args)
        ctx.signoff = args.signoff or None
        if ctx.signoff:
            ctx.signoff = ctx.signoff.replace('\\n', '\n')
        ctx.spelling = args.spelling
        ctx.em_dash = getattr(args, 'em_dash', '-')
        ctx.context = (common.read_context(args.context) if args.context
                       else None)
        ctx.comments_path = lookup.write_comments_file(series_data, pwork)

        if getattr(args, 'coverity', False):
            ctx.coverity_text = _run_coverity(ctx, args)

        _run_and_store_reviews(ctx, args)
        workflow.reviewed(cser, ctx.series_id, ctx.svid)
        gitutil.remove_worktree(ctx.main_repo, wt_path)

        return 0
    finally:
        _release_review_lock(lock_fd)


def _join_by_b4(db, groups):
    """Join groups of review series which have the same b4 key

    The versions of a series which b4 sent can be recognised by their
    Message-IDs, even when the title changes between them.

    Args:
        db (Database): Database holding the reviews
        groups (dict): key (str): Cleaned title
            value (list of Series): Review series with that title

    Returns:
        dict: The groups, with those which share a b4 key joined under the
            title of the first
    """
    msgids = db.review_get_msgids()
    title_of = {}
    by_key = {}
    for title, group in groups.items():
        for ser in group:
            title_of[ser.idnum] = title
            for key in {lookup.b4_key(mid)
                        for mid in msgids.get(ser.idnum, ())} - {None}:
                by_key.setdefault(key, []).append(ser.idnum)
    for ids in by_key.values():
        titles = sorted({title_of[sid] for sid in ids},
                        key=lambda title: min(ser.idnum
                                              for ser in groups[title]))
        for title in titles[1:]:
            groups[titles[0]] += groups.pop(title)
            for ser in groups[titles[0]]:
                title_of[ser.idnum] = titles[0]
    return groups


def _do_relink(args, cser):
    """Merge review series that were split across versions

    Older patman stored each version of a series under its own record,
    keyed by the raw '[vN,0/M] ...' cover-letter subject, so the versions
    of one series did not link and follow-up reviews had no earlier
    feedback for context. Group the review series by their cleaned title,
    and join groups whose patches were sent by b4 as versions of the same
    series, since the title may change between versions. Merge each group
    into a single series holding all the versions and clean the stored
    description.

    Older patman also left a review series with no versions when it found
    nothing to review, e.g. a series for another project, which looks like
    an earlier review of a later version. Remove these first. The database
    is backed up before any change.

    Args:
        args (Namespace): Command-line arguments (unused)
        cser (Cseries): Open cseries instance

    Returns:
        int: 0 on success
    """
    backup = f'{cser.db.db_path}.bak'
    shutil.copy2(cser.db.db_path, backup)
    tout.notice(f'Backed up database to {backup}')

    removed = cser.db.series_remove_empty_reviews()
    series = cser.db.series_get_dict(include_archived=True, reviews_only=True)
    groups = {}
    for ser in series.values():
        groups.setdefault(lookup.clean_series_name(ser.desc), []).append(ser)
    groups = _join_by_b4(cser.db, groups)

    merged = 0
    cleaned = 0
    for clean, group in groups.items():
        group.sort(key=lambda ser: ser.idnum)
        canon = group[0]
        if canon.desc != clean:
            cser.db.series_set_desc(canon.idnum, clean)
            cleaned += 1
        for other in group[1:]:
            for svid in cser.db.ser_ver_get_svids(other.idnum):
                cser.db.ser_ver_set_series(svid, canon.idnum)
            cser.db.series_remove(other.idnum)
            merged += 1
    cser.commit()
    tout.notice(f'Relinked {merged} duplicate series record(s); cleaned '
                f'{cleaned} description(s); removed {removed} empty '
                'series record(s)')
    return 0


# Model aliases accepted by --model, most to least capable. Each resolves
# to the latest model in its tier, so this list does not go stale as new
# generations ship. The Claude SDK and CLI expose no way to enumerate
# models, and the REST models API needs an API key that need not match the
# subscription a review authenticates with, so a fixed alias list is both
# the most reliable answer and exactly what --model expects
_MODEL_ALIASES = (
    ('opus', 'Most capable; best for a thorough review'),
    ('sonnet', 'Balanced capability and speed'),
    ('haiku', 'Fastest and cheapest; light reviews'),
)


def _list_models():
    """Print the model aliases that --model accepts

    Returns:
        int: 0
    """
    print("Models you can pass to --model (or set as the 'model' setting):")
    print()
    for alias, desc in _MODEL_ALIASES:
        print(f'  {alias:<8} {desc}')
    print()
    print('Each alias selects the latest model in its tier. A full model')
    print('id (e.g. claude-sonnet-5) also works. With none set, your global')
    print('Claude default is used.')
    return 0


def do_review(args, pwork, cser, own_db=None):
    """Run the review command

    Dispatches to learn-voice, sync, scan, relink, stats, or the main review
    flow which fetches, applies, reviews and optionally drafts.

    Args:
        args (Namespace): Command-line arguments
        pwork (Patchwork): Configured patchwork instance
        cser (Cseries): Open cseries instance
        own_db (Database or None): Database holding your own series, if
            the reviews are kept apart from them, else None
    """
    if getattr(args, 'list_models', False):
        return _list_models()

    # Fix the model for the whole run, so every agent uses the one chosen
    # with --model / the 'model' setting rather than the user's default
    common.set_agent_model(getattr(args, 'model', None))

    if args.learn_voice:
        return voice.do_learn_voice(args, pwork)

    if args.sync:
        return replies.do_sync(args, cser)

    if (getattr(args, 'list_replies', False) or
            getattr(args, 'suggest_reply', None) or
            getattr(args, 'revise_reply', None) or
            getattr(args, 'skip_reply', None) or
            getattr(args, 'discuss_reply', None) or
            getattr(args, 'end_discussion', None) or
            getattr(args, 'set_response', None) or
            getattr(args, 'draft_reply', None) or
            getattr(args, 'send_reply', None)):
        return replies.do_reply_cmd(args, cser)

    if args.relink:
        return _do_relink(args, cser)

    if getattr(args, 'stats', 0):
        stats.show_stats(cser.db, args.stats)
        return 0

    if args.scan:
        # Reading the whole of lore for a month would take far too long
        ups = getattr(pwork, 'upstream', None)
        if (isinstance(pwork, lorelist.LoreList) and ups and
                (own_db or cser.db).upstream_get_no_feed(ups)):
            raise ValueError(f"Upstream '{ups}' has no feed, so cannot be "
                             'scanned for new versions; review each one '
                             'with -s')
        return scan.do_scan(args, pwork, cser)

    if getattr(args, 'suggest_rules', False):
        return suggest_rules.do_rules(pwork)

    if getattr(args, 'suggest', False):
        return suggest.do_suggest(args, pwork, cser, _own_emails(args),
                                  own_db or cser.db)

    if getattr(args, 'explain', None):
        link = args.explain
        if isinstance(pwork, lorelist.LoreList):
            link = lorelist.parse_link(link)
        return explain.do_explain(args, pwork, cser, _own_emails(args),
                                  own_db or cser.db, link)

    has_patch = getattr(args, 'patch', None)
    has_patch_title = getattr(args, 'patch_title', None)
    if not args.pw_link and not args.title and not has_patch and \
            not has_patch_title:
        raise ValueError("Please provide -s <series>, -S <title>, "
            "-p <patch-id> or -P <patch-title>")

    # -p/-P locate the series via one of its patches. By default the review
    # is then restricted to just that patch; -w reviews the whole series
    whole = getattr(args, 'whole_series', False)
    link = args.pw_link
    # A series on lore is known by its Message-ID, perhaps in a link
    if link and (isinstance(pwork, lorelist.LoreList) or '@' in link):
        link = lorelist.parse_link(link)
    if not link and has_patch:
        link, patch_seq = lookup.lookup_patch_series(pwork, args.patch)
        if not whole:
            args.patches = str(patch_seq)
    elif not link and has_patch_title:
        link, patch_seq = lookup.search_patch(pwork, args.patch_title)
        if not whole:
            args.patches = str(patch_seq)
    elif not link:
        link = lookup.search_series(
            pwork, args.title, getattr(args, 'version', None))

    if getattr(args, 'checkout', False):
        return checkout.do_checkout(args, pwork, cser, link)

    if getattr(args, 'list_comments', False):
        return replies.list_comments(args, pwork, cser, link)

    if getattr(args, 'import_replies', None):
        return replies.import_replies(args, pwork, cser, link)

    if getattr(args, 'respond_comment', None):
        return replies.respond_to_comment(args, pwork, cser, link)

    if (getattr(args, 'send', False) or getattr(args, 'revise', None) or
            getattr(args, 'delete', False)):
        return stored.do_stored(args, pwork, cser, link)

    # A redraft needs nothing from patchwork if the reviews' headers are
    # stored, so it works when patchwork is slow or cannot be reached
    if (getattr(args, 'redraft', False) and not getattr(args, 'force', False)
            and drafts.redraft_from_db(args, cser, link)):
        return 0
    return _review_link(args, pwork, cser, link, own_db)
