#!/usr/bin/env python3
"""Compatibility entrypoint for the legacy native-features contract suite.

The legacy test file from cf7a4d6 is byte-identical to the helper and
LocalGpkgContractTests portion (lines 1-299) of the composed-api canonical
suite in test_legacy_pins_contract.py.  That canonical suite additionally owns
the public-pin scrub and V2-default-off gate tests.  This module preserves the
old invocation path (`python server/test_native_features.py -v`) while
delegating to the canonical suite, so no assertions are duplicated or weakened.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path


if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    from test_legacy_pins_contract import (
        LocalGpkgContractTests,
        RootContractPayloadTests,
        ServerUpdateV2GateTests,
    )

    loader = unittest.TestLoader()
    suite = unittest.TestSuite(
        loader.loadTestsFromTestCase(cls)
        for cls in (LocalGpkgContractTests, RootContractPayloadTests, ServerUpdateV2GateTests)
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
