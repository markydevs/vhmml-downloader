#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""vHMML Downloader: a desktop window and a command-line interface.

Start with a platform launcher, or run this script after installing requirements.txt.
Only uses images made available to your own vHMML account. No ID guessing.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import html
import io
import json
import math
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import webbrowser
from urllib.parse import quote, unquote, urlsplit

try:
    import requests
    import pymupdf as fitz
    from PIL import Image
except ImportError:
    print("Use Start-Mac.command, Start-Windows.bat or sh Start-Linux.sh to install dependencies.")
    print("Or: python -m pip install -r requirements.txt")
    raise SystemExit(1)

BASE = "https://www.vhmml.org"
VERSION = "4"
DEFAULT_OUTPUT = Path.home() / "Downloads" / "vHMML Downloads"


class DownloadError(Exception):
    """An error whose text is safe to show without exposing session secrets."""


class SignInRequired(DownloadError):
    pass


class Cancelled(DownloadError):
    pass


def check_cancel(cancel):
    if cancel.is_set():
        raise Cancelled("Stopped. Run the same download again to resume.")


def wait_cancel(cancel, seconds):
    if cancel.wait(seconds):
        check_cancel(cancel)


def text_value(value):
    if isinstance(value, dict):
        value = " ".join(text_value(v) for v in value.values())
    elif isinstance(value, list):
        value = " ".join(text_value(v) for v in value)
    return html.unescape(re.sub(r"<[^>]+>", "", str(value or ""))).strip()


def safe_name(value, fallback="Manuscript"):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text_value(value))
    name = re.sub(r"\s+", "_", name).strip(" ._")[:70].rstrip(". ")
    if not name:
        name = fallback
    if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", name, re.I):
        name = "_" + name
    return name


def https_url(url):
    try:
        p = urlsplit(url)
        _ = p.port
    except ValueError:
        raise DownloadError("This page has an invalid image URL.") from None
    if p.scheme != "https" or not p.hostname or p.username or p.password:
        raise DownloadError("Only HTTPS links without a username or password are supported.")
    return quote(url, safe=":/?&=%+#,;@!$'()*[]~")


def normalize_input(value):
    """Return (kind, canonical URL). Bare numbers intentionally remain ambiguous."""
    value = value.strip().strip('<>"\'')
    if value.startswith(("www.vhmml.org/", "vhmml.org/", "w3id.org/")):
        value = "https://" + value
    try:
        p = urlsplit(value)
        port = p.port
    except ValueError:
        raise DownloadError("Check the address and paste the full vHMML link.") from None
    host = (p.hostname or "").lower()
    path = unquote(p.path).rstrip("/")
    if p.username or p.password or port not in (None, 80, 443):
        raise DownloadError("Paste a normal vHMML Reading Room or IIIF manifest link.")
    if p.scheme not in ("http", "https"):
        raise DownloadError("Paste the whole Reading Room or IIIF manifest link, not just its number.")
    if host == "w3id.org" and path.startswith("/vhmml/"):
        path = path[len("/vhmml"):]
    elif host not in ("vhmml.org", "www.vhmml.org"):
        raise DownloadError("This downloader accepts vHMML links only.")
    if re.fullmatch(r"/readingRoom/view/\d+", path):
        return "record", BASE + path
    if re.fullmatch(r"/image/manifest/\d+", path):
        return "manifest", BASE + path
    raise DownloadError("Use a Reading Room /view/NUMBER or /image/manifest/NUMBER link.")


def parse_inputs(value):
    values = value.split() if isinstance(value, str) else value
    result = []
    for index, item in enumerate(values, 1):
        try:
            pair = normalize_input(item)
        except DownloadError as exc:
            raise DownloadError(f"Link {index}: {exc}") from None
        if pair not in result:
            result.append(pair)
    if not result:
        raise DownloadError("Paste at least one manuscript link first.")
    return result


def imported_headers(value):
    """Accept a Cookie value or copied request headers, without decoding cookie tokens."""
    value = value.strip()
    agent = ""
    if re.search(r"(?im)^\s*cookie\s*:", value):
        lines = value.splitlines()
        cookie_lines = [line.split(":", 1)[1].strip() for line in lines
                        if re.match(r"^\s*cookie\s*:", line, re.I)]
        value = "; ".join(cookie_lines)
        for line in lines:
            if re.match(r"^\s*user-agent\s*:", line, re.I):
                agent = line.split(":", 1)[1].strip()
    if not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise DownloadError("Paste the Cookie request-header value, or the copied request headers. "
                            "Do not paste Set-Cookie response headers or just the session number.")
    # A semicolon inside a quoted value is data; retain quotes and escapes byte-for-byte.
    parts, start, quoted, escaped = [], 0, False, False
    for i, char in enumerate(value):
        if escaped:
            escaped = False
        elif char == "\\" and quoted:
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == ";" and not quoted:
            parts.append(value[start:i].strip())
            start = i + 1
    parts.append(value[start:].strip())
    if quoted:
        raise DownloadError("The pasted Cookie header has an unfinished quote. Copy its complete value again.")
    result = {}
    for part in parts:
        if not part:
            continue
        name, sep, token = part.partition("=")
        if not sep or not re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", name):
            raise DownloadError("The pasted text is not a complete Cookie request header. "
                                "Use Request Headers > Cookie, not Response Headers > Set-Cookie.")
        if name.lower() in ("path", "domain", "expires", "max-age", "samesite"):
            raise DownloadError("That looks like a Set-Cookie response header. Copy Request Headers > Cookie instead.")
        if name in result and result[name] != token:
            raise DownloadError("This request contains two different values for the same cookie. "
                                "Try copying the Cookie header from a fresh Reading Room home-page request.")
        result[name] = token
    if not result:
        raise DownloadError("No Cookie name=value pairs were found in the pasted text.")
    return result, agent


def make_session(cookies=(), raw_cookie="", user_agent=""):
    session = requests.Session()
    session.headers.update({"User-Agent": user_agent or f"vHMML-Downloader/{VERSION} (personal research)",
                            "Referer": BASE + "/"})
    # Never put Cookie in session.headers: that would leak it to external image hosts.
    for c in cookies:
        domain = c.get("domain", "")
        if domain.lstrip(".") not in ("vhmml.org", "www.vhmml.org"):
            continue
        expiry = c.get("expires", -1)
        session.cookies.set(c["name"], c["value"], domain=domain,
                            path=c.get("path", "/"), secure=c.get("secure", True),
                            expires=int(expiry) if expiry and expiry > 0 else None)
    if raw_cookie.strip():
        values, copied_agent = imported_headers(raw_cookie)
        if copied_agent:
            session.headers["User-Agent"] = copied_agent
        for name, token in values.items():
            # This Cookie header came from the canonical www host. Match that host so a
            # later Set-Cookie can replace it instead of creating a second JSESSIONID.
            session.cookies.set(name, token, domain="www.vhmml.org", path="/", secure=True)
    session.vhmml_checks = []
    session.vhmml_login_hint = "Not checked"
    return session


def get_response(session, url, cancel, *, stream=False, timeout=60, headers=None):
    """Bounded retries, including rate limits, without printing response bodies/cookies."""
    url = https_url(url)
    for attempt in range(4):
        check_cancel(cancel)
        try:
            response = session.get(url, timeout=(15, timeout), stream=stream, headers=headers)
        except requests.RequestException:
            if attempt == 3:
                raise DownloadError("The connection failed. Check your internet connection and try again.") from None
            wait_cancel(cancel, 2 ** attempt)
            continue
        if hasattr(session, "vhmml_checks"):
            path = urlsplit(url).path
            category = ("manifest" if "/image/manifest/" in path else "catalog record" if "/readingRoom/view/" in path
                        else "catalog home" if path.rstrip("/") == "/readingRoom" else "image/resource")
            session.vhmml_checks.append(f"{category}: HTTP {response.status_code}")
            session.vhmml_checks = session.vhmml_checks[-12:]
        if response.status_code in (401, 403):
            code = response.status_code
            response.close()
            raise SignInRequired(f"vHMML did not accept this request (HTTP {code}). Your browser may still be signed in. "
                                 "The imported session, account permissions, or the site's request checks may be responsible. "
                                 "Copy diagnostics for a report with no cookie values.")
        if response.status_code == 429 or response.status_code in (500, 502, 503, 504):
            delay = response.headers.get("Retry-After", "")
            delay = min(120, max(1, int(delay))) if delay.isdigit() else 2 ** (attempt + 1)
            response.close()
            if attempt == 3:
                raise DownloadError("The server is busy or limiting downloads. Please try again later.")
            wait_cancel(cancel, delay)
            continue
        if not response.ok:
            code = response.status_code
            response.close()
            raise DownloadError(f"The server returned HTTP {code}. Check the manuscript link and try again.")
        if urlsplit(response.url).scheme != "https":
            response.close()
            raise DownloadError("The server redirected to an insecure link. Download stopped.")
        if re.search(r"/(?:login|signin)(?:/|$)", urlsplit(response.url).path, re.I):
            response.close()
            raise SignInRequired("Your login has expired. Sign in and try again.")
        return response
    raise DownloadError("Request failed.")


def verify_login(session, cancel):
    """Advisory hint only. The actual requested manifest decides whether access works."""
    with get_response(session, BASE + "/readingRoom/", cancel,
                      headers={"Cache-Control": "no-cache", "Pragma": "no-cache"}) as response:
        source = response.text
    # The page can initialize false, then assign true later. Do not read just the
    # first declaration or treat a public/cached home page as proof of image denial.
    values = re.findall(r"\bisAuthenticated\s*=\s*(true|false)\s*;", source)
    logout_link = re.search(r"href\s*=\s*['\"][^'\"]*/(?:logout|signout)(?:[/?'\"])", source, re.I)
    signed_in = bool(logout_link or (values and values[-1] == "true"))
    session.vhmml_login_hint = "Home page reports signed in" if signed_in else "Home page did not confirm login; access not yet tested"
    return signed_in


def import_login_check(session, cancel):
    """Keep a well-formed import even when the optional home-page check is inconclusive."""
    try:
        verify_login(session, cancel)
    except Cancelled:
        raise
    except DownloadError:
        session.vhmml_login_hint = "Home-page check unavailable; access not yet tested"
    return session.vhmml_login_hint


def diagnostic_report(session):
    lines = [f"vHMML Downloader v{VERSION} diagnostic report", f"System: {sys.platform}; Python {sys.version.split()[0]}"]
    if session is None:
        lines.append("No imported session")
    else:
        lines += [f"Cookies loaded: {len(session.cookies)}",
                  "JSESSIONID present: " + ("yes" if any(c.name.upper() == "JSESSIONID" for c in session.cookies) else "no"),
                  "Login check: " + getattr(session, "vhmml_login_hint", "Not checked"),
                  "Requests: " + (", ".join(getattr(session, "vhmml_checks", [])) or "None")]
    lines.append("No cookie values, passwords, account details, or full URLs are included.")
    return "\n".join(lines)


def record_info(source):
    # Current Reading Room pages embed their catalog record as JSON, not executable code.
    match = re.search(r"\bselectedObjectJson\s*=\s*", source)
    if not match:
        return {}
    try:
        value, _ = json.JSONDecoder().raw_decode(source[match.end():])
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def resolve_record(session, url, cancel):
    with get_response(session, url, cancel) as response:
        source = response.text
    info = record_info(source)
    wanted = url.rsplit("/", 1)[1]
    if not info or str(info.get("id")) != wanted:
        raise DownloadError("Could not identify this Reading Room record. Open it in vHMML, "
                            "copy its IIIF Link from the information button, and paste that link instead.")
    if info.get("viewableOnline") is False:
        raise DownloadError(f"{info.get('hmmlProjectNumber', 'This record')} has no online images available.")
    # The site's own template supplies /image/manifest/{{id}} using this record's id.
    # Require that template or an explicit link; never infer IDs from neighboring records.
    pattern = r"/image/manifest/(?:\{\{\s*id\s*\}\}|" + re.escape(wanted) + r")(?!\d)"
    if not re.search(pattern, source):
        raise DownloadError("The Reading Room page format has changed. Paste its IIIF manifest link instead.")
    return BASE + "/image/manifest/" + wanted, info


def as_list(value):
    return value if isinstance(value, list) else [value] if value else []


def image_url(resource):
    if not isinstance(resource, dict):
        raise DownloadError("This page has an unsupported image description.")
    if resource.get("type") == "Choice" or resource.get("@type") == "oa:Choice":
        raise DownloadError("This page offers multiple image choices. It cannot be downloaded reliably by this version.")
    for service in as_list(resource.get("service")):
        if not isinstance(service, dict):
            continue
        sid = service.get("id") or service.get("@id")
        kind = str(service.get("type", "")) + str(service.get("@type", ""))
        context = json.dumps(service.get("@context", "")) + json.dumps(service.get("profile", ""))
        if not sid or "Auth" in kind or "auth/" in context:
            continue
        if "ImageService" not in kind and "image/" not in context and not service.get("profile"):
            continue
        version = 3 if "ImageService3" in kind or "image/3" in context else 2
        quality = "native" if "image/1" in context or "image-api/1" in context else "default"
        size = "max" if version == 3 else "full"
        return https_url(str(sid).rstrip("/") + f"/full/{size}/0/{quality}.jpg")
    direct = resource.get("id") or resource.get("@id")
    if not direct:
        raise DownloadError("This page does not provide a downloadable image.")
    return https_url(str(direct))


@dataclass
class Page:
    number: int
    label: str
    url: str


def manifest_pages(manifest):
    try:
        return _manifest_pages(manifest)
    except (AttributeError, TypeError, IndexError, KeyError):
        raise DownloadError("The manifest has an incomplete page description. Check the viewer’s IIIF link.") from None


def _manifest_pages(manifest):
    sequences = manifest.get("sequences") or []
    if sequences:
        canvases = sequences[0].get("canvases", [])
        v2 = True
    else:
        canvases = manifest.get("items", [])
        v2 = False
    if not canvases:
        raise DownloadError("This link has no manuscript pages. It may be a collection or metadata-only record.")
    pages = []
    for i, canvas in enumerate(canvases, 1):
        if v2:
            resources = [a.get("resource") for a in canvas.get("images", [])]
        else:
            resources = []
            for annotation_page in canvas.get("items", []):
                if "items" not in annotation_page:
                    raise DownloadError("This manifest uses linked annotation pages, which this version does not support.")
                for annotation in annotation_page.get("items", []):
                    if "painting" in as_list(annotation.get("motivation")):
                        resources.extend(as_list(annotation.get("body")))
        if len(resources) != 1:
            raise DownloadError(f"Page {i} has {len(resources)} image layers. "
                                "This version supports one complete image per page; no partial PDF was created.")
        pages.append(Page(i, text_value(canvas.get("label")) or f"Page {i}", image_url(resources[0])))
    return pages


@dataclass
class Manuscript:
    source: str
    url: str
    title: str
    manifest: dict
    pages: list[Page]

    @property
    def folder_name(self):
        identifier = self.url.rsplit("/", 1)[-1]
        return safe_name(self.title) + "__" + identifier


def inspect_manuscript(session, kind, url, cancel):
    source = url
    info = {}
    if kind == "record":
        url, info = resolve_record(session, url, cancel)
    with get_response(session, url, cancel) as response:
        try:
            manifest = response.json()
        except ValueError:
            raise SignInRequired("The manifest returned a web page instead of image information. "
                                 "Sign in and try again, or paste the IIIF Link from the viewer.") from None
    if not isinstance(manifest, dict):
        raise DownloadError("This link did not return a manuscript manifest.")
    label = text_value(manifest.get("label"))
    project = text_value(info.get("hmmlProjectNumber"))
    # Cross-check catalog identity when available. Require separate word/number tokens.
    if project:
        metadata = " ".join(text_value(m.get("value")) for m in as_list(manifest.get("metadata"))
                            if isinstance(m, dict))
        tokenized = re.sub(r"[\W_]+", " ", label + " " + metadata).casefold().split()
        tokens = re.sub(r"[\W_]+", " ", project).casefold().split()
        if not all(t in tokenized for t in tokens):
            raise DownloadError(f"The manifest does not identify {project}. "
                                "Download stopped to avoid saving a different manuscript. Paste its IIIF Link instead.")
    return Manuscript(source, url, project or label or "Manuscript", manifest, manifest_pages(manifest))


def atomic_json(path, value):
    temp = path.with_name(path.name + ".part")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def valid_image(path):
    try:
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            image.load()
            return image.width > 0 and image.height > 0
    except (OSError, ValueError, Image.DecompressionBombError, SyntaxError):
        return False


def fetch_image(session, page, path, cancel):
    partial = path.with_name(path.name + ".part")
    try:
        for attempt in range(3):
            check_cancel(cancel)
            try:
                with get_response(session, page.url, cancel, stream=True, timeout=60) as response:
                    content_type = response.headers.get("Content-Type", "").lower()
                    if "html" in content_type or "json" in content_type:
                        raise SignInRequired("The image server returned a sign-in or error page. "
                                             "Sign in again, import the refreshed session, and retry your links.")
                    expected_size = response.headers.get("Content-Length", "")
                    with partial.open("wb") as file:
                        for chunk in response.iter_content(256 * 1024):
                            check_cancel(cancel)
                            if chunk:
                                file.write(chunk)
                    # Length is only comparable when requests has not decompressed the response.
                    if expected_size.isdigit() and not response.headers.get("Content-Encoding"):
                        if partial.stat().st_size != int(expected_size):
                            raise ValueError("Incomplete image")
                if not valid_image(partial):
                    raise ValueError("Invalid image")
                os.replace(partial, path)
                return
            except (requests.RequestException, ValueError):
                if attempt == 2:
                    raise DownloadError(f"Page {page.number} was incomplete or unreadable. "
                                        "Try again to resume; completed pages are kept.") from None
                wait_cancel(cancel, 2 ** attempt)
    finally:
        partial.unlink(missing_ok=True)


def make_pdf(paths, output, title, cancel, log):
    temp = output.with_name(output.stem + ".part.pdf")
    try:
        with fitz.open() as pdf:
            for i, path in enumerate(paths, 1):
                check_cancel(cancel)
                try:
                    with fitz.open(path) as image:
                        data = image.convert_to_pdf()
                except (fitz.FileDataError, ValueError):
                    # Some direct resources (notably WebP) need a lossless format conversion.
                    # Pixel dimensions are kept; normal JPEGs use the direct path above.
                    buffer = io.BytesIO()
                    with Image.open(path) as image:
                        image.convert("RGB").save(buffer, format="PNG")
                    with fitz.open("png", buffer.getvalue()) as image:
                        data = image.convert_to_pdf()
                with fitz.open("pdf", data) as page_pdf:
                    pdf.insert_pdf(page_pdf)
                if i % 25 == 0 or i == len(paths):
                    log(f"Building PDF: {i}/{len(paths)} pages")
            pdf.set_metadata({"title": title, "creator": "vHMML Downloader"})
            pdf.save(temp, garbage=3, deflate=True)
        check_cancel(cancel)
        with fitz.open(temp) as check:
            if check.page_count != len(paths):
                raise DownloadError("The PDF page count did not match. Images have been kept.")
        os.replace(temp, output)
    finally:
        temp.unlink(missing_ok=True)


def download_manuscript(session, manuscript, output, cancel, log=print,
                        progress=lambda a, b: None, images_only=False, delay=0.5):
    check_cancel(cancel)
    folder = output / manuscript.folder_name
    images = folder / "images"
    images.mkdir(parents=True, exist_ok=True)
    state_file = folder / "download-state.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict) or not isinstance(state.get("pages"), dict):
        state = {}
    if state.get("manifest") != manuscript.url:
        state = {"manifest": manuscript.url, "pages": {}}
    atomic_json(folder / "manifest.json", manuscript.manifest)
    atomic_json(folder / "source.json", {"reading_room_or_manifest": manuscript.source,
                                       "manifest": manuscript.url, "title": manuscript.title})
    paths, hashes = [], []
    for page in manuscript.pages:
        check_cancel(cancel)
        # Sequence prefix preserves order and prevents duplicate labels overwriting each other.
        # .image is intentional: IIIF's direct resource can be JPEG, PNG, TIFF, or JP2.
        # The downloaded format is identified from its bytes; the extension is fixed below.
        key = f"{page.number:06d}"
        entry = state["pages"].get(key, {})
        if not isinstance(entry, dict):
            entry = {}
        filename = entry.get("file", "")
        valid_name = (isinstance(filename, str) and filename.startswith(key + "_")
                      and "\x00" not in filename and Path(filename).name == filename)
        path = images / filename if valid_name else images / (key + ".image")
        reusable = (valid_name and entry.get("url") == page.url and path.is_file()
                    and entry.get("sha256") == digest(path) and valid_image(path))
        if reusable:
            log(f"{manuscript.title}: {page.number}/{len(manuscript.pages)} — already saved")
        else:
            log(f"{manuscript.title}: {page.number}/{len(manuscript.pages)} — downloading {page.label}")
            path = images / (key + ".image")
            fetch_image(session, page, path, cancel)
            with Image.open(path) as image:
                extension = {"JPEG": ".jpg", "PNG": ".png", "TIFF": ".tif", "JPEG2000": ".jp2",
                             "WEBP": ".webp", "GIF": ".gif", "BMP": ".bmp"}.get(image.format, ".image")
            named = images / (key + "_" + safe_name(Path(page.label).stem, "page") + extension)
            if named != path:
                os.replace(path, named)
            path = named
            state["pages"][key] = {"url": page.url, "file": path.name, "sha256": digest(path)}
            atomic_json(state_file, state)
        paths.append(path)
        hashes.append(state["pages"][key]["sha256"])
        progress(page.number, len(manuscript.pages))
        if not reusable:
            wait_cancel(cancel, delay)
    check_cancel(cancel)
    if not images_only:
        pdf = folder / (safe_name(manuscript.title) + ".pdf")
        previous = state.get("pdf")
        if (isinstance(previous, dict) and previous.get("images") == hashes
                and previous.get("title") == manuscript.title and pdf.is_file()
                and previous.get("sha256") == digest(pdf)):
            log(f"{manuscript.title}: verified existing PDF")
        else:
            log(f"{manuscript.title}: creating PDF…")
            make_pdf(paths, pdf, manuscript.title, cancel, log)
            state["pdf"] = {"title": manuscript.title, "images": hashes, "sha256": digest(pdf)}
            atomic_json(state_file, state)
    log(f"Saved: {folder}")
    return folder


def browser_login(start_url, finish, cancel, log, ready=lambda: None):
    """Run entirely on one worker thread; the GUI communicates using Events."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise DownloadError("Browser sign-in needs Playwright. Open the platform launcher to install it.") from None
    with sync_playwright() as playwright:
        browser = None
        # Reuse an installed browser binary, with an isolated session and no existing profile access.
        for channel in ("chrome", "msedge", None):
            check_cancel(cancel)
            try:
                browser = playwright.chromium.launch(headless=False, **({"channel": channel} if channel else {}))
                break
            except Exception:
                pass
        if browser is None:
            log("Installing the sign-in browser for first use. This may take a few minutes...")
            process = subprocess.Popen([sys.executable, "-m", "playwright", "install", "chromium"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            while process.poll() is None:
                if cancel.wait(0.2):
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    check_cancel(cancel)
            if process.returncode:
                raise DownloadError("The sign-in browser could not be installed. Check your internet connection. "
                                    "On Linux, Playwright may also need system browser libraries.")
            check_cancel(cancel)
            try:
                browser = playwright.chromium.launch(headless=False)
            except Exception:
                raise DownloadError("The sign-in browser could not open. Try the advanced cookie option, "
                                    "or install the Playwright browser system dependencies on Linux.") from None
        try:
            context = browser.new_context()
            page = context.new_page()
            try:
                page.goto(start_url, wait_until="domcontentloaded", timeout=60000)
            except Exception:
                log("The page is still loading. You can navigate in the browser yourself.")
            log("In the opened browser: sign in to vHMML. No manuscript viewer is needed. "
                "Then return here and choose 'Use this login'. Keep the browser open until then.")
            ready()
            while not finish.is_set():
                check_cancel(cancel)
                if not browser.is_connected() or not context.pages:
                    raise DownloadError("The sign-in browser was closed before the login was copied. Please try again.")
                # Pump Playwright events, including page-close/disconnect events.
                try:
                    context.pages[0].wait_for_timeout(200)
                except Exception:
                    raise DownloadError("The sign-in browser closed. Please try again.") from None
            check_cancel(cancel)
            cookies = [c for c in context.cookies()
                       if c.get("domain", "").lstrip(".") in ("vhmml.org", "www.vhmml.org")]
            if not cookies:
                raise DownloadError("No vHMML session was found. Sign in to vHMML before continuing; no viewer is needed.")
            user_agent = context.pages[0].evaluate("navigator.userAgent")
            return cookies, user_agent
        finally:
            browser.close()


def open_folder(folder):
    folder.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(folder))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


def run_gui(initial_urls=(), output=DEFAULT_OUTPUT):
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, simpledialog, ttk
        from tkinter.scrolledtext import ScrolledText
    except ImportError:
        raise DownloadError("The window needs Tkinter. Install Python with Tcl/Tk from python.org, "
                            "or run with --cli and a manuscript link.") from None

    class App:
        def __init__(self, root):
            self.root = root
            self.events = queue.Queue()
            self.cancel = threading.Event()
            self.finish_login = threading.Event()
            self.http_session = None
            self.manuscripts = []
            self.checked_input = ""
            self.busy = False
            self.closing = False
            self.auth_visible = False
            self.details_window = None
            self.history = []
            root.title("vHMML Downloader")
            root.geometry("790x560")
            root.minsize(630, 475)
            root.protocol("WM_DELETE_WINDOW", self.close)
            root.columnconfigure(0, weight=1)
            root.rowconfigure(0, weight=1)
            panel = ttk.Frame(root, padding=16)
            panel.grid(sticky="nsew")
            panel.columnconfigure(0, weight=1)
            panel.rowconfigure(4, weight=1)

            header = ttk.Frame(panel)
            header.grid(row=0, sticky="ew", pady=(0, 8))
            ttk.Label(header, text="Manuscript links", font="TkHeadingFont").pack(side="left")
            self.auth_button = ttk.Button(header, text="Sign in", command=self.toggle_auth)
            self.auth_button.pack(side="right")
            self.auth = ttk.Frame(panel)
            self.auth.grid(row=1, sticky="ew", pady=(0, 8))
            self.browser_button = ttk.Button(self.auth, text="Separate browser", command=self.login)
            self.browser_button.pack(side="left")
            self.login_button = ttk.Button(self.auth, text="Open Reading Room", command=self.normal_login)
            self.login_button.pack(side="left", padx=4)
            self.finish_button = ttk.Button(self.auth, text="Import login", command=self.paste_cookie)
            self.finish_button.pack(side="left")
            self.logout_button = ttk.Button(self.auth, text="Sign out", command=self.logout)
            self.auth.grid_remove()

            link_box = ttk.Frame(panel, borderwidth=1, relief="solid", padding=3)
            link_box.grid(row=2, sticky="ew")
            self.links = tk.Text(link_box, height=3, width=42, wrap="word", font="TkTextFont", undo=True,
                                 borderwidth=0, highlightthickness=1, padx=4, pady=2)
            scroll = ttk.Scrollbar(link_box, orient="vertical", command=self.links.yview)
            scroll.pack(side="right", fill="y")
            self.links.configure(yscrollcommand=scroll.set)
            self.links.pack(fill="x", expand=True)
            self.links.insert("1.0", "\n".join(initial_urls))
            self.links.edit_modified(False)
            self.links.bind("<<Modified>>", self.input_changed)
            actions = ttk.Frame(panel)
            actions.grid(row=3, sticky="ew", pady=(6, 12))
            self.paste_button = ttk.Button(actions, text="Paste & preview", command=self.paste_links)
            self.paste_button.pack(side="left")
            self.clear_button = ttk.Button(actions, text="Clear", command=self.clear_links)
            self.clear_button.pack(side="left", padx=4)
            self.preview_button = ttk.Button(actions, text="Preview", command=self.preview)
            self.preview_button.pack(side="right")
            shortcut = "Command" if sys.platform == "darwin" else "Control"
            self.links.bind(f"<{shortcut}-Return>", self.preview_shortcut)

            table_frame = ttk.Frame(panel)
            table_frame.grid(row=4, sticky="nsew")
            table_frame.columnconfigure(0, weight=1)
            table_frame.rowconfigure(0, weight=1)
            self.table = ttk.Treeview(table_frame, columns=("name", "pages", "state"),
                                      show="headings", height=4, selectmode="none")
            for key, label, width in [("name", "Manuscript", 290), ("pages", "Pages", 80), ("state", "Status", 185)]:
                anchor = "center" if key == "pages" else "w"
                self.table.heading(key, text=label, anchor=anchor)
                self.table.column(key, width=width, minwidth=55, anchor=anchor, stretch=key != "pages")
            self.table.grid(row=0, column=0, sticky="nsew")
            bar = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
            bar.grid(row=0, column=1, sticky="ns")
            self.table.configure(yscrollcommand=bar.set)

            location = ttk.Frame(panel)
            location.grid(row=5, sticky="ew", pady=(12, 8))
            location.columnconfigure(1, weight=1)
            ttk.Label(location, text="Save to").grid(row=0, column=0, padx=(0, 8))
            self.output = tk.StringVar(value=str(output))
            self.output_entry = ttk.Entry(location, textvariable=self.output)
            self.output_entry.grid(row=0, column=1, sticky="ew")
            self.browse_button = ttk.Button(location, text="Browse…", command=self.browse)
            self.browse_button.grid(row=0, column=2, padx=(8, 0))
            self.open_button = ttk.Button(location, text="Open folder", command=self.reveal)
            self.open_button.grid(row=0, column=3, padx=(4, 0))

            self.progress = ttk.Progressbar(panel, mode="determinate")
            self.progress.grid(row=6, sticky="ew", pady=4)
            self.status = tk.StringVar(value="Paste Reading Room or IIIF links, one per line. Sign in only if required.")
            self.status_label = ttk.Label(panel, textvariable=self.status, wraplength=570)
            self.status_label.grid(row=7, sticky="ew", pady=(3, 10))
            panel.bind("<Configure>", lambda e: self.status_label.configure(wraplength=max(320, e.width - 40)))
            controls = ttk.Frame(panel)
            controls.grid(row=8, sticky="ew")
            self.images_only = tk.BooleanVar(value=False)
            self.images_check = ttk.Checkbutton(controls, text="Images only", variable=self.images_only)
            self.images_check.pack(side="left")
            ttk.Button(controls, text="Details", command=self.show_details).pack(side="left", padx=8)
            self.download_button = ttk.Button(controls, text="Download", command=self.download, state="disabled")
            self.download_button.pack(side="right")
            self.stop_button = ttk.Button(controls, text="Stop", command=self.stop, state="disabled")
            self.stop_button.pack(side="right", padx=6)
            self.links.focus_set()
            root.after(100, self.poll)

        def toggle_auth(self):
            self.auth_visible = not self.auth_visible
            if self.auth_visible:
                self.auth.grid()
                self.status.set("Sign in using a separate browser, or open the Reading Room in your browser and import your login.")
            else:
                self.auth.grid_remove()
                self.status.set("Choose Preview to check your links.")
            self.auth_button.configure(text="Hide sign-in" if self.auth_visible else
                                       "Session options" if self.http_session is not None and self.http_session.cookies else "Sign in")

        def logout(self):
            if self.http_session is not None:
                self.http_session.close()
            self.http_session = make_session()
            self.logout_button.pack_forget()
            self.reset_preview()
            self.toggle_auth()
            self.status.set("Session cleared from this app. Your browser is unchanged.")

        def stop(self):
            self.cancel.set()
            self.stop_button.configure(state="disabled")
            self.status.set("Stopping after the current request…")

        def reset_preview(self):
            self.manuscripts = []
            self.checked_input = ""
            self.table.delete(*self.table.get_children())
            self.download_button.configure(state="disabled")
            self.progress["value"] = 0

        def input_changed(self, event):
            if self.links.edit_modified():
                self.links.edit_modified(False)
                if self.checked_input and self.links.get("1.0", "end").strip() != self.checked_input:
                    self.reset_preview()
                    self.status.set("Links changed. Preview again before downloading.")

        def clear_links(self):
            self.links.delete("1.0", "end")
            self.reset_preview()
            self.links.focus_set()
            self.status.set("Paste a Reading Room or IIIF manifest link.")

        def paste_links(self):
            try:
                value = self.root.clipboard_get().strip()
                parse_inputs(value)
            except (tk.TclError, DownloadError):
                self.status.set("Copy a full Reading Room or vHMML IIIF link first.")
                return
            current = self.links.get("1.0", "end").strip()
            if current:
                self.links.insert("end", "\n")
            self.links.insert("end", value)
            self.links.see("end")
            self.preview()

        def preview_shortcut(self, event):
            if not self.busy:
                self.preview()
            return "break"

        def show_details(self):
            if self.details_window is not None and self.details_window.winfo_exists():
                self.details_window.lift()
                return
            window = self.details_window = tk.Toplevel(self.root)
            window.title("Download details")
            window.geometry("660x340")
            ttk.Button(window, text="Copy diagnostics", command=self.copy_diagnostics).pack(side="bottom", anchor="e", padx=10, pady=8)
            self.log_area = ScrolledText(window, wrap="word", font="TkTextFont")
            self.log_area.pack(fill="both", expand=True, padx=10, pady=(10, 0))
            self.log_area.insert("end", "\n".join(self.history) + ("\n" if self.history else ""))
            self.log_area.see("end")
            self.log_area.configure(state="disabled")

        def log(self, message):
            self.events.put(("log", message))

        def append_log(self, message):
            self.history.append(message)
            if self.details_window is None or not self.details_window.winfo_exists():
                return
            self.log_area.configure(state="normal")
            self.log_area.insert("end", message + "\n")
            self.log_area.see("end")
            self.log_area.configure(state="disabled")

        def set_busy(self, busy):
            self.busy = busy
            state = "disabled" if busy else "normal"
            for widget in (self.auth_button, self.login_button, self.browser_button, self.logout_button,
                           self.paste_button, self.clear_button, self.preview_button, self.browse_button,
                           self.images_check, self.output_entry, self.links):
                widget.configure(state=state)
            self.download_button.configure(state="normal" if self.manuscripts and not busy else "disabled")
            self.stop_button.configure(state="normal" if busy else "disabled")
            self.finish_button.configure(state=state, text="Import login", command=self.paste_cookie)
            if busy:
                self.cancel.clear()
                self.progress["value"] = 0

        def launch(self, function):
            self.set_busy(True)
            def worker():
                try:
                    function()
                except Cancelled as exc:
                    self.events.put(("error", str(exc), False))
                except SignInRequired as exc:
                    self.events.put(("auth-needed", str(exc)))
                except DownloadError as exc:
                    if self.http_session is not None:
                        self.log(diagnostic_report(self.http_session))
                    self.events.put(("error", str(exc), True))
                except OSError:
                    self.events.put(("error", "Could not read or write a file. Check free disk space and folder permissions.", True))
                except Exception as exc:
                    self.events.put(("error", f"An unexpected {type(exc).__name__} occurred. Your completed images are kept. "
                                     "Try again, or report the error type along with the manuscript link.", True))
                finally:
                    self.events.put(("idle",))
            threading.Thread(target=worker, daemon=True).start()

        def session(self):
            # Retain cookies refreshed by the server across preview, download, and new batches.
            # Workers run sequentially; this session is never used concurrently.
            if self.http_session is None:
                self.http_session = make_session(raw_cookie=os.environ.get("VHMML_COOKIE", os.environ.get("VHMM_COOKIE", "")))
            return self.http_session

        def install_session(self, session):
            if self.http_session is not None:
                self.http_session.close()
            self.http_session = session
            self.reset_preview()
            self.logout_button.pack(side="right")
            if self.auth_visible:
                self.toggle_auth()

        def destination(self):
            value = self.output.get().strip()
            try:
                if value and "\x00" not in value:
                    folder = Path(value).expanduser().resolve()
                    if not folder.exists() or folder.is_dir():
                        return folder
            except (OSError, ValueError, RuntimeError):
                pass
            messagebox.showerror("Choose a folder", "Choose a valid folder for your downloads.")
            return None

        def browse(self):
            selected = filedialog.askdirectory(initialdir=str(Path.home()), title="Choose a save folder")
            if selected:
                self.output.set(selected)

        def reveal(self):
            try:
                folder = self.destination()
                if folder is not None:
                    open_folder(folder)
            except OSError:
                messagebox.showerror("Could not open folder", "Choose a valid save folder first.")

        def copy_diagnostics(self):
            self.root.clipboard_clear()
            self.root.clipboard_append(diagnostic_report(self.http_session))
            self.status.set("Copied diagnostics. The report contains no cookie values, passwords, or full URLs.")

        def paste_cookie(self):
            value = simpledialog.askstring("Import your normal browser login",
                "Sign in to the Reading Room in your usual browser.\n\n"
                "1. Open Developer Tools and select Network.\n"
                "2. Refresh the Reading Room home page.\n"
                "3. Select the readingRoom/ document, then Request Headers.\n"
                "4. Copy the Cookie value and paste it below.\n\n"
                "The app keeps this login in memory. Never share it.",
                show="*", parent=self.root)
            if value:
                try:
                    candidate = make_session(raw_cookie=value)
                except DownloadError as exc:
                    messagebox.showerror("Cookie not recognized", str(exc))
                    return
                self.status.set("Checking your login on the Reading Room home page…")
                def work():
                    try:
                        import_login_check(candidate, self.cancel)
                    except BaseException:
                        candidate.close()
                        raise
                    self.events.put(("session", candidate))
                self.launch(work)

        def normal_login(self):
            url = BASE + "/readingRoom/"
            try:
                opened = webbrowser.open(url, new=2)
            except webbrowser.Error:
                opened = False
            if not opened:
                messagebox.showinfo("Open your browser", "Open this link in your normal browser:\n\n" + url)
            self.status.set("Sign in on the Reading Room home page, then choose Import login.")

        def login(self):
            self.append_log("If browser verification fails, click Stop, then Open Reading Room and Import login.")
            start_url = BASE + "/readingRoom/"
            self.finish_login.clear()
            self.status.set("Opening a separate browser. If verification fails, click Stop and use Open Reading Room.")
            def work():
                cookies, agent = browser_login(start_url, self.finish_login, self.cancel, self.log,
                                               ready=lambda: self.events.put(("login-ready",)))
                candidate = make_session(cookies, user_agent=agent)
                try:
                    import_login_check(candidate, self.cancel)
                except BaseException:
                    candidate.close()
                    raise
                self.events.put(("session", candidate))
            self.launch(work)

        def preview(self):
            source = self.links.get("1.0", "end").strip()
            try:
                inputs = parse_inputs(source)
            except (DownloadError, ValueError) as exc:
                messagebox.showerror("Check the links", str(exc))
                return
            self.reset_preview()
            self.status.set("Reading manuscript information…")
            def work():
                found = []
                failed = 0
                session = self.session()
                for kind, url in inputs:
                    check_cancel(self.cancel)
                    try:
                        manuscript = inspect_manuscript(session, kind, url, self.cancel)
                        if manuscript.url not in [m.url for m in found]:
                            found.append(manuscript)
                            self.log(f"Preview: {manuscript.title} — {len(manuscript.pages)} pages")
                    except (SignInRequired, Cancelled):
                        raise
                    except DownloadError as exc:
                        failed += 1
                        self.log(f"Could not preview {url}: {exc}")
                self.events.put(("preview", found, source, failed))
            self.launch(work)

        def download(self):
            if self.links.get("1.0", "end").strip() != self.checked_input:
                messagebox.showinfo("Preview the new links", "The links have changed. Choose Preview again first.")
                return
            output = self.destination()
            if output is None:
                return
            images_only = self.images_only.get()
            manuscripts = list(self.manuscripts)
            for row in self.table.get_children():
                self.table.set(row, "state", "Waiting")
            self.status.set("Downloading…")
            def work():
                saved = 0
                failed = 0
                session = self.session()
                for index, manuscript in enumerate(manuscripts):
                    check_cancel(self.cancel)
                    self.events.put(("row", index, "Downloading"))
                    try:
                        download_manuscript(session, manuscript, output, self.cancel, self.log,
                                            lambda a, b: self.events.put(("progress", a, b)), images_only)
                        saved += 1
                        self.events.put(("row", index, "Saved"))
                    except (Cancelled, SignInRequired):
                        self.events.put(("row", index, "Stopped"))
                        raise
                    except DownloadError as exc:
                        failed += 1
                        self.events.put(("row", index, "Failed"))
                        self.log(f"{manuscript.title}: {exc}")
                    except Exception:
                        self.events.put(("row", index, "Failed"))
                        raise
                self.events.put(("complete", saved, failed, str(output.resolve())))
            self.launch(work)

        def poll(self):
            while True:
                try:
                    event = self.events.get_nowait()
                except queue.Empty:
                    break
                kind, *data = event
                if kind == "log":
                    self.append_log(data[0])
                elif kind == "login-ready":
                    self.finish_button.configure(state="normal", text="Use this login", command=self.finish_login.set)
                    self.status.set("Sign in to vHMML, then choose Use this login. No manuscript viewer is needed.")
                elif kind == "session":
                    self.install_session(*data)
                    self.status.set("Login imported. Preview your links to check access.")
                    self.append_log(getattr(self.http_session, "vhmml_login_hint", "Login not checked"))
                elif kind == "preview":
                    self.manuscripts, self.checked_input, failed = data
                    for index, manuscript in enumerate(self.manuscripts):
                        self.table.insert("", "end", iid=str(index), values=(manuscript.title, len(manuscript.pages), "Ready"))
                    count = len(self.manuscripts)
                    pages = sum(len(m.pages) for m in self.manuscripts)
                    summary = f"{count} manuscript{'s' if count != 1 else ''} · {pages} page{'s' if pages != 1 else ''}"
                    if failed:
                        summary += f". {failed} failed to preview. See Details."
                        self.show_details()
                    self.status.set(summary)
                elif kind == "row":
                    index, label = data
                    self.table.set(str(index), "state", label)
                    self.table.see(str(index))
                    if label == "Downloading":
                        self.current_index = index
                        self.progress["value"] = 0
                        self.status.set(f"Downloading {self.manuscripts[index].title}…")
                elif kind == "progress":
                    self.progress["maximum"] = data[1]
                    self.progress["value"] = data[0]
                    manuscript = self.manuscripts[self.current_index]
                    self.status.set(f"{manuscript.title} · {data[0]} of {data[1]} pages saved")
                    if data[0] == data[1] and not self.images_only.get():
                        self.table.set(str(self.current_index), "state", "Preparing PDF")
                        self.status.set(f"Preparing PDF for {manuscript.title}…")
                elif kind == "complete":
                    saved, failed, folder = data
                    text = f"Saved {saved} manuscript{'s' if saved != 1 else ''}."
                    if failed:
                        text += f" {failed} failed. See Details."
                        self.show_details()
                    self.status.set(text)
                    self.append_log(f"{text} Folder: {folder}")
                elif kind == "auth-needed":
                    self.append_log(data[0])
                    if not self.auth_visible:
                        self.toggle_auth()
                    self.status.set("Access denied. Check your vHMML login and permissions, then try again. See Details.")
                elif kind == "error":
                    self.status.set("Check Details for the error." if data[1] else data[0])
                    self.append_log(data[0])
                    if data[1] and not self.closing:
                        messagebox.showerror("Download needs attention", data[0])
                elif kind == "idle":
                    for row in self.table.get_children():
                        if self.table.set(row, "state") == "Waiting":
                            self.table.set(row, "state", "Ready")
                    self.set_busy(False)
            self.root.after(100, self.poll)

        def close(self):
            if self.busy:
                self.closing = True
                self.cancel.set()
                self.status.set("Stopping safely… The window will close when the current operation stops.")
                self.close_when_idle()
            else:
                if self.http_session is not None:
                    self.http_session.close()
                self.root.destroy()

        def close_when_idle(self):
            if self.busy:
                self.root.after(200, self.close_when_idle)
            else:
                if self.http_session is not None:
                    self.http_session.close()
                self.root.destroy()

    try:
        root = tk.Tk()
    except tk.TclError:
        raise DownloadError("A desktop display could not be opened. Run with --cli on this computer, "
                            "or use the launcher in a desktop session.") from None
    App(root)
    root.mainloop()


def cli(args):
    cancel = threading.Event()
    cookies, user_agent = [], ""
    if args.browser_login:
        finish = threading.Event()
        def ready():
            def prompt():
                try:
                    input("After signing in to vHMML (no manuscript viewer needed), press Enter here: ")
                    finish.set()
                except EOFError:
                    cancel.set()
            threading.Thread(target=prompt, daemon=True).start()
        cookies, user_agent = browser_login(BASE + "/readingRoom/", finish, cancel, print, ready)
    raw_cookie = "" if args.browser_login else os.environ.get("VHMML_COOKIE", os.environ.get("VHMM_COOKIE", ""))
    if args.ask_cookie:
        from getpass import getpass
        raw_cookie = getpass("Paste the Cookie header value (hidden): ")
    failed = 0
    seen = set()
    with make_session(cookies, raw_cookie, user_agent) as session:
        if args.browser_login or args.ask_cookie:
            print(import_login_check(session, cancel))
        for kind, url in parse_inputs(args.urls):
            try:
                manuscript = inspect_manuscript(session, kind, url, cancel)
                if manuscript.url in seen:
                    continue
                seen.add(manuscript.url)
                print(f"\n{manuscript.title}: {len(manuscript.pages)} pages\nManifest: {manuscript.url}")
                if not args.list:
                    download_manuscript(session, manuscript, args.output.expanduser(), cancel,
                                        images_only=args.images_only, delay=args.delay)
            except SignInRequired:
                print(diagnostic_report(session), file=sys.stderr)
                raise
            except DownloadError as exc:
                failed += 1
                print(f"Could not finish {url}: {exc}", file=sys.stderr)
    if failed:
        print(f"{failed} manuscript(s) failed. Completed images are kept; rerun to resume.", file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Download vHMML manuscripts. Opens a window by default.")
    parser.add_argument("urls", nargs="*", help="Reading Room or IIIF manifest links")
    parser.add_argument("--cli", action="store_true", help="Use the terminal instead of the window")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Save folder")
    parser.add_argument("--images-only", action="store_true", help="Skip PDF creation (CLI)")
    parser.add_argument("--list", action="store_true", help="Preview titles and page counts without saving (CLI)")
    login = parser.add_mutually_exclusive_group()
    login.add_argument("--browser-login", action="store_true", help="Sign in in a separate browser (CLI)")
    login.add_argument("--ask-cookie", action="store_true", help="Prompt for a hidden cookie value (CLI)")
    parser.add_argument("--delay", type=float, default=0.5, help="Seconds between images; minimum 0.25 (CLI)")
    args = parser.parse_args(argv)
    if not math.isfinite(args.delay) or args.delay < 0.25:
        parser.error("--delay must be at least 0.25 seconds")
    if args.cli:
        if not args.urls:
            parser.error("With --cli, include at least one Reading Room or manifest link.")
        return cli(args)
    if any((args.images_only, args.list, args.browser_login, args.ask_cookie)):
        parser.error("These options require --cli. The window has its own sign-in and download controls.")
    run_gui(args.urls, args.output)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nStopped. Run the same download again to resume.", file=sys.stderr)
        raise SystemExit(130)
    except DownloadError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
    except OSError:
        print("Could not read or write a file. Check free disk space and folder permissions.", file=sys.stderr)
        raise SystemExit(1)
