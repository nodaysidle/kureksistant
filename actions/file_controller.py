import os
import re
import shutil
import platform
from pathlib import Path
from datetime import datetime
from typing import Callable

try:
    import send2trash
    _SEND2TRASH = True
except ImportError:
    _SEND2TRASH = False

from core import confirm
from core.undo import push_undo
from actions import _safe_paths
from actions.codebase import _is_dynamic_secret, is_secret_file

_OS = platform.system()  # "Windows" | "Darwin" | "Linux"

# Undo keeps a file's previous contents in memory so `write` can be reversed.
# Above this size it does not — a 200 MB log would sit in RAM for the rest of
# the session to protect an edit nobody is going to take back.
_UNDO_CONTENT_LIMIT = 1_000_000


def _undo_move(src: Path, dst: Path):
    """Reverse of a move: put it back where it came from."""
    def _fn():
        if not dst.exists():
            return f"'{dst.name}' is no longer there — nothing moved back."
        src.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dst), str(src))
        return f"'{src.name}' is back in {src.parent.name}/."
    return _fn


def _undo_create(target: Path):
    """Reverse of a create: remove what we made — and only if we still made it.

    Deliberately refuses to touch a directory that has since been filled: the
    undo for 'create a folder' is not 'delete whatever ended up in it'."""
    def _fn():
        if not target.exists():
            return f"'{target.name}' is already gone."
        if target.is_dir():
            if any(target.iterdir()):
                return (f"'{target.name}' is not empty any more — "
                        f"leaving it alone rather than deleting your files.")
            target.rmdir()
        else:
            target.unlink()
        return f"Removed '{target.name}'."
    return _fn


def _undo_write(target: Path, previous: str | None):
    """Reverse of a write: restore the old contents, or remove a file that did
    not exist before the write created it."""
    def _fn():
        if previous is None:
            if target.exists():
                target.unlink()
                return f"Removed '{target.name}' — it did not exist before."
            return f"'{target.name}' is already gone."
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(previous, encoding="utf-8")
        return f"Restored the previous contents of '{target.name}'."
    return _fn


def _restore_from_trash(original: Path) -> str:
    """Best-effort undelete.

    delete_file uses send2trash, so the file lands in the desktop Trash where
    the person can also find it themselves. Pulling it back out automatically
    is not supported here; this says where the file is instead of pretending
    the restore failed — the file is not lost either way."""
    return (f"'{original.name}' is in the Trash — I could not pull it back "
            f"automatically, but it is there and can be restored by hand.")


_SAFE_ROOTS: list[Path] = [
    Path.home(),
]

def _is_safe_path(target: Path) -> bool:
    """Is the given path inside _SAFE_ROOTS? If not, reject the operation."""
    try:
        resolved = target.resolve()
        return any(
            resolved == root.resolve() or resolved.is_relative_to(root.resolve())
            for root in _SAFE_ROOTS
        )
    except Exception:
        return False


def secret_file_refusal(target: Path) -> str | None:
    """The refusal when a file tool must not read target, else None. Checks the path as given and
    after symlinks against actions/codebase.py's credential files and anything under ~/.ssh, so a
    link or a bare name in the notes folder cannot get round it. Shell dotfiles and other config
    stay readable: _safe_paths.is_sensitive guards writes, not reads. /proc is refused whole: a
    process's environ holds every key the daemon loaded."""
    real = _safe_paths.resolve(target)
    if (is_secret_file(target) or is_secret_file(real) or _is_dynamic_secret(real)
            or real.is_relative_to(_safe_paths.resolve(Path.home() / ".ssh"))
            or Path(target).is_relative_to("/proc") or real.is_relative_to("/proc")):
        return (f"Refused: '{target.name}' may hold credentials (.env, keys, tokens, SSH files or "
                "a process environment), so file tools do not read it.")
    return None


def secret_escape_refusal(src: Path, dst: Path) -> str | None:
    """Refuse copying, moving or renaming a secret to a name the read check would let through."""
    refusal = secret_file_refusal(src)
    return refusal if refusal and not secret_file_refusal(dst) else None

def _get_desktop() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DESKTOP_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Desktop"

def _get_downloads() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DOWNLOAD_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Downloads"

def _get_documents() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DOCUMENTS_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Documents"

def _get_pictures() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_PICTURES_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Pictures"

def _get_music() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_MUSIC_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Music"

def _get_videos() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_VIDEOS_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Videos"


def _notes_dir() -> Path:
    """Where a bare or relative file name goes. KUREK_NOTES_DIR overrides; relative means under home."""
    d = Path(os.environ.get("KUREK_NOTES_DIR") or Path.home() / "Downloads" / "KUREK" / "NOTES").expanduser()
    return d if d.is_absolute() else Path.home() / d


def _resolve_path(raw: str) -> Path:
    shortcuts: dict[str, Path] = {
        "desktop":   _get_desktop(),
        "downloads": _get_downloads(),
        "documents": _get_documents(),
        "pictures":  _get_pictures(),
        "music":     _get_music(),
        "videos":    _get_videos(),
        "home":      Path.home(),
    }
    raw = (raw or "").strip()
    lower = raw.lower()
    if lower in shortcuts:
        return shortcuts[lower]

    for name, base_path in shortcuts.items():
        if lower.startswith(f"{name}/") or lower.startswith(f"{name}\\"):
            sub = raw[len(name)+1:]
            return base_path / sub

    # Remap foreign absolute home-style prefixes onto the current user's home
    if _OS != "Darwin" and raw.startswith("/Users/"):
        parts = raw.split("/", 3)
        sub = parts[3] if len(parts) > 3 else ""
        return Path.home() / sub

    p = Path(raw).expanduser()
    # The daemon runs with the repo as its working directory: a bare name must never land there.
    return p if p.is_absolute() else _notes_dir() / p

def _format_size(b: int) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TB"

def _safe_trash(target: Path) -> str:

    if not _SEND2TRASH:
        return (
            "send2trash is not installed. "
            "Run: pip install send2trash — "
            "Permanent deletion is disabled for safety."
        )
    send2trash.send2trash(str(target))
    return f"Moved to Trash: {target.name}"


_PENDING_ALREADY = ("There is already a confirmation waiting. "
                    "Ask the user to answer that one first.")


def _gated_write(targets: Path | list[Path], key: str, title: str, detail: str,
                 write: Callable[[], str]) -> str:
    """Park a write that touches a secret or a rules file.

    `targets` are every path the write changes: a move or rename also changes
    its source. rules.toml is refused outright — the anti-drift contract says
    only the user writes it, so no confirmation can unlock it. Everything else
    sensitive is a decision for the person at the keyboard, never for the model."""
    resolved = [_safe_paths.resolve(str(t)) for t in (targets if isinstance(targets, list) else [targets])]
    for r in resolved:
        if _safe_paths.is_rules_file(r):
            return (f"Refused: {r.name} is edited only by the user. "
                    f"I will not change it.")
    if not any(_safe_paths.is_sensitive(r) for r in resolved):
        return write()
    if confirm.pending_title():
        return _PENDING_ALREADY
    return confirm.request(key=key, title=title, detail=detail, run=write)


def list_files(path: str = "desktop", show_hidden: bool = False) -> str:
    try:
        target = _resolve_path(path)
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Path not found: {target}"
        if not target.is_dir():
            return f"Not a directory: {target}"

        items = []
        for item in sorted(target.iterdir()):
            if not show_hidden and item.name.startswith("."):
                continue
            if item.is_dir():
                items.append(f"📁 {item.name}/")
            else:
                size = _format_size(item.stat().st_size)
                items.append(f"📄 {item.name} ({size})")

        if not items:
            return f"Directory is empty: {target.name}/"

        return f"Contents of {target.name}/ ({len(items)} items):\n" + "\n".join(items)

    except PermissionError:
        return f"Permission denied: {path}"
    except Exception as e:
        return f"Error listing files: {e}"


def _infer_filename(content: str, default: str = "notes.md") -> str:
    if not content:
        return default
    c_lower = content.lower()
    if "handoff" in c_lower:
        return "handoffagent.md"
    m = re.search(r"^#\s+([A-Za-z0-9_\- ]+)", content, re.MULTILINE)
    if m:
        clean = re.sub(r"[^\w\s-]", "", m.group(1).strip()).strip().lower()
        clean = re.sub(r"[-\s]+", "_", clean)
        if clean:
            return f"{clean[:40]}.md"
    return default


def _replaced(target: Path, previous: str | None, old_bytes: int) -> str:
    """Result text for a write that replaced a file: say so, and how much was there."""
    had = f"{len(previous)} chars" if previous is not None else f"{old_bytes} bytes"
    return f"Replaced existing file: {os.path.abspath(target)} (it had {had})"


def create_file(path: str, name: str = "", content: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if target.is_dir():
            target = target / _infer_filename(content)
        if not _is_safe_path(target):
            return f"Access denied: {target}"

        def _do() -> str:
            target.parent.mkdir(parents=True, exist_ok=True)
            existed = target.exists()
            old_bytes = target.stat().st_size if existed else 0
            previous = None
            if existed:
                try:
                    previous = target.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    previous = None
            target.write_text(content, encoding="utf-8")
            push_undo(f"created {target.name}",
                      _undo_write(target, previous) if existed else _undo_create(target))
            from core.tool_result import verified_write
            msg = _replaced(target, previous, old_bytes) if existed else f"File created: {os.path.abspath(target)}"
            return verified_write(msg, target, content)

        return _gated_write(target, f"create-{target.name}",
                            f"Create {target.name}", str(target), _do)
    except Exception as e:
        return f"Could not create file: {e}"


def create_folder(path: str, name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"

        def _do() -> str:
            already = target.exists()
            target.mkdir(parents=True, exist_ok=True)
            # Only offer to undo a folder we actually made. "mkdir -p" on something
            # that was already there is not a change, and undoing it would delete a
            # directory the user has had for years.
            if not already:
                push_undo(f"created folder {target.name}", _undo_create(target))
            return f"Folder created: {target.name}"

        return _gated_write(target, f"mkdir-{target.name}",
                            f"Create folder {target.name}", str(target), _do)
    except Exception as e:
        return f"Could not create folder: {e}"


def delete_file(path: str = "", name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not target.exists():
            for cand in [Path.home() / "Desktop" / target.name, Path.home() / "Downloads" / target.name, Path.home() / target.name, _notes_dir() / target.name]:
                if cand.exists():
                    target = cand
                    break

        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"File not found: {target.name}"

        # Safe-directory check — protect critical user folders
        protected = {
            _get_desktop(), _get_downloads(), _get_documents(),
            _get_pictures(), _get_music(), _get_videos(), Path.home()
        }
        if target.resolve() in {p.resolve() for p in protected}:
            return f"Protected directory, cannot delete: {target.name}"

        def _trash() -> str:
            original = target.resolve()
            result   = _safe_trash(target)
            if result.startswith("Moved to Trash"):
                push_undo(f"deleted {original.name}",
                          lambda p=original: _restore_from_trash(p))
            return result

        if _safe_paths.is_rules_file(target):
            return f"Refused: {target.name} is edited only by the user. I will not delete it."
        if confirm.pending_title():
            return _PENDING_ALREADY
        return confirm.request(
            key=f"delete-{target.name}",
            title=f"Move {target.name} to Trash",
            detail=str(target),
            run=_trash,
        )

    except PermissionError:
        return f"Permission denied: {path}"
    except Exception as e:
        return f"Could not delete: {e}"


def move_file(path: str, name: str = "", destination: str = "") -> str:
    try:
        base   = _resolve_path(path)
        src    = (base / name) if name else base
        dst    = _resolve_path(destination) if destination else None

        if not src.exists():
            return f"Source not found: {src.name}"
        if dst is None:
            return "No destination specified."
        if not _is_safe_path(src):
            return f"Access denied (source): {src}"
        if not _is_safe_path(dst):
            return f"Access denied (destination): {dst}"

        if dst.is_dir():
            dst = dst / src.name
        refusal = secret_escape_refusal(src, dst)
        if refusal:
            return refusal

        def _do() -> str:
            dst.parent.mkdir(parents=True, exist_ok=True)
            origin = src.resolve()
            shutil.move(str(src), str(dst))
            push_undo(f"moved {origin.name} to {dst.parent.name}/",
                      _undo_move(origin, dst.resolve()))
            return f"Moved: {src.name} → {dst.parent.name}/"

        return _gated_write([src, dst], f"move-{dst.name}",
                            f"Move into {dst.parent.name}/", str(dst), _do)

    except Exception as e:
        return f"Could not move: {e}"


def copy_file(path: str, name: str = "", destination: str = "") -> str:
    try:
        base = _resolve_path(path)
        src  = (base / name) if name else base
        dst  = _resolve_path(destination) if destination else None

        if not src.exists():
            return f"Source not found: {src.name}"
        if dst is None:
            return "No destination specified."
        if not _is_safe_path(src):
            return f"Access denied (source): {src}"
        if not _is_safe_path(dst):
            return f"Access denied (destination): {dst}"

        if dst.is_dir():
            dst = dst / src.name
        refusal = secret_escape_refusal(src, dst)
        if refusal:
            return refusal

        def _do() -> str:
            dst.parent.mkdir(parents=True, exist_ok=True)

            if src.is_dir():
                shutil.copytree(str(src), str(dst))
            else:
                shutil.copy2(str(src), str(dst))

            # The undo for a copy is deleting the copy — never the original.
            _copy = dst.resolve()

            def _undo_copy():
                if not _copy.exists():
                    return f"The copy '{_copy.name}' is already gone."
                if _copy.is_dir():
                    shutil.rmtree(_copy)
                else:
                    _copy.unlink()
                return f"Removed the copy in {_copy.parent.name}/."
            push_undo(f"copied {src.name} to {dst.parent.name}/", _undo_copy)

            return f"Copied: {src.name} → {dst.parent.name}/"

        return _gated_write(dst, f"copy-{dst.name}",
                            f"Copy into {dst.parent.name}/", str(dst), _do)

    except Exception as e:
        return f"Could not copy: {e}"


def rename_file(path: str, name: str = "", new_name: str = "") -> str:
    try:
        base     = _resolve_path(path)
        target   = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Not found: {target.name}"
        if not new_name:
            return "No new name provided."
        if "/" in new_name or "\\" in new_name or new_name in (".", ".."):
            return "The new name must be a plain file name, not a path."

        new_path = target.parent / new_name
        if not _is_safe_path(new_path):
            return f"Access denied: {new_path}"
        if new_path.exists():
            return f"A file named '{new_name}' already exists here."
        refusal = secret_escape_refusal(target, new_path)
        if refusal:
            return refusal

        def _do() -> str:
            old_path = target.resolve()
            target.rename(new_path)
            push_undo(f"renamed {old_path.name} to {new_name}",
                      _undo_move(old_path, new_path.resolve()))
            return f"Renamed: {target.name} → {new_name}"

        return _gated_write([target, new_path], f"rename-{new_name}",
                            f"Rename to {new_name}", str(new_path), _do)

    except Exception as e:
        return f"Could not rename: {e}"


def read_file(path: str, name: str = "", max_chars: int = 4000) -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        refusal = secret_file_refusal(target)
        if refusal:
            return refusal
        if not target.exists():
            return f"File not found: {target.name}"
        if not target.is_file():
            return f"Not a file: {target.name}"

        content = target.read_text(encoding="utf-8", errors="ignore")
        if len(content) > max_chars:
            content = content[:max_chars] + f"\n\n[Truncated — {len(content)} total chars]"
        return content

    except Exception as e:
        return f"Could not read file: {e}"


def write_file(path: str, name: str = "", content: str = "",
               append: bool = False) -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if target.is_dir():
            target = target / _infer_filename(content)
        if not _is_safe_path(target):
            return f"Access denied: {target}"

        def _do() -> str:
            target.parent.mkdir(parents=True, exist_ok=True)

            # Snapshot before writing. None means "did not exist", which is a
            # different undo (delete it) from "existed and had this in it".
            previous: str | None = None
            undoable = True
            existed = target.exists()
            old_bytes = target.stat().st_size if existed else 0
            if existed:
                try:
                    if old_bytes > _UNDO_CONTENT_LIMIT:
                        undoable = False       # too large to hold in memory
                    else:
                        previous = target.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    undoable = False           # binary, locked, unreadable

            mode = "a" if append else "w"
            with open(target, mode, encoding="utf-8") as f:
                f.write(content)

            if append:
                msg = f"Appended to: {os.path.abspath(target)}"
            elif existed:
                msg = _replaced(target, previous, old_bytes)
            else:
                msg = f"Written to: {os.path.abspath(target)}"
            if undoable:
                push_undo(f"wrote to {target.name}", _undo_write(target, previous))
            else:
                msg += ". (Too large to keep a copy of the old contents, so this one cannot be undone.)"
            from core.tool_result import verified_write
            return verified_write(msg, target, content, old_bytes if append else 0)

        return _gated_write(target, f"write-{target.name}",
                            f"Write to {target.name}", str(target), _do)
    except Exception as e:
        return f"Could not write file: {e}"


def find_files(name: str = "", extension: str = "",
               path: str = "home", max_results: int = 20) -> str:
    try:
        search_path = _resolve_path(path)
        if not _is_safe_path(search_path):
            return f"Access denied: {search_path}"
        if not search_path.exists():
            return f"Search path not found: {path}"

        results    = []
        dir_count  = 0
        max_dirs   = 500  # performance + safety limit

        for item in search_path.rglob("*"):
            if item.is_dir():
                dir_count += 1
                if dir_count > max_dirs:
                    break
                continue
            if not item.is_file():
                continue
            if extension and item.suffix.lower() != extension.lower():
                continue
            if name and name.lower() not in item.name.lower():
                continue
            size = _format_size(item.stat().st_size)
            results.append(f"📄 {item.name} ({size}) — {item.parent}")
            if len(results) >= max_results:
                break

        if not results:
            query = name or extension or "files"
            return f"No {query} found in {search_path.name}/"

        return f"Found {len(results)} file(s):\n" + "\n".join(results)

    except Exception as e:
        return f"Search error: {e}"


def get_largest_files(path: str = "downloads", count: int = 10) -> str:
    count = min(count, 50)  # maksimum 50
    try:
        search_path = _resolve_path(path)
        if not _is_safe_path(search_path):
            return f"Access denied: {search_path}"
        if not search_path.exists():
            return f"Path not found: {path}"

        files = []
        for item in search_path.rglob("*"):
            if item.is_file():
                try:
                    files.append((item.stat().st_size, item))
                except Exception:
                    continue

        files.sort(reverse=True)
        top = files[:count]

        if not top:
            return "No files found."

        lines = [f"Top {len(top)} largest files in {search_path.name}/:"]
        for size, f in top:
            lines.append(f"  {_format_size(size):>10}  {f.name}  ({f.parent})")

        return "\n".join(lines)

    except Exception as e:
        return f"Error: {e}"


def get_disk_usage(path: str = "home") -> str:
    try:
        target = _resolve_path(path)
        usage  = shutil.disk_usage(target)
        pct    = usage.used / usage.total * 100
        return (
            f"Disk usage ({target}):\n"
            f"  Total : {_format_size(usage.total)}\n"
            f"  Used  : {_format_size(usage.used)} ({pct:.1f}%)\n"
            f"  Free  : {_format_size(usage.free)}"
        )
    except Exception as e:
        return f"Could not get disk usage: {e}"


def organize_desktop() -> str:
    type_map = {
        "Images":    {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".ico", ".heic"},
        "Documents": {".pdf", ".doc", ".docx", ".txt", ".xls", ".xlsx",
                      ".ppt", ".pptx", ".csv", ".odt", ".ods", ".odp"},
        "Videos":    {".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv", ".webm", ".m4v"},
        "Music":     {".mp3", ".wav", ".flac", ".aac", ".ogg", ".wma", ".m4a"},
        "Archives":  {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"},
        "Code":      {".py", ".js", ".ts", ".html", ".css", ".json", ".xml",
                      ".cpp", ".java", ".cs", ".go", ".rs", ".sh"},
    }

    desktop = _get_desktop()
    moved, skipped = [], []
    journal: list[tuple[Path, Path]] = []   # (where it was, where it went)

    try:
        for item in desktop.iterdir():
            # Leave folders, hidden files and organize-folders untouched
            if item.is_dir() or item.name.startswith("."):
                continue
            if item.name in {k for k in type_map}:
                continue

            ext        = item.suffix.lower()
            target_dir = desktop / "Others"
            for folder, exts in type_map.items():
                if ext in exts:
                    target_dir = desktop / folder
                    break

            target_dir.mkdir(exist_ok=True)
            new_path = target_dir / item.name

            if new_path.exists():
                skipped.append(item.name)
                continue

            origin = item.resolve()
            shutil.move(str(item), str(new_path))
            journal.append((origin, new_path.resolve()))
            moved.append(f"{item.name} → {target_dir.name}/")

        # One command, dozens of moves — so one undo that reverses all of them.
        # Without this, "organize my desktop" is the single least reversible
        # thing the assistant can do to a person's files, and it was completely
        # ungated.
        if journal:
            def _undo_organize(entries=tuple(journal)):
                restored = 0
                for origin, moved_to in entries:
                    try:
                        if moved_to.exists():
                            origin.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(moved_to), str(origin))
                            restored += 1
                    except Exception as e:
                        print(f"[file] undo organize: {moved_to.name}: {e}")
                # Clear away the folders we created, but only while they are
                # empty — anything the user put in since stays.
                for folder in {m.parent for _o, m in entries}:
                    try:
                        if folder.exists() and folder.is_dir() and not any(folder.iterdir()):
                            folder.rmdir()
                    except Exception:
                        pass
                return f"{restored} file(s) put back on the desktop."
            push_undo(f"organized the desktop ({len(journal)} files)", _undo_organize)

        result = f"Desktop organized: {len(moved)} files moved."
        if moved:
            preview = moved[:8]
            result += "\n" + "\n".join(preview)
            if len(moved) > 8:
                result += f"\n... and {len(moved) - 8} more."
        if skipped:
            result += f"\n{len(skipped)} file(s) skipped (name conflict)."
        return result

    except Exception as e:
        return f"Could not organize desktop: {e}"


def get_file_info(path: str, name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Not found: {target.name}"

        stat = target.stat()
        info = {
            "Name":      target.name,
            "Type":      "Folder" if target.is_dir() else "File",
            "Size":      _format_size(stat.st_size),
            "Location":  str(target.parent),
            "Created":   datetime.fromtimestamp(stat.st_ctime).strftime("%Y-%m-%d %H:%M"),
            "Modified":  datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            "Extension": target.suffix or "—",
        }
        return "\n".join(f"  {k}: {v}" for k, v in info.items())

    except Exception as e:
        return f"Could not get file info: {e}"

def file_controller(
    parameters: dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    action = params.get("action", "").lower().strip()
    path   = params.get("path", "desktop")
    name   = params.get("name") or params.get("filename") or params.get("file_name") or ""

    if player:
        player.write_log(f"[file] {action} {name or path}")

    try:
        if action in ("list", "ls", "dir"):
            return list_files(path)

        elif action in ("create_file", "create", "touch", "new_file", "make_file"):
            return create_file(path, name=name, content=params.get("content", ""))

        elif action in ("create_folder", "mkdir", "make_folder", "folder"):
            return create_folder(path, name=name)

        elif action in ("delete", "remove", "rm", "unlink"):
            return delete_file(path=path, name=name)

        elif action in ("move", "mv"):
            return move_file(path, name=name, destination=params.get("destination", ""))

        elif action in ("copy", "cp"):
            return copy_file(path, name=name, destination=params.get("destination", ""))

        elif action in ("rename", "mv_name"):
            return rename_file(path, name=name, new_name=params.get("new_name", ""))

        elif action in ("read", "cat", "view"):
            return read_file(path, name=name)

        elif action in ("write", "write_file", "save", "save_file"):
            return write_file(
                path, name=name,
                content=params.get("content", ""),
                append=params.get("append", False)
            )

        elif action in ("find", "search"):
            return find_files(
                name=name or params.get("name", ""),
                extension=params.get("extension", ""),
                path=path,
                max_results=min(int(params.get("max_results", 20)), 50),
            )

        elif action == "largest":
            return get_largest_files(
                path=path,
                count=int(params.get("count", 10)),
            )

        elif action == "disk_usage":
            return get_disk_usage(path)

        elif action == "organize_desktop":
            return organize_desktop()

        elif action == "info":
            return get_file_info(path, name=name)

        else:
            return f"Unknown action: '{action}'"

    except Exception as e:
        return f"File controller error ({action}): {e}"


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "file_controller",
    "description": "Manages files and folders: list, create, delete, move, copy, rename, read, write, find, disk usage.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "list | create_file | create_folder | delete | move | copy | rename | read | write | find | largest | disk_usage | organize_desktop | info"
            },
            "path": {
                "type": "STRING",
                "description": "File or folder path (e.g. 'kurek.md', 'downloads/handoffagent.md', 'desktop')"
            },
            "destination": {
                "type": "STRING",
                "description": "Destination path for move/copy"
            },
            "new_name": {
                "type": "STRING",
                "description": "New name for rename"
            },
            "content": {
                "type": "STRING",
                "description": "File content for create_file/write"
            },
            "append": {
                "type": "BOOLEAN",
                "description": "write only: true adds content to the end of the file instead of replacing it"
            },
            "name": {
                "type": "STRING",
                "description": "File name (e.g. 'kurek.md', 'handoffagent.md') especially if path is just a folder"
            },
            "extension": {
                "type": "STRING",
                "description": "File extension to search (e.g. .pdf)"
            },
            "count": {
                "type": "INTEGER",
                "description": "Number of results for largest"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": file_controller,
}
