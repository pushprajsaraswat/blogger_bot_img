#!/usr/bin/env python3
"""Local Android share receiver for blogger_bot_img artwork. Loopback-only.

Pipeline
--------
ChatGPT (Android) -> Android share sheet -> installed PWA -> POST /share
                                                -> private inbox (unique ID, never overwrites)
Hermes / user     -> web UI or /api/*     -> POST /api/publish
                                                -> validate request/category/count/signature/size
                                                -> run discovery_validate.py
                                                -> git add/commit/push
                                                -> delete inbox copy ONLY after push succeeds

Auth
----
Sensitive endpoints require Authorization: Bearer ***
The secret is never embedded in URLs, the manifest, HTML pages, or logs.
"""
import hashlib
import html
import json
import os
import re
import secrets
import struct
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated, Optional

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response

ROOT = Path(os.environ.get("BLOGGER_BOT_REPO", str(Path.home() / "blogger_bot_img"))).resolve()
BRANCH = os.environ.get("GIT_BRANCH", "main")
MAX_BYTES = int(os.environ.get("MAX_IMAGE_BYTES", str(15 * 1024 * 1024)))
INBOX = Path(os.environ.get("IMAGE_INBOX", str(Path.home() / ".blogger-image-inbox"))).resolve()
CONFIG_DIR = Path(os.environ.get("BLOGGER_IMAGE_CONFIG",
                                 str(Path.home() / ".config" / "blogger-image-inbox"))).resolve()
SECRET_FILE = CONFIG_DIR / "secret"
SHARE_SECRET = os.environ.get("SHARE_SECRET", "")
if not SHARE_SECRET and SECRET_FILE.is_file():
    SHARE_SECRET = SECRET_FILE.read_text(encoding="utf-8").strip()
PORT = int(os.environ.get("PORT", "8765"))
HOST = "127.0.0.1"
GIT_USER_NAME = os.environ.get("GIT_USER_NAME", "Blogger Bot Image Publisher")
GIT_USER_EMAIL = os.environ.get("GIT_USER_EMAIL", "blogger-bot-img@localhost.local")
MAX_INBOX_FILES = 200

app = FastAPI(title="Blogger Artwork Inbox", docs_url=None, redoc_url=None)

INBOX.mkdir(parents=True, exist_ok=True)
os.chmod(INBOX, 0o700)
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
os.chmod(CONFIG_DIR, 0o700)

STATE_FILE = CONFIG_DIR / "publish-state.json"
_publish_state = {}
if STATE_FILE.is_file():
    try:
        _publish_state = json.loads(STATE_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        _publish_state = {}


def _save_state() -> None:
    try:
        STATE_FILE.write_text(json.dumps(_publish_state, indent=2), encoding="utf-8")
        os.chmod(STATE_FILE, 0o600)
    except OSError:
        pass


def git(*args, timeout: int = 300) -> str:
    """Run a git command inside the repo with a fixed local identity."""
    cmd = ["git", "-C", str(ROOT),
           "-c", f"user.name={GIT_USER_NAME}",
           "-c", f"user.email={GIT_USER_EMAIL}",
           *args]
    p = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError((p.stderr or p.stdout or "git failed").strip())
    return p.stdout.strip()


def require_secret(authorization: Optional[str] = None) -> None:
    """Bearer-auth check for sensitive endpoints. Secret never appears in URLs."""
    if not SHARE_SECRET:
        raise HTTPException(500, "Receiver secret not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Authentication required: send Authorization: Bearer ***")
    token = authorization[len("Bearer "):].strip()
    if not secrets.compare_digest(token, SHARE_SECRET):
        raise HTTPException(401, "Authentication failed: invalid receiver secret")


def image_ext(data: bytes) -> Optional[str]:
    """Validate by file signature, never by filename alone."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    return None


def image_dimensions(data: bytes):
    """Best-effort width/height from image headers (no third-party packages)."""
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
            return struct.unpack(">II", data[16:24])
        if (data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= 30
                and data[12:16] == b"VP8X"):
            return (1 + int.from_bytes(data[24:27], "little"),
                    1 + int.from_bytes(data[27:30], "little"))
        if data[:2] == b"\xff\xd8":
            i = 2
            while i < len(data) - 1:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                if i + 4 > len(data):
                    break
                length = int.from_bytes(data[i + 2:i + 4], "big")
                if marker in (0xC0, 0xC1, 0xC2) and i + 9 <= len(data):
                    height = int.from_bytes(data[i + 5:i + 7], "big")
                    width = int.from_bytes(data[i + 7:i + 9], "big")
                    return width, height
                i += 2 + length
    except (OSError, ValueError, IndexError):
        pass
    return None


def sha256_bytes(data: bytes) -> str:
    h = hashlib.sha256()
    h.update(data)
    return h.hexdigest()


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def pending_requests() -> list[dict]:
    """List pending artwork requests (metadata only, no embedded content)."""
    rows: list[dict] = []
    for platform in ("blogger", "telegram"):
        base = ROOT / platform
        if not base.is_dir():
            continue
        for folder in sorted(base.iterdir()):
            if not folder.is_dir():
                continue
            req = read_json(folder / "request.json")
            if not req:
                continue
            if req.get("request_status") not in ("pending", "in_progress"):
                continue
            ident = req.get("content_identity") or {}
            rows.append({
                "platform": platform,
                "folder": folder.name,
                "content_id": str(ident.get("platform_content_id", "")),
                "title": str(ident.get("title", folder.name)),
                "anime": str((req.get("anime_identity") or {}).get("anime_name", "")),
                "categories": list(req.get("required_artwork_categories", ["featured", "inline"])),
                "counts": req.get("artwork_count_requirements", {}),
                "featured_requirements": req.get("featured_image_requirements", {}),
                "suggested_filenames": req.get("suggested_filenames", {}),
                "visual_instructions": req.get("visual_context_and_instructions", ""),
            })
    return rows


def find_request(content_id):
    for row in pending_requests():
        if row["content_id"] == str(content_id):
            return row
    return None


def category_usage(row: dict, category: str):
    """Return (needed, existing_count) for a category in a request."""
    counts = row.get("counts") or {}
    needed = int(counts.get(category, 1))
    target = ROOT / row["platform"] / row["folder"] / "artwork" / category
    existing = 0
    if target.is_dir():
        existing = sum(1 for p in target.iterdir()
                       if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"))
    return needed, existing


def resolve_destination(row: dict, category: str, ext: str):
    """Pick the target directory and filename, following repo conventions.

    featured -> <featured base from suggested_filenames or 'featured'> + ext
    other    -> category_01.ext, category_02.ext, ...
    Never overwrites an existing file.
    """
    folder = ROOT / row["platform"] / row["folder"]
    target = folder / "artwork" / category
    target.mkdir(parents=True, exist_ok=True)
    if category == "featured":
        suggested = ((row.get("suggested_filenames") or {}).get("featured") or "")
        base = suggested.split(".")[0] if suggested else "featured"
        name = base + ext
    else:
        i = 1
        while (target / f"{category}_{i:02d}{ext}").exists():
            i += 1
        name = f"{category}_{i:02d}{ext}"
    dest = target / name
    if dest.exists():
        raise HTTPException(409, f"Artwork file already exists: {dest.relative_to(ROOT).as_posix()}")
    return target, name


def do_publish(content_id: str, category: str, inbox_id: str) -> dict:
    row = find_request(content_id)
    if not row:
        raise HTTPException(404, "Pending request not found")
    if category not in row["categories"]:
        raise HTTPException(400, f"Category '{category}' is not requested for this content")
    needed, existing = category_usage(row, category)
    if existing >= needed:
        raise HTTPException(409, f"Category '{category}' is full ({existing}/{needed})")
    if not re.fullmatch(r"[a-f0-9]{32}", inbox_id):
        raise HTTPException(400, "Invalid inbox ID")
    candidates = list(INBOX.glob(inbox_id + ".*"))
    if len(candidates) != 1:
        raise HTTPException(404, "Inbox image not found")
    source = candidates[0]
    data = source.read_bytes()
    if not data:
        raise HTTPException(400, "Inbox image is empty")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "Inbox image too large")
    ext = image_ext(data)
    if ext is None:
        raise HTTPException(415, "Inbox image is not a valid PNG/JPEG/WebP (signature check failed)")
    dims = image_dimensions(data)
    digest = sha256_bytes(data)
    target, name = resolve_destination(row, category, ext)
    dest = target / name
    try:
        git("pull", "--ff-only", "origin", BRANCH)
        dest.write_bytes(data)
        os.chmod(dest, 0o600)
        validator = ROOT / "discovery_validate.py"
        if validator.is_file():
            p = subprocess.run([sys.executable, str(validator)], cwd=ROOT,
                               text=True, capture_output=True, timeout=300)
            if p.returncode:
                subprocess.run(["git", "-C", str(ROOT), "checkout", "--", "."],
                               text=True, capture_output=True)
                dest.unlink(missing_ok=True)
                raise RuntimeError("Artwork validator failed: " + (p.stderr or p.stdout)[-1500:])
        add_paths = [dest.relative_to(ROOT).as_posix()]
        status_rel = Path(row["platform"]) / row["folder"] / "status.json"
        if (ROOT / status_rel).is_file():
            add_paths.append(status_rel.as_posix())
        git("add", *add_paths)
        git("commit", "-m", f"Add {category} artwork for {content_id}")
        git("push", "origin", BRANCH)
        remote_sha = git("ls-remote", "origin", BRANCH).split()[0]
        local_sha = git("rev-parse", "HEAD")
        if remote_sha != local_sha:
            raise RuntimeError("Push verification failed: remote HEAD does not match local commit")
        result = {
            "ok": True,
            "platform": row["platform"],
            "content_id": content_id,
            "category": category,
            "path": dest.relative_to(ROOT).as_posix(),
            "filename": name,
            "commit": local_sha,
            "branch": BRANCH,
            "github_url": (f"https://github.com/pushprajsaraswat/blogger_bot_img/blob/main/"
                           f"{dest.relative_to(ROOT).as_posix()}"),
            "verified": True,
            "image": {
                "sha256": digest,
                "size": len(data),
                "format": ext.lstrip("."),
                "dimensions": {"width": dims[0], "height": dims[1], "unit": "px"} if dims else None,
            },
        }
        source.unlink(missing_ok=True)
        _publish_state[inbox_id] = result
        _save_state()
        return result
    except HTTPException:
        raise
    except Exception as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(500, f"Publish failed; inbox copy retained. {str(exc)[:900]}")


# ---------------------------------------------------------------------------
# Public endpoints
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    return {"ok": True, "repo_exists": ROOT.is_dir(), "branch": BRANCH,
            "host": HOST, "port": PORT, "inbox": str(INBOX),
            "secret_configured": bool(SHARE_SECRET)}


@app.get("/manifest.webmanifest")
def manifest():
    return Response(json.dumps({
        "name": "Blogger Artwork Inbox",
        "short_name": "Artwork",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#10131a",
        "theme_color": "#10131a",
        "share_target": {
            "action": "/share",
            "method": "POST",
            "enctype": "multipart/form-data",
            "params": {
                "title": "title",
                "text": "text",
                "url": "url",
                "files": [{"name": "file",
                           "accept": ["image/png", "image/jpeg", "image/webp"]}],
            },
        },
    }), media_type="application/manifest+json")


@app.get("/", response_class=HTMLResponse)
def home():
    rows = pending_requests()
    page = (_HTML_HEAD
            + "<p id='health'>checking receiver...</p>"
            + "<section><h3>Pending artwork requests</h3>" + _requests_html() + "</section>"
            + "<section><h3>Receiver secret</h3>"
            + "<p class=muted>Enter the receiver share secret. It is held only in this page's memory (not stored) and sent as an Authorization header for publish/validate actions.</p>"
            + "<label>Receiver secret</label>"
            + "<input type='password' id='secret' placeholder='Share secret'>"
            + "<button class='secondary' onclick='storeSecret()'>Store secret for this session</button>"
            + "</section>"
            + "<section><h3>Received inbox images</h3>"
            + "<button class='secondary' onclick='loadInbox()'>Refresh inbox</button>"
            + "<div id='inbox'>Enter the secret above, then refresh to list received images.</div>"
            + "</section>"
            + _STATUS_JS.replace("__REQUESTS_JSON__", json.dumps(rows))
            + "</body></html>")
    return page


_HTML_HEAD = """<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="manifest" href="/manifest.webmanifest"><title>Blogger Artwork Inbox</title>
<style>
body{font:16px system-ui;max-width:760px;margin:28px auto;padding:0 16px;background:#10131a;color:#f4f4f5}
section{background:#202631;padding:18px;border-radius:14px;margin:14px 0}
h1{font-size:20px;margin:0 0 10px}h3{font-size:16px;margin:0 0 10px;color:#93c5fd}
label,span.caption{font:14px system-ui;display:block;margin:8px 0 4px}
input,select,button{font:inherit;padding:10px;width:100%;box-sizing:border-box;margin:6px 0}
button{background:#2563eb;color:#fff;border:none;border-radius:8px;cursor:pointer}
button.secondary{background:#374151}button:disabled{opacity:.5;cursor:not-allowed}
pre{font:12px ui-monospace,SFMono-Regular;background:#0b0e14;padding:10px;border-radius:8px;overflow:auto}
a{color:#93c5fd}table{width:100%;border-collapse:collapse;font-size:14px}
th,td{border:1px solid #374151;padding:6px 8px;text-align:left}th{background:#1f2937}
.ok{color:#4ade80}.err{color:#f87171}.muted{color:#9ca3af}
</style></head><body><h1>Blogger Artwork Inbox</h1>"""

_STATUS_JS = """
<script>
let secret = "";
function $v(id){return document.getElementById(id).value;}
function escapeHtml(s){return String(s).replace(/[&<>"']/g,c=>({ '&':"&amp;",'<':"&lt;",'>':"&gt;",'"':"&quot;","'":"&#39;"}[c]));}
async function api(path,method,body){
  const headers={Authorization:"Bearer "+secret};
  if(body)headers["Content-Type"]="application/json";
  const r=await fetch(path,{method,headers,body:body?JSON.stringify(body):undefined});
  const txt=await r.text();
  let data;try{data=JSON.parse(txt)}catch(e){data={error:txt}}
  if(!r.ok)throw new Error((data.error||data.detail||r.statusText||txt)+" (HTTP "+r.status+")");
  return data;
}
function setHealth(d){document.getElementById("health").innerHTML=d.ok?"<span class=ok>Receiver healthy</span> - repo: "+(d.repo_exists?"yes":"no")+" branch: "+d.branch+" secret: "+(d.secret_configured?"configured":"MISSING")+"<br>inbox: "+escapeHtml(d.inbox):"<span class=err>Receiver unhealthy</span> "+JSON.stringify(d);}
async function loadHealth(){try{setHealth(await api("/health","GET"))}catch(e){document.getElementById("health").innerHTML='<span class=err>Health check failed: '+escapeHtml(e.message)+'</span>';}}
function renderRequests(rows){
  if(!rows.length){document.getElementById("requests").innerHTML='<p class=muted>No pending artwork requests.</p>';return;}
  let h='<table><tr><th>Platform</th><th>Title</th><th>Anime</th><th>Categories</th><th>Needed (category)</th><th>Featured size</th></tr>';
  for(const r of rows){
    h+='<tr><td>'+escapeHtml(r.platform)+'</td><td>'+escapeHtml(r.title)+'</td><td>'+escapeHtml(r.anime)+'</td>';
    h+='<td>'+escapeHtml(r.categories.join(", "))+'</td>';
    h+='<td>'+JSON.stringify(r.counts)+'</td>';
    h+='<td>'+escapeHtml(JSON.stringify(r.featured_requirements))+'</td></tr>';
  }
  h+='</table>';
  document.getElementById("requests").innerHTML=h;
}
async function loadRequests(){
  try{renderRequests(await api("/api/requests","GET"))}catch(e){document.getElementById("requests").innerHTML='<span class=err>Failed to load requests: '+escapeHtml(e.message)+'</span>';}
}
async function loadInbox(){
  try{
    const imgs=await api("/api/inbox","GET");
    const box=document.getElementById("inbox");
    if(!imgs.length){box.innerHTML='<p class=muted>Inbox empty.</p>';return;}
    let h='<table><tr><th>Inbox ID</th><th>File</th><th>Size</th><th>Format</th><th>SHA-256</th><th>Publish</th></tr>';
    for(const im of imgs){
      h+='<tr><td>'+escapeHtml(im.inbox_id)+'</td><td>'+escapeHtml(im.filename)+'</td><td>'+im.size+'</td><td>'+escapeHtml(im.format)+'</td><td>'+escapeHtml(im.sha256)+'</td>';
      h+='<td><div class=pubrow><label>Post</label><select class="cid" id="cid-'+escapeHtml(im.inbox_id)+'"></select>';
      h+='<label>Category</label><select class="cat" id="cat-'+escapeHtml(im.inbox_id)+'"></select>';
      h+='<button class=secondary onclick="publishImage(\''+escapeHtml(im.inbox_id)+'\')">Publish</button>';
      h+='<div id="result-'+escapeHtml(im.inbox_id)+'" class="result"></div></div></td></tr>';
    }
    h+='</table>';
    box.innerHTML=h;
    const sel=document.getElementById("cid-template")||null;
    const rows=await api("/api/requests","GET");
    for(const r of rows){
      for(const cidSel of document.querySelectorAll(".cid")){
        const o=document.createElement("option");o.value=r.content_id;o.textContent=r.platform+" \u00b7 "+escapeHtml(r.title);
        cidSel.appendChild(o.cloneNode(true));
      }
    }
    document.querySelectorAll(".cat").forEach(catSel=>{
      const cid=catSel.id.replace("cat-","cid-");
      const csel=document.getElementById(cid);
      const row=rows.find(r=>r.content_id===csel.value);
      catSel.innerHTML="";
      if(row)for(const c of row.categories){const o=document.createElement("option");o.value=c;o.textContent=c;catSel.appendChild(o);}
    });
  }catch(e){document.getElementById("inbox").innerHTML='<span class=err>Inbox load failed: '+escapeHtml(e.message)+' (enter receiver secret and click Refresh)</span>';}
}
function storeSecret(){secret=$v("secret");}
async function publishImage(inboxId){
  const cid=document.getElementById("cid-"+inboxId).value;
  const cat=document.getElementById("cat-"+inboxId).value;
  if(!cid||!cat){alert("Select post and category");return;}
  const out=document.getElementById("result-"+inboxId);
  out.innerHTML="Publishing...";
  try{
    const res=await api("/api/publish","POST",{content_id:cid,category:cat,inbox_id:inboxId});
    out.innerHTML='<span class=ok>Published</span>: '+escapeHtml(res.path)+'<br>commit '+escapeHtml(res.commit)+' on '+escapeHtml(res.branch)+'<br><a href="'+escapeHtml(res.github_url)+'" target="_blank" rel=noopener>GitHub file link</a>';
    loadInbox();
  }catch(e){out.innerHTML='<span class=err>Publish failed: '+escapeHtml(e.message)+'</span>';}
}
async function loadAll(){loadHealth();loadRequests();loadInbox();}
loadAll();
</script>
"""

REQUESTS_TABLE_JS = """
<script>
window.__requests__ = __REQUESTS_JSON__;
</script>
"""


def _requests_html() -> str:
    rows = pending_requests()
    if not rows:
        return "<p class=muted>No pending artwork requests.</p>"
    h = '<table><tr><th>Platform</th><th>Title</th><th>Anime</th><th>Categories</th><th>Counts</th><th>Featured requirements</th></tr>'
    for r in rows:
        h += "<tr><td>" + html.escape(r["platform"]) + "</td><td>" + html.escape(r["title"]) + "</td>"
        h += "<td>" + html.escape(r["anime"]) + "</td>"
        h += "<td>" + html.escape(", ".join(r["categories"])) + "</td>"
        h += "<td>" + html.escape(json.dumps(r["counts"])) + "</td>"
        h += "<td>" + html.escape(json.dumps(r["featured_requirements"])) + "</td></tr>"
    h += "</table>"
    return h


def _share_page(inbox_id: str, title: str, size: int, fmt: str, digest: str) -> str:
    return ("<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'><title>Image received</title>"
            "<style>body{font:16px system-ui;max-width:560px;margin:40px auto;padding:16px;background:#10131a;color:#f4f4f5}"
            "pre{background:#0b0e14;padding:12px;border-radius:8px;overflow:auto}button{background:#2563eb;color:#fff;border:none;padding:10px 16px;border-radius:8px;cursor:pointer}</style></head>"
            "<body><h2>Image received</h2><p>" + html.escape(title or "Shared image") + "</p>"
            "<p>Inbox ID: <b>" + html.escape(inbox_id) + "</b><br>"
            "File: " + html.escape(title) + " &middot; " + str(size) + " bytes &middot; " + html.escape(fmt) + " &middot; SHA-256: " + html.escape(digest) + "</p>"
            "<p>Open the Artwork Inbox app, select the post and category, then publish this image.</p>"
            "<button onclick=\"location='/'\">Open publisher</button></body></html>")


@app.post("/share")
async def share_receive(file: Annotated[UploadFile, File()],
                        title: str = Form(""), text: str = Form(""), url: str = Form("")):
    """Receive a shared image into the private inbox. No auth (loopback-only);
    publishing a received image requires the receiver secret."""
    data = await file.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise HTTPException(413, "Image too large or empty")
    ext = image_ext(data)
    if ext is None:
        raise HTTPException(415, "Only PNG, JPEG and WebP images are accepted")
    if len(list(INBOX.iterdir())) >= MAX_INBOX_FILES:
        raise HTTPException(507, "Inbox full; publish or remove received images first")
    ident = uuid.uuid4().hex
    while (INBOX / (ident + ext)).exists():
        ident = uuid.uuid4().hex
    path = INBOX / (ident + ext)
    path.write_bytes(data)
    os.chmod(path, 0o600)
    digest = sha256_bytes(data)
    want_json = "application/json" in (file.headers.get("accept") or "")
    if want_json:
        return JSONResponse({"ok": True, "inbox_id": ident, "filename": path.name,
                             "size": len(data), "format": ext.lstrip("."), "sha256": digest})
    return HTMLResponse(_share_page(ident, title or file.filename or "Shared image", len(data),
                                    ext.lstrip("."), digest))


@app.post("/publish")
def publish_form(content_id: str = Form(...), category: str = Form(...),
                 inbox_id: str = Form(...), secret: str = Form("")):
    """Web-UI publish path. Secret arrives in the POST body, never in the URL."""
    if secret:
        require_secret(f"Bearer {secret}")
    elif SHARE_SECRET:
        raise HTTPException(401, "Authentication required: provide the receiver secret")
    result = do_publish(content_id, category, inbox_id)
    return HTMLResponse("<h2>Published successfully</h2>"
                        "<p>Path: " + html.escape(result["path"]) + "</p>"
                        "<p>Commit: " + html.escape(result["commit"]) + " on " + html.escape(result["branch"]) + "</p>"
                        "<p>GitHub: <a href='" + html.escape(result["github_url"]) + "'>" +
                        html.escape(result["github_url"]) + "</a></p>"
                        "<a href='/'>Back</a>")


# ---------------------------------------------------------------------------
# Authenticated Hermes API
# ---------------------------------------------------------------------------

@app.get("/api/requests")
def api_requests(authorization: Optional[str] = Header(None)):
    require_secret(authorization)
    return {"requests": pending_requests()}


@app.get("/api/inbox")
def api_inbox(authorization: Optional[str] = Header(None)):
    require_secret(authorization)
    images = []
    for path in sorted(INBOX.iterdir()):
        if not path.is_file():
            continue
        data = path.read_bytes()
        ext = image_ext(data)
        stat = path.stat()
        dims = image_dimensions(data)
        images.append({
            "inbox_id": path.stem,
            "filename": path.name,
            "size": len(data),
            "format": ext.lstrip(".") if ext else "unknown",
            "sha256": sha256_bytes(data),
            "dimensions": {"width": dims[0], "height": dims[1], "unit": "px"} if dims else None,
            "received_at": datetime.fromtimestamp(stat.st_mtime).isoformat(),
        })
    return {"images": images}


@app.get("/api/inbox/{inbox_id}")
def api_inbox_item(inbox_id: str, authorization: Optional[str] = Header(None)):
    require_secret(authorization)
    if not re.fullmatch(r"[a-f0-9]{32}", inbox_id):
        raise HTTPException(400, "Invalid inbox ID")
    candidates = list(INBOX.glob(inbox_id + ".*"))
    if len(candidates) != 1:
        raise HTTPException(404, "Inbox image not found")
    path = candidates[0]
    data = path.read_bytes()
    stat = path.stat()
    ext = image_ext(data)
    dims = image_dimensions(data)
    return {
        "inbox_id": path.stem,
        "filename": path.name,
        "size": len(data),
        "format": ext.lstrip(".") if ext else "unknown",
        "sha256": sha256_bytes(data),
        "dimensions": {"width": dims[0], "height": dims[1], "unit": "px"} if dims else None,
        "received_at": datetime.fromtimestamp(stat.st_mtime).isoformat(),
    }


@app.post("/api/validate")
def api_validate(content_id: str = Form(...), category: str = Form(...),
                 inbox_id: str = Form(...), authorization: Optional[str] = Header(None)):
    """Dry-run validation: request pending, category requested, count not full,
    image present and valid. No files are written."""
    require_secret(authorization)
    row = find_request(content_id)
    if not row:
        raise HTTPException(404, "Pending request not found")
    errors = []
    if category not in row["categories"]:
        errors.append(f"Category '{category}' not requested")
    needed, existing = category_usage(row, category)
    if existing >= needed:
        errors.append(f"Category '{category}' is full ({existing}/{needed})")
    if not re.fullmatch(r"[a-f0-9]{32}", inbox_id):
        errors.append("Invalid inbox ID")
        return JSONResponse({"valid": False, "errors": errors}, status_code=400)
    candidates = list(INBOX.glob(inbox_id + ".*"))
    if len(candidates) != 1:
        errors.append("Inbox image not found")
        return JSONResponse({"valid": False, "errors": errors}, status_code=404)
    data = candidates[0].read_bytes()
    ext = image_ext(data)
    if ext is None:
        errors.append("Not a valid PNG/JPEG/WebP image (signature check failed)")
    if len(data) > MAX_BYTES:
        errors.append("Image too large")
    target, _name = resolve_destination(row, category, ext or ".png")
    if (target / (_name or "x")).exists():
        errors.append("Destination file already exists")
    return JSONResponse({"valid": not errors, "errors": errors,
                         "request": {"content_id": row["content_id"], "title": row["title"],
                                     "platform": row["platform"], "folder": row["folder"],
                                     "categories": row["categories"], "counts": row["counts"]},
                         "category": category, "needed": needed, "existing": existing})


@app.post("/api/publish")
def api_publish(content_id: str = Form(...), category: str = Form(...),
                inbox_id: str = Form(...), authorization: Optional[str] = Header(None)):
    """Associate one inbox image with one request+category and publish to GitHub."""
    require_secret(authorization)
    result = do_publish(content_id, category, inbox_id)
    return JSONResponse(result)


@app.get("/api/publish/result")
def api_publish_result(inbox_id: str, authorization: Optional[str] = Header(None)):
    require_secret(authorization)
    if inbox_id not in _publish_state:
        raise HTTPException(404, "No publish result recorded for this inbox ID")
    return _publish_state[inbox_id]


# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT)
