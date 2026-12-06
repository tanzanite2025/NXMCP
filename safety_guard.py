"""Safety guardrails preventing accidental overwrites of hand-edited NX parts and cluttered roots."""
import datetime
import hashlib
import json
import os
import re
import shutil


MANIFEST_FILENAME = ".nxmcp_manifest.json"
LOCK_FILENAME = ".nxmcp_lock.json"


def get_directory_lock(target_dir):
    """Check target_dir and ancestor directories for an active .nxmcp_lock.json protection lock."""
    abs_dir = os.path.abspath(target_dir)
    if os.path.isfile(abs_dir):
        abs_dir = os.path.dirname(abs_dir)
    cur = abs_dir
    while True:
        candidate = os.path.join(cur, LOCK_FILENAME)
        if os.path.isfile(candidate):
            with open(candidate, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"[CRITICAL] Corrupted lock file: {candidate}")
            if data.get("locked", True):
                return {"locked": True, "lock_file": candidate, "data": data}
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        cur = parent
    return {"locked": False, "lock_file": None, "data": None}


def set_directory_lock(target_dir, locked=True, note=""):
    """Enable or remove a persistent rebuild-protection lock (.nxmcp_lock.json) on target_dir."""
    if not target_dir:
        raise ValueError("[CRITICAL] set_directory_lock requires target_dir")
    abs_dir = os.path.abspath(target_dir)
    os.makedirs(abs_dir, exist_ok=True)
    lock_file = os.path.join(abs_dir, LOCK_FILENAME)
    if locked:
        payload = {
            "locked": True,
            "target_dir": abs_dir,
            "note": str(note or "Protected CAD directory"),
            "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        with open(lock_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        return {"locked": True, "lock_file": lock_file, "data": payload}
    existed = os.path.exists(lock_file)
    if existed:
        os.remove(lock_file)
    return {"locked": False, "lock_file": lock_file, "removed_existing": existed}


def _file_fingerprint(abs_path):
    st = os.stat(abs_path)
    h = hashlib.sha256()
    with open(abs_path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return {
        "sha256": h.hexdigest(),
        "size": int(st.st_size),
        "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
    }


def _manifest_path(base_dir, backup_subdir="_nxmcp_backups"):
    return os.path.join(os.path.abspath(base_dir), backup_subdir, MANIFEST_FILENAME)


def load_manifest(base_dir, backup_subdir="_nxmcp_backups"):
    mpath = _manifest_path(base_dir, backup_subdir=backup_subdir)
    if not os.path.exists(mpath):
        return {}
    with open(mpath, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"[CRITICAL] Corrupted NXMCP manifest (expected dict): {mpath}")
    return data


def record_manifest_write(part_path, source_action="safe_save", backup_subdir="_nxmcp_backups"):
    """Record SHA-256 fingerprint of an NXMCP-written .prt to detect later manual edits in NX GUI."""
    abs_path = os.path.abspath(part_path)
    if not os.path.exists(abs_path):
        raise FileNotFoundError(f"[CRITICAL] Cannot record manifest for missing file: {abs_path}")
    base_dir = os.path.dirname(abs_path)
    backup_dir = os.path.join(base_dir, backup_subdir)
    os.makedirs(backup_dir, exist_ok=True)
    manifest = load_manifest(base_dir, backup_subdir=backup_subdir)
    fp = _file_fingerprint(abs_path)
    key = os.path.normcase(abs_path)
    manifest[key] = {
        "path": abs_path,
        "sha256": fp["sha256"],
        "size": fp["size"],
        "mtime_ns": fp["mtime_ns"],
        "source_action": source_action,
        "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    mpath = _manifest_path(base_dir, backup_subdir=backup_subdir)
    with open(mpath, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    return manifest[key]


def _collect_prt_files(target_path, backup_subdir="_nxmcp_backups"):
    abs_target = os.path.abspath(target_path)
    if os.path.isfile(abs_target):
        return [abs_target] if abs_target.lower().endswith(".prt") else []
    if not os.path.isdir(abs_target):
        return []
    out = []
    for root, dirs, files in os.walk(abs_target):
        dirs[:] = [d for d in dirs if d != backup_subdir and not d.startswith(".")]
        for fn in files:
            if fn.lower().endswith(".prt"):
                out.append(os.path.join(root, fn))
    out.sort()
    return out


def inspect_manual_edits(target_path, backup_subdir="_nxmcp_backups"):
    """Compare on-disk .prt files against NXMCP write fingerprints to detect manual GUI edits."""
    abs_target = os.path.abspath(target_path)
    prt_files = _collect_prt_files(abs_target, backup_subdir=backup_subdir)
    manifest_cache = {}
    items = []
    hand_edited = []
    untracked = []

    for prt in prt_files:
        parent_dir = os.path.dirname(prt)
        norm_dir = os.path.normcase(parent_dir)
        if norm_dir not in manifest_cache:
            manifest_cache[norm_dir] = load_manifest(parent_dir, backup_subdir=backup_subdir)
        manifest = manifest_cache[norm_dir]
        entry = manifest.get(os.path.normcase(prt))
        fp = _file_fingerprint(prt)
        if entry is None:
            status = "UNTRACKED_EXISTING"
            untracked.append(prt)
        elif entry.get("sha256") != fp["sha256"]:
            status = "HAND_EDITED_ON_DISK"
            hand_edited.append(prt)
        else:
            status = "CLEAN_MCP_TRACKED"
        items.append(
            {
                "path": prt,
                "status": status,
                "size": fp["size"],
                "sha256": fp["sha256"],
                "last_mcp_action": entry.get("source_action") if entry else None,
                "last_mcp_time": entry.get("updated_at") if entry else None,
            }
        )

    return {
        "target": abs_target,
        "total_prt_count": len(items),
        "hand_edited_on_disk": hand_edited,
        "untracked_existing": untracked,
        "items": items,
    }


def snapshot_backup(file_path, backup_subdir="_nxmcp_backups", tag=None):
    """Copy an existing file into an isolated timestamped backup folder before overwriting it."""
    if not file_path:
        raise ValueError("[CRITICAL] snapshot_backup requires a file_path")
    abs_path = os.path.abspath(file_path)
    if not os.path.exists(abs_path):
        return None
    parent_dir = os.path.dirname(abs_path)
    backup_dir = os.path.join(parent_dir, backup_subdir)
    os.makedirs(backup_dir, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(abs_path))
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    suffix = ""
    if tag:
        safe_tag = re.sub(r"[^A-Za-z0-9_-]+", "_", str(tag)).strip("_")
        if safe_tag:
            suffix = f"_{safe_tag}"
    backup_path = os.path.join(backup_dir, f"{stem}_{stamp}{suffix}{ext}")
    shutil.copy2(abs_path, backup_path)
    if not os.path.exists(backup_path):
        raise RuntimeError(f"[CRITICAL] Failed to create backup snapshot: {backup_path}")
    return backup_path


def snapshot_directory(target_dir, tag="rebuild", backup_subdir="_nxmcp_backups"):
    """Backup every .prt file inside target_dir into a timestamped full_snapshots subfolder."""
    abs_dir = os.path.abspath(target_dir)
    if not os.path.isdir(abs_dir):
        raise FileNotFoundError(f"[CRITICAL] Directory does not exist: {abs_dir}")
    prt_files = _collect_prt_files(abs_dir, backup_subdir=backup_subdir)
    if not prt_files:
        return {"target_dir": abs_dir, "snapshot_dir": None, "file_count": 0, "files": []}

    safe_tag = re.sub(r"[^A-Za-z0-9_-]+", "_", str(tag or "snapshot")).strip("_") or "snapshot"
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    snap_dir = os.path.join(abs_dir, backup_subdir, "full_snapshots", f"{stamp}_{safe_tag}")
    os.makedirs(snap_dir, exist_ok=True)

    copied = []
    for src in prt_files:
        rel = os.path.relpath(src, abs_dir)
        dst = os.path.join(snap_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(src):
            raise RuntimeError(f"[CRITICAL] Full directory snapshot verification failed for: {src} -> {dst}")
        copied.append({"source": src, "backup": dst, "rel_path": rel, "size": os.path.getsize(dst)})

    return {
        "target_dir": abs_dir,
        "snapshot_dir": snap_dir,
        "file_count": len(copied),
        "files": copied,
    }


def list_backups(path, backup_subdir="_nxmcp_backups"):
    """List timestamped backups and full directory snapshots for a .prt file or folder."""
    if not path:
        raise ValueError("[CRITICAL] list_backups requires a file or directory path")
    abs_path = os.path.abspath(path)
    is_file_target = abs_path.lower().endswith(".prt") or os.path.isfile(abs_path)
    base_dir = os.path.dirname(abs_path) if is_file_target else abs_path
    backup_dir = os.path.join(base_dir, backup_subdir)

    target_stem = os.path.splitext(os.path.basename(abs_path))[0].lower() if is_file_target else None
    target_ext = os.path.splitext(os.path.basename(abs_path))[1].lower() if is_file_target else None

    file_backups = []
    if os.path.isdir(backup_dir):
        for fn in os.listdir(backup_dir):
            full = os.path.join(backup_dir, fn)
            if not os.path.isfile(full) or fn == MANIFEST_FILENAME:
                continue
            fn_lower = fn.lower()
            if is_file_target:
                if not (fn_lower.startswith(target_stem + "_") and fn_lower.endswith(target_ext)):
                    continue
            st = os.stat(full)
            file_backups.append(
                {
                    "backup_path": full,
                    "filename": fn,
                    "size": int(st.st_size),
                    "mtime": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                }
            )
    file_backups.sort(key=lambda x: x["mtime"], reverse=True)

    full_snapshots = []
    full_root = os.path.join(backup_dir, "full_snapshots")
    if os.path.isdir(full_root):
        for entry in sorted(os.listdir(full_root), reverse=True):
            snap_path = os.path.join(full_root, entry)
            if not os.path.isdir(snap_path):
                continue
            prts = _collect_prt_files(snap_path, backup_subdir=backup_subdir)
            if is_file_target:
                base_name = os.path.basename(abs_path).lower()
                matched = [p for p in prts if os.path.basename(p).lower() == base_name]
                if not matched:
                    continue
                full_snapshots.append(
                    {
                        "snapshot_dir": snap_path,
                        "name": entry,
                        "matched_files": matched,
                    }
                )
            else:
                total_bytes = sum(os.path.getsize(p) for p in prts)
                full_snapshots.append(
                    {
                        "snapshot_dir": snap_path,
                        "name": entry,
                        "prt_count": len(prts),
                        "total_bytes": int(total_bytes),
                    }
                )

    return {
        "target": abs_path,
        "backup_dir": backup_dir,
        "file_backups": file_backups,
        "full_snapshots": full_snapshots,
    }


def _find_open_part_by_path(session, abs_path):
    if session is None:
        return None
    norm = os.path.normcase(os.path.abspath(abs_path))
    for p in session.Parts:
        try:
            p_path = os.path.abspath(p.FullPath)
        except Exception:
            continue
        if os.path.normcase(p_path) == norm:
            return p
    return None


def restore_backup(
    backup_path,
    target_prt_path,
    session=None,
    confirm_restore=False,
    reopen_in_nx=True,
    backup_subdir="_nxmcp_backups",
):
    """Safely restore a backup snapshot over target_prt_path and optionally reopen the open NX part in-session."""
    if not confirm_restore:
        raise RuntimeError(
            "[CRITICAL] Refusing to overwrite target part from backup without confirm_restore=True."
        )
    abs_backup = os.path.abspath(backup_path)
    abs_target = os.path.abspath(target_prt_path)
    if not os.path.isfile(abs_backup):
        raise FileNotFoundError(f"[CRITICAL] Backup snapshot does not exist: {abs_backup}")

    open_part = _find_open_part_by_path(session, abs_target)
    if open_part is not None and getattr(open_part, "IsModified", False):
        raise RuntimeError(
            f"[CRITICAL] Target part '{open_part.Leaf}' has unsaved in-memory edits in NX UI ({abs_target}). "
            "Save or discard/undo in NX first before restoring a disk backup."
        )

    pre_restore_backup = None
    if os.path.exists(abs_target):
        pre_restore_backup = snapshot_backup(abs_target, backup_subdir=backup_subdir, tag="pre_restore")

    os.makedirs(os.path.dirname(abs_target), exist_ok=True)
    shutil.copy2(abs_backup, abs_target)
    if os.path.getsize(abs_target) != os.path.getsize(abs_backup):
        raise RuntimeError(f"[CRITICAL] Restore verification size mismatch: {abs_backup} -> {abs_target}")

    record_manifest_write(abs_target, source_action="restore_backup", backup_subdir=backup_subdir)

    reopened = False
    if reopen_in_nx and session is not None and open_part is not None:
        import NXOpen

        work_before = session.Parts.Work
        was_work = work_before is not None and os.path.normcase(os.path.abspath(work_before.FullPath)) == os.path.normcase(abs_target)
        res = open_part.Reopen(
            NXOpen.BasePart.CloseWholeTree.FalseValue,
            NXOpen.BasePart.CloseModified.CloseModified,
            None,
        )
        reloaded_part = res[0] if isinstance(res, tuple) else res
        reopen_report = res[1] if isinstance(res, tuple) and len(res) > 1 else None
        if reopen_report is not None and hasattr(reopen_report, "Dispose"):
            reopen_report.Dispose()
        if was_work and reloaded_part is not None:
            session.Parts.SetWork(reloaded_part)
        reopened = True

    return {
        "restored_to": abs_target,
        "from_backup": abs_backup,
        "pre_restore_backup": pre_restore_backup,
        "open_in_session": open_part is not None,
        "reopened_in_nx": reopened,
        "note": (
            "Part reopened in live NX session."
            if reopened
            else (
                "Part is open in NX session; pass reopen_in_nx=True or reopen manually in NX."
                if open_part is not None
                else "Restored cleanly on disk."
            )
        ),
    }


def ensure_safe_part_write(part_path, session=None, allow_overwrite=False, create_backup=True):
    """Fail loudly if overwriting an existing/modified part without explicit consent; backup first."""
    abs_path = os.path.abspath(part_path)
    existed = os.path.exists(abs_path)

    open_part = _find_open_part_by_path(session, abs_path)
    if open_part is not None and getattr(open_part, "IsModified", False) and not allow_overwrite:
        raise RuntimeError(
            f"[CRITICAL] Target part has unsaved in-memory edits in NX UI: {abs_path}. "
            "Refusing to overwrite without explicit allow_overwrite=True or user save."
        )

    manual_status = None
    if existed:
        scan = inspect_manual_edits(abs_path)
        if scan["items"]:
            manual_status = scan["items"][0]["status"]

    if existed and not allow_overwrite:
        extra = ""
        if manual_status == "HAND_EDITED_ON_DISK":
            extra = " [WARNING: File appears manually edited on disk since last NXMCP save!]"
        elif manual_status == "UNTRACKED_EXISTING":
            extra = " [WARNING: Existing file is untracked by NXMCP manifest and may contain manual edits!]"
        raise RuntimeError(
            f"[CRITICAL] Target file already exists on disk: {abs_path}.{extra} "
            "Pass allow_overwrite=True (which creates an isolated backup first) to update it intentionally."
        )

    backup_path = None
    if existed and create_backup:
        backup_path = snapshot_backup(abs_path)
    return {
        "target": abs_path,
        "existed": existed,
        "manual_status": manual_status,
        "backup_path": backup_path,
    }


def preflight_rebuild(target_dir, session=None, create_full_snapshot=True, tag="preflight"):
    """Hard gate before any multi-part / full-assembly rebuild: inspect unsaved & manual edits and snapshot first."""
    if not target_dir:
        raise ValueError("[CRITICAL] preflight_rebuild requires target_dir")
    abs_dir = os.path.abspath(target_dir)
    os.makedirs(abs_dir, exist_ok=True)

    modified_in_session = []
    open_parts_in_target_dir = []
    norm_dir = os.path.normcase(abs_dir)
    if session is not None:
        for p in session.Parts:
            leaf = getattr(p, "Leaf", str(p))
            try:
                full = os.path.abspath(p.FullPath)
            except Exception:
                full = ""
            is_mod = bool(getattr(p, "IsModified", False))
            if is_mod:
                modified_in_session.append({"leaf": leaf, "full_path": full})
            if full and os.path.normcase(full).startswith(norm_dir + os.sep):
                open_parts_in_target_dir.append({"leaf": leaf, "full_path": full, "is_modified": is_mod})

    lock_info = get_directory_lock(abs_dir)
    edit_scan = inspect_manual_edits(abs_dir)
    snapshot_info = None
    if create_full_snapshot and edit_scan["total_prt_count"] > 0:
        snapshot_info = snapshot_directory(abs_dir, tag=tag)

    blocking_reasons = []
    if lock_info["locked"]:
        note = (lock_info.get("data") or {}).get("note", "")
        blocking_reasons.append(
            f"Directory is protected by rebuild lock ({lock_info['lock_file']}): {note}"
        )
    if modified_in_session:
        blocking_reasons.append(
            f"Session has {len(modified_in_session)} unsaved IsModified part(s): "
            + ", ".join(x["leaf"] for x in modified_in_session)
        )
    if edit_scan["hand_edited_on_disk"]:
        blocking_reasons.append(
            f"Found {len(edit_scan['hand_edited_on_disk'])} .prt file(s) manually edited on disk since last NXMCP save."
        )
    if edit_scan["untracked_existing"]:
        blocking_reasons.append(
            f"Found {len(edit_scan['untracked_existing'])} existing .prt file(s) not tracked by NXMCP (possible manual work)."
        )
    if edit_scan["total_prt_count"] > 0 and not blocking_reasons:
        blocking_reasons.append(
            f"Target directory already contains {edit_scan['total_prt_count']} tracked .prt file(s); explicit user approval required for full rebuild."
        )

    return {
        "target_dir": abs_dir,
        "blocked": bool(blocking_reasons),
        "protected_locked": bool(lock_info["locked"]),
        "lock_info": lock_info,
        "requires_user_confirmation": edit_scan["total_prt_count"] > 0 or bool(modified_in_session) or bool(lock_info["locked"]),
        "blocking_reasons": blocking_reasons,
        "modified_in_session": modified_in_session,
        "open_parts_in_target_dir": open_parts_in_target_dir,
        "disk_scan": {
            "total_prt_count": edit_scan["total_prt_count"],
            "hand_edited_on_disk": edit_scan["hand_edited_on_disk"],
            "untracked_existing": edit_scan["untracked_existing"],
        },
        "full_snapshot": snapshot_info,
    }
