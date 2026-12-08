"""04.85: omit only the unused standalone upstream video-recording executable.

Pinned Playwright coreBundle.js:36432-36440 enables video only for recordVideo;
the fixed renderer never supplies that option or exposes the screencast API.
Keep the original licence and every browser/OS library. The final Docker stage
copies the cleaned merged root so excluded bytes are absent from saved layers.
"""
import hashlib
from pathlib import Path

binary = Path("/ms-playwright/ffmpeg-1011/ffmpeg-linux")
notice = binary.with_name("COPYING.LGPLv2.1")
if binary.is_symlink() or not binary.is_file() or binary.stat().st_size != 5101056:
    raise ValueError("unused upstream video executable differs")
if hashlib.sha256(binary.read_bytes()).hexdigest() != "460d44f3416005662f528d4b92e7b94ace924e8a0288106d3803b73c56eaadc8":
    raise ValueError("unused upstream video executable hash differs")
if hashlib.sha256(notice.read_bytes()).hexdigest() != "b634ab5640e258563c536e658cad87080553df6f34f62269a21d554844e58bfe":
    raise ValueError("upstream video notice differs")
binary.unlink()
