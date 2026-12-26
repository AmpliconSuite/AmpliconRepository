"""The tool versions an update is built with. Change these for the next AC release."""

import os
import re

AC_REPO = 'https://github.com/AmpliconSuite/AmpliconClassifier.git'
AC_TAG = 'v2.1.0'
AC_VERSION = '2.1.0'
# Checked as well as the tag, so a moved tag can't change results unnoticed.
AC_COMMIT = '2bdb67b12f530bf2138adc1fb1e75e07d5d142c9'

BFBARCHITECT = '1.0.5'
GUROBI = '14.0.0'
REQUIRED_SOLVER = 'gurobi'

SITE_REQUIREMENTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 'requirements.txt')


def aggregator_pin(path=SITE_REQUIREMENTS):
    """The aggregator the site runs. The site rebuilds every upload with it."""
    with open(path) as handle:
        for line in handle:
            match = re.match(r'\s*AmpliconSuiteAggregator==(\S+)', line, re.I)
            if match:
                return match.group(1)
    raise ValueError('no AmpliconSuiteAggregator pin in %s' % path)
