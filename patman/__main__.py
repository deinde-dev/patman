#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (c) 2011 The Chromium OS Authors.
#

"""See README for more information"""

import os
import sys

# Allow 'from patman import xxx' to work, preferring this copy of patman, e.g.
# a checkout, to one which is installed
# pylint: disable=C0413
our_path = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(our_path, '..'))

# Our modules
from patman import cmdline
from patman import control
from patman import snap
from u_boot_pylib import test_util
from u_boot_pylib import tout


def run_patman():
    """Run patamn

    This is the main program. It collects arguments and runs either the tests or
    the control module.
    """
    try:
        snap.check_setup()
    except ValueError as exc:
        sys.exit(f'patman: {exc}')
    args = cmdline.parse_args()

    if not args.debug:
        sys.tracebacklimit = 0

    tout.init(tout.INFO if args.verbose else tout.NOTICE)

    # Run our reasonably good tests
    if args.cmd == 'test':
        # pylint: disable=C0415
        from patman import func_test
        from patman import test_checkpatch
        from patman import test_common
        from patman import test_cseries
        from patman import test_pwcache
        from patman import test_reqlog
        from patman import test_database
        from patman import test_discuss
        from patman import test_lore
        from patman import test_maint
        from patman import test_maint_apply
        from patman import test_maint_ci
        from patman import test_maint_pr
        from patman import test_maint_thanks
        from patman import test_review
        from patman import test_send
        from patman import test_server
        from patman import test_settings
        from patman import test_snap
        from patman import test_status
        from patman import test_suggest
        from patman import test_suggest_extra
        from patman import test_upstream
        from patman import test_workflow
        from u_boot_pylib import test_command

        test_common.isolate()
        to_run = args.testname if args.testname not in [None, 'test'] else None
        result = test_util.run_test_suites(
            'patman', False, args.verbose, args.no_capture,
            args.test_preserve_dirs, None, to_run, None,
            [test_checkpatch.TestPatch, func_test.TestFunctional,
             'patman.settings', test_cseries.TestCseries,
             test_cseries.TestGetUpstreamBranch, test_status.TestSeriesStatus,
             test_upstream.TestUpstream, test_workflow.TestWorkflow,
             test_database.TestDatabase, test_discuss.TestDiscuss,
             test_review.TestReview,
             test_send.TestSend, test_settings.TestSettings,
             test_snap.TestSnap,
             test_pwcache.TestPwCache, test_reqlog.TestReqLog, test_lore.TestLore,
             test_maint.TestMaint, test_maint_apply.TestMaintApply,
             test_maint_ci.TestMaintCi, test_maint_pr.TestMaintPr,
             test_maint_thanks.TestMaintThanks,
             test_server.TestWebServer, test_suggest.TestSuggest,
             test_suggest_extra.TestSuggestExtra,
             test_command.TestRunInteractive])
        sys.exit(0 if result.wasSuccessful() else 1)

    # Process commits, produce patches files, check them, email them
    else:
        exit_code = control.do_patman(args)
        sys.exit(exit_code)


if __name__ == "__main__":
    sys.exit(run_patman())
