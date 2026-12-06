"""The integration must import on a clean Home Assistant install."""

import subprocess
import sys


def test_modules_import_without_async_timeout() -> None:
    """async_timeout is not a dependency of Home Assistant (J4)."""
    code = (
        "import sys; sys.modules['async_timeout'] = None; "
        "import custom_components.judo.api, custom_components.judo.cloud"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
