"""Make host-supplied text safe for UTF-8 encoders.

DeepSeek Harness, Codex and the Feishu bridge exchange UTF-8 JSON over stdio.
On Windows a piped Python child otherwise decodes stdin with the GBK locale
codec and ``surrogateescape``: Chinese turns into mojibake and stray bytes
become lone surrogates that make ``str.encode("utf-8")`` raise. Force UTF-8 on
pipes and keep a sanitizer for text that still carries such code points.
"""

import sys


def ensure_utf8_stdio():
    """Decode/encode piped stdio as UTF-8 instead of the Windows locale codec."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            if stream.isatty():
                continue
            reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def clean(value):
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, list):
        return [clean(item) for item in value]
    if isinstance(value, tuple):
        return tuple(clean(item) for item in value)
    if isinstance(value, dict):
        return {clean(key): clean(item) for key, item in value.items()}
    return value
