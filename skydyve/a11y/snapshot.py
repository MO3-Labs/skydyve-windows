"""Compact semantic UI snapshot builder, ref registry (e*/o*), filtering, diffing, and OCR fallback."""

from __future__ import annotations

import difflib
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from skydyve.a11y import ocr as ocr_mod
from skydyve.a11y.tree import (
    WindowInfo,
    _enable_app_cache,
    _safe_extents,
    extract_node_info,
    is_chromium_or_electron,
    wake_up_accessible_tree,
)

CONTAINER_ROLES: set[str] = {
    "filler",
    "panel",
    "section",
    "scroll pane",
    "viewport",
    "split pane",
    "layered pane",
    "root pane",
    "grouping",
    "redundant object",
    "internal frame",
    "canvas",
    "unknown",
}

INTERACTIVE_ROLES: set[str] = {
    "push button",
    "button",
    "toggle button",
    "radio button",
    "check box",
    "combo box",
    "menu",
    "menu item",
    "check menu item",
    "radio menu item",
    "link",
    "entry",
    "text",
    "password text",
    "spin button",
    "slider",
    "page tab",
    "tab",
    "tree item",
    "list item",
    "table cell",
    "switch",
    "color chooser",
}

IMPORTANT_ROLES: set[str] = {
    "heading",
    "alert",
    "dialog",
    "tool tip",
    "notification",
    "status bar",
    "info bar",
    "label",
    "paragraph",
    "document web",
    "document frame",
    "terminal",
}

INTERESTING_STATES: tuple[str, ...] = (
    "focused",
    "checked",
    "selected",
    "expanded",
    "collapsed",
    "pressed",
    "disabled",
)

SPARSE_INTERACTIVE_THRESHOLD = 3


@dataclass
class RefEntry:
    ref: str
    kind: str  # "atspi" | "ocr"
    window_id: str
    role: str
    name: str
    accessible: Any = field(default=None, repr=False)
    extents: tuple[int, int, int, int] | None = None
    window_extents: tuple[int, int, int, int] | None = None
    window_active: bool = True
    cx: int | None = None
    cy: int | None = None
    _extents_resolved: bool = field(default=False, repr=False)

    def ensure_extents(self) -> tuple[int, int, int, int] | None:
        """Lazily fetch AT-SPI2 bounding box once when coordinates are actually needed."""
        if self.extents is not None:
            self._extents_resolved = True
            return self.extents
        if self.kind != "atspi" or self._extents_resolved or self.accessible is None:
            return self.extents
        self._extents_resolved = True
        ext = _safe_extents(self.accessible)
        if ext is not None:
            self.extents = ext
            self.cx = ext[0] + ext[2] // 2
            self.cy = ext[1] + ext[3] // 2
        return self.extents


@dataclass
class WalkResult:
    lines: list[str]
    entries: list[tuple[str, str, int, bool, RefEntry | None]]
    refs: dict[str, RefEntry]
    interactive_count: int
    visited_count: int


def _is_interactive(info: dict[str, Any]) -> bool:
    role = info["role"]
    if role in INTERACTIVE_ROLES:
        return True
    if info["editable"]:
        return True
    actions = info["actions"]
    if actions and role not in ("frame", "window", "application", "desktop frame"):
        return True
    return False


def _is_visible(info: dict[str, Any]) -> bool:
    states = info["states"]
    if states is None:
        return True
    return "showing" in states


def _format_node_line(
    info: dict[str, Any],
    ref_id: str | None,
    depth: int,
) -> str:
    indent = "  " * depth
    role = info["role"] or "node"
    parts = [role]
    name = info["name"]
    if name:
        escaped = name.replace("\n", " ").replace('"', '\\"')
        if len(escaped) > 100:
            escaped = escaped[:97] + "..."
        parts.append(f'"{escaped}"')

    text = info["text"]
    if text and text != name:
        if role == "password text":
            parts.append("value=[redacted]")
        else:
            t = text.replace('"', '\\"')
            if len(t) > 80:
                t = t[:77] + "..."
            parts.append(f'value="{t}"')

    meta: list[str] = []
    if ref_id:
        meta.append(f"ref={ref_id}")
    states = info["states"]
    for st in INTERESTING_STATES:
        if st in states:
            meta.append(st)
    if meta:
        parts.append(f"[{' '.join(meta)}]")
    return indent + " ".join(parts)


def walk_tree(
    root: Any,
    window_id: str = "w0",
    max_depth: int = 10,
    interactive_only: bool = False,
    max_nodes: int = 2500,
    max_raw_depth: int = 40,
    max_emit: int | None = None,
) -> WalkResult:
    """Walk an AT-SPI2 (or mock) accessible tree into compact lines and RefEntries."""
    entries: list[tuple[str, str, int, bool, RefEntry | None]] = []
    refs: dict[str, RefEntry] = {}
    ref_counter = 0
    interactive_count = 0
    visited = 0

    def _visit(node: Any, raw_depth: int, indent_level: int) -> None:
        nonlocal ref_counter, interactive_count, visited
        if node is None or visited >= max_nodes or raw_depth > max_raw_depth or indent_level > max_depth + 1:
            return
        if max_emit is not None and len(entries) >= max_emit:
            return
        visited += 1

        info = extract_node_info(
            node,
            skip_hidden=(raw_depth > 0),
            need_extents=False,
            interactive_only=interactive_only,
        )
        role = info["role"]

        # Skip non-visible subtrees (except top-level root)
        if raw_depth > 0 and not _is_visible(info):
            return

        is_inter = _is_interactive(info)
        is_container = role in CONTAINER_ROLES and not is_inter and not info["name"] and not info["text"]
        should_emit = False
        if raw_depth == 0:
            should_emit = False
        elif interactive_only:
            should_emit = is_inter or role in ("alert", "dialog", "notification")
        elif not is_container:
            if is_inter or role in IMPORTANT_ROLES or info["name"] or info["text"]:
                should_emit = True

        next_indent = indent_level
        if should_emit and indent_level <= max_depth:
            ref_id: str | None = None
            entry: RefEntry | None = None
            if is_inter:
                ref_counter += 1
                interactive_count += 1
                ref_id = f"e{ref_counter}"
                ext = info["extents"]
                entry = RefEntry(
                    ref=ref_id,
                    kind="atspi",
                    window_id=window_id,
                    role=role,
                    name=info["name"] or info["text"] or "",
                    accessible=node,
                    extents=ext,
                    cx=(ext[0] + ext[2] // 2) if ext else None,
                    cy=(ext[1] + ext[3] // 2) if ext else None,
                )
                refs[ref_id] = entry
            line = _format_node_line(info, ref_id, indent_level)
            entries.append((line, role, indent_level, is_inter, entry))
            next_indent = indent_level + 1
        elif should_emit and interactive_only:
            # Keep scanning deep interactive controls even past semantic indent cap
            next_indent = indent_level

        try:
            count = int(node.get_child_count())
        except Exception:
            count = 0
        for i in range(min(count, 200)):
            if visited >= max_nodes or (max_emit is not None and len(entries) >= max_emit):
                break
            try:
                child = node.get_child_at_index(i)
            except Exception:
                continue
            _visit(child, raw_depth + 1, next_indent)

    _visit(root, 0, 1)
    lines = [e[0] for e in entries]
    return WalkResult(
        lines=lines,
        entries=entries,
        refs=refs,
        interactive_count=interactive_count,
        visited_count=visited,
    )


def _apply_find(lines: list[str], pattern: str, context: int = 2) -> list[str]:
    ctx = max(0, min(10, context))
    regex: re.Pattern[str] | None = None
    if len(pattern) >= 2 and pattern.startswith("/") and pattern.rfind("/") > 0:
        last_slash = pattern.rfind("/")
        body = pattern[1:last_slash]
        flag_str = pattern[last_slash + 1 :]
        flags = 0
        if "i" in flag_str:
            flags |= re.IGNORECASE
        if "m" in flag_str:
            flags |= re.MULTILINE
        regex = re.compile(body, flags)
    needle = pattern.lower()

    matches: list[int] = []
    for i, line in enumerate(lines):
        if regex is not None:
            if regex.search(line):
                matches.append(i)
        elif needle in line.lower():
            matches.append(i)

    if not matches:
        return [f'  (no matches for "{pattern}")']

    keep: set[int] = set()
    for m in matches:
        for k in range(max(0, m - ctx), min(len(lines), m + ctx + 1)):
            keep.add(k)

    out: list[str] = []
    prev = -2
    for idx in sorted(keep):
        if idx > prev + 1 and prev >= 0:
            out.append("  ...")
        out.append(lines[idx])
        prev = idx
    return out


def _cap_lines(
    entries: list[tuple[str, str, int, bool, RefEntry | None]],
    max_items: int,
) -> tuple[list[str], int]:
    if max_items <= 0 or len(entries) <= max_items:
        return [e[0] for e in entries], 0
    # Prioritize interactive items while preserving document order
    interactive_indices = {i for i, e in enumerate(entries) if e[3]}
    chosen: set[int] = set()
    for i in sorted(interactive_indices):
        if len(chosen) >= max_items:
            break
        chosen.add(i)
    for i in range(len(entries)):
        if len(chosen) >= max_items:
            break
        chosen.add(i)
    kept = [entries[i][0] for i in sorted(chosen)]
    return kept, len(entries) - len(kept)


class SnapshotManager:
    """Manages snapshots, unified e*/o* ref lookup, and diff/delta state."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.refs: dict[str, dict[str, RefEntry]] = {}
        self.last_window_id: str | None = None
        self.prev_lines: dict[str, list[str]] = {}
        self._wakeup_cache: dict[int, float] = {}

    def lookup_ref(self, ref_id: str, window_id: str | None = None) -> RefEntry | None:
        key = ref_id.strip()
        with self._lock:
            if window_id and window_id in self.refs and key in self.refs[window_id]:
                return self.refs[window_id][key]
            if self.last_window_id and self.last_window_id in self.refs and key in self.refs[self.last_window_id]:
                return self.refs[self.last_window_id][key]
            for w_refs in self.refs.values():
                if key in w_refs:
                    return w_refs[key]
        return None

    def get_overlay_items(self, window_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            target = window_id or self.last_window_id
            table = self.refs.get(target or "", {})
            items: list[dict[str, Any]] = []
            for entry in table.values():
                ext = entry.ensure_extents()
                if ext:
                    x, y, w, h = ext
                    items.append({"ref": entry.ref, "x": x, "y": y, "w": w, "h": h})
            return items

    def snapshot_window(
        self,
        win: WindowInfo,
        *,
        depth: int = 10,
        interactive: bool = False,
        find: str | None = None,
        context: int = 2,
        diff: bool = False,
        delta: bool = False,
        within: str | None = None,
        max_items: int = 100,
        ocr: str = "auto",
        ocr_runner: Callable[[], list[ocr_mod.OcrItem]] | None = None,
        ocr_available: bool | None = None,
        wakeup_wait: float = 0.18,
        stateless: bool = False,
        workspace: bool = False,
    ) -> dict[str, Any]:
        """Build a compact snapshot for `win` with automatic wake-up and OCR fallback."""
        root = win.accessible
        if within:
            sub = self.lookup_ref(within, win.id)
            if sub is None or sub.accessible is None:
                raise ValueError(f"Unknown or non-AT-SPI2 ref for --within: {within!r}")
            root = sub.accessible

        _enable_app_cache(win.app_accessible)
        early_cap = (
            int(max_items)
            if (interactive and not find and not diff and not delta and max_items > 0)
            else None
        )
        walk = walk_tree(
            root,
            window_id=win.id,
            max_depth=depth,
            interactive_only=interactive,
            max_emit=early_cap,
        )

        woke_up = False
        now = time.monotonic()
        last_wake = self._wakeup_cache.get(win.pid, 0.0)
        if (
            not within
            and walk.interactive_count < SPARSE_INTERACTIVE_THRESHOLD
            and is_chromium_or_electron(win.app, win.exe, win.cmdline)
            and (last_wake == 0.0 or (now - last_wake) >= 30.0)
        ):
            self._wakeup_cache[win.pid] = now
            if wake_up_accessible_tree(win.app_accessible, win.accessible):
                woke_up = True
                if wakeup_wait > 0:
                    time.sleep(wakeup_wait)
                walk = walk_tree(
                    root,
                    window_id=win.id,
                    max_depth=depth,
                    interactive_only=interactive,
                    max_emit=early_cap,
                )

        merged_refs: dict[str, RefEntry] = {}
        for k, entry in walk.refs.items():
            entry.window_extents = win.extents
            entry.window_active = win.active
            merged_refs[k] = entry
        ocr_mode = (ocr or "auto").lower()
        ocr_items: list[ocr_mod.OcrItem] = []
        ocr_used = False
        has_ocr = ocr_available if ocr_available is not None else ocr_mod.is_available()

        occluded = bool(getattr(win, "occluded", False)) or (not win.active)
        ocr_skipped: str | None = None
        should_ocr = False
        if occluded and not workspace:
            if ocr_mode in ("auto", "always"):
                ocr_skipped = "occluded"
        elif ocr_mode == "always":
            should_ocr = True
        elif (
            ocr_mode == "auto"
            and not within
            and walk.interactive_count < SPARSE_INTERACTIVE_THRESHOLD
            and (win.active or workspace or not bool(getattr(win, "occluded", False)))
        ):
            should_ocr = True

        if should_ocr and has_ocr and ocr_runner is not None:
            ocr_items = ocr_runner()
            if ocr_items:
                ocr_used = True
                for item in ocr_items:
                    merged_refs[item.ref] = RefEntry(
                        ref=item.ref,
                        kind="ocr",
                        window_id=win.id,
                        role="text",
                        name=item.text,
                        accessible=None,
                        extents=(item.x, item.y, item.w, item.h),
                        window_extents=win.extents,
                        window_active=win.active,
                        cx=item.cx,
                        cy=item.cy,
                    )

        # Save refs for subsequent click/fill/hover calls unless polling statelessly
        if not stateless:
            with self._lock:
                self.refs[win.id] = merged_refs
                self.last_window_id = win.id

        if ocr_used and walk.interactive_count == 0:
            source = "ocr"
        elif ocr_used:
            source = "atspi+ocr"
        else:
            source = "atspi"

        ocr_target_occluded = bool(ocr_used and not win.active and not workspace)

        # Header
        active_tag = " active" if win.active else ""
        header = f'window "{win.title or win.app}" [win={win.id} app={win.app}{active_tag} source={source}]'
        body_entries = list(walk.entries)
        if ocr_used:
            tag_line = (
                "  [ocr fallback: sparse accessibility tree]"
                if ocr_mode == "auto"
                else "  [ocr results]"
            )
            body_entries.append((tag_line, "note", 1, False, None))
            if ocr_target_occluded:
                body_entries.append(
                    (
                        "  [warning: target window is not active; OCR captured the visible screen]",
                        "note",
                        1,
                        False,
                        None,
                    )
                )
            for item in ocr_items:
                entry = merged_refs[item.ref]
                body_entries.append(("  " + item.format_line(), "text", 1, True, entry))

        full_body_lines = [e[0] for e in body_entries]
        cache_key = f"{win.id}:{interactive}:{within or ''}:{ocr_mode}"

        if (diff or delta) and not stateless:
            with self._lock:
                prev = self.prev_lines.get(cache_key)
                self.prev_lines[cache_key] = full_body_lines
            if prev is not None:
                diff_lines = list(
                    difflib.unified_diff(prev, full_body_lines, lineterm="", n=1)
                )
                # Strip --- / +++ header lines
                filtered = [ln for ln in diff_lines if not ln.startswith(("---", "+++", "@@"))]
                output_lines = [header, *(filtered if filtered else ["  (no changes)"])]
                return {
                    "window": win.to_dict(),
                    "source": source,
                    "text": "\n".join(output_lines),
                    "interactiveCount": walk.interactive_count,
                    "ocrCount": len(ocr_items),
                    "ocrAvailable": has_ocr,
                    "ocrTargetOccluded": ocr_target_occluded,
                    "ocrSkipped": ocr_skipped,
                    "wokeUp": woke_up,
                    "refCount": len(merged_refs),
                    "isDiff": True,
                }
            if diff and prev is None:
                return {
                    "window": win.to_dict(),
                    "source": source,
                    "text": f"{header}\n  (no previous snapshot for diff)",
                    "interactiveCount": walk.interactive_count,
                    "ocrCount": len(ocr_items),
                    "ocrAvailable": has_ocr,
                    "ocrTargetOccluded": ocr_target_occluded,
                    "ocrSkipped": ocr_skipped,
                    "wokeUp": woke_up,
                    "refCount": len(merged_refs),
                    "isDiff": True,
                }

        if not stateless:
            with self._lock:
                self.prev_lines[cache_key] = full_body_lines

        if find:
            body_lines = _apply_find(full_body_lines, find, context=context)
            omitted = 0
        else:
            body_lines, omitted = _cap_lines(body_entries, max_items=max_items)

        output_lines = [header, *body_lines]
        if omitted > 0:
            output_lines.append(f"  ... ({omitted} more lines omitted; use --find or --max-items)")

        return {
            "window": win.to_dict(),
            "source": source,
            "text": "\n".join(output_lines),
            "interactiveCount": walk.interactive_count,
            "ocrCount": len(ocr_items),
            "ocrAvailable": has_ocr,
            "ocrTargetOccluded": ocr_target_occluded,
            "ocrSkipped": ocr_skipped,
            "wokeUp": woke_up,
            "refCount": len(merged_refs),
            "refs": sorted(merged_refs.keys()),
            "isDiff": False,
        }
