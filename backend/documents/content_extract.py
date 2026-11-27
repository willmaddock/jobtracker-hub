"""Pure existing extraction algorithms; upload parsing runs in a bounded child."""
import re
from contextlib import nullcontext
from . import date_extract, role_extract


def extract_stream(stream, ext):
    def stream_context():
        stream.seek(0)
        return nullcontext(stream)
    ext = (ext or "").lower()

    if ext == ".txt":
        try:
            with stream_context() as fh:
                raw = fh.read()
            return raw.decode("utf-8", errors="replace"), True, None
        except OSError as e:
            return "", False, str(e)

    if ext == ".pdf":
        try:
            from pypdf import PdfReader
            from pypdf.errors import PdfReadError

            with stream_context() as fh:
                reader = PdfReader(fh)
                if reader.is_encrypted:
                    # Try an empty-password unlock (common for "owner
                    # password only" PDFs); if that fails, report it
                    # rather than crash.
                    try:
                        reader.decrypt("")
                    except Exception:
                        return "", False, "PDF is encrypted/password-protected"
                parts = []
                for page in reader.pages:
                    try:
                        parts.append(page.extract_text() or "")
                    except Exception:
                        continue  # one bad page shouldn't sink the whole document
                return "\n".join(parts), True, None
        except (PdfReadError, Exception) as e:  # noqa: BLE001 - deliberately broad, see docstring
            return "", False, str(e)

    return "", False, f"Unsupported file type for extraction: {ext or '(none)'}"


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Requires a real 10-digit US-style number (optional leading +1) so we don't
# false-positive on job IDs, zip+4 codes, or dates.
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}(?!\d)"
)

_URL_RE = re.compile(r"\bhttps?://[^\s<>\"')\]]+|\bwww\.[^\s<>\"')\]]+", re.I)

_TRAILING_PUNCT = ".,;:)]}\"'"


def _dedupe_keep_order(items: list[str]) -> list[str]:
    seen = set()
    out = []
    for item in items:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def extract_emails(text: str) -> list[str]:
    found = [m.rstrip(_TRAILING_PUNCT) for m in _EMAIL_RE.findall(text)]
    return _dedupe_keep_order(found)


def extract_phones(text: str) -> list[str]:
    found = [m.strip() for m in _PHONE_RE.findall(text)]
    # Dedupe on digits-only so "(303) 555-1234" and "303-555-1234" collapse
    # to one entry even though the surface text differs.
    seen_digits = set()
    out = []
    for raw in found:
        digits = re.sub(r"\D", "", raw)
        if digits in seen_digits:
            continue
        seen_digits.add(digits)
        out.append(raw)
    return out


def extract_urls(text: str) -> list[str]:
    found = [m.rstrip(_TRAILING_PUNCT) for m in _URL_RE.findall(text)]
    return _dedupe_keep_order(found)


def extract_contacts(text: str) -> dict:
    return {
        "emails": extract_emails(text),
        "phones": extract_phones(text),
        "urls": extract_urls(text),
    }



def extraction_facts(text, ok, error):
    contacts = extract_contacts(text) if ok else {"emails": [], "phones": [], "urls": []}
    role_sections = (
        role_extract.extract_role_sections(text) if ok else role_extract.empty_role_sections()
    )
    date_evidence = date_extract.extract_date_evidence(text if ok else "")
    detected_date_applied = date_evidence["date"]
    return {
        "extraction_ok": ok,
        "error": error,
        "text_length": len(text),
        **contacts,
        "detected_date_applied": detected_date_applied,
        "date_evidence": date_evidence,
        **role_sections,
    }


def bounded_extract(raw, ext, heartbeat=lambda: None, timeout=30):
    """No inherited application environment, named spool or unbounded result pipe."""
    import json
    from pathlib import Path
    import subprocess
    import sys
    import tempfile
    import time
    code = ('import sys; sys.path.insert(0, ' + repr(str(Path(__file__).resolve().parents[1])) + '); '
            'from documents.content_extract import child_main; child_main()')
    env = {'PATH': '/usr/bin:/bin', 'PYTHONDONTWRITEBYTECODE': '1', 'LANG': 'C.UTF-8'}
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as result:
        source.write(raw)
        source.seek(0)
        child = subprocess.Popen([sys.executable, '-I', '-B', '-c', code, ext], env=env,
                                 stdin=source, stdout=result, stderr=subprocess.DEVNULL, close_fds=True)
        deadline = time.monotonic() + min(30, timeout)
        try:
            while child.poll() is None:
                heartbeat()
                if time.monotonic() >= deadline:
                    break
                time.sleep(.05)
            if child.poll() is None:
                child.kill()
                child.wait()
                if timeout < 30:
                    raise TimeoutError('Foreground extraction budget exhausted')
                return extraction_facts('', False, 'Extraction resource limit')
            result.seek(0)
            output = result.read(16 * 1024 * 1024 + 1)
            if child.returncode or len(output) > 16 * 1024 * 1024:
                return extraction_facts('', False, 'Extraction resource limit')
            return json.loads(output)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


def child_main():
    import json
    import resource
    import sys
    # RLIMIT_AS is effective on the initial production Linux target; Darwin's
    # virtual-address accounting is not used as proof of the same memory limit.
    if sys.platform.startswith('linux'):
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))
    text, ok, error = extract_stream(sys.stdin.buffer, sys.argv[1])
    # stdin is a seekable anonymous file, not a socket or browser upload object.
    sys.stdout.write(json.dumps(extraction_facts(text, ok, error)))
