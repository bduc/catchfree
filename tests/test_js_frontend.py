"""Runs the front-end suite (tests/js) from the Python one, when node is here.

The web layer is about 2,400 lines of JavaScript that the Python suite cannot
reach, so it has a suite of its own -- node's built-in test runner, no npm, no
package.json, no third-party dependency. This wrapper exists only so that the
one command in CLAUDE.md's Checks section covers both halves.

It SKIPS, loudly but harmlessly, when node is not installed: the Python suite
has to stay runnable on a bare box (that is the same rule the daemon lives
under), and a machine without node is not a machine with a failing test. Run
the JS suite directly with:

    node --test tests/js/*.test.js
"""

import glob
import os
import shutil
import subprocess
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_JS_DIR = os.path.join(_HERE, "js")


class JsFrontendSuite(unittest.TestCase):
    def test_node_suite_passes(self):
        node = shutil.which("node")
        if node is None:
            raise unittest.SkipTest(
                "node is not installed; run the front-end suite with "
                "`node --test tests/js/*.test.js` on a machine that has it")
        files = sorted(glob.glob(os.path.join(_JS_DIR, "*.test.js")))
        self.assertTrue(files, "no test files in %s" % _JS_DIR)
        # No shell: the glob is expanded here, so a path with a space or a
        # star in it is an argument, never something a shell gets to reread.
        done = subprocess.run(
            [node, "--test"] + files,
            cwd=os.path.dirname(_HERE), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(done.returncode, 0, done.stdout)


if __name__ == "__main__":
    unittest.main()
