import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

# Isolated data dir + no background worker, set before the app modules are imported.
_TMP = tempfile.mkdtemp(prefix="clipmachine-test-")
os.environ["CM_DATA_DIR"] = _TMP
os.environ["CM_RUN_WORKER"] = "0"
os.environ["CM_RUN_LIVE"] = "0"
os.environ.setdefault("CM_MIN_CLIP_SECONDS", "3")


@pytest.fixture(scope="session")
def sample_video() -> Path:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    path = Path(_TMP) / "sample.mp4"
    if not path.exists():
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=40",
             "-f", "lavfi", "-i", "sine=frequency=330:duration=40", "-c:v", "libx264", "-preset", "ultrafast",
             "-c:a", "aac", "-shortest", str(path)],
            check=True,
        )
    return path
