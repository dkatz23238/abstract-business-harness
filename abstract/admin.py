"""Admin API: manage users; rewrite a profile's files, env, and reload.

Trusted-developer surface: every route needs a user with the admin role.
Every mutating write is validated in a temp copy first; on success the
previous file is copied to profiles/<id>/_history/<utc>_<relpath>.
Env values are never written into the audit copies.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import plugins, profile as profile_mod
from .api_docs import (
    ADMIN,
    ApiKeyResponse,
    CreatedUserResponse,
    CreateUserBody,
    EnvValueBody,
    UpdateUserBody,
    UserOut,
    text_request_body,
)
from .profile import ProfileError, delete_secret, write_secret
from .users import UserError


_ALLOWED_SKILL = "SKILL.md"
_PREVIEW_CHARS = 240


def _preview(text: str, n: int = _PREVIEW_CHARS) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= n:
        return collapsed
    cut = collapsed[: n + 1]
    space = cut.rfind(" ")
    snippet = cut[:space] if space > n // 2 else collapsed[:n]
    return snippet.rstrip(".,;:—-") + "…"


def _tools_payload(p) -> list[dict]:
    rows = {row["name"]: row for row in plugins.inventory(p)}
    if not p.tools_dir.exists():
        return list(rows.values())
    out = []
    for path in sorted(p.tools_dir.glob("*.py")):
        row = rows.get(path.name)
        if row is None:
            row = {"name": path.name, "functions": 0, "helper": True, "names": [], "entries": []}
        out.append(row)
    return out


def _require_admin(request: Request) -> JSONResponse | None:
    user = getattr(request.state, "user", None)
    if user is None:
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    if not user.is_admin:
        return JSONResponse({"detail": "admin role required"}, status_code=403)
    return None


def _audit(profile_path: Path, rel: str, previous: bytes | None) -> None:
    if previous is None:
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = profile_path / "_history" / f"{stamp}_{rel.replace('/', '_')}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(previous)


def _audit_env(state, name: str, note: bytes) -> None:
    """Record that a variable changed, never its value.

    Deployments often mount the profile read-only, so the record falls back to
    the data root, next to the secrets file. The secret is already saved by
    now: a failed record must not stop the reload that makes it take effect.
    """
    error: OSError | None = None
    for root in (state.profile_path, state.profile.data_dir):
        try:
            return _audit(root, f"env/{name}", note)
        except OSError as exc:
            error = exc
    print(f"[admin] could not record the change to {name}: {error!r}", file=sys.stderr)


def _validate_copy(src: Path) -> list[str]:
    """Load + import tools from a directory; return problems (empty = ok)."""
    try:
        p = profile_mod.load(src)
    except ProfileError as exc:
        return list(exc.problems)
    missing = p.missing_env()
    if missing:
        return [f"required environment variable {n} is not set" for n in missing]
    try:
        plugins.load(p, reload=True)
    except plugins.PluginError as exc:
        return list(exc.problems)
    except Exception as exc:
        return [f"{type(exc).__name__}: {exc}"]
    return []


_INSTRUCTIONS_EXAMPLE = "Write the report in the house style.\n\n{{ core.execution }}\n"
_TOML_EXAMPLE = '[profile]\nname = "Example Agent"\ndescription = "A sample profile."\n'
_TOOL_EXAMPLE = (
    'def get_post(post_id: int) -> dict:\n    """Fetch one post."""\n    return {"id": post_id}\n'
)
_SKILL_EXAMPLE = (
    "---\nname: filing-review\ndescription: Review one filing.\n---\n\n"
    "Review one filing at a time.\n"
)


def mount(app: FastAPI, state) -> None:
    @app.get("/admin/profile", tags=[ADMIN], summary="Profile editor snapshot")
    async def admin_get(request: Request):
        """Toml, instruction preview, tools, skills, and env status for the loaded profile."""
        if err := _require_admin(request):
            return err
        p = state.profile
        skills = []
        if p.skills_dir.exists():
            inline = set(p.skills.inline)
            deferred = set(p.skills.deferred)
            for folder in sorted(p.skills_dir.iterdir(), key=lambda s: s.name):
                if not folder.is_dir():
                    continue
                if folder.name in inline:
                    load = "inline"
                elif folder.name in deferred:
                    load = "deferred"
                else:
                    load = "unused"
                skills.append({"name": folder.name, "load": load})
        rendered = p.render(p.instructions_template, where="instructions.md")
        return {
            "id": p.id,
            "name": p.name,
            "description": p.description,
            "model": p.model.spec,
            "code_tool": p.code_tool.name,
            "hash": p.hash,
            "reload_key": p.reload_key,
            "toml": p.raw_toml,
            "instructions_preview": _preview(rendered),
            "instructions_chars": len(rendered),
            "tools": _tools_payload(p),
            "skills": skills,
            "env": p.env_status(),
        }

    _mount_users(app, state)

    @app.post("/admin/profile/reload", tags=[ADMIN], summary="Reload the profile from disk")
    async def admin_reload(request: Request):
        """Re-read the profile directory and drop cached agents. This route has no body."""
        if err := _require_admin(request):
            return err
        p = state.reload_from_disk()
        return {"ok": True, "hash": p.hash}

    @app.get(
        "/admin/profile/profile.toml",
        tags=[ADMIN],
        summary="Read profile.toml",
        response_class=PlainTextResponse,
    )
    async def get_toml(request: Request):
        """Raw `profile.toml` for the loaded profile."""
        return _get_text(request, state, "profile.toml")

    @app.get(
        "/admin/profile/instructions.md",
        tags=[ADMIN],
        summary="Read instructions.md",
        response_class=PlainTextResponse,
    )
    async def get_instructions(request: Request):
        """Raw `instructions.md` template, including `{{ core.* }}` placeholders."""
        return _get_text(request, state, "instructions.md")

    @app.post(
        "/admin/profile/render-instructions",
        tags=[ADMIN],
        summary="Preview rendered instructions",
        response_class=PlainTextResponse,
        response_description="Instructions after `{{ core.* }}` placeholders are filled in.",
        responses={
            422: {
                "description": (
                    "The template uses an unknown placeholder or otherwise failed to render."
                )
            }
        },
        openapi_extra=text_request_body(
            "UTF-8 `instructions.md` template, including `{{ core.* }}` placeholders. "
            "The response is the text the model would see.",
            _INSTRUCTIONS_EXAMPLE,
        ),
    )
    async def render_instructions(request: Request):
        """Render an instructions template against the loaded profile without saving it."""
        if err := _require_admin(request):
            return err
        try:
            text = (await request.body()).decode("utf-8")
        except UnicodeDecodeError:
            return JSONResponse({"detail": "body must be utf-8 text"}, status_code=400)
        try:
            rendered = state.profile.render(text, where="instructions.md")
        except ProfileError as exc:
            return JSONResponse(
                {"detail": "render failed", "problems": list(exc.problems)},
                status_code=422,
            )
        return PlainTextResponse(rendered)

    @app.get(
        "/admin/profile/tools/{name}",
        tags=[ADMIN],
        summary="Read a tool module",
        response_class=PlainTextResponse,
    )
    async def get_tool(name: str, request: Request):
        """Python source for one file in the profile's `tools/` directory."""
        if not name.endswith(".py") or "/" in name or name.startswith("."):
            return JSONResponse({"detail": "invalid tool name"}, status_code=400)
        return _get_text(request, state, f"tools/{name}")

    @app.get(
        "/admin/profile/skills/{skill}/SKILL.md",
        tags=[ADMIN],
        summary="Read a skill",
        response_class=PlainTextResponse,
    )
    async def get_skill(skill: str, request: Request):
        """`SKILL.md` for one skill directory."""
        if "/" in skill or skill.startswith("."):
            return JSONResponse({"detail": "invalid skill name"}, status_code=400)
        return _get_text(request, state, f"skills/{skill}/{_ALLOWED_SKILL}")

    @app.put(
        "/admin/profile/instructions.md",
        tags=[ADMIN],
        summary="Replace instructions.md",
        responses={
            422: {"description": "The template failed validation against a copy of the profile."}
        },
        openapi_extra=text_request_body(
            "Full UTF-8 replacement for `instructions.md`. Validated, then saved and reloaded.",
            _INSTRUCTIONS_EXAMPLE,
        ),
    )
    async def put_instructions(request: Request):
        """Replace `instructions.md`. The previous file is copied into `_history/`."""
        return await _put_text(request, state, "instructions.md")

    @app.put(
        "/admin/profile/profile.toml",
        tags=[ADMIN],
        summary="Replace profile.toml",
        responses={
            422: {"description": "The toml failed validation against a copy of the profile."}
        },
        openapi_extra=text_request_body(
            "Full UTF-8 replacement for `profile.toml`. Validated, then saved and reloaded.",
            _TOML_EXAMPLE,
        ),
    )
    async def put_toml(request: Request):
        """Replace `profile.toml`. The previous file is copied into `_history/`."""
        return await _put_text(request, state, "profile.toml")

    @app.put(
        "/admin/profile/tools/{name}",
        tags=[ADMIN],
        summary="Write a tool module",
        responses={422: {"description": "The module failed to import from a copy of the profile."}},
        openapi_extra=text_request_body(
            "Full UTF-8 Python source for `tools/{name}`. `name` must be a single `*.py` filename.",
            _TOOL_EXAMPLE,
        ),
    )
    async def put_tool(name: str, request: Request):
        """Create or replace one tool module. The previous file is copied into `_history/`."""
        if not name.endswith(".py") or "/" in name or name.startswith("."):
            return JSONResponse({"detail": "invalid tool name"}, status_code=400)
        return await _put_text(request, state, f"tools/{name}")

    @app.delete("/admin/profile/tools/{name}", tags=[ADMIN], summary="Delete a tool module")
    async def delete_tool(name: str, request: Request):
        """Delete one tool module and reload. The previous file is copied into `_history/`."""
        if err := _require_admin(request):
            return err
        if not name.endswith(".py") or "/" in name:
            return JSONResponse({"detail": "invalid tool name"}, status_code=400)
        path = state.profile.tools_dir / name
        if not path.exists():
            return JSONResponse({"detail": "not found"}, status_code=404)
        _audit(state.profile_path, f"tools/{name}", path.read_bytes())
        path.unlink()
        state.reload_from_disk()
        return {"ok": True}

    @app.put(
        "/admin/profile/skills/{skill}/SKILL.md",
        tags=[ADMIN],
        summary="Write a skill",
        responses={
            422: {"description": "The skill failed validation against a copy of the profile."}
        },
        openapi_extra=text_request_body(
            "Full UTF-8 replacement for `skills/{skill}/SKILL.md`.",
            _SKILL_EXAMPLE,
        ),
    )
    async def put_skill(skill: str, request: Request):
        """Create or replace one skill file. The previous file is copied into `_history/`."""
        if "/" in skill or skill.startswith("."):
            return JSONResponse({"detail": "invalid skill name"}, status_code=400)
        return await _put_text(request, state, f"skills/{skill}/{_ALLOWED_SKILL}")

    @app.get("/admin/profile/env", tags=[ADMIN], summary="Environment variable status")
    async def env_list(request: Request):
        """Which declared variables are set, and where the value comes from.

        Values themselves are omitted.
        """
        if err := _require_admin(request):
            return err
        return {"env": state.profile.env_status()}

    @app.put(
        "/admin/profile/env/{name}",
        tags=[ADMIN],
        summary="Set an environment variable",
        responses={
            409: {"description": "The process environment sets this variable and would win."}
        },
    )
    async def env_set(name: str, request: Request, body: EnvValueBody):
        """Write one variable into the secrets file and reload.

        The audit copy records that the variable changed and leaves the value out.
        """
        if err := _require_admin(request):
            return err
        if override := state.profile.env_override(name):
            return JSONResponse(
                {
                    "detail": (
                        f"{override} is set in the server's environment, which wins over "
                        "values saved here. Nothing was changed. Remove it there and restart "
                        f"the server, then set {name} here."
                    )
                },
                status_code=409,
            )
        write_secret(state.profile, name, body.value)
        _audit_env(state, name, b"(value omitted)\n")
        state.reload_from_disk()
        return {"ok": True, "name": name}

    @app.delete(
        "/admin/profile/env/{name}",
        tags=[ADMIN],
        summary="Delete an environment variable",
    )
    async def env_delete(name: str, request: Request):
        """Remove one variable from the secrets file and reload."""
        if err := _require_admin(request):
            return err
        delete_secret(state.profile, name)
        _audit_env(state, name, b"(deleted)\n")
        state.reload_from_disk()
        return {"ok": True}


def _mount_users(app: FastAPI, state) -> None:
    _not_found = {404: {"description": "No such user."}}

    @app.get("/admin/users", tags=[ADMIN], summary="List users")
    async def list_users(request: Request):
        """Every account with its role and visibility."""
        if err := _require_admin(request):
            return err
        return {"users": [u.public() for u in state.users.all()]}

    @app.post(
        "/admin/users",
        tags=[ADMIN],
        summary="Create a user",
        status_code=201,
        response_model=CreatedUserResponse,
        responses={400: {"description": "Invalid or duplicate username, or a short password."}},
    )
    def create_user(body: CreateUserBody, request: Request):
        """Add an account. The response carries the user's API key, shown only here."""
        if err := _require_admin(request):
            return err
        try:
            user, key = state.users.create(
                body.username, body.password, role=body.role, visibility=body.visibility
            )
        except UserError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        return JSONResponse({"user": user.public(), "api_key": key}, status_code=201)

    @app.patch(
        "/admin/users/{username}",
        tags=[ADMIN],
        summary="Change a user",
        response_model=UserOut,
        responses={400: {"description": "Invalid value."}, **_not_found},
    )
    def update_user(username: str, body: UpdateUserBody, request: Request):
        """Change role, visibility, or password. A new password ends that user's sessions."""
        if err := _require_admin(request):
            return err
        try:
            user = state.users.update(
                username, role=body.role, visibility=body.visibility, password=body.password
            )
        except KeyError:
            return JSONResponse({"detail": "no such user"}, status_code=404)
        except UserError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        return user.public()

    @app.post(
        "/admin/users/{username}/api-key",
        tags=[ADMIN],
        summary="Rotate a user's API key",
        response_model=ApiKeyResponse,
        responses=_not_found,
    )
    async def rotate_user_api_key(username: str, request: Request):
        """Replace one user's API key. The new key is returned once."""
        if err := _require_admin(request):
            return err
        try:
            return {"api_key": state.users.rotate_api_key(username)}
        except KeyError:
            return JSONResponse({"detail": "no such user"}, status_code=404)

    @app.delete(
        "/admin/users/{username}",
        tags=[ADMIN],
        summary="Delete a user",
        responses={400: {"description": "That user cannot be deleted."}, **_not_found},
    )
    async def delete_user(
        username: str,
        request: Request,
        purge: bool = Query(
            False, description="Also delete the user's threads and workspaces from disk."
        ),
    ):
        """Remove an account. Their folder stays on disk (admins can still read it) unless `purge`."""
        if err := _require_admin(request):
            return err
        if username == request.state.user.username:
            return JSONResponse({"detail": "you cannot delete yourself"}, status_code=400)
        try:
            state.users.delete(username)
        except KeyError:
            return JSONResponse({"detail": "no such user"}, status_code=404)
        except UserError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        if purge:
            shutil.rmtree(state.profile.users_dir / username, ignore_errors=True)
        return {"ok": True, "purged": purge}


def _get_text(request: Request, state, rel: str) -> JSONResponse | PlainTextResponse:
    if err := _require_admin(request):
        return err
    path = state.profile_path / rel
    if not path.is_file():
        return JSONResponse({"detail": "not found"}, status_code=404)
    return PlainTextResponse(path.read_text())


async def _put_text(request: Request, state, rel: str) -> JSONResponse:
    if err := _require_admin(request):
        return err
    body = await request.body()
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return JSONResponse({"detail": "body must be utf-8 text"}, status_code=400)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp) / "profile"
        shutil.copytree(
            state.profile_path,
            tmp_path,
            ignore=shutil.ignore_patterns("_history", "__pycache__", "*.pyc"),
        )
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)
        problems = _validate_copy(tmp_path)
        if problems:
            return JSONResponse({"detail": "validation failed", "problems": problems}, status_code=422)

    real = state.profile_path / rel
    previous = real.read_bytes() if real.exists() else None
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_text(text)
    _audit(state.profile_path, rel, previous)
    state.reload_from_disk()
    return JSONResponse({"ok": True, "hash": state.profile.hash})
