"""CodeFix AI application API. Room permissions remain server authoritative."""
from __future__ import annotations
import asyncio, os, random, re, socket, string, time, json, shutil, subprocess, tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Literal
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from . import store

load_dotenv()

app = FastAPI(title="CodeFix AI", version="0.2.0")
app.add_middleware(CORSMiddleware, allow_origins=os.getenv("FRONTEND_URL", "http://localhost:5173").split(","), allow_methods=["*"], allow_headers=["*"], allow_credentials=True)
store.init_store()

Language = Literal["python", "c", "cpp", "java", "javascript"]
class Member(BaseModel):
    id: str; name: str = Field(max_length=40); device: str = "Desktop"
    role: Literal["host", "editor", "viewer"] = "viewer"
    # Optional editor time slot: when set, the member is automatically moved
    # back to Viewer at this Unix timestamp.
    editor_until: float | None = None
class CreateRoom(Member):
    language: Language = "python"
class Room(BaseModel):
    id: str; host_id: str; members: dict[str, Member] = {}; pending: dict[str, Member] = {}; language: Language = "python"
    # Host-controlled session clock. ends_at is a Unix timestamp so the server,
    # not the host's browser tab, owns when the session runs out.
    ends_at: float | None = None
    minutes: int | None = None
class SessionStart(BaseModel):
    # Omit minutes (or send null) to run the session with no time limit.
    minutes: int | None = Field(default=None, ge=1, le=1440)
class RoleUpdate(BaseModel):
    role: Literal["editor", "viewer"]
    # When role is editor, optionally limit it to this many minutes.
    minutes: int | None = Field(default=None, ge=1, le=1440)
class Execute(BaseModel):
    code: str = Field(max_length=100_000); language: Literal["python", "c", "cpp", "java", "javascript"]; stdin: str = Field(default="", max_length=20_000)
class AiRequest(BaseModel):
    # AI diagnosis must work for every file in the workspace, including files
    # whose language has no online/local runtime (TypeScript, Markdown, text,
    # or anything imported from a repository), so language stays free-form here.
    code: str = Field(max_length=100_000)
    language: str = Field(default="text", max_length=40)
    stdin: str = Field(default="", max_length=20_000)
    stderr: str = Field(default="", max_length=20_000)
class AskRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=20_000)
class FileSave(BaseModel):
    path: str = Field(max_length=500); content: str = Field(default="", max_length=1_000_000); language: str | None = None
class NodeCreate(BaseModel):
    parent: str = Field(default="", max_length=500); name: str = Field(default="", max_length=200); is_directory: bool = False; language: str | None = None
class NodeRename(BaseModel):
    from_path: str = Field(max_length=500); to_path: str = Field(max_length=500); language: str | None = Field(default=None, max_length=40)
class LanguageChange(BaseModel):
    from_path: str = Field(max_length=500); to_path: str = Field(max_length=500); language: str = Field(max_length=40)
class ReopenRequest(BaseModel):
    project_id: str = Field(min_length=5, max_length=40); id: str; name: str = Field(max_length=40); device: str = "Desktop"
class ImportFile(BaseModel):
    path: str = Field(max_length=1000); content: str = Field(default="", max_length=1_000_000)
class ImportUpload(BaseModel):
    files: list[ImportFile] = Field(max_length=2000)
class ImportPathRequest(BaseModel):
    dir: str = Field(min_length=1, max_length=2000)
class ImportGithubRequest(BaseModel):
    url: str = Field(min_length=6, max_length=1000); branch: str | None = Field(default=None, max_length=200)
class RunProjectRequest(BaseModel):
    entry: str | None = Field(default=None, max_length=500); stdin: str = Field(default="", max_length=20_000)
# JDoodle language codes and their current version indexes. Update these when
# choosing a different runtime version from JDoodle's supported-languages list.
JDOODLE_LANGUAGES = {
    "python": ("python3", "6"),
    "c": ("c", "7"),
    "cpp": ("cpp", "7"),
    "java": ("java", "6"),
    "javascript": ("nodejs", "7"),
}

rooms: dict[str, Room] = {}
sockets: dict[str, dict[str, WebSocket]] = defaultdict(dict)
active_files: dict[str, dict[str, dict[str, str]]] = defaultdict(lambda: defaultdict(lambda: {"path": "", "name": ""}))
language_requests: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
def _member_color(uid: str) -> str:
    colors = ["#7c5cff","#00b894","#ff8a4c","#e056fd"]
    return colors[sum(ord(c) for c in uid) % len(colors)]
def room_id() -> str:
    rid = "CFX-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
    if rooms.get(rid) or store.load_project(rid):
        return room_id()
    return rid
async def broadcast(rid: str, event: str, data: Any, except_id: str | None = None):
    payload = {"event": event, "data": data}
    for user, ws in list(sockets[rid].items()):
        if user != except_id:
            try: await ws.send_json(payload)
            except RuntimeError: sockets[rid].pop(user, None)
def get_room(rid: str) -> Room:
    r = rooms.get(rid)
    if not r:
        raise HTTPException(404, "Room not found")
    return r
def _snapshot(rid: str) -> list[dict[str, str]]:
    active = active_files.get(rid, {})
    members = rooms[rid].members if rid in rooms else {}
    return [{"id": uid, "name": members[uid].name, "activeFile": active[uid].get("path", "")} for uid in active if uid in members]
@app.post("/api/rooms", response_model=Room)
async def create_room(host: CreateRoom):
    rid = room_id(); host.role = "host"
    room = Room(id=rid, host_id=host.id, members={host.id: host}, language=host.language)
    rooms[rid] = room
    store.upsert_user(host.id, host.name)
    project = store.ensure_project(rid, host.id, f"{host.name}'s workspace", {host.id: host}, language=host.language)
    if not project["filesystem"]:
        bootstrap_workspace(rid, host.id, host.name, host.language)
    return room

STARTER_CODES: dict[str, tuple[str, str]] = {
    "python": ("main.py", "# Welcome to CodeFix AI\n# Invite teammates and edit together in real time.\ndef hello():\n    print(\"Hello, World!\")\n\n\nhello()\n"),
    "javascript": ("main.js", '// Welcome to CodeFix AI\nfunction hello() {\n  console.log("Hello, World!");\n}\n\nhello();\n'),
    "c": ("main.c", '#include <stdio.h>\n\nint main(void) {\n    printf("Hello, World!\\n");\n    return 0;\n}\n'),
    "cpp": ("main.cpp", '#include <iostream>\n\nint main() {\n    std::cout << "Hello, World!" << std::endl;\n    return 0;\n}\n'),
    "java": ("Main.java", 'public class Main {\n    public static void main(String[] args) {\n        System.out.println("Hello, World!");\n    }\n}\n'),
}

def bootstrap_workspace(rid: str, owner: str, name: str, language: str = "python") -> None:
    """Seed a fresh project whose starter file uses the chosen starting language."""
    filename, code = STARTER_CODES.get(language, STARTER_CODES["python"])
    node = store.create_node(rid, "", filename, False, language, owner_id=owner)
    store.save_file(rid, filename, code, node.get("language"))
    readme = "# CodeFix AI workspace\n\nA shared project. Starter language: **%s** — any member can switch\nlanguage, with the host approving the file rename.\n" % language
    node = store.create_node(rid, "", "README.md", False, "markdown", owner_id=owner)
    store.save_file(rid, "README.md", readme, "markdown")
@app.post("/api/rooms/open", response_model=Room)
async def open_room(body: ReopenRequest):
    """Reopen a saved project: it becomes a live room again with its members."""
    project = store.load_project(body.project_id)
    if not project:
        raise HTTPException(404, "Saved project not found")
    host_id = project["owner_id"]
    cached = rooms.get(body.project_id)
    if cached:
        members = dict(cached.members)
    else:
        members = {}
        for uid, m in project.get("members", {}).items():
            member = Member(id=uid, name=m.get("name", uid), device=m.get("device", "Desktop"), role=m.get("role", "viewer"), editor_until=m.get("editor_until"))
            if uid == host_id:
                member.role = "host"
                member.editor_until = None
            members[uid] = member
    # Reopening must admit the current browser as a member even if this project
    # was last used by a different device/session id, otherwise workspace calls
    # and the room socket reject them and the file tree never appears.
    if body.id not in members:
        members[body.id] = Member(
            id=body.id,
            name=body.name,
            device=body.device,
            role="host" if body.id == host_id else "editor",
        )
        store.upsert_user(body.id, body.name)
    else:
        members[body.id].name = body.name
        members[body.id].device = body.device
        if body.id == host_id:
            members[body.id].role = "host"
            members[body.id].editor_until = None
    # A saved time slot may already be over by the time the room is reopened.
    now = time.time()
    for member in members.values():
        if member.role == "editor" and member.editor_until is not None and member.editor_until <= now:
            member.role = "viewer"
            member.editor_until = None
    store.sync_members(body.project_id, members)
    language = project.get("language", "python")
    if language not in STARTER_CODES:
        language = "python"
    room = Room(id=body.project_id, host_id=host_id, members=members, language=language)
    rooms[body.project_id] = room
    return room
@app.get("/api/projects")
async def projects(owner_id: str = "", owner_name: str = ""):
    """Saved projects owned by this user (for the 'reopen' landing flow)."""
    return {"projects": store.list_projects(owner_id, owner_name) if owner_id or owner_name else store.list_projects("")}
@app.get("/api/rooms/{rid}", response_model=Room)
async def room(rid: str): return get_room(rid)
@app.post("/api/rooms/{rid}/join")
async def request_join(rid: str, member: Member):
    r = get_room(rid); r.pending[member.id] = member
    store.upsert_user(member.id, member.name)
    await broadcast(rid, "room:join_request", member.model_dump()); return {"status": "pending"}
@app.post("/api/rooms/{rid}/members/{uid}/approve")
async def approve(rid: str, uid: str, host_id: str, role: Literal["editor", "viewer"] = "editor"):
    r = get_room(rid)
    if r.host_id != host_id: raise HTTPException(403, "Host permission required")
    m = r.pending.pop(uid, None)
    if not m: raise HTTPException(404, "Join request not found")
    m.role = role; r.members[uid] = m
    store.upsert_user(uid, m.name); store.sync_members(rid, r.members)
    await broadcast(rid, "room:join_accepted", m.model_dump()); return m
@app.post("/api/rooms/{rid}/members/{uid}/reject")
async def reject(rid: str, uid: str, host_id: str):
    r = get_room(rid)
    if r.host_id != host_id: raise HTTPException(403, "Host permission required")
    m = r.pending.pop(uid, None)
    if not m: raise HTTPException(404, "Join request not found")
    await broadcast(rid, "room:join_rejected", m.model_dump()); return {"status": "rejected"}
@app.delete("/api/rooms/{rid}/members/{uid}")
async def remove_member(rid: str, uid: str, host_id: str):
    """Host kicks any member: they are removed, disconnected, and notified."""
    r = get_room(rid)
    if r.host_id != host_id: raise HTTPException(403, "Host permission required")
    if uid == host_id: raise HTTPException(400, "The host cannot remove themself")
    m = r.members.pop(uid, None)
    if not m: raise HTTPException(404, "Member not found")
    store.sync_members(rid, r.members)
    active_files[rid].pop(uid, None); language_requests[rid].pop(uid, None)
    await broadcast(rid, "room:removed", m.model_dump())
    await broadcast(rid, "presence:update", _snapshot(rid))
    ws = sockets[rid].pop(uid, None)
    if ws:
        try: await ws.close(code=4000)
        except RuntimeError: pass
    return {"status": "removed"}
@app.post("/api/rooms/{rid}/members/{uid}/role")
async def change_member_role(rid: str, uid: str, body: RoleUpdate, host_id: str):
    """Host promotes or demotes a member between Editor and Viewer at any time."""
    r = get_room(rid)
    if r.host_id != host_id: raise HTTPException(403, "Host permission required")
    # The host controls everyone else's role. They cannot assign a role to
    # themselves — the host always keeps full permissions.
    if uid == host_id: raise HTTPException(400, "The host role cannot be changed")
    m = r.members.get(uid)
    if not m: raise HTTPException(404, "Member not found")
    m.role = body.role
    # A time slot only applies to Editor. Viewer (or no minutes) clears it.
    m.editor_until = time.time() + body.minutes * 60 if body.role == "editor" and body.minutes else None
    r.members[uid] = m
    store.sync_members(rid, r.members)
    await broadcast(rid, "room:role", {**m.model_dump(), "by": host_id})
    return m
async def _shutdown_room(rid: str, reason: str) -> None:
    """Disconnect everyone and drop the live room while keeping the project saved."""
    r = rooms.pop(rid, None)
    if not r:
        return
    store.sync_members(rid, r.members)
    await broadcast(rid, "room:closed", {"id": rid, "reason": reason})
    for ws in list(sockets[rid].values()):
        try: await ws.close(code=1000)
        except RuntimeError: pass
    sockets.pop(rid, None); active_files.pop(rid, None); language_requests.pop(rid, None)

@app.delete("/api/rooms/{rid}")
async def close_room(rid: str, host_id: str):
    """Host leaves and closes the room: everyone is disconnected and the room is deleted."""
    r = get_room(rid)
    if r.host_id != host_id: raise HTTPException(403, "Host permission required")
    await _shutdown_room(rid, "The host closed the room")
    return {"status": "closed"}

@app.post("/api/rooms/{rid}/session")
async def start_session(rid: str, body: SessionStart, host_id: str):
    """Host sets (or resets) the shared timer, or clears it for unlimited time."""
    r = get_room(rid)
    if r.host_id != host_id: raise HTTPException(403, "Host permission required")
    r.minutes = body.minutes
    r.ends_at = time.time() + body.minutes * 60 if body.minutes is not None else None
    payload = {"ends_at": r.ends_at, "minutes": r.minutes, "unlimited": r.ends_at is None, "by": host_id}
    await broadcast(rid, "session:update", payload)
    return {"status": "started" if r.ends_at is not None else "unlimited", **payload}

@app.delete("/api/rooms/{rid}/session")
async def stop_session(rid: str, host_id: str):
    """Host stops the session immediately: everyone is disconnected."""
    r = get_room(rid)
    if r.host_id != host_id: raise HTTPException(403, "Host permission required")
    await _shutdown_room(rid, "The host stopped the session")
    return {"status": "stopped"}

async def _session_watchdog() -> None:
    """Server-side clock: close expired sessions and end timed Editor slots."""
    while True:
        now = time.time()
        for rid, r in list(rooms.items()):
            if r.ends_at is not None and r.ends_at <= now:
                await _shutdown_room(rid, "The session time is up")
                continue
            expired: list[Member] = []
            for m in r.members.values():
                if m.role == "editor" and m.editor_until is not None and m.editor_until <= now:
                    m.role = "viewer"
                    m.editor_until = None
                    expired.append(m)
            if expired:
                store.sync_members(rid, r.members)
                for m in expired:
                    await broadcast(rid, "room:role", {**m.model_dump(), "by": "system", "expired": True})
        await asyncio.sleep(2)

@app.on_event("startup")
async def _start_session_watchdog() -> None:
    asyncio.create_task(_session_watchdog())

def _member(rid: str, actor_id: str | None) -> Member:
    r = get_room(rid)
    if not actor_id:
        raise HTTPException(401, "actor_id is required")
    m = r.members.get(actor_id)
    if not m:
        raise HTTPException(403, "You are not a member of this room")
    return m

@app.get("/api/workspace/{rid}")
async def workspace(rid: str, actor_id: str | None = None):
    """Project state: file tree, members, and live presence snapshot."""
    _member(rid, actor_id)
    project = store.load_project(rid) or store.ensure_project(rid, rooms[rid].host_id, f"{rooms[rid].host_id}'s workspace", rooms[rid].members)
    members = [m.model_dump() for m in rooms[rid].members.values()]
    return {"project": project, "filesystem": project.get("filesystem", []), "members": members, "presence": _snapshot(rid)}

@app.get("/api/workspace/{rid}/file")
async def workspace_file(rid: str, path: str, actor_id: str | None = None):
    _member(rid, actor_id)
    content = store.read_file(rid, path)
    project = store.load_project(rid) or {}
    language = next((n.get("language") for n in project.get("filesystem", []) if n.get("path") == path), None)
    return {"path": path, "content": content or "", "language": language}

@app.put("/api/workspace/{rid}/file")
async def workspace_save(rid: str, body: FileSave, actor_id: str | None = None):
    _member(rid, actor_id)
    if rooms[rid].members[actor_id].role == "viewer":
        raise HTTPException(403, "Viewers cannot edit files")
    store.save_file(rid, body.path, body.content, body.language)
    return {"saved": True}

@app.post("/api/workspace/{rid}/nodes")
async def workspace_create(rid: str, body: NodeCreate, actor_id: str | None = None):
    m = _member(rid, actor_id)
    if m.role not in ("host", "editor"):
        raise HTTPException(403, "Only editors may create files")
    node = store.create_node(rid, body.parent, body.name, body.is_directory, body.language or None, owner_id=rooms[rid].host_id)
    return node

@app.put("/api/workspace/{rid}/nodes")
async def workspace_rename(rid: str, body: NodeRename, actor_id: str | None = None):
    m = _member(rid, actor_id)
    if m.role not in ("host", "editor"):
        raise HTTPException(403, "Only editors may rename files")
    try:
        return store.rename_node(rid, body.from_path, body.to_path, owner_id=rooms[rid].host_id, language=body.language)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc

@app.post("/api/workspace/{rid}/language")
async def workspace_language(rid: str, body: LanguageChange, actor_id: str | None = None):
    """Change a file's language (and extension). Host applies immediately;
    editors send a request that only the host can approve."""
    m = _member(rid, actor_id)
    if m.role == "viewer":
        raise HTTPException(403, "Viewers cannot change language")
    request = {"id": m.id, "name": m.name, "from": body.from_path, "to": body.to_path, "language": body.language}
    if m.role == "host":
        try:
            store.rename_node(rid, body.from_path, body.to_path, owner_id=rooms[rid].host_id, language=body.language)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        language_requests[rid].pop(m.id, None)
        await broadcast(rid, "file:renamed", request)
        return {"status": "applied", **request}
    language_requests[rid][m.id] = request
    await broadcast(rid, "language:request", request, m.id)
    return {"status": "pending", **request}

@app.get("/api/workspace/{rid}/language/requests")
async def list_language_requests(rid: str, host_id: str):
    r = get_room(rid)
    if r.host_id != host_id:
        raise HTTPException(403, "Host permission required")
    return list(language_requests[rid].values())

@app.post("/api/rooms/{rid}/language/{uid}/approve")
async def approve_language(rid: str, uid: str, host_id: str):
    r = get_room(rid)
    if r.host_id != host_id:
        raise HTTPException(403, "Host permission required")
    request = language_requests[rid].pop(uid, None)
    if not request:
        raise HTTPException(404, "Language change request not found")
    try:
        store.rename_node(rid, request["from"], request["to"], owner_id=r.host_id, language=request["language"])
    except ValueError as exc:
        await broadcast(rid, "language:rejected", {"id": uid, "from": request["from"], "to": request["to"], "language": request["language"], "reason": str(exc)})
        raise HTTPException(409, str(exc)) from exc
    await broadcast(rid, "file:renamed", {**request, "approved": True})
    return {"status": "approved", **request}

@app.post("/api/rooms/{rid}/language/{uid}/reject")
async def reject_language(rid: str, uid: str, host_id: str):
    r = get_room(rid)
    if r.host_id != host_id:
        raise HTTPException(403, "Host permission required")
    request = language_requests[rid].pop(uid, None)
    if not request:
        raise HTTPException(404, "Language change request not found")
    await broadcast(rid, "language:rejected", {"id": uid, "from": request["from"], "to": request["to"], "language": request["language"]})
    return {"status": "rejected"}

@app.delete("/api/workspace/{rid}/nodes")
async def workspace_delete(rid: str, path: str, actor_id: str | None = None):
    m = _member(rid, actor_id)
    if m.role not in ("host", "editor"):
        raise HTTPException(403, "Only editors may delete files")
    store.delete_node(rid, path, owner_id=rooms[rid].host_id)
    return {"deleted": path}

MAX_IMPORT_BYTES = 8_000_000

def _require_editor(rid: str, actor_id: str | None):
    m = _member(rid, actor_id)
    if m.role not in ("host", "editor"):
        raise HTTPException(403, "Only editors may import files")
    return m

async def _import_and_broadcast(rid: str, entries: list[tuple[str, str]]) -> dict[str, Any]:
    stats = store.import_files(rid, entries, owner_id=rooms[rid].host_id)
    await broadcast(rid, "workspace:imported", {"count": len(stats["added"]), "skipped": stats["skipped"]})
    return {"added": len(stats["added"]), "skipped": stats["skipped"]}

def _collect_dir(src: Path) -> list[tuple[str, str]]:
    """Read every text file under ``src`` as (relative path, content)."""
    entries: list[tuple[str, str]] = []
    for p in sorted(src.rglob("*")):
        if p.is_dir():
            continue
        rel = p.relative_to(src).as_posix()
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        entries.append((rel, text))
        if sum(len(c) for _, c in entries) > MAX_IMPORT_BYTES:
            raise HTTPException(413, "Project too large to import")
    return entries

@app.post("/api/workspace/{rid}/import/json")
async def workspace_import_json(rid: str, body: ImportUpload, actor_id: str | None = None):
    """Import files uploaded from the browser (source-only text files)."""
    _require_editor(rid, actor_id)
    if sum(len(f.content) for f in body.files) > MAX_IMPORT_BYTES:
        raise HTTPException(413, "Project too large to import")
    return await _import_and_broadcast(rid, [(f.path, f.content) for f in body.files])

@app.post("/api/workspace/{rid}/import/path")
async def workspace_import_path(rid: str, body: ImportPathRequest, actor_id: str | None = None):
    """Import a project folder that already exists on the backend machine."""
    _require_editor(rid, actor_id)
    src = Path(body.dir).expanduser()
    if not src.is_dir():
        raise HTTPException(404, f"Folder not found on server: {src}")
    return await _import_and_broadcast(rid, _collect_dir(src))

@app.post("/api/workspace/{rid}/import/github")
async def workspace_import_github(rid: str, body: ImportGithubRequest, actor_id: str | None = None):
    """Clone a GitHub/git repository and import its files into the workspace."""
    _require_editor(rid, actor_id)
    url = body.url.strip()
    if not url or "://" not in url and not url.startswith("git@"):
        raise HTTPException(400, "Invalid repository URL")
    tmp = tempfile.mkdtemp(prefix="cfx-import-")
    try:
        cmd = ["git", "clone", "--depth", "1"]
        if body.branch:
            cmd += ["--branch", body.branch]
        cmd += [url, "repo"]
        proc = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0:
            raise HTTPException(502, f"git clone failed: {proc.stderr.strip()[:600]}")
        src = Path(tmp) / "repo"
        if not src.is_dir():
            raise HTTPException(502, "Repository clone returned no folder")
        return await _import_and_broadcast(rid, _collect_dir(src))
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(504, "git clone timed out") from exc
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

@app.post("/api/rooms/{rid}/execute")
async def execute(rid: str, actor_id: str, body: Execute):
    r=get_room(rid); member=r.members.get(actor_id)
    if not member or member.role=="viewer": raise HTTPException(403,"Run permission denied")
    await broadcast(rid,"execution:start",{"user":member.name})
    result = await run_code(body)
    await broadcast(rid,"execution:result",result); return result

async def run_with_jdoodle(body: Execute) -> dict[str, Any]:
    """Run code remotely through JDoodle without exposing credentials to browsers."""
    client_id = os.getenv("JDOODLE_CLIENT_ID", "")
    client_secret = os.getenv("JDOODLE_CLIENT_SECRET", "")
    if not client_id or not client_secret:
        raise HTTPException(503, "JDoodle is not configured. Set JDOODLE_CLIENT_ID and JDOODLE_CLIENT_SECRET in .env.")

    language, version_index = JDOODLE_LANGUAGES[body.language]
    payload = {
        "clientId": client_id,
        "clientSecret": client_secret,
        "script": body.code,
        "stdin": body.stdin,
        "language": language,
        "versionIndex": version_index,
        "compileOnly": False,
    }
    try:
        # Generous timeout + one retry: Render free-tier instances wake from sleep
        # and the first outbound connection to JDoodle can drop silently.
        async with httpx.AsyncClient(timeout=60) as client:
            response = None
            for attempt in range(2):
                try:
                    response = await client.post("https://api.jdoodle.com/v1/execute", json=payload)
                    response.raise_for_status()
                    break
                except httpx.TransportError as exc:
                    detail = f"{type(exc).__name__}: {exc or 'connection failed'}"
                    if attempt == 1:
                        raise HTTPException(502, f"JDoodle request failed: {detail}") from exc
            data = response.json()
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text
        raise HTTPException(502, f"JDoodle rejected the execution request: {detail}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"JDoodle request failed: {exc}") from exc
    except ValueError as exc:
        raise HTTPException(502, "JDoodle returned an invalid response.") from exc

    success = data.get("isExecutionSuccess")
    status = "Success" if success else "Failed"
    if data.get("compilationStatus") not in (None, 0):
        status = "Compilation Error"
    output = data.get("output") or ""
    error = data.get("error") or ""
    # JDoodle returns compiler/runtime text in `output` for failed executions.
    # Expose it as stderr so the UI can render diagnostics instead of treating it
    # as successful program output.
    return {
        "status": status,
        "stdout": output if success else "",
        "stderr": error or (output if not success else ""),
        "time": data.get("cpuTime"),
        "memory": data.get("memory"),
    }
ONLINECOMPILER_URL = "https://api.onlinecompiler.io/api/run-code-sync/"
# OnlineCompiler.io compiler ids (see https://www.onlinecompiler.io/docs/compilers).
ONLINECOMPILER_COMPILERS = {
    "python": "python-3.14",
    "javascript": "nodejs-24",
    "c": "gcc-15",
    "cpp": "g++-15",
    "java": "openjdk-25",
}

async def run_with_onlinecompiler(body: Execute) -> dict[str, Any]:
    """Run code remotely through OnlineCompiler.io without exposing the API key."""
    api_key = os.getenv("ONLINECOMPILER_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(503, "OnlineCompiler is not configured. Set ONLINECOMPILER_API_KEY in .env.")

    payload = {
        "compiler": ONLINECOMPILER_COMPILERS[body.language],
        "code": body.code,
        "input": body.stdin,
    }
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = None
            for attempt in range(2):
                try:
                    response = await client.post(
                        ONLINECOMPILER_URL,
                        headers={"Authorization": api_key, "Content-Type": "application/json"},
                        json=payload,
                    )
                    response.raise_for_status()
                    break
                except httpx.TransportError as exc:
                    detail = f"{type(exc).__name__}: {exc or 'connection failed'}"
                    if attempt == 1:
                        raise HTTPException(502, f"OnlineCompiler request failed: {detail}") from exc
            data = response.json()
    except httpx.HTTPStatusError as exc:
        try:
            detail = exc.response.json().get("error") or exc.response.text
        except ValueError:
            detail = exc.response.text
        raise HTTPException(502, f"OnlineCompiler rejected the execution request: {str(detail)[:500]}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"OnlineCompiler request failed: {exc}") from exc
    except ValueError as exc:
        raise HTTPException(502, "OnlineCompiler returned an invalid response.") from exc

    exit_code = data.get("exit_code")
    status = "Success" if exit_code == 0 else "Failed"
    if exit_code == 124:
        status = "Timeout"
    elif exit_code in (137, 153, 71):
        status = "Failed"
    return {
        "status": status,
        "stdout": data.get("output") or "",
        "stderr": data.get("error") or "",
        "time": data.get("time") or data.get("total"),
        "memory": data.get("memory"),
        "note": "onlinecompiler",
    }

def run_code_locally(code: str, language: str, stdin: str) -> dict[str, Any]:
    """Compile/run a single editor snapshot on the backend machine.

    Used automatically when JDoodle is not configured or cannot be reached so
    the user still gets real compiler output instead of "execution unavailable".
    """
    started = time.time()
    tmpdir = tempfile.mkdtemp(prefix="cfx-exec-")
    names = {"python": "main.py", "javascript": "main.js", "c": "main.c", "cpp": "main.cpp", "java": "Main.java"}
    filename = names.get(language)
    if not filename:
        raise HTTPException(400, f"Unsupported language: {language}")
    entry = Path(tmpdir) / filename
    if language == "java":
        public_class = re.search(r"public\s+(?:final\s+)?class\s+(\w+)", code)
        if public_class:
            filename = public_class.group(1) + ".java"
            entry = Path(tmpdir) / filename
    entry.write_text(code, encoding="utf-8")
    try:
        try:
            if language == "python":
                engine = _find("python3", "python")
                if not engine:
                    raise HTTPException(503, "python3 is not installed on the backend machine")
                result = subprocess.run([engine, str(entry)], cwd=tmpdir, input=stdin, capture_output=True, text=True, timeout=20)
            elif language == "javascript":
                engine = _find("node")
                if not engine:
                    raise HTTPException(503, "node is not installed on the backend machine")
                result = subprocess.run([engine, str(entry)], cwd=tmpdir, input=stdin, capture_output=True, text=True, timeout=20)
            elif language == "c":
                engine = _find("cc", "clang", "gcc")
                if not engine:
                    raise HTTPException(503, "A C compiler (cc/clang/gcc) is not installed on the backend machine")
                exe = str(Path(tmpdir) / "a.out")
                built = subprocess.run([engine, str(entry), "-o", exe], capture_output=True, text=True, timeout=30)
                if built.returncode != 0:
                    return {"status": "Compilation Error", "stdout": "", "stderr": built.stderr or built.stdout, "time": round(time.time() - started, 2), "memory": "local"}
                result = subprocess.run([exe], cwd=tmpdir, input=stdin, capture_output=True, text=True, timeout=20)
            elif language == "cpp":
                engine = _find("c++", "clang++", "g++")
                if not engine:
                    raise HTTPException(503, "A C++ compiler (c++/clang++/g++) is not installed on the backend machine")
                exe = str(Path(tmpdir) / "a.out")
                built = subprocess.run([engine, str(entry), "-o", exe], capture_output=True, text=True, timeout=30)
                if built.returncode != 0:
                    return {"status": "Compilation Error", "stdout": "", "stderr": built.stderr or built.stdout, "time": round(time.time() - started, 2), "memory": "local"}
                result = subprocess.run([exe], cwd=tmpdir, input=stdin, capture_output=True, text=True, timeout=20)
            else:
                javac = _find("javac")
                if not javac:
                    raise HTTPException(503, "javac is not installed on the backend machine")
                built = subprocess.run([javac, "-d", tmpdir, str(entry)], capture_output=True, text=True, timeout=30)
                if built.returncode != 0:
                    return {"status": "Compilation Error", "stdout": "", "stderr": built.stderr or built.stdout, "time": round(time.time() - started, 2), "memory": "local"}
                java = _find("java")
                if not java:
                    raise HTTPException(503, "java is not installed on the backend machine")
                result = subprocess.run([java, "-cp", tmpdir, Path(filename).stem], cwd=tmpdir, input=stdin, capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            return {"status": "Timeout", "stdout": "", "stderr": "Execution timed out after 20 seconds", "time": "20", "memory": "local"}
        return {
            "status": "Success" if result.returncode == 0 else "Failed",
            "stdout": result.stdout,
            "stderr": result.stderr,
            "time": round(time.time() - started, 2),
            "memory": "local",
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

async def run_code(body: Execute) -> dict[str, Any]:
    """Run through the online compilers (OnlineCompiler, then JDoodle); compile locally as a last resort."""
    errors: list[str] = []
    for runner in (run_with_onlinecompiler, run_with_jdoodle):
        try:
            return await runner(body)
        except HTTPException as exc:
            errors.append(str(exc.detail))
    try:
        result = await asyncio.to_thread(run_code_locally, body.code, body.language, body.stdin)
    except HTTPException:
        raise HTTPException(503, " | ".join(errors) or "No compiler is available")
    except Exception as exc:
        raise HTTPException(502, " | ".join(errors) or f"Execution failed: {exc}") from exc
    result["note"] = "local"
    return result

@app.post("/api/execute")
async def execute_current(body: Execute):
    """Run the exact editor snapshot, falling back to local compile when needed."""
    return await run_code(body)

ENTRY_PREFERENCES = ["main.py", "main.js", "index.js", "app.js", "Main.java", "main.c", "main.cpp", "main.cc", "main.cxx"]

def _project_dir(rid: str) -> Path:
    return store.project_path(rid) / "content"

def detect_project_entry(rid: str) -> str | None:
    project = store.load_project(rid) or {}
    paths = {n.get("path") for n in project.get("filesystem", []) if not n.get("is_directory")}
    for preferred in ENTRY_PREFERENCES:
        if preferred in paths:
            return preferred
    for p in sorted(paths):
        if p.rsplit(".", 1)[-1].lower() in {"py", "js", "c", "cpp", "cc", "cxx", "java"} and "/" not in p:
            return p
    return None

def _find(*progs: str) -> str | None:
    for prog in progs:
        found = shutil.which(prog)
        if found:
            return found
    return None

def run_project_locally(rid: str, entry: str, stdin: str) -> dict[str, Any]:
    """Execute a whole multi-file project from disk, VS Code style.

    Runs in the project's content directory so sibling imports/headers resolve
    naturally. Falls back engines are resolved via PATH; a 503 is raised when the
    required runtime is not installed on the backend machine.
    """
    content_root = _project_dir(rid)
    entry_path = content_root / store.sanitize_path(entry)
    if not entry_path.is_file():
        raise HTTPException(404, f"Entry file not found: {entry}")
    ext = entry_path.suffix.lower()
    started = time.time()
    tmpdir = tempfile.mkdtemp(prefix="cfx-run-")
    try:
        try:
            if ext == ".py":
                engine = _find("python3", "python")
                if not engine:
                    raise HTTPException(503, "python3 is not installed on the backend machine")
                result = subprocess.run([engine, str(entry_path)], cwd=content_root, input=stdin, capture_output=True, text=True, timeout=20)
            elif ext == ".js":
                engine = _find("node")
                if not engine:
                    raise HTTPException(503, "node is not installed on the backend machine")
                result = subprocess.run([engine, str(entry_path)], cwd=content_root, input=stdin, capture_output=True, text=True, timeout=20)
            elif ext == ".c":
                engine = _find("cc", "clang", "gcc")
                if not engine:
                    raise HTTPException(503, "A C compiler (cc/clang/gcc) is not installed on the backend machine")
                exe = str(Path(tmpdir) / "a.out")
                built = subprocess.run([engine, str(entry_path), "-o", exe], capture_output=True, text=True, timeout=30)
                if built.returncode != 0:
                    return {"status": "Compilation Error", "stdout": "", "stderr": built.stderr or built.stdout, "time": round(time.time() - started, 2), "memory": "local"}
                result = subprocess.run([exe], cwd=content_root, input=stdin, capture_output=True, text=True, timeout=20)
            elif ext in {".cpp", ".cc", ".cxx"}:
                engine = _find("c++", "clang++", "g++")
                if not engine:
                    raise HTTPException(503, "A C++ compiler (c++/clang++/g++) is not installed on the backend machine")
                exe = str(Path(tmpdir) / "a.out")
                built = subprocess.run([engine, str(entry_path), "-o", exe], capture_output=True, text=True, timeout=30)
                if built.returncode != 0:
                    return {"status": "Compilation Error", "stdout": "", "stderr": built.stderr or built.stdout, "time": round(time.time() - started, 2), "memory": "local"}
                result = subprocess.run([exe], cwd=content_root, input=stdin, capture_output=True, text=True, timeout=20)
            elif ext == ".java":
                engine = _find("javac")
                if not engine:
                    raise HTTPException(503, "javac is not installed on the backend machine")
                java_files = [str(p) for p in content_root.rglob("*.java")]
                built = subprocess.run([engine, "-d", tmpdir, *java_files], capture_output=True, text=True, timeout=30)
                if built.returncode != 0:
                    return {"status": "Compilation Error", "stdout": "", "stderr": built.stderr or built.stdout, "time": round(time.time() - started, 2), "memory": "local"}
                main_class = entry_path.stem
                java = _find("java")
                if not java:
                    raise HTTPException(503, "java is not installed on the backend machine")
                result = subprocess.run([java, "-cp", tmpdir, main_class], cwd=content_root, input=stdin, capture_output=True, text=True, timeout=20)
            else:
                raise HTTPException(400, f"Unsupported entry language: .{ext}")
        except subprocess.TimeoutExpired:
            return {"status": "Timeout", "stdout": "", "stderr": "Execution timed out after 20 seconds", "time": "20", "memory": "local"}
        return {
            "status": "Success" if result.returncode == 0 else "Failed",
            "stdout": result.stdout,
            "stderr": result.stderr,
            "time": round(time.time() - started, 2),
            "memory": "local",
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

@app.post("/api/rooms/{rid}/execute-project")
async def execute_project(rid: str, actor_id: str, body: RunProjectRequest):
    """Run the whole project (multi-file) directly on the backend machine."""
    r = get_room(rid); member = r.members.get(actor_id)
    if not member or member.role == "viewer":
        raise HTTPException(403, "Run permission denied")
    entry = (body.entry or "").strip() or detect_project_entry(rid)
    if not entry:
        raise HTTPException(400, "No runnable entry file in this project")
    await broadcast(rid, "execution:start", {"user": member.name})
    try:
        result = await asyncio.to_thread(run_project_locally, rid, entry, body.stdin)
    except HTTPException as exc:
        result = {"status": "Failed", "stdout": "", "stderr": str(exc.detail), "time": "—", "memory": "local"}
    result["entry"] = entry
    await broadcast(rid, "execution:result", result)
    return result
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_OPENROUTER_MODEL = "openai/gpt-4o-mini"

def _openrouter_key() -> str:
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    return "" if key.startswith("your-openrouter") else key

def _openrouter_model() -> str:
    return os.getenv("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL).strip() or DEFAULT_OPENROUTER_MODEL

async def _ai_generate(prompt: str, temperature: float, schema: dict | None = None) -> str:
    """Generate text through OpenRouter's OpenAI-compatible chat completions API."""
    key = _openrouter_key()
    if not key:
        raise HTTPException(503, "AI is not configured. Set OPENROUTER_API_KEY in the backend .env.")

    messages = [{"role": "user", "content": prompt}]
    if schema:
        messages.insert(0, {"role": "system", "content": (
            "Return only a valid JSON object matching this schema. Do not use markdown fences or extra text.\n"
            f"{json.dumps(schema)}"
        )})

    try:
        async with httpx.AsyncClient(timeout=90) as client:
            response = await client.post(
                OPENROUTER_URL,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={"model": _openrouter_model(), "messages": messages, "temperature": temperature},
            )
            response.raise_for_status()
            result = response.json()
            content = result["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
            if not isinstance(content, str) or not content.strip():
                raise HTTPException(502, "OpenRouter returned an empty response.")
            return content
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text[:500]
        raise HTTPException(502, f"OpenRouter request failed ({exc.response.status_code}): {detail}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"OpenRouter request failed: {exc}") from exc
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise HTTPException(502, "OpenRouter returned an unexpected response.") from exc

@app.get("/api/ai-status")
async def ai_status():
    """Expose provider readiness and model without ever returning the API key."""
    return {"provider": "OpenRouter", "model": _openrouter_model(), "configured": bool(_openrouter_key())}

RUNTIME_LANGUAGES = {"python", "javascript", "c", "cpp", "java"}
# Programs that stop because they expected stdin are not bugs. Without this the
# repair loop would "fix" EOFError by hard-coding inputs into the user's code.
_MISSING_INPUT_RE = re.compile(
    r"(EOFError|no more (?:lines|input)|NoSuchElementException|No line found|unexpected end of input|"
    r"EOF when reading|end of file|EOF on stdin)",
    re.I,
)
MAX_FIX_ATTEMPTS = 3

def _result_text(result: dict[str, Any]) -> str:
    """Human-readable failure text from an execution result."""
    stderr = str(result.get("stderr") or "").strip()
    stdout = str(result.get("stdout") or "").strip()
    return (stderr or stdout or f"Program exited with status {result.get('status')}")[:4000]

def _needs_input(result: dict[str, Any]) -> bool:
    return result.get("status") != "Success" and bool(_MISSING_INPUT_RE.search(str(result.get("stderr") or "")))

async def _check_code(code: str, language: str, stdin: str) -> dict[str, Any] | None:
    """Run a candidate program exactly like ▶ Run does, so AI output is verified.

    Local runtimes are tried first (fast and quota-free); the online compilers
    used by the Run button are the fallback. Returns None when this editor has
    no runtime for the language.
    """
    if language not in RUNTIME_LANGUAGES:
        return None
    try:
        return await asyncio.to_thread(run_code_locally, code, language, stdin)
    except HTTPException:
        pass
    except Exception:
        pass
    try:
        return await run_code(Execute(code=code, language=language, stdin=stdin))
    except HTTPException as exc:
        return {"status": "Unavailable", "stdout": "", "stderr": str(exc.detail), "time": "—", "memory": "—"}

def _parse_ai_json(text: str) -> dict[str, Any]:
    """Parse a JSON object even when the model wraps it in markdown fences."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned
        cleaned = cleaned.rsplit("```", 1)[0]
    try:
        data = json.loads(cleaned)
    except ValueError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start < 0 or end <= start:
            raise HTTPException(502, "AI did not return a valid JSON fix.")
        try:
            data = json.loads(cleaned[start:end + 1])
        except ValueError as exc:
            raise HTTPException(502, "AI did not return a valid JSON fix.") from exc
    if not isinstance(data, dict):
        raise HTTPException(502, "AI did not return a valid JSON fix.")
    return data

def _fix_prompt(code: str, language: str, error: str, stdin: str, attempt: int, needs_input: bool) -> str:
    stdin_block = stdin.strip() or "(none — the user did not provide program input)"
    error_block = error.strip() or "(the program currently runs without errors)"
    retry_note = ""
    if attempt > 1:
        retry_note = (
            "\nIMPORTANT: your previous fixed_code was executed and STILL FAILED. "
            f"The real error from that run is above. Return a different, working version.\n"
        )
    input_note = ""
    if needs_input:
        input_note = (
            "\nNOTE: the program stops because it is waiting for input (EOF). That is not a bug. "
            "Keep the program reading input normally — do NOT hard-code values, and return the code unchanged "
            "if this is the only problem.\n"
        )
    return f"""You are the AI debugger inside CodeFix AI, a collaborative coding IDE.
Language: {language}

Goal: return a corrected version of the program that compiles and runs successfully in this IDE.
Everything you return will be executed immediately, so fixed_code must be a complete, valid, runnable file.

Compiler/runtime output from the current code:
---
{error_block}
---

Program input (stdin) the user supplied (one value per line, may be empty):
---
{stdin_block}
---

Current source code:
```{language}
{code}
```
{retry_note}{input_note}
Rules:
- fixed_code MUST contain the whole file as it should be saved — never a diff, snippet, ellipsis, or placeholder.
- Fix every compiler/runtime error the output above reports. Do not just rename or delete failing features.
- Preserve the program's original behavior and language. Do not hard-code answers or stdin values.
- Do not add infinite loops, forced exits, or try/except blocks that hide real errors.
- If the current code really is correct, return it unchanged in fixed_code and leave explanation empty.

Respond with STRICT JSON only (no markdown fences, no commentary) in this exact shape:
{{
  "program_summary": "what this program does, in English",
  "how_it_works": ["clear step-by-step explanation in English"],
  "key_parts": ["important functions, variables, or concepts and what they do"],
  "root_cause": "short root-cause explanation of the error, or why there is none",
  "explanation": "what the fix changes and why (empty when no fix is needed)",
  "changes": ["concrete change 1", "concrete change 2"],
  "fixed_code": "the complete corrected source code"
}}"""

FIX_SCHEMA = {
    "type": "object",
    "properties": {
        "program_summary": {"type": "string"},
        "how_it_works": {"type": "array", "items": {"type": "string"}},
        "key_parts": {"type": "array", "items": {"type": "string"}},
        "root_cause": {"type": "string"},
        "explanation": {"type": "string"},
        "changes": {"type": "array", "items": {"type": "string"}},
        "fixed_code": {"type": "string"},
    },
    "required": ["program_summary", "how_it_works", "key_parts", "root_cause", "explanation", "changes", "fixed_code"],
}

async def run_ai_fix(body: AiRequest) -> dict[str, Any]:
    """Diagnose code and return a fix that was actually executed and verified.

    The model's first answer is only a draft: every candidate is run through the
    same executor as ▶ Run, and any remaining error is fed back to the model for
    another attempt. That way "Apply Fix" never installs code that still fails.
    """
    language = body.language
    stdin = body.stdin
    original = body.code
    error = body.stderr.strip()

    # Never trust a stale client error: run the current snapshot first.
    probe = await _check_code(original, language, stdin)
    checked = probe is not None and probe.get("status") not in {None, "Unavailable"}
    if checked:
        if probe.get("status") == "Success":
            error = ""
        else:
            error = _result_text(probe) or error

    data: dict[str, Any] = {}
    fixed = original
    verified: bool | None = None
    needs_input = checked and _needs_input(probe) if probe else False
    # The program stopped only because it wanted stdin. Rewriting it in that
    # case is what produced bogus "fixed the main module error" answers.
    only_needs_input = needs_input
    probe_ok = bool(probe) and probe.get("status") == "Success"
    attempts = 0
    current = original
    current_error = error

    for attempt in range(1, MAX_FIX_ATTEMPTS + 1):
        attempts = attempt
        prompt = _fix_prompt(current, language, current_error, stdin, attempt, needs_input)
        data = _parse_ai_json(await _ai_generate(prompt, 0.2, FIX_SCHEMA))
        candidate = str(data.get("fixed_code") or "").strip()
        if not candidate:
            candidate = current
        fixed = candidate
        check = await _check_code(candidate, language, stdin)
        if check is None:
            verified = None
            break
        if check.get("status") == "Success":
            verified = True
            break
        if _needs_input(check):
            needs_input = True
            verified = None
            current_error = _result_text(check)
            break
        verified = False
        current_error = _result_text(check)
        current = candidate

    if probe_ok:
        # It already runs. Never let the model rewrite working code just to
        # look useful — the user only gets the explanation.
        fixed = original
        verified = True
        data["explanation"] = ""
        data["changes"] = []
        data["root_cause"] = "No errors found — the current code compiled and ran successfully."

    if only_needs_input:
        # Never hand back a rewritten program for a run that merely lacked input:
        # the source was fine, the run just had nothing on stdin.
        fixed = original
        verified = None
        data["explanation"] = ""
        data["changes"] = []
        data["root_cause"] = (
            "This is not a code error: the program is waiting for keyboard input and the run provided none. "
            "The code is left unchanged — open the Input tab, enter the values the program should read "
            "(one per line), then press ▶ Run with this input."
        )

    return {
        "base_version": int(time.time()),
        "program_summary": data.get("program_summary", ""),
        "how_it_works": data.get("how_it_works", []),
        "key_parts": data.get("key_parts", []),
        "root_cause": data.get("root_cause", "Review required."),
        "explanation": data.get("explanation", ""),
        "changes": data.get("changes", []),
        "fixed_code": fixed or original,
        # Verification metadata lets the UI promise "this now runs" honestly.
        "verified": verified,
        "verification_error": "" if verified else current_error,
        "needs_input": needs_input,
        "attempts": attempts,
    }
async def run_ai_ask(prompt: str) -> dict[str, str]:
    """Answer any question / write a program through the AI Ask chat."""
    prompt_text = (f"You are the AI assistant inside a collaborative coding platform. "
                   f"Always answer in clear English, helpfully and concisely. When you include code, put the complete "
                   f"program inside a single markdown fenced code block. Do not interleave multiple blocks.\n\n"
                   f"User question:\n{prompt}")
    text = await _ai_generate(prompt_text, 0.4)
    return {"answer": text.strip()}
@app.post("/api/ask")
async def ai_ask(body: AskRequest):
    """AI Ask sidebar: answer any question or write a program through OpenRouter."""
    return await run_ai_ask(body.prompt)
@app.post("/api/ai-fix")
async def ai_fix_current(body: AiRequest):
    """Analyze the exact editor snapshot with AI and return a fix proposal."""
    return await run_ai_fix(body)

# --- AI Test: fill-in-the-blank exercises, never a finished solution ---------
class TestCase(BaseModel):
    name: str = Field(default="", max_length=160)
    stdin: str = Field(default="", max_length=20_000)
    expected_output: str = Field(default="", max_length=20_000)

class AiTestRequest(BaseModel):
    code: str = Field(default="", max_length=100_000)
    language: str = Field(default="python", max_length=40)
    topic: str = Field(default="", max_length=200)

class CheckAnswerRequest(BaseModel):
    code: str = Field(max_length=100_000)
    language: str = Field(default="python", max_length=40)
    tests: list[TestCase] = Field(default_factory=list, max_length=20)

TEST_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "task": {"type": "string"},
        "template_code": {"type": "string"},
        "blanks": {"type": "array", "items": {"type": "string"}},
        "hints": {"type": "array", "items": {"type": "string"}},
        "reference_code": {"type": "string"},
        "tests": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "stdin": {"type": "string"},
                    "expected_output": {"type": "string"},
                },
                "required": ["name", "stdin", "expected_output"],
            },
        },
    },
    "required": ["title", "task", "template_code", "blanks", "hints", "reference_code", "tests"],
}

def _test_prompt(code: str, language: str, topic: str) -> str:
    context = ""
    if code.strip():
        context = f"""
The user is currently working on this {language} file — base the exercise on the same
idea, but leave the important logic for the user to write:
```{language}
{code[:6000]}
```
"""
    topic_line = f"Exercise topic: {topic.strip()}" if topic.strip() else "Exercise topic: choose something useful for the file above."
    return f"""You are a programming tutor creating a hands-on practice exercise.
Language: {language}
{topic_line}
{context}
Build a FILL-IN-THE-BLANK exercise, not a finished program:
- template_code must be a complete, runnable file EXCEPT for the parts the user must write.
- Every gap must be an EMPTY placeholder that cannot work yet: leave it as
  "raise NotImplementedError(\"TODO: implement ...\")" (Python), "throw new Error('TODO: ...')" (JS/Java),
  or a "/* TODO: implement ... */" block with no code (C/C++).
- The template MUST fail the tests until the user fills the gaps. Never leave working logic behind a TODO comment.
- Do NOT put the answer anywhere in template_code: no commented-out solution, no unused helper that solves it,
  and no leftover copy of the original working method next to the empty one.
- Put only 1-3 small gaps, each one focused on the lesson.
- blanks: short descriptions of what belongs in each TODO (questions, not answers).
- hints: 1-3 nudges that explain the idea without giving the code away.
- reference_code: the COMPLETE working solution with every TODO filled in. It stays private on the
  server — it is only used to compute the expected outputs, and is never shown to the user.
- tests: 2-4 cases that define correct behavior. "stdin" is what the program types/reads.
  Make the program's behavior depend on stdin (read values with input()/scanf/Scanner/etc.) so the
  cases differ; if the template hardcodes its sample values, keep a single case with empty stdin.
  "expected_output" must be the exact stdout of reference_code for that stdin, plain program output
  only (no prompts or labels) so it can be compared automatically.

Respond with STRICT JSON only (no markdown fences, no commentary):
{{
  "title": "short exercise title",
  "task": "what the user must accomplish, in clear English",
  "template_code": "the partial program with TODO markers",
  "blanks": ["what to write at TODO 1", "what to write at TODO 2"],
  "hints": ["hint without revealing the answer"],
  "reference_code": "the complete worked solution (private, never shown)",
  "tests": [{{"name": "case 1", "stdin": "input the program reads", "expected_output": "exact stdout"}}]
}}"""

def _normalize_output(text: str) -> str:
    """Compare program output ignoring trailing spaces and blank lines."""
    lines = [line.rstrip() for line in str(text or "").replace("\r\n", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)

# Markers that prove a template really has gaps the user must fill.
_GAP_RE = re.compile(r"(TODO|FIXME|NotImplementedError|throw new Error|raise NotImplementedError|your code here|\.\.\.)", re.I)

async def _make_exercise(body: AiTestRequest, feedback: str = "") -> tuple[dict[str, Any], str]:
    """Generate one exercise and report a problem with it ("" when it is usable)."""
    prompt = _test_prompt(body.code, body.language, body.topic) + feedback
    data = _parse_ai_json(await _ai_generate(prompt, 0.45, TEST_SCHEMA))
    template = str(data.get("template_code") or "").strip()
    if not template:
        raise HTTPException(502, "AI did not return an exercise template.")
    tests: list[dict[str, str]] = []
    for case in data.get("tests") or []:
        if not isinstance(case, dict):
            continue
        tests.append({
            "name": str(case.get("name") or f"case {len(tests) + 1}")[:160],
            "stdin": str(case.get("stdin") or "")[:20_000],
            "expected_output": str(case.get("expected_output") or "")[:20_000],
        })
    if not tests:
        raise HTTPException(502, "AI did not return any test cases for this exercise.")

    runnable = body.language in RUNTIME_LANGUAGES
    # Expected outputs are computed by actually running the private reference
    # solution, so a wrong guess from the model can never mark correct work as
    # failing (or accept wrong work). The reference itself is dropped below.
    reference = str(data.get("reference_code") or "").strip()
    if reference and runnable:
        verified_tests: list[dict[str, str]] = []
        for case in tests:
            outcome = await _check_code(reference, body.language, case["stdin"])
            # A case the reference solution itself cannot run is unusable: its
            # expected output would be a guess, so it is dropped entirely.
            if outcome and outcome.get("status") == "Success":
                case["expected_output"] = _normalize_output(str(outcome.get("stdout") or ""))
                verified_tests.append(case)
        if verified_tests:
            tests = verified_tests

    problem = ""
    if not _GAP_RE.search(template):
        problem = (
            "template_code contains no TODO gap markers, so the important logic is already written. "
            "Leave a real gap (raise NotImplementedError / throw new Error / /* TODO: ... */ with no code) "
            "and mark it with a TODO comment."
        )
    elif reference and template.strip() == reference.strip():
        problem = "template_code is identical to the reference solution. Remove the logic the user must write."
    elif runnable:
        solved = True
        for case in tests:
            outcome = await _check_code(template, body.language, case["stdin"])
            ok = (
                outcome is not None
                and outcome.get("status") == "Success"
                and _normalize_output(str(outcome.get("stdout") or "")) == _normalize_output(case["expected_output"])
            )
            if not ok:
                solved = False
                break
        if solved:
            problem = (
                "template_code already passes every test, so there is nothing to practice. "
                "Replace the logic the user must write with an empty TODO placeholder."
            )

    return {
        "language": body.language,
        "title": str(data.get("title") or "Practice exercise")[:160],
        "task": str(data.get("task") or "")[:4000],
        "template_code": template,
        "blanks": [str(b)[:300] for b in data.get("blanks") or []][:10],
        "hints": [str(h)[:400] for h in data.get("hints") or []][:10],
        "tests": tests[:8],
        # The answer travels with the exercise but the UI keeps it hidden behind
        # a "Show answer" button, so it is never inserted or shown by default.
        "solution_code": reference,
        "solution_available": bool(reference),
    }, problem

@app.post("/api/ai-test")
async def ai_test(body: AiTestRequest):
    """Create a fill-in-the-blank exercise, never a finished solution.

    The template is verified to fail its own tests before it is returned, so the
    user always has something real to write. If the model hands back an already
    solved template it is asked again with that feedback.
    """
    payload, problem = await _make_exercise(body)
    for _ in range(2):
        if not problem:
            break
        payload, problem = await _make_exercise(body, f"\n\nYour previous attempt was rejected: {problem}")
    if problem:
        raise HTTPException(502, f"AI could not build a usable exercise ({problem}) Try again, or change the topic.")
    return payload

@app.post("/api/ai-test/check")
async def check_answer(body: CheckAnswerRequest):
    """Grade the user's code against the exercise's test cases by running it."""
    if body.language not in RUNTIME_LANGUAGES:
        raise HTTPException(400, f"{body.language} cannot be executed here, so answers cannot be checked automatically.")
    if not body.tests:
        raise HTTPException(400, "No test cases to check against.")
    results: list[dict[str, Any]] = []
    passed = 0
    for case in body.tests:
        outcome = await _check_code(body.code, body.language, case.stdin)
        if outcome is None:
            raise HTTPException(400, f"{body.language} cannot be executed here.")
        actual = str(outcome.get("stdout") or "")
        expected = case.expected_output
        ok = outcome.get("status") == "Success" and _normalize_output(actual) == _normalize_output(expected)
        if ok:
            passed += 1
        results.append({
            "name": case.name or f"case {len(results) + 1}",
            "passed": ok,
            "stdin": case.stdin,
            "expected_output": expected,
            "actual_output": actual,
            "stderr": str(outcome.get("stderr") or "")[:4000],
            "status": outcome.get("status"),
        })
    return {
        "passed": passed,
        "total": len(results),
        "all_passed": passed == len(results),
        "results": results,
    }

@app.post("/api/rooms/{rid}/ai-fix")
async def ai_fix(rid: str, actor_id: str, body: AiRequest):
    r=get_room(rid); member=r.members.get(actor_id)
    if not member or member.role=="viewer": raise HTTPException(403,"AI permission denied")
    suggestion = await run_ai_fix(body)
    await broadcast(rid,"ai:fix_ready",suggestion); return suggestion
@app.websocket("/ws/rooms/{rid}/{uid}")
async def websocket(ws: WebSocket, rid: str, uid: str):
    r=get_room(rid)
    is_member=uid in r.members; is_pending=uid in r.pending
    if not (is_member or is_pending): await ws.close(code=4403); return
    await ws.accept(); sockets[rid][uid] = ws
    if is_member:
        await ws.send_json({"event": "room:members", "data": [m.model_dump() for m in r.members.values()]})
        await ws.send_json({"event": "presence:states", "data": _snapshot(rid)})
        await ws.send_json({"event": "session:state", "data": {"ends_at": r.ends_at, "minutes": r.minutes}})
        await broadcast(rid, "room:user_joined", r.members[uid].model_dump(), uid)
    try:
        while True:
            event = await ws.receive_json()
            # Event payloads are bounded and permissions are enforced for state-changing actions.
            ev = event.get("event")
            data = event.get("data", {}) or {}
            if ev == "editor:activefile" and uid in r.members:
                path = data.get("path") or data.get("file") or ""
                if path:
                    active_files[rid][uid] = {"path": path, "name": r.members[uid].name}
                else:
                    active_files[rid].pop(uid, None)
                await broadcast(rid, "presence:update", _snapshot(rid))
            elif ev in {"chat:message", "editor:cursor", "editor:selection", "typing", "execution:start", "execution:result", "ai:fix_ready", "file:renamed", "file:deleted"}:
                await broadcast(rid, ev, data, uid)
    except WebSocketDisconnect: pass
    finally:
        if sockets[rid].get(uid) is ws: sockets[rid].pop(uid, None)
        if is_member:
            active_files[rid].pop(uid, None)
            await broadcast(rid, "room:user_left", {"id": uid})
            await broadcast(rid, "presence:update", _snapshot(rid))
@app.get("/health")
async def health(): return {"status":"ok"}
@app.get("/api/network")
async def network():
    """Report the LAN IP of the machine the backend runs on, so localhost users
    can generate a share link/QR that phones on the same Wi-Fi can open."""
    ip = "0.0.0.0"; s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]
    except OSError: pass
    finally: s.close()
    return {"ip": ip, "port": 5173}
