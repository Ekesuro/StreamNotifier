import re
import unittest

from version import VERSION


class VersionTest(unittest.TestCase):
    def test_format(self):
        # build.py turns this into the exe's file version; release tags use the same form (e.g. 1.2.0)
        self.assertRegex(VERSION, r"^\d+\.\d+\.\d+$")


if __name__ == "__main__":
    unittest.main()
