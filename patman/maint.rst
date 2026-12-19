.. SPDX-License-Identifier: GPL-2.0+

.. _maint:

Maintaining a project
=====================

A maintainer applies other people's patches to the project's tree, then pushes
them upstream. Each project has its own rules for this, such as which trailers
each commit ends with, and whether merge commits are allowed. Following them
is mechanical, so patman holds them as settings, applies patches by them and
checks the commits against them, rather than leaving you (or an AI assistant)
to read them.

The ``patman maint`` subcommands are steps, taken in this order for each
series, which is also the order of their names:

1. ``apply`` applies the series to the push branch
2. ``check`` runs the project's tests on it
3. ``ci`` pushes it to run CI and waits for it
4. ``publish`` pushes it upstream and drafts the thanks
5. ``tidy`` checks that the series is upstream and the thanks were sent,
   deletes any drafts of the thanks left in Gmail and archives the series
   if it is yours

Three more are needed only now and then, since other steps do their work:

- ``audit`` checks the commits against the rules, as ``apply``, ``ci`` and
  ``publish`` do, e.g. for patches applied some other way
- ``prs`` lists the open pull requests on GitHub and merge requests on
  GitLab
- ``thanks`` drafts the thanks, as ``publish`` does, e.g. for a series which
  went upstream some other way, or to draft them again

``patman maint -h`` lists the steps in this way. In 0.7.0 the steps had
other names: ``audit`` was ``check``, ``check`` was ``test`` and ``tidy``
was ``done``. ``test`` and ``done`` still work.

1. Applying a series
--------------------

``patman maint apply`` applies a series from the mailing list to the push
branch, ``main-push`` for an upstream branch of ``main``, which it makes from
the upstream branch if there is none. It fetches the upstream first, since
someone else may have pushed to it, and moves the push branch up to the
upstream if it has nothing of its own, e.g. once its commits are published
and others have been pushed since. Give it the Message-ID of the cover
letter, or of the first patch if there is none, or a link to it on lore::

    $ patman maint apply 20261102093012.81234-1-fred@x.org
       1 [v2,1/2] libfdt: Use fdt_ro_probe_() in fdt_path_offset()
           + Reviewed-by: David Gibson <david@gibson.dropbear.id.au>
       2 [v2,2/2] libfdt: Drop an unused variable
           + Reviewed-by: David Gibson <david@gibson.dropbear.id.au>
           + Tested-by: Herve Codina <herve.codina@bootlin.com>
    Created main-push from us/main

    Checking 2 commits in us/main..main-push
      ok   4c9e1a7b2d30 libfdt: Use fdt_ro_probe_() in fdt_path_offset()
      ok   a81f6d02c5e9 libfdt: Drop an unused variable
    2 of 2 patches applied to main-push

For one of your own series, give its name, or nothing for the series on the
current branch: patman applies the latest version which it sent, using the
Message-ID it recorded then::

    $ patman maint apply -n
    Series 'readme-meson' v1: 20261028112007.3980089-1-sjg@chromium.org
       1 [1/2] README: Explain how to build with meson
           + Reviewed-by: David Gibson <david@gibson.dropbear.id.au>
           + Reviewed-by: Herve Codina <herve.codina@bootlin.com>
       2 [2/2] README: Use meson in the Python section
           + Reviewed-by: David Gibson <david@gibson.dropbear.id.au>
           + Reviewed-by: Herve Codina <herve.codina@bootlin.com>
    Would apply 2 of 2 patches to main-push

It reads the series from the upstream's list on lore (see
:ref:`series_lore`), with the Reviewed-by, Acked-by and Tested-by tags given
in reply to each patch, or to the cover letter, which go on every patch. Only
the replies to this version count: a tag given to an earlier version must be
added to the new one by its author. Each patch gets these tags after its own,
then the trailers which ``trailers_end`` gives, e.g. its ``Message-ID:`` and
your sign-off, leaving out your sign-off on your own patches if
``signoff_own`` is ``no``. Then the push branch is audited, as below.

The patches are applied in a temporary worktree, so the tree you are working
in is not touched, whatever is checked out and whatever changes it has. If the
push branch is checked out somewhere, they are applied there instead, once it
has no changes. A patch which does not apply is tried again with a three-way
merge; if that fails too, nothing is applied.

It refuses a series which is not all on the list yet, or which has a newer
version, unless given ``-f``. A series which is already upstream or on the
push branch has nothing to apply, so it says so; if only some patches are
there, it says which ``-P`` applies the others. ``-P`` applies only some
patches, e.g. ``-P 1-3,5``, and ``-n`` says what would be applied without
applying it.

To apply a series again, e.g. once more tags have come in, or to throw away
what is on the push branch, give ``-R``. This starts the push branch again
from upstream, dropping everything on it, then applies the series. It says
how many commits it drops and where the push branch was; with ``-n`` it only
says what it would drop. If the series then does not apply, the push branch is
put back as it was::

    $ patman maint apply -R 20261102093012.81234-1-fred@x.org
       1 [v2,1/2] libfdt: Use fdt_ro_probe_() in fdt_path_offset()
           + Reviewed-by: David Gibson <david@gibson.dropbear.id.au>
           + Acked-by: Rob Herring <robh@kernel.org>
       2 [v2,2/2] libfdt: Drop an unused variable
           + Reviewed-by: David Gibson <david@gibson.dropbear.id.au>
           + Tested-by: Herve Codina <herve.codina@bootlin.com>
    Starting main-push again from us/main, dropping 2 commits (was a81f6d02c5e9)

    Checking 2 commits in us/main..main-push
      ok   7d2b90e4f1a8 libfdt: Use fdt_ro_probe_() in fdt_path_offset()
      ok   e05c3a9b6d12 libfdt: Drop an unused variable
    2 of 2 patches applied to main-push

2. Testing the queue
--------------------

``patman maint check`` runs the project's tests, which the ``test`` setting
gives, on the push branch, which holds the queue, or the branch given with
``-b``; ``maint ci`` and ``maint publish`` use the same branch. The tests run
one after the other in a temporary worktree of the branch's last commit, so
they see only what is committed, the build starts clean and the tree you are
working in is not touched. They stop at the first which fails, showing the end
of its output::

    $ patman maint check
    Testing main-push at e5353eb4e214
      ok   make check
      ok   meson setup build
      ok   meson test -C build

3. Running CI
-------------

``patman maint ci`` audits the push branch as ``maint audit`` does, then
pushes it to each place which the ``ci_push`` setting gives and waits for CI
to finish on the commit pushed, on GitHub (using ``gh``) and GitLab, as the
``github`` and ``gitlab`` settings say. Any run for that commit counts,
wherever it was started from::

    $ patman maint ci
    Checking 2 commits in us/main..main-push
      ok   a2f78f549e91 README: Explain how to build with meson
      ok   e5353eb4e214 README: Use meson in the Python section
    Pushed e5353eb4e214 to david +main-push:ci, gl +main-push:ci
    Waiting for github: https://github.com/dgibson/dtc/actions/runs/40843398095
    Waiting for gitlab: https://gitlab.com/dgibson/dtc/-/pipelines/3002858044
      ok      github https://github.com/dgibson/dtc/actions/runs/40843398095
      ok      gitlab https://gitlab.com/dgibson/dtc/-/pipelines/3002858044

Each run is shown once it starts, so that you can follow it. Nothing is pushed
if the check fails. It exits with 1 unless CI passes everywhere, including
when CI does not start within five minutes, or does not finish within an hour.
``-n`` says where the branch would be pushed, and ``-W`` pushes it without
waiting.

4. Publishing the queue
-----------------------

``patman maint publish`` pushes the push branch to the remotes which the
``publish`` setting gives, in order. First it fetches them, so that it knows
what they have, and audits the branch as ``maint audit`` does. Then CI must
have passed on the branch's last commit, everywhere it runs; if anything was
applied or changed since ``maint ci``, run that again. It asks before
pushing::

    $ patman maint publish
    Checking 2 commits in us/main..main-push
      ok   a2f78f549e91 README: Explain how to build with meson
      ok   e5353eb4e214 README: Use meson in the Python section
    Publish e5353eb4e214 to us main-push:main main-push:master, david main-push:main, gl main-push:main? [y/N] y
    Published e5353eb4e214 to us main-push:main main-push:master, david main-push:main, gl main-push:main

It stops at the first push which fails, after saying where it has pushed so
far. A remote which has the commit already is left out, so once the problem
is fixed, publishing again carries on where it stopped. ``-n`` says where the
branch would be pushed, ``-y`` pushes without asking and ``-f`` publishes
even if CI has not passed, e.g. if it fails for a reason which does not
matter here, after showing its state.

Once the upstream has the commits, the submitters are thanked, as below,
even if a push to another remote then fails.

5. Tidying up a series
----------------------

Once you have sent the thanks, ``patman maint tidy`` finishes with the
series. It checks that the whole series is upstream and that the thanks
were sent. They are looked for on the list, as a reply from the ``signoff``
address sent after the patches were applied, so they count however you
sent them, e.g. as a reply you wrote yourself. Since the list may take a
little while to have them, it then looks in Gmail, where a draft which has
gone was sent if your reply is in its thread, as for reviews. Any draft of
the thanks left in Gmail is deleted, so that it is not sent by mistake. It
lists any issue which a ``Closes:`` trailer names and which is still open;
GitHub and GitLab close these themselves when the commits reach the
project's default branch, so there is normally none. Then, for your own
series, it asks before archiving it, as ``patman series archive`` does,
which tags its branches and deletes them::

    $ patman maint tidy
    Series 'readme-meson' v1: 20261028112007.3980089-1-sjg@chromium.org
    Found the thanks on the list, sent 2026-10-30
    Deleted 2 unsent draft(s) of the thanks
    Archive series 'readme-meson'? [y/N] y
    Finished with 'README: Explain how to build with meson (v1)'

As with ``maint thanks`` (below), the series may be given by its Message-ID,
link or name, and is the current branch's by default. On a branch with no
series, such as the push branch, it goes through each series which is thanked
but not finished with, which suits series from other people. It says why a
series is not finished; ``-f`` finishes with it anyway, ``-n`` says what would
be done and ``-y`` archives without asking.

Auditing the queue
------------------

``patman maint audit`` checks the queue: the commits which are not upstream
yet. It checks the branch which is checked out, if that has commits of its
own, else the push branch, or the branch given with ``-b``. Run it before
pushing, however the patches were applied, e.g. with ``b4 am``::

    $ patman maint audit
    Checking 3 commits in us/main..main
      ok   1c3f0a2b9d4e libfdt: Add fdt_get_alias_namelen()
      ok   7e21d9c0a3b5 tests: Check fdt_get_alias_namelen()
      FAIL 0b9a8f3e6c12 dtc: Warn about a missing #size-cells
           - No Signed-off-by from the author, Fred Bloggs <fred@x.org>
    1 of 3 with problems

It exits with 1 if any commit has a problem, so a script can stop before
pushing.

Pull and merge requests
-----------------------

Some patches come as a pull request on GitHub or a merge request on GitLab,
rather than on the list. ``patman maint prs`` lists the open ones in the
repos which the ``github`` and ``gitlab`` settings give, noting any which are
on the push branch already::

    $ patman maint prs
    github.com/dgibson/dtc: 2 open pull requests
      #43    2026-11-08  marex            libfdt: Export a node function (on main-push)
      #206   2026-12-04  Avinesh          README: Add openSUSE instructions
    gitlab.com/dgibson/dtc: no open merge requests

It uses ``gh`` to read GitHub, so that must be logged in, and GitLab's public
API, which needs no token.

``patman maint apply --pr <num>`` applies a pull request to the push branch,
and ``--mr <num>`` a merge request, as does a link to either. The commits are
applied in order onto the push branch, as a rebase would, each with your
sign-off; the last ends with the trailers which ``pr_trailers_end`` gives,
such as a ``Link:`` to the request, which is how ``audit`` knows where the
commits came from::

    $ patman maint apply --pr 206
    dgibson/dtc#206: README: Add openSUSE package install instructions
       1 README: Add openSUSE package install instructions
           + Signed-off-by: Simon Glass <sjg@chromium.org>
       2 scripts: Install dependencies on openSUSE and SLES
           + Link: https://github.com/dgibson/dtc/pull/206
           + Signed-off-by: Simon Glass <sjg@chromium.org>

    Checking 2 commits in us/main..main-push
      ok   aa8fe687cb12 README: Add openSUSE package install instructions
      ok   57f8f2d51e47 scripts: Install dependencies on openSUSE and SLES
    2 commits applied to main-push

The request is fetched from the remote for its repo, if there is one, else
from its URL. A request which is not open is refused unless ``-f`` is given,
as is one with a merge commit, which needs a rebase. ``-n`` and ``-R`` work as
for a series.

Thanking the submitters
-----------------------

Once a series is upstream, patman drafts a reply in Gmail to say so (see
:ref:`review_gmail`), for you to add any comments to and send. ``maint publish``
does this for each series it pushes, finding them from the ``Message-ID:``
trailers of the commits. Each series is read from lore, and the reply is
about its cover letter, or its first patch if it has none, and goes to
everyone the series went to. It comes at the end of any discussion, as a
reply to the latest message in reply to the cover letter or patch, with
everyone on that message copied in. It quotes the cover letter or patch, as
a review does::

    Hi Fred,

    On 2026-10-27T08:38:38, Fred Bloggs <fred@x.org> wrote:
    > libfdt: Tidy up path lookup
    >
    > This drops some duplication in fdt_path_offset().

    Applied to main, thanks.

    [1/2] libfdt: Use fdt_ro_probe_() in fdt_path_offset()
          7d2b90e4f1a8
    [2/2] libfdt: Drop an unused variable
          e05c3a9b6d12

    Regards,
    Simon

The closing lines come from the ``signoff`` setting in ``[settings]``, as
for reviews. Your own series are not thanked, nor are commits which did not
come from the list. A series is thanked only once, and patman notes how far
upstream it has thanked, so ``patman maint thanks`` drafts the thanks for
what has gone upstream since, e.g. if Gmail could not be reached when
publishing, or when someone else pushed the commits. Give it a range of
commits, e.g. ``patman maint thanks us/main~3..us/main``, the first time,
and ``-n`` to show the thanks without drafting them. ``--redraft`` drafts
the thanks again for series which have them already, e.g. after changing the
settings, and deletes the drafts made before.

To thank one series, give its Message-ID, link or name. On a branch whose
series patman sent, ``patman maint thanks`` thanks that series by default.
Either way it is thanked for those of its patches which are upstream, even
if it is your own, in which case the reply just says where they were
applied, with no greeting or thanks::

    $ patman maint thanks
    Series 'readme-meson' v1: 20261028112007.3980089-1-sjg@chromium.org
    Drafted thanks for README: Explain how to build with meson

The rules
---------

The rules go in the ``[maint]`` section of the settings, which is best kept
in the tree's ``.patman``, or in a tracked ``.patman-defaults`` so that every
maintainer of the project has them. For dtc:

.. code-block:: ini

    [maint]
    upstream: git.kernel.org/pub/scm/utils/dtc/dtc.git main
    history: prefer-linear
    trailers_end: message-id signoff
    pr_trailers_end: link signoff
    signoff_own: no
    require: author-signoff
    issue_trailers: Closes Link
    github: dgibson/dtc
    gitlab: dgibson/dtc
    test: make check; meson setup build; meson test -C build
    ci_push: david +{branch}:ci; gl +{branch}:ci
    publish: us {branch}:main {branch}:master; david {branch}:main; gl {branch}:main

The settings are:

``upstream``
    The upstream remote and its branch, which the queue goes on top of. The
    remote may be given by its name, e.g. ``us main``, or by its URL without
    the scheme, as here, so that the rules suit everyone whatever they call
    their remotes. This one is needed

``push_branch``
    The branch which ``patman maint apply`` applies patches to (default: the
    upstream branch with ``-push`` after it, e.g. ``main-push``)

``signoff``
    Your sign-off, e.g. ``Simon Glass <sjg@chromium.org>``. The default is
    your name and email address in git

``history``
    ``linear`` (the default) allows no merge commits, ``prefer-linear``
    allows one only with ``--allow-merge``, so that it is not pushed by
    mistake, and ``any`` allows them

``trailers_end``
    The trailers which each patch from the mailing list ends with, in order:
    ``message-id`` for its ``Message-ID:``, ``link`` for a ``Link:`` to the
    message, e.g. on lore, and ``signoff`` for your sign-off. The default is
    ``signoff``

``pr_trailers_end``
    The same for the last commit of a pull request on GitHub, or a merge
    request on GitLab, where ``link`` is a ``Link:`` to the request. The
    other commits of the request end with your sign-off. The default is
    ``signoff``

``signoff_own``
    ``no`` if your own patches do not end with your sign-off, since you
    signed them off as their author, e.g. when you apply them without
    ``git am -s``. The default is ``yes``

``require``
    Other rules: ``author-signoff`` refuses a commit which its author has not
    signed off, for the Developer's Certificate of Origin

``issue_trailers``
    The trailers which may link to an issue (default ``Closes Link``), e.g.
    ``Closes:`` for an issue which the commit fixes and ``Link:`` for one
    which it relates to. A link to an issue in any other trailer, such as
    ``Fixes:``, is a problem

``github``, ``gitlab``
    The project's repos, e.g. ``dgibson/dtc``. A link to an issue must be to
    one of them, and a pull or merge request is recognised by its link to
    one of them. ``maint ci`` waits for CI in each of them

``test``
    The commands which ``maint check`` runs, separated by semicolons. Each runs
    in the shell, at the top of the tree

``ci_push``
    Where ``maint ci`` pushes the branch to run CI, separated by semicolons:
    each is a remote and its refspecs, with ``{branch}`` for the branch, e.g.
    ``david +{branch}:ci``. The ``+`` forces the push, since a branch which
    only runs CI is usually replaced each time

``publish``
    Where ``maint publish`` pushes the branch, in the same form, e.g.
    ``us {branch}:main {branch}:master`` to push it to both ``main`` and
    ``master`` on the remote ``us``. These pushes are not forced

``thanks_to``
    What the thanks reply to: ``cover`` (the default) for the cover letter,
    or the first patch of a series with none, listing the patches applied,
    or ``each`` for a reply to each patch

What is checked
---------------

The branch must contain the upstream branch, so that it can be pushed without
forcing. If it does not, the check says how to rebase it, then checks its
commits anyway. A branch which is behind the upstream, with no commits of its
own, has nothing to check; the check says how to bring it up to date. Each
commit is checked:

- A patch from the list is one with a ``Message-ID:``, or a ``Link:`` to a
  message. Its trailers end as ``trailers_end`` says, and it has only one
  ``Message-ID:``
- A commit with a ``Link:`` to a pull or merge request is the last of that
  request, and the commits before it, back to the last patch from the list,
  are the rest of it. They end as ``pr_trailers_end`` says
- Your own commit, i.e. whose author has your email address, need not have
  been sent to the list, and ends with your sign-off
- Any other commit is a problem, since nothing says where it came from
- Links to issues are in the right trailers and to the project's repos
- patman's own tags, such as ``Series-links:``, are not there: ``patman send``
  removes them from the patches it sends, but a push would not
- With ``require: author-signoff``, the author has signed off
- Merge commits follow ``history``

Tags given in reply to a patch, such as ``Reviewed-by:``, come before the
``Message-ID:``, where ``b4 am`` puts them, since the commit ends with the
``Message-ID:`` and your sign-off.
