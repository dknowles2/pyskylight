"""Tests for the package version."""

from importlib.metadata import version

import pyskylight


def test_version_matches_the_installed_package():
    assert pyskylight.__version__ == version("pyskylight")
