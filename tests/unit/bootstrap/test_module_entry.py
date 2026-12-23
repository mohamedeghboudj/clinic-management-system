"""Check the production command uses the same bundle type as the visit composer."""

import runpy
import sys
import warnings
from unittest.mock import Mock, patch

from clinic_management.bootstrap.adapters import FeatureAdapters


def test_module_entry_accepts_real_bundle() -> None:
    """Run the executable module without binding a port or reading credentials."""
    bundle = FeatureAdapters(Mock(), Mock(), Mock(), lambda _: ())
    with (
        warnings.catch_warnings(),
        patch.object(sys, "argv", ["serve", "--adapters", "clinic_management.bootstrap.visit"]),
        patch("clinic_management.bootstrap.visit.adapters", return_value=bundle),
        patch("clinic_management.config.server.load_server_settings"),
        patch("clinic_management.infrastructure.persistence.postgres.database"),
        patch.dict("os.environ", {"DISPATCH_DATABASE_URL": "mock"}),
        patch("clinic_management.bootstrap.platform.build_app") as build,
        patch("aiohttp.web.run_app") as run,
    ):
        warnings.filterwarnings(
            "ignore", message=".*bootstrap.serve.*found in sys.modules", category=RuntimeWarning
        )
        runpy.run_module("clinic_management.bootstrap.serve", run_name="__main__")
        assert build.call_args.args[2] is bundle.identity
        run.assert_called_once()
