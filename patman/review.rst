.. SPDX-License-Identifier: GPL-2.0+

Assisted patch review
=====================

Patman can review other people's patches from Patchwork using a Claude
agent, and create Gmail draft replies with the review comments. Nothing
is sent until you have checked a draft and chosen to send it.

:doc:`How patch review works </review-internals>` describes what the agents
do with each series.

Setting up
----------

Packages
~~~~~~~~

Patch review needs the Claude Agent SDK, and creating Gmail drafts needs the
Google API packages. Install them along with patman::

    pip install patch-manager[review,gmail]

On Debian and Ubuntu, the Google packages are also available with apt::

    sudo apt install python3-google-auth python3-google-auth-oauthlib \
        python3-google-auth-httplib2 python3-googleapi

.. _review_gmail:

Gmail API access
~~~~~~~~~~~~~~~~

1. Go to https://console.cloud.google.com and create (or select) a project.

2. Enable the **Gmail API**:

   - Navigate to **APIs & Services > Enabled APIs & services**
   - Click **Enable APIs and services**, search for "Gmail API", enable it

3. Configure the **OAuth consent screen**:

   - Navigate to **APIs & Services > OAuth consent screen**
   - Set publishing status to **Testing**
   - Under **Test users**, add your email address (e.g. sjg@chromium.org)

4. Create **OAuth client credentials**:

   - Navigate to **APIs & Services > Credentials**
   - Click **Create Credentials > OAuth client ID**
   - Application type: **Desktop app**
   - Download the JSON file

5. Save the credentials::

    mkdir -p ~/.config/patman.d
    mv ~/Downloads/client_secret_*.json ~/.config/patman.d/client_secret.json

The first time you create drafts, a browser window opens for OAuth
consent. After authentication, the token is cached in
``~/.config/patman.d/`` and reused for future runs.

Patchwork
~~~~~~~~~

Configure an upstream with its Patchwork URL::

    patman upstream add us https://source.denx.de/u-boot/u-boot.git \
        --patchwork-url https://patchwork.ozlabs.org
    patman patchwork set-project U-Boot us

:doc:`The Patchwork chapter </patchwork>` describes the patchwork commands.

.. _review_lore:

A list without patchwork
~~~~~~~~~~~~~~~~~~~~~~~~

Some projects, such as dtc, have a mailing list but no patchwork project.
Patman can read their series from the list's archive on lore.kernel.org
instead. Give the list on lore when adding the upstream, with no patchwork
URL::

    patman upstream add dtc https://github.com/dgibson/dtc \
        --lore-url https://lore.kernel.org/devicetree-compiler

No ``patchwork set-project`` is needed. An upstream which has a patchwork URL
uses patchwork, even if it has a list on lore too. A series is known by the Message-ID of
its cover letter, or of its first patch if it has none. Give it with ``-s``,
with or without the angle brackets, or as the URL of the message on lore::

    patman review -U dtc -s 20261001121036.2910243-1-ann@amd.com
    patman review -U dtc -s https://lore.kernel.org/devicetree-compiler/20261001121036.2910243-1-ann@amd.com/

The patches are the messages in the thread which have the same version and
number of patches, so a new version sent in reply to an old one is kept apart.
The other messages in the thread are the comments. Lore has no patch states,
so every patch counts as new. Searching by title, with ``-S`` or ``-P``, is
not supported yet. The inbox on the ``patman serve`` page lists the newest series sent to the list (see
:ref:`a list on lore <serve_lore>`).

The review branch is named after the part of the Message-ID before the ``@``,
e.g. ``dtc-20261001121036.2910243-1-ann-review``, with any characters which
git does not allow in a branch name changed to ``_``. A long one, such as from
Gmail, is cut short and ends with a hash of the whole Message-ID.

Settings
~~~~~~~~

Add these to your ``~/.patman`` file to avoid repeating flags:

.. code-block:: ini

    [settings]
    signoff: Regards,\nSimon
    spelling: British
    em_dash: -

The ``signoff`` is appended to reviews that have comments (not to
clean Reviewed-by-only replies). The ``spelling`` setting controls
the spelling convention used in review comments.

The agent tends to use em dashes (—), which are unusual in plain-text
email, so patman replaces each one in its reviews and suggested responses
with the ``em_dash`` setting, a hyphen by default, with a space each side.
Quoted lines are left alone. Set ``em_dash`` to ``—`` to keep them, or use
``--em-dash``.

.. _review_project:

Reviewing another project
~~~~~~~~~~~~~~~~~~~~~~~~~

The agent is told which project it is reviewing for, and given that
project's conventions to check each patch against. By default the project is
U-Boot, with a few of U-Boot's own conventions, such as log categories and
driver model. For another project, add a ``[review]`` section to the repo's
``.patman-defaults``, so that everyone reviewing in that tree gets it, or to
your own ``.patman``:

.. code-block:: ini

    [review]
    project: dtc
    conventions: .patman-review.md

``project`` is the name used in the prompts, e.g. 'an experienced dtc
developer'. ``conventions`` names a file holding the project's conventions,
in plain text or Markdown, which goes into the prompt for each patch and for
the cover letter. A relative name is taken from the top of the repo, so a
project can ship the file alongside its ``.patman-defaults``. The review stops
with an error if the file cannot be read. A project other than U-Boot with no
``conventions`` file is reviewed without any. The section can also name the
file holding your writing voice, with ``voice`` (see
:ref:`review_voice`).

``source_url`` gives where the ``patman serve`` page links to a line of the
project's source, with ``{path}`` and ``{line}`` standing for the file and the
line, e.g.:

.. code-block:: ini

    [review]
    source_url: https://elixir.bootlin.com/u-boot/v2026.07/source/{path}#L{line}

U-Boot and Linux use Elixir's latest release by default, e.g.
``https://elixir.bootlin.com/u-boot/latest/source/{path}#L{line}``, and dtc
uses ``https://github.com/dgibson/dtc/blob/main/{path}#L{line}``.

The file might say which coding style the project follows, what its commit
subjects look like, which tags a patch needs, and what a reviewer should look
out for in each part of the tree. Keep it to what the agent cannot easily
learn from the code itself.

Reviewing a series
------------------

The review applies the series to a branch in its own worktree, has an agent
review each patch and the cover letter, and stores the reviews in the
database.

Choosing what to review
~~~~~~~~~~~~~~~~~~~~~~~

Review a series by Patchwork link::

    patman review -s 497923 -U us --reviewer 'Your Name <your@email>'

Or search by cover-letter title::

    patman review -S 'boot/bootm: Disable interrupts' -U us \
        --reviewer 'Your Name <your@email>'

A title search reviews the most recent version by default. Use ``-V``
to review a specific version::

    patman review -S 'boot/bootm: Disable interrupts' -V 2 -U us \
        --reviewer 'Your Name <your@email>'

A series is sometimes not on Patchwork at all, e.g. when the list which
Patchwork reads holds back the first patch from a new sender, though lore
has it from another list. If Patchwork has no series with the title, lore
is searched instead, and the series is reviewed from there, known by its
Message-ID. You can also give its Message-ID, or a link to it on lore,
with ``-s``::

    patman review -s 20261103164206.129723-1-info@daylightlinux.ch -U us

To review a single patch by its Patchwork patch ID (the series is
found automatically)::

    patman review -p 2219748

Or search for a patch by title::

    patman review -P 'Add SPL support for Qualcomm'

Both ``-p`` and ``-P`` review just the patch found. When you know a
patch but not the cover letter, add ``-w`` to review the whole series
it belongs to instead::

    patman review -P 'Add SPL support for Qualcomm' -w

To review only specific patches by index within the series::

    patman review -s 497923 -i 1,3,5

A range may leave out its start, so ``-i -3`` is the same as ``-i 1-3``,
or its end, so ``-i 2,4-`` reviews patch 2 and everything from patch 4
onwards.

The cover letter is reviewed along with the whole series, but only if the
agent has something to say about the series as a whole. Use ``-i 0`` to ask
for a review of just the cover letter, e.g. after reviewing the patches::

    patman review -s 497923 -i 0

.. _review_suggest:

Finding series to review
~~~~~~~~~~~~~~~~~~~~~~~~

If you are not sure which series to review, ask patman::

    patman review --suggest

This lists the recent series which you might want to review, best first,
each with its score, its link and the reasons for the score. It needs no
settings: until you write rules of your own, it uses these two::

    [suggest]
    similar:  similar  +2
    small:    patches -5  +1

``similar`` matches a series which is like those you reviewed before, so
the suggestions fit better the more you review. ``small`` matches a series
of five patches or fewer, which is a good place to start, so these come
first when you have not reviewed anything yet.

A series is like those you reviewed when the prefix of one of its patch
subjects, such as ``dm: core:``, is on patches in at least two of them, or
when you reviewed at least two series from its submitter. Once you have
reviewed more than 200 series, this becomes one in 100 of them, so that
only what you review often counts. Earlier versions of the series itself
are left out, and ``reviewed-before`` (below) covers those. The submitters
come from the headers of your reviews, kept once a review has a draft, and
from the recent series. To choose for yourself, give a range of the number
of series, e.g. ``similar 5-``. ``patman review --explain`` (below) shows
what a series shares with those you reviewed, such as
``dm: core: (6), from alice@example.com (2); needs 4``.

``patman serve`` shows the same suggestions in its inbox, under the
'Suggested' filter (see the Web server chapter).

Rules for suggesting series
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Which series to review is a personal choice: you may want anything which
touches your part of the tree, series from newcomers, or those which nobody
has reviewed yet. Write the rules for this in the ``[suggest]`` section of
the settings, one to a line, each under a name of your choosing::

    [suggest]
    i2c:      path drivers/i2c/** arch/arm/mach-bcm283x/**  +3
    listed:   maintainer R M  +3
    boot:     prefix boot: bootstd: pxe:  +2
    friends:  from *@chromium.org alice@example.com  +2
    newcomer: newcomer  +2
    reviewed: has reviewed-by acked-by  -3
    bots:     from *bot*@*  skip
    huge:     patches 25-  skip
    stable:   not rfc  +1
    limit:    8
    min_score: 2

    [linux_suggest]
    i2c:      path drivers/i2c/busses/i2c-bcm2835.c  +3
    boot:     off

A rule is an optional ``not``, a test, the test's arguments and then a
score: ``+N`` or ``-N`` adds to the series' score when the rule matches,
``skip`` leaves the series out, and ``need`` leaves it out unless the rule
matches. Arguments are split as in the shell, so quote one with spaces in
it. Names are in lower case, as for all settings.

A project's section, such as ``[linux_suggest]``, adds to ``[suggest]``: a
rule there replaces the one of the same name, and ``off`` turns it off for
that project. A repo's ``.patman`` can add or replace rules in the same way.

Your rules replace the default ``similar`` and ``small`` rules, so add
``similar: similar +2`` to keep it. Turning one of them ``off``, with no
rules of your own, keeps the other.

The tests are, from the cheapest to the costliest to run:

========================  ====================================================
Test                      Matches when
========================  ====================================================
``prefix P...``           a patch subject starts with one of these
``from GLOB...``          the submitter's address or name matches
``patches RANGE``         the number of patches is in the range
``version RANGE``         the version of the series is in the range
``age RANGE``             the days since the series was sent are in the range
``rfc``                   the series is an RFC
``reviewed-before``       you reviewed an earlier version
``similar [RANGE]``       it is like the series you reviewed before (see
                          :ref:`review_suggest`)
``state S...``            a patch is in one of these patchwork states
``path GLOB...``          a patch touches a matching file
``only-path GLOB...``     every file touched matches
``lines RANGE``           the number of lines added and removed is in the range
``maintainer [M] [R]``    you are listed in MAINTAINERS for a file touched, as
                          M:, R: or (with neither) either
``word REGEX...``         the diff adds or removes a line which matches
``has TAG...``            a patch has one of these tags, e.g. ``reviewed-by``
``to-me``                 you are in To: or Cc: of a patch
``fixes``                 a Fixes: tag names one of your commits
``no-replies RANGE``      the days since it was sent, with no replies, are in
                          the range
``delegate me|none``      the patchwork delegate is you, or nobody
``checks pass|fail``      patchwork's CI result
``blame``                 the series changes lines you wrote
``newcomer``              the submitter has no earlier series
========================  ====================================================

The tests from ``prefix`` to ``state`` need only the list of series. Those
from ``path`` to ``fixes`` need the patches, which are read in one request
for each series, as an mbox, and the rest need more requests, or work in your
git repo:

- ``no-replies`` reads the comments on the cover letter and then on each
  patch, stopping at the first from someone other than the submitter. It
  reads nothing for a series whose age is outside the range, so ``3-``
  costs nothing for the newest series
- ``delegate`` and ``checks`` read the patchwork list of the series'
  patches, in one request, which gives each patch's delegate and CI result.
  ``checks pass`` matches if every patch passes, ``checks fail`` if any
  fails

The tests which use your git repo look at the history of the tree you run
patman in:

- ``fixes`` looks up the commit which each Fixes: tag names, and matches if
  you wrote it
- ``blame`` runs ``git blame`` on the lines which the patches remove or
  change, in the commit given by the series' ``base-commit:`` trailer if the
  repo has it, else in the upstream branch, as for reviewing (see
  ``--base-branch``). A line in a later patch is found by its number in that
  patch, so it may be a little off if an earlier patch in the series changes
  the same file
- ``newcomer`` matches if the submitter has sent no series before this one,
  apart from earlier versions of it. It looks first at the other recent
  series, then at the authors of the commits in the upstream branch, and only
  then asks patchwork or lore for the series the submitter sent before. That
  answer is kept for good once there is one, since it does not go away, and
  otherwise asked again after a day

A range is as for ``-i``: ``5``, ``3-10``, ``-3`` (3 or fewer) or ``25-``
(25 or more). In a file pattern, ``**`` matches anything, ``*`` and ``?``
match anything but ``/``, and a pattern ending in ``/`` matches everything
below it, so ``drivers/i2c/`` and ``drivers/i2c/**`` are the same. The
MAINTAINERS files are all those in the repo, including those for each board,
with your address taken from ``--reviewer``, else git. A list on lore has
no states, delegates or checks, so rules using those never match there.

The other settings are ``limit``, the most series to suggest (default 10),
``min_score``, the lowest score to suggest (default 1), ``days``, how far
back to look (default 30), and ``max_reads``, the most series whose patches
are read in one run (default 30).

To check the rules, and see them as patman understands them, after merging
the project's section and the repo's settings::

    patman review --suggest-rules

This fails if a rule is not valid, or can never match.

To see the suggestions, best first::

    patman review --suggest

Each series has its score, its link on patchwork or lore, and the rules
which gave the score::

      5  boot: Fix the order of bootflows (v3, 4 patches)
           https://patchwork.ozlabs.org/project/uboot/list/?series=530512&state=*&archive=both
           boot +2, again +3
    1 of 112 recent series suggested, reading the patches of 6

The series are those sent in the last ``days``, read as for the inbox, and
from the pages it read where it can: the first page if it was read in the
last hour, and each later page if it was read with the first or since, so
that no series falls between pages read at different times. Suggestions can
therefore leave out a series sent in the last hour. Your own series are left
out, as are those you have reviewed at that version and older versions of a
series. Use ``--limit N`` to see more or fewer than the ``limit`` setting.

To keep the requests down, the tests which need only the list of series are
run first, on every series. The patches are then read only for the series
which could still reach ``min_score``, taking those which could reach the
highest score first, and stopping once none left could get into the top
``limit``. Once ``max_reads`` series have been read, a series whose patches
are needed is left out. On patchwork, an mbox read in the last hour is used
again. The tests which use git or extra requests come last, again only for
the series which could still be suggested.

What each of these costly tests finds on a series is kept in the patchwork
cache (see :ref:`patchwork_cache`), so that the next run, or the inbox in
``patman serve``, uses it rather than reading and testing the series again.
A result from the patches alone, e.g. ``path`` or ``word``, is kept as long
as the cache keeps it, since the patches do not change. ``has``,
``no-replies``, ``delegate`` and ``checks`` are tested again after an hour,
since replies and CI change them, and ``maintainer``, ``fixes``, ``blame``
and ``newcomer``, which look at your repo, after a day. A rule which is
renamed or given a new score uses the result of the same test. A rule
which says ``need`` with a cheap test is the best way to narrow the series
down before any patches are read. A costly test with a high score does the
opposite: until it has run, any series could gain that score, so the patches
of more series are read.

To see how the rules score one series, and why it is or is not suggested,
give it as for ``-s``::

    patman review --explain 530954

This runs every rule, including those which ``--suggest`` would not reach,
e.g. after a ``skip`` rule matches, and shows what each test saw: the files
which matched a ``path`` rule, or else those the series touches, the lines
you wrote for ``blame``, and so on::

    imagemap: structural and cosmetic review follow-ups (v3, 11 patches)
      https://patchwork.ozlabs.org/project/uboot/list/?series=530954&state=*&archive=both
      Rule   Test               Match  Score  Seen
      boot   prefix boot:       yes    +2     boot: bootm:, boot: imagemap:
      huge   patches 25-        no     skip   11
      i2c    path drivers/i2c/  no     +3     test/cmd_ut.c, boot/bootm.c, boot/imagemap.c and 6 more
      mine   maintainer M       yes    +3     M
      fresh  newcomer           no     +2     has commits in the tree
      wrote  blame              yes    +2     10 in boot/bootm.c, 2 in boot/image-fit.c
    Score 7: suggested if among the best 10 recent series

``patman serve`` shows the suggestions in its inbox, with an 'Explain'
button on each series (see the Web server chapter). It runs these commands
with ``--json``, which gives the result as JSON on the last line of the
output.

Choosing the model
~~~~~~~~~~~~~~~~~~

By default the review uses whatever your Claude default model resolves
to. To review with a particular model instead, use ``--model``::

    patman review -s 497923 --model sonnet

This overrides your global Claude default for the review, so if your
default is set to something you would rather not review with, a review
still uses the model you name. Put ``model`` in ``.patman`` to pin it
for a project::

    [u-boot_settings]
    model: sonnet

To see the aliases ``--model`` accepts::

    patman review --list-models

The aliases (``opus``, ``sonnet``, ``haiku``) each select the latest
model in their tier; a full model id works too.

.. _review_checkout:

Trying a series
~~~~~~~~~~~~~~~

To try a series in your tree, e.g. to build it and run it on a board, use
``--checkout``::

    patman review -U us -s 528812 --checkout

A series which you have reviewed already has a branch from the review,
named after its patchwork ID, e.g. ``us-528812-review``, so that branch is
checked out. Otherwise the series is applied with ``git am`` to a new branch
of that name, from the base which a review would use (see below), and
checked out; a later review uses the same name. The tree must have no
uncommitted changes.

Nothing is recorded in the database and no agent is used, so this is quick,
but a series which does not apply cleanly is left alone and the tree is put
back as it was. Use ``-b`` to choose another base, or ``--apply-only``, which
has the agent deal with any conflicts. ``-S``, ``-p`` and ``-P`` find the
series as they do for a review.

On the ``patman serve`` page, 'Try it' on a series in the inbox, or on a
reviewed series, shows this command with a button to copy it, and says
which branch it checks out.

Choosing the base branch
~~~~~~~~~~~~~~~~~~~~~~~~

Use ``--apply-only`` to download and apply patches without running the
review -- useful for checking that patches apply cleanly.

By default the review branch is created from ``<upstream>/next`` when
that branch has commits ahead of the main branch, and from the main
branch otherwise. The main branch is ``<upstream>/main``, or
``<upstream>/master`` if the upstream has no ``main``. This tracks
U-Boot's release cadence: right after a release ``next`` is merged into
``main`` and stays empty until the next cycle's RC1, so reviews land on
``main`` during that window and switch back to ``next`` automatically
once it diverges.

Series often say what they are based on, which matters during the merge
window, when some are written against ``main`` and do not apply to
``next``. If the cover letter (or the last patch, if there is no cover
letter) has a ``base-commit:`` line, as added by ``git format-patch
--base`` and by patman, the review uses whichever of ``next`` and
``main`` holds that commit, or the commit itself if neither does. The
upstream is fetched first if the commit is not known yet. Without a base
commit, a cover letter which says it is 'based on' or 'applies to'
``main``, ``master`` or ``next`` picks that branch.

Use ``-b`` / ``--base-branch`` to override the choice for a particular
run::

    patman review -s 497923 -U us -b us/main \
        --reviewer 'Your Name <your@email>'

Active series only
~~~~~~~~~~~~~~~~~~

By default patman only reviews a series when at least one of its
patches is in an active patchwork state: new, RFC, under-review,
changes-requested or needs-review-ack. Reviewing a series
that patchwork has finished with (accepted, superseded, rejected and so
on) fails with a message naming the override. Use ``--any-state`` to
review regardless::

    patman review -s 497923 --any-state

.. _review_own:

Your own series
~~~~~~~~~~~~~~~

A series which you sent is not reviewed, since the review would go to you.
It is yours if its submitter has the reviewer's email address, or if it is
one of your own series in the database, which you may have sent from another
address. The inbox on the ``patman serve`` page marks the same series as
yours. Use
``patman series review`` (see `Reviewing your own series before sending`_)
to review it before sending it, or ``--any-author`` to review it anyway::

    patman review -s 497923 --any-author

Coverity static analysis
~~~~~~~~~~~~~~~~~~~~~~~~

With ``--coverity``, patman runs Coverity on the series and feeds the
new defects into the review. Coverity analyses a whole build rather
than a diff, so patman builds and analyses the base branch and the
patched branch separately and reports only the defects the series
introduces (matched by Coverity's mergeKey)::

    patman review -s 497923 -U us --coverity \
        --reviewer 'Your Name <your@email>'

This needs the ``cov-build``, ``cov-analyze`` and ``cov-format-errors``
tools on your PATH; if they are missing the check is skipped with a
warning. The build uses ``sandbox_defconfig`` by default; use
``--coverity-defconfig`` to pick another board. Building twice makes
this much slower than a normal review.

The new defects are passed to the review agent as context, so it can
raise the ones that fall in the code each patch changes.

New versions and reviewing again
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

When reviewing a new version of a previously reviewed series, patman gives
the agent your earlier reviews as context, so it can check whether earlier
issues were addressed and avoid raising fresh points the earlier versions
did not. Versions are linked by their cleaned cover-letter title, or for a
series sent with b4, whose title may change between versions, by the name
of its change-id, which is in the Message-ID of each patch. The inbox finds
your review of an earlier version in the same way.

If the title of a series not sent with b4 changes, patman cannot tell that
it is a new version, so give the earlier review series, by its ID or name::

    patman review -s 20261113210918.356261-1-dianders@chromium.org --follows 1

The series then takes the new title, so that later versions which keep it
are found as usual. On the review page of ``patman serve``, 'New version'
does the same.

Each patch is given its latest review from any earlier version, matched by
subject, since patches are often added, dropped or moved between versions,
or to the closest subject if it changed a little. A patch which is new has
no earlier review, and the cover letter has the latest earlier cover-letter
review. A patch whose code is the same as in the last version reviewed is
marked as unchanged, so that the agent only follows up the earlier review.

An older database may have stored each version as a separate, unlinked
record, leaving follow-up reviews without this context. It may also hold a
series with no versions, left by a review which found nothing to review,
such as a series for another project, which looks like an earlier review
of the next version in the inbox. Repair it by merging the split records,
including the versions of a series sent with b4 under different titles, and
removing the empty ones, which backs up the database (to ``<db>.bak``)
first::

    patman review --relink

Use ``-f`` / ``--force`` to re-review a series that has already been
reviewed. This deletes the old review records and runs the review
again::

    patman review -s 497923 -U us -f --reviewer 'Your Name <your@email>'

With ``-d``, the Gmail drafts from the previous review are deleted too,
so the re-review does not leave duplicates in the thread.

.. _review_before_send:

Reviewing your own series before sending
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

To have your own series reviewed before sending it, add the series with
``patman series add``, check out its branch and run::

    patman series review

This reviews each commit on the branch, from the upstream branch which it
tracks, with the same agent as ``patman review``, along with the cover letter
(stored as patch 0), and saves the findings in the database, keyed by
version. To review another series, give its name to ``patman series``, before
the subcommand::

    patman series -s video review

The agent works in your checkout rather than a worktree, reading the code
around each change from the files there, so check out the series' branch
first. It checks the patches against the project's conventions, from the
``[review]`` section of the config (see :ref:`review_project`), so a series
in a Linux tree is checked against Linux's rules rather than U-Boot's.

Give the agent anything it should know with ``-c``, as text or ``@file``,
e.g. that the series is an RFC; ``--spelling`` and ``--em-dash`` work as for
``patman review``::

    patman series review -c 'This is an RFC; ignore style for now'

Because the review is expensive, it is saved so you can read it later
without re-running::

    patman series info -r          # show the stored review
    patman series info -r 2 3      # just patches 2 and 3

Re-running is refused when a review is already stored; pass ``-f`` to
review again, replacing the stored one. Unlike ``patman review``, this
needs no patchwork link and creates no drafts -- it is purely a local
pre-send check. Reviews from the previous version are used as context,
so a follow-up review focuses on what changed. The ``patman serve`` page
cannot start such a review or show it yet; use the commands above.

Working with the reviews
------------------------

Reviews are kept in the database until you send them, as Gmail drafts which
reply to each patch.

Gmail drafts
~~~~~~~~~~~~

To create Gmail drafts threaded under the original emails::

    patman review -s 497923 -U us \
        --reviewer 'Your Name <your@email>' \
        -d --gmail-account your@email

Use ``-n`` with ``-d`` for a dry run that shows what would be created
without calling the Gmail API.

If a draft failed to create or was lost, ``--redraft`` recreates the
Gmail drafts from the stored reviews, even when the series has already
been reviewed and the drafts already exist::

    patman review -s 497923 --redraft --gmail-account your@email

Any existing draft is deleted first, so it is not left as a duplicate
in the thread.

You may have started a reply to a patch in Gmail before reviewing it. Gmail
then has two drafts replying to the same email, and its thread view may show
only one of them, so patman says when it makes a draft beside one of yours,
and the review's page in ``patman serve`` marks it 'your draft too'. Yours is
left as it is, and can be found in Gmail's Drafts.

Each review keeps the headers it needs to be sent as a reply to its patch:
the subject, the Message-ID it replies to and the To and Cc addresses.
These are stored when its first draft is created, so ``--redraft`` does not
need patchwork, which helps when the server is slow or cannot be reached.
A review whose first draft was made by an older patman asks patchwork for
them once.

If the reviewer email (from ``--reviewer`` or git config) differs from
the ``--gmail-account``, patman sets the From header on the draft so
the email is sent with the correct identity.

Revising reviews
~~~~~~~~~~~~~~~~

To have the agent change reviews which have not been sent yet, say what you
want in a note with ``--revise``. It changes only what the note asks for,
and can check the code using the review branch. It also sees the cover
letter, the other reviews of the series, the comments from patchwork and
your writing voice, so that the new text fits with the rest. When you revise
a single review, the agent carries on from the session which wrote it, so it
knows what that agent found; this works while Claude Code keeps the session
(30 days by default), and a new session is used after that. Use ``-i`` to pick which
patches' reviews it looks at (0 is the cover letter), and ``-d`` to update
the Gmail drafts of the reviews which change::

    patman review -s 497923 -U us -i 4 -d \
        --revise 'Ask for a timeout rather than an unbounded loop'
    patman review -s 497923 -U us --revise 'Drop the comments about style'

The review approves the patch (with a ``Reviewed-by`` tag) if the note says
the patch is fine, and stops approving it if the note asks for a change. A
review which the note leaves with nothing to say, e.g. 'No new comments on
code which was reviewed before', is dropped, along with its Gmail draft
when ``-d`` is given.

Sending the reviews
~~~~~~~~~~~~~~~~~~~

Once you are happy with the drafts, you can send them without opening Gmail.
``--send`` sends the Gmail drafts of a series' reviews, the cover letter's
first, and records each review as sent, with the text which was sent, in
case you changed it in Gmail. Use ``-i`` to send only some of them, and
``-n`` to see what would be sent.

If you have already sent a draft from Gmail, ``--send`` records that review as
sent, with the text which went out, rather than failing. The same goes for
``--send-reply``.

If a review has been changed since its draft was made, e.g. edited on the
``patman serve`` page without updating the draft, or revised without
``-d``, its draft no longer matches it. Its status is then 'edited', and
``--send`` creates its draft again before sending it, so that the change is
sent. A review stored before patman kept the headers of its reply needs
patchwork for this, so ``--send`` stops and asks for ``--redraft`` first::

    patman review -s 497923 -U us --send -n
    patman review -s 497923 -U us --send -i 0,2

Deleting reviews
~~~~~~~~~~~~~~~~

To drop the review of a patch, or of the cover letter, before it is sent, e.g.
because the agent's comments are not worth sending, delete it with
``--delete``, giving the patches with ``-i`` (0 for the cover letter)::

    patman review -s 497923 -U us --delete -i 0,3

Its Gmail draft is deleted too. A review which has been sent cannot be deleted,
since it is part of the discussion on the mailing list. To review a patch
again, delete its review and review just that patch with ``-i``.

Syncing drafts
~~~~~~~~~~~~~~

After editing and sending (or deleting) Gmail drafts::

    patman review --sync --gmail-account your@email \
        --reviewer 'Your Name <your@email>'

This:

- Detects which drafts have been sent and records the final email
  content in the database (for context when reviewing future versions)
- Detects deleted drafts (review not sent)
- Refines the voice profile if the sent text differs from the draft,
  for up to three reviews written in the last two weeks
- Records replies to your reviews, from the patch author or other
  reviewers, in reviews sent in the last 90 days
- Suggests a response to each new reply from the last 14 days when one
  is needed (e.g. answering questions, pushing back on objections, or
  conceding gracefully), or notes that none is needed. Older replies are
  recorded without a suggestion, so that a backlog does not cause a lot of
  work for the agent; use ``--suggest-reply`` for any that need one
- Records replies which you have already answered as answered
- Detects when a draft response has been sent

A review counts as sent once you have sent a message about the same patch
(the same subject, version and patch number) after the review was written,
whether that is the draft itself or a reply you wrote instead. The message is
looked for in the Gmail thread of the draft, which is noted each time
``--sync`` runs while the draft is pending, or else by searching your sent
mail for a distinctive phrase from the review or for the patch's subject. A
message which only shares the subject must be sent within 14 days of the
review. Pending drafts are checked like this for reviews from the last 90
days; older ones are only checked to see whether the draft has gone. A review
is only marked as deleted if its draft has gone and no such message is found.

Only messages which reply to your review are recorded; other messages in
the same thread, and your own, are ignored.

Responding to replies
~~~~~~~~~~~~~~~~~~~~~

To see the replies which still need a response, and act on them::

    patman review --replies             # list them, with their IDs
    patman review --suggest-reply 12    # ask the agent (again) for a response
    patman review --draft-reply 12      # create a Gmail draft of it
    patman review --send-reply 12       # send it
    patman review --skip-reply 12       # no response needed: drop it

``--skip-reply`` drops the response and deletes its Gmail draft, if there is
one, unless the draft has been sent from Gmail, in which case that is
recorded instead.

To have the agent change a response, say what to change with ``--revise``,
adding ``-d`` to update its Gmail draft too::

    patman review --revise-reply 12 --revise 'Mention the spec PR' -d

The agent sees your review, the reply and the response, and changes only what
the note asks for. This works for a response to a comment, too.

Talking it through
~~~~~~~~~~~~~~~~~~

To talk through a reply with the agent before deciding what to say, start a
discussion::

    patman review --discuss-reply 12
    patman review --end-discussion 12

This starts an interactive Claude session with Remote Control, named after the
reply, in a tmux session, and gives its link, so you can use it from
claude.ai/code or the Claude app. Where it can, it carries on from the session
which wrote the review, in the review's worktree, so it knows the patches and
what it found; otherwise it starts afresh in the repo. It is given your review,
the reply, the response so far and a link to the thread.

Once you agree on a response, the session stores it in patman with
``--set-response 12 --file FILE -d``, which also puts it in a Gmail draft,
replacing any earlier one, so it is ready to send. You can still change it as
usual. The session stays open in case you want more
changes, until you end it, which also removes the review's worktree if it was
checked out for the discussion.

This needs tmux, and Claude Code must trust the repo: run ``claude`` there once
and say that you trust it, if you have not already.

The draft is threaded as a reply to the reply, with a 'Re:' subject, and is
copied to everyone the reply went to. ``--send-reply`` sends the draft as it
is in Gmail, so any changes made there are kept, and records the text which
was sent. If the response has no draft yet, or has been changed since the
draft was created, the draft is created first. If the draft has been deleted
in Gmail, nothing is sent.

Responding to other comments
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Someone else may comment on a series you reviewed, e.g. asking the author a
question in reply to the cover letter, which you would like to answer. To have
the agent suggest a response to any comment on patchwork about a reviewed
series, give the comment's ID on patchwork (the number in its URL) and, with
``-i``, the patch it is about, 0 for the cover letter::

    patman review -s 528450 -U us --respond-comment 3773405 -i 0
    patman review -s 528450 -U us --respond-comment 3773405 -i 0 \
        -c 'Explain why fit,compress differs from compress'

For a series on a list on lore, give the comment as ``lore:`` and its
Message-ID, e.g. ``--respond-comment lore:1234.abcd@example.com``. The page
lists the comments with their IDs, so it is easiest to respond from there.

The agent sees the comment, what it is about (the cover letter, or the patch
with its diff), your review of it, if any, and the other comments on it. Use
``-c`` to say what you would like to say. The comment is recorded along with
the replies to your reviews, so ``--replies``, ``--draft-reply`` and
``--send-reply`` work for it in the same way, and ``-d`` drafts the response
straight away. The response is threaded as a reply to the comment, to the
person who made it, copied to everyone it went to.

The response can also be edited, drafted and sent from the Reviews tab of
``patman serve``: tap 'Send' under it, or 'Edit response' then 'Save and
send'. Both need a second tap to confirm.

Replying to comments on your own series
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Add ``--own`` to reply to a comment on one of your own series, as its author.
The agent reads the code on the series' branch, and the reply is kept in the
main database with the series, so give ``--own`` with ``--draft-reply`` and
``--send-reply`` too. With ``--own``, ``-s`` can give the series' name, as for
``patman series``, rather than its link::

    patman review --own -s dt-forest -V 3 --respond-comment lore:1234@x.com -i 2

``-V`` or a number at the end of the name (``dt-forest3``) gives the version.
Without either, it is the latest version which has a link, since that is the
one people comment on. The series' upstream is used unless ``-U`` is given.

``--list-comments`` lists the comments on the series, for a tool to read, as a
JSON list with an object for each comment::

    patman review --own -s dt-forest -V 3 --list-comments

=============== ===============================================================
Field           Meaning
=============== ===============================================================
``seq``         Patch which the comment is about, 0 for the cover letter
``id``          ID of the comment, as ``--respond-comment`` takes it
``msgid``       Message-ID of the comment, e.g. ``<1234@x.com>``
``in_reply_to`` Message-ID which the comment replies to, or ``null``
``sender``      Who sent the comment, as ``Name <email>``
``date``        When the comment was sent
``subject``     Subject of the comment
``own``         ``true`` if you sent the comment
``body``        Text of the comment, including what it quotes
``reply``       Your reply to the comment, if one is recorded, with its ``id``
                (as ``--draft-reply`` takes it) and ``status`` (``new``,
                ``suggested``, ``skip``, ``draft`` or ``sent``), else ``null``
=============== ===============================================================

This works without ``--own`` too, for a series you reviewed.

Importing replies
~~~~~~~~~~~~~~~~~

If the replies are already written, e.g. by a Claude session which works on
the next version of the series and knows what was changed for each comment,
``--import-replies`` stores them without asking the agent::

    patman review --own -s dt-forest -V 3 --import-replies replies.json

The file holds a JSON list, with an object for each reply giving the
``comment`` it replies to, by its ``id`` or ``msgid`` from
``--list-comments``, and the reply's ``body``. Use ``-`` to read the list from
stdin::

    [
      {"comment": "lore:20261107.1234@gibson.dropbear.id.au",
       "body": "> Please split this patch\n\nDone in v4.\n"},
      {"comment": "<20261108.5678@gibson.dropbear.id.au>",
       "body": "I'd rather leave that for a follow-up, since ..."}
    ]

The body may quote lines from the comment, with ``>``, between the answers.
patman adds the greeting, a line saying who wrote the comment and when, and
your ``signoff``, as for a response which the agent writes, and threads it as
a reply to the comment, to the person who made it, copied to everyone it went
to.

Each reply is stored as the suggested response to its comment, as with
``--respond-comment``, so that it can be changed, drafted and sent from
``patman serve``, or with ``--draft-reply`` and ``--send-reply``. Nothing is
drafted or sent unless ``-d`` is given, which drafts each stored response in
Gmail. If any comment cannot be found, nothing is stored.

Importing again replaces the suggested response, including any change made to
it on the page, but leaves alone a response which has been drafted or sent, or
a comment marked as needing none.

Stats
~~~~~

``--stats`` counts the reviews in the database: the series and patches
reviewed, the Reviewed-by tags given, the emails sent, the drafts still
waiting and the replies, along with how many of each happened in each of
the last eight weeks::

    patman review --stats

    Series reviewed        370  (543 versions)
    Patches reviewed      1770
    Cover letters          162
    Reviewed-by given      767
    Emails sent            692  (643 reviews, 49 responses)
    Drafts to send         973
    Not drafted             27
    Drafts deleted         289
    Replies received       207  (to 123 reviews)
    Replies waiting        150
    No response needed       8

    Week of          Series    Patches       Sent    Replies  Responses
    2026-08-31           13         27          0          3          0
    ...
    2026-10-19           34        137          0          4          0

Give a number to show more weeks, e.g. ``--stats 26`` for six months. The
emails sent are the reviews and responses to replies, since each review of a
patch goes as an email of its own. A week counts the series versions which
had a review written, the patches reviewed, the reviews sent, the replies
received, by their Date, and the responses sent. Patman records when a
review or response is sent from database v20, when it sends it or finds that
you sent it, so emails sent earlier are only in the totals.

The Stats page of ``patman serve``, in the menu at the top right, shows the
same, with a chart of the weeks.

Scanning for new versions
~~~~~~~~~~~~~~~~~~~~~~~~~

Rather than reviewing one series at a time, ``--scan`` looks on
patchwork, or on the upstream's list on lore, for new versions of series
you have already reviewed and reviews them::

    patman review --scan -U us --reviewer 'Your Name <your@email>'

It reads the series sent to patchwork in the last 30 days, a page at a
time as the inbox does, and matches each to a series you reviewed by its
title, or by its b4 Message-IDs if the title changed. For each reviewed
series it takes the highest version above the latest one reviewed. A
version sent more than 30 days ago is not looked for, though the inbox
still shows it. The pages are kept for ten minutes, so scanning again
soon after does not read patchwork again. A version is reviewed only once it has
fully appeared on patchwork; if the newest version is still arriving,
the series is left to wait rather than reviewing an older, now
superseded one. Inactive series (see `Active series only`_) are
skipped.

A list on lore is read in the same way, from its feed. An upstream with
no feed (see :ref:`a list on lore <serve_lore>`), such as one with the
whole of lore, cannot be scanned, since that would read far too much.

Reviews run in parallel, each in its own child process and review
worktree, up to ``--jobs`` (``-j``) at a time (default 4).

Each review's output is buffered and printed as one block when it
finishes, prefixed with a ``[done/total]`` counter. Once all the
reviews finish, a per-series summary lists, for each reviewed series,
its link, patch count, how many patches drew comments, how many were
approved and the title, followed by the one-line totals::

    Review summary:
      511354: 11 patches, 0 with comments, 3 approved - Qualcomm IPQ5210 SoC bringup
      511094: 6 patches, 5 with comments, 0 approved - Improve U-Boot's TPM handling
    Scanned: 3 new, 1 reviewed, 1 waiting, 1 skipped, 0 failed

A patch counts as approved when its review approved it and as commented
when the review requested changes; a patch the review had nothing to
say about counts as neither.

Add ``-d`` to create Gmail drafts as it goes. This also catches up any
series reviewed by an earlier scan without ``-d``: their reviews are
already stored, so ``patman review --scan -d`` drafts them from the
database without reviewing them again. The one-line summary then ends
with how many were drafted::

    Scanned: 0 new, 0 reviewed, 0 waiting, 2 skipped, 0 failed, 13 drafted

Use ``-n`` / ``--dry-run`` to see which series would be reviewed,
waiting or skipped -- and, with ``-d``, which would be drafted --
without launching any reviews or creating any drafts.

.. _review_voice:

Learning your writing voice
---------------------------

Build a voice profile so draft reviews match your writing style::

    # From Gmail (searches your sent reviews to the mailing list)
    patman review --learn-voice gmail -U us \
        --gmail-account your@email --reviewer 'Your Name <your@email>'

    # From Patchwork (scans your comments on recent patches)
    patman review --learn-voice patchwork -U us \
        --reviewer 'Your Name <your@email>'

Use ``--voice-count N`` to control how many reviews to collect
(default: 20). The voice profile is saved to
``~/.config/patman.d/voice.md`` and automatically used in subsequent
reviews.

To keep it somewhere else, e.g. so that several people each have their own,
or so that you keep yours with your other files, name the file with the
``voice`` setting in the ``[review]`` section of your ``.patman``:

.. code-block:: ini

    [review]
    voice: ~/notes/review-voice.md

Learning, refining and using the voice all use that file. A relative name is
taken from the top of the repo, as for ``conventions``. Until the voice is
learned, the file does not exist and the reviews have no voice.
