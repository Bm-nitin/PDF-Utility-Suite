"""
ui.py

All GUI construction and UI state management for PDF Utility Suite.

PHASE 4 NOTE: "Select PDF Files" and "Add More" now open the real native
Windows file picker (via file_manager.py), validate each selected PDF
(via pdf_engine.py), reject duplicates by resolved path, and populate the
file list with real filenames, sizes, and page counts. Validation runs on
a background thread so the GUI doesn't freeze while pages are counted --
results are handed back to the main thread through a queue and applied
via root.after(), per Tkinter's threading rules.

Clear All and the action buttons become enabled once files exist; Clear
All has been fully implemented since Phase 5.

PHASE 6 NOTE: The single "MERGE & COMPRESS" placeholder is now replaced
with three independent buttons -- MERGE ONLY, COMPRESS ONLY, and
MERGE + COMPRESS -- per the corrected requirement that merging and
compression are two independent operations. Only MERGE ONLY is wired to
real logic in this phase: it calls pdf_engine.merge_pdfs() directly and
never routes through merge_and_compress(). COMPRESS ONLY and
MERGE + COMPRESS exist as correctly-enabled/disabled placeholders whose
click handlers are still stubs -- their real processing is Phase 7/8.

The compression preset selector (Low/Recommended/Maximum) stays visually
enabled at all times rather than being dynamically grayed based on which
action button might be clicked next. There is no "selected operation"
concept in this three-independent-buttons design (unlike a mode-selector
UI, which was deliberately rejected in favor of three buttons) -- each
button is just always available when the file count allows it. "Inert
for MERGE ONLY" is satisfied functionally: _on_merge_only_clicked() never
reads compression_var, so changing the preset has zero effect on a merge
-- not by graying the control out, which would need to be re-enabled
again the moment COMPRESS ONLY ships in Phase 8 for no real benefit now.

PHASE 5 NOTE: Each file row now has working Remove, Move Up, and Move
Down controls. There is no separate "select a row" concept in this UI
(rows are plain Frames, not Listbox entries), so Move Up/Down are
per-row arrow buttons rather than a shared control acting on some
externally-tracked selection -- this mirrors the existing per-row Remove
button pattern from Phase 4 rather than introducing new selection-state
machinery that Phase 5 doesn't otherwise need.

Every row control is bound to the specific PDFFile object by identity
(not by row index), so remove/move always act on the correct file even
after the list has been reordered and row indices have shifted -- see
_find_index() below.

Drag-and-drop import (listed under Phase 4 in the original master plan)
and drag-and-drop reordering (listed under Phase 5 in the original master
plan) are deliberately NOT implemented in this pass -- both were left out
of the explicit requirements given for their respective phases, and plain
Tkinter has no built-in OS drag-and-drop support; it would need an extra
dependency (e.g. tkinterdnd2) that hasn't been approved yet. Flagging
this rather than silently adding a dependency or silently skipping a
spec'd feature.

This module must never contain PDF merge/compress algorithms directly --
it calls into pdf_engine.py and file_manager.py for that.
"""

from __future__ import annotations

import queue
import sys
import threading
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

import tkinter as tk
import webbrowser
from tkinter import colorchooser, messagebox, ttk

import extract_engine
import file_manager
import image_compress_engine
import images_to_pdf_engine
import models
import organize_engine
import page_numbers_engine
import pdf_engine
import pdf_to_images_engine
import pdf_worker
import protect_engine
import remove_pages_engine
import rotate_engine
import split_engine
import thumbnail_preview
import tool_registry
import ui_theme
import unlock_engine
import watermark_engine
from config import APP_NAME, APP_VERSION
import update_checker
from drag_reorder import FileRowDrag

# ---------------------------------------------------------------------------
# Color palette -- clean modern light theme
# ---------------------------------------------------------------------------

COLOR_BG = "#f5f6f8"
COLOR_CARD = "#ffffff"
COLOR_BORDER = "#e0e2e7"
COLOR_TEXT_PRIMARY = "#1a1a1a"
COLOR_TEXT_SECONDARY = "#6b7280"
COLOR_TEXT_MUTED = "#9ca3af"
COLOR_ACCENT = "#2563eb"
COLOR_ACCENT_HOVER = "#1d4ed8"
COLOR_ACCENT_DISABLED = "#a8c2f7"
COLOR_DROPZONE_BORDER = "#c7cad1"
COLOR_SECONDARY_BTN_BG = "#eef0f3"


# ---------------------------------------------------------------------------
# Pure import-classification logic
# ---------------------------------------------------------------------------
# Deliberately kept free of any tkinter dependency so it can be unit tested
# without a display (see tests/test_ui_import.py). This is the function the
# background worker thread calls; it never touches widgets.

def prepare_import(
    paths: Iterable[Path],
    existing_paths: Set[Path],
) -> Dict[str, list]:
    """Validate and classify a batch of candidate PDF paths.

    `existing_paths` should be the set of already-imported files' resolved
    paths (i.e. duplicate detection is by exact path, not filename, per
    the Phase 4 requirement -- two different folders' "report.pdf" are NOT
    duplicates of each other).

    Returns:
        {
            "added": [models.PDFFile, ...],       # in selection order
            "skipped_duplicates": [Path, ...],
            "errors": [(Path, str), ...],          # (path, human-readable reason)
        }

    Never raises: every per-file failure is caught and classified so one
    bad file can't abort the whole batch.
    """
    added: List[models.PDFFile] = []
    skipped_duplicates: List[Path] = []
    errors: List[Tuple[Path, str]] = []

    seen = set(existing_paths)

    for raw_path in paths:
        try:
            path = Path(raw_path)
            resolved = path.resolve()
        except Exception:
            # Defense in depth: Path construction/resolution can fail on
            # genuinely malformed input (e.g. certain reserved names or
            # malformed UNC paths on Windows). One bad path must not
            # abort the rest of the batch, same as any other per-file
            # failure below.
            errors.append((
                Path(str(raw_path)),
                f"'{raw_path}' is not a valid file path.",
            ))
            continue

        if resolved in seen:
            skipped_duplicates.append(path)
            continue

        try:
            info = pdf_engine.get_pdf_info(path)
            pdf_file = models.PDFFile(**info)
        except pdf_engine.PDFEngineError as exc:
            errors.append((path, str(exc)))
            continue
        except Exception:
            # Defense in depth: pdf_engine should only raise PDFEngineError
            # subclasses, but a truly unexpected error must still not
            # crash the batch or leak a raw traceback to the user.
            errors.append(
                (path, f"'{path.name}' could not be read due to an "
                       f"unexpected error.")
            )
            continue

        added.append(pdf_file)
        seen.add(resolved)

    return {
        "added": added,
        "skipped_duplicates": skipped_duplicates,
        "errors": errors,
    }


def prepare_image_import(paths: Iterable[Path]) -> Dict[str, list]:
    """Validate and classify a batch of candidate image paths -- the
    Images -> PDF (Phase 22) analogue of prepare_import() above.

    Deliberately has NO duplicate-detection step (prepare_import()'s
    `existing_paths`/`seen`/`skipped_duplicates`): per the Phase 22
    requirement that the same image selected twice must produce two
    output pages, every accepted path is unconditionally added, in
    selection order, as its own models.ImageFile instance -- there is
    no "skipped_duplicates" key in the returned dict at all, since the
    concept doesn't apply here.

    Returns:
        {
            "added": [models.ImageFile, ...],   # in selection order
            "errors": [(Path, str), ...],        # (path, human-readable reason)
        }

    Never raises: every per-file failure is caught and classified so one
    bad file can't abort the whole batch -- same convention as
    prepare_import().
    """
    added: List[models.ImageFile] = []
    errors: List[Tuple[Path, str]] = []

    for raw_path in paths:
        try:
            path = Path(raw_path)
        except Exception:
            errors.append((
                Path(str(raw_path)),
                f"'{raw_path}' is not a valid file path.",
            ))
            continue

        try:
            info = images_to_pdf_engine.get_image_info(path)
            image_file = models.ImageFile(**info)
        except images_to_pdf_engine.ImagesToPdfError as exc:
            errors.append((path, str(exc)))
            continue
        except Exception:
            errors.append(
                (path, f"'{path.name}' could not be read due to an "
                       f"unexpected error.")
            )
            continue

        added.append(image_file)

    return {"added": added, "errors": errors}


class MainWindow:
    """Owns the root Tk window and all widgets."""

    def __init__(self, root: tk.Tk, *, settings_path: Optional[Path] = None):
        self.root = root
        self._settings_path = settings_path
        self._theme = ui_theme.load_theme(settings_path) if settings_path else "light"
        self._settings_window: Optional[tk.Toplevel] = None

        # Real application state (Phase 4+).
        self.state = models.AppState()

        # Background import worker communicates back to the main thread
        # through this queue; only the main thread ever touches widgets.
        self._import_queue: "queue.Queue[dict]" = queue.Queue()
        self._import_in_progress = False

        # Phase 6: separate queue/flag for the merge operation, kept
        # distinct from import so each has its own clear lifecycle, even
        # though both are prevented from running concurrently (see
        # _set_controls_enabled).
        self._merge_queue: "queue.Queue[dict]" = queue.Queue()
        self._merge_in_progress = False

        # Phase 8: separate queues/flags for Compress Only and
        # Merge + Compress, following the same pattern as import/merge.
        # Each queue carries typed items ({"type": "progress", ...} or
        # {"type": "done", ...}) so a single poll loop can both surface
        # incremental status updates (e.g. "Compressing file 2 of 5...")
        # and detect completion, without needing separate flags for
        # "is there a progress update" vs "is the operation done".
        self._compress_queue: "queue.Queue[dict]" = queue.Queue()
        self._compress_in_progress = False

        self._mergecompress_queue: "queue.Queue[dict]" = queue.Queue()
        self._mergecompress_in_progress = False

        self.compression_var = tk.StringVar(value="recommended")
        self.status_var = tk.StringVar(value="Status: Ready")
        self.files_count_var = tk.StringVar(value="Files: 0")
        self.pages_count_var = tk.StringVar(value="Pages: 0")
        self.size_var = tk.StringVar(value="Size: 0 B")

        # Phase 12: which tool is currently shown in the workspace.
        # Starts on the default tool (Merge & Compress) so the app opens
        # exactly where it always has.
        self.current_tool_id: str = tool_registry.DEFAULT_TOOL_ID
        self.tool_nav_buttons: Dict[str, tk.Widget] = {}

        # Phase 13: Split PDF's own state, deliberately separate from
        # self.state (the Merge/Compress multi-file AppState) -- Split
        # operates on exactly one source file at a time, which is a
        # different shape of state, not a one-file-list special case of
        # the multi-file list. Kept as a plain models.PDFFile (reusing
        # that existing model) rather than a new one-off type.
        self.split_source: Optional[models.PDFFile] = None
        self.split_mode_var = tk.StringVar(value="individual")
        self.split_n_var = tk.StringVar(value="1")
        self.split_ranges_var = tk.StringVar(value="")
        self.split_status_var = tk.StringVar(value="Status: Ready")

        self._split_import_queue: "queue.Queue[dict]" = queue.Queue()
        self._split_import_in_progress = False
        self._split_queue: "queue.Queue[dict]" = queue.Queue()
        self.split_in_progress = False

        # Phase 14: Remove Pages' own state, deliberately separate from
        # self.state and from Split's self.split_source -- like Split,
        # it operates on exactly one source file at a time, but its
        # second piece of state (a page/range selection string to
        # validate live as the user types, rather than a split mode) is
        # its own genuinely different shape, not a variant of either
        # existing tool's state.
        self.remove_pages_source: Optional[models.PDFFile] = None
        self.remove_pages_selection_var = tk.StringVar(value="")
        self.remove_pages_status_var = tk.StringVar(value="Status: Ready")

        self._remove_pages_import_queue: "queue.Queue[dict]" = queue.Queue()
        self._remove_pages_import_in_progress = False
        self._remove_pages_queue: "queue.Queue[dict]" = queue.Queue()
        self.remove_pages_in_progress = False

        # Phase 15: Extract Pages' own state, deliberately separate from
        # self.state, self.split_source, and self.remove_pages_source --
        # like Split and Remove Pages, it operates on exactly one source
        # file at a time. Its shape (a source file + a live-validated
        # page/range selection string) is closest to Remove Pages', but
        # it is NOT the same tool with the selection inverted -- see
        # extract_engine.py's module docstring for the order/duplicate-
        # preserving semantic that makes it genuinely different.
        self.extract_source: Optional[models.PDFFile] = None
        self.extract_selection_var = tk.StringVar(value="")
        self.extract_status_var = tk.StringVar(value="Status: Ready")

        self._extract_import_queue: "queue.Queue[dict]" = queue.Queue()
        self._extract_import_in_progress = False
        self._extract_queue: "queue.Queue[dict]" = queue.Queue()
        self.extract_in_progress = False

        # Phase 16: Organize/Reorder Pages' own state, deliberately
        # separate from every other tool's -- shape-wise closest to
        # Extract Pages' (single source + a live-validated order text),
        # but the text represents a *complete permutation* of every
        # source page rather than a subset. self._organize_current_order
        # is the 0-based order most recently successfully parsed from
        # organize_order_var's text -- it's what Move Up/Move Down
        # operate on (see _on_organize_move_up_clicked() /
        # _on_organize_move_down_clicked()); it is kept in sync with the
        # text any time the text parses successfully (see
        # _update_organize_feedback()), and is None whenever the text
        # does not currently represent a valid, complete order.
        self.organize_source: Optional[models.PDFFile] = None
        self.organize_order_var = tk.StringVar(value="")
        self.organize_status_var = tk.StringVar(value="Status: Ready")
        self._organize_current_order: Optional[List[int]] = None

        self._organize_import_queue: "queue.Queue[dict]" = queue.Queue()
        self._organize_import_in_progress = False
        self._organize_queue: "queue.Queue[dict]" = queue.Queue()
        self.organize_in_progress = False

        # Phase 17: Rotate Pages' own state, deliberately separate from
        # every other tool's -- shape-wise closest to Remove/Extract
        # Pages' (single source + a live-validated page-selection text,
        # reusing split_engine.parse_page_ranges() via rotate_engine.
        # resolve_pages_to_rotate() -- see that module's docstring),
        # plus a direction (clockwise/counterclockwise) and an angle
        # (90/180/270) choice that together resolve to a single
        # clockwise-degrees delta applied to every selected page.
        self.rotate_source: Optional[models.PDFFile] = None
        self.rotate_selection_var = tk.StringVar(value="")
        self.rotate_direction_var = tk.StringVar(value=rotate_engine.CLOCKWISE)
        self.rotate_angle_var = tk.IntVar(value=90)
        self.rotate_status_var = tk.StringVar(value="Status: Ready")

        self._rotate_import_queue: "queue.Queue[dict]" = queue.Queue()
        self._rotate_import_in_progress = False
        self._rotate_queue: "queue.Queue[dict]" = queue.Queue()
        self.rotate_in_progress = False

        # Phase 18: Protect PDF's own state, deliberately separate from
        # every other tool's -- single source + password/confirm-
        # password StringVars (never written anywhere but into the
        # worker call itself -- see _on_protect_execute_clicked() and
        # the "Password lifetime" notes throughout this section) plus a
        # show/hide toggle and the three permission checkboxes described
        # in protect_engine.py's own module docstring.
        self.protect_source: Optional[models.PDFFile] = None
        self.protect_password_var = tk.StringVar(value="")
        self.protect_confirm_var = tk.StringVar(value="")
        self.protect_show_password_var = tk.BooleanVar(value=False)
        self.protect_allow_printing_var = tk.BooleanVar(value=True)
        self.protect_allow_copying_var = tk.BooleanVar(value=True)
        self.protect_allow_modifying_var = tk.BooleanVar(value=True)
        self.protect_status_var = tk.StringVar(value="Status: Ready")

        self._protect_import_queue: "queue.Queue[dict]" = queue.Queue()
        self._protect_import_in_progress = False
        self._protect_queue: "queue.Queue[dict]" = queue.Queue()
        self.protect_in_progress = False

        # Phase 19: Unlock PDF's own state, deliberately separate from
        # every other tool's -- single source (which, unlike every
        # other tool, is EXPECTED to be encrypted -- see
        # unlock_engine.get_source_info()) + a single password
        # StringVar, following the exact same password-lifetime
        # discipline Protect PDF established in Phase 18 (never written
        # anywhere but into the worker call itself -- see
        # _on_unlock_execute_clicked()) plus its own show/hide toggle.
        # Unlike every other single-source tool, Unlock has no output
        # Save As dialog at all -- see _on_unlock_execute_clicked()'s
        # docstring and file_manager.generate_unlocked_output_path()'s
        # own docstring for why -- so there is no output-path state to
        # track here either; the resulting path is shown directly in
        # self.unlock_status_var once the operation completes.
        self.unlock_source: Optional[models.PDFFile] = None
        self.unlock_password_var = tk.StringVar(value="")
        self.unlock_show_password_var = tk.BooleanVar(value=False)
        self.unlock_status_var = tk.StringVar(value="Status: Ready")

        self._unlock_import_queue: "queue.Queue[dict]" = queue.Queue()
        self._unlock_import_in_progress = False
        self._unlock_queue: "queue.Queue[dict]" = queue.Queue()
        self.unlock_in_progress = False

        # Phase 20: Add Page Numbers' own state, deliberately separate
        # from every other tool's -- single source + a live-validated
        # page-selection text (reusing split_engine.parse_page_ranges()
        # via page_numbers_engine.resolve_pages_to_number(), exactly
        # like Remove/Extract/Rotate's own page-selection state), a
        # mode toggle between "all pages" and "selected pages", and the
        # four page-number options (start number, position, font size,
        # margin) page_numbers_engine.py's own module docstring
        # documents. Like Unlock PDF (Phase 19), this tool has no
        # output Save As dialog -- see
        # file_manager.generate_numbered_output_path()'s own docstring
        # for why -- so there is no output-path state to track here
        # either; the resulting path is shown directly in
        # self.page_numbers_status_var once the operation completes.
        self.page_numbers_source: Optional[models.PDFFile] = None
        self.page_numbers_all_pages_var = tk.BooleanVar(value=True)
        self.page_numbers_selection_var = tk.StringVar(value="")
        self.page_numbers_start_var = tk.StringVar(
            value=str(page_numbers_engine.DEFAULT_START_NUMBER)
        )
        self.page_numbers_position_var = tk.StringVar(
            value=page_numbers_engine.DEFAULT_POSITION
        )
        self.page_numbers_font_size_var = tk.StringVar(
            value=str(page_numbers_engine.DEFAULT_FONT_SIZE)
        )
        self.page_numbers_margin_var = tk.StringVar(
            value=str(page_numbers_engine.DEFAULT_MARGIN)
        )
        self.page_numbers_status_var = tk.StringVar(value="Status: Ready")

        self._page_numbers_import_queue: "queue.Queue[dict]" = queue.Queue()
        self._page_numbers_import_in_progress = False
        self._page_numbers_queue: "queue.Queue[dict]" = queue.Queue()
        self.page_numbers_in_progress = False

        # Phase 21: Add Watermark's own state, deliberately separate
        # from every other tool's -- single source + a live-validated
        # page-selection text (reusing split_engine.parse_page_ranges()
        # via watermark_engine.resolve_pages_to_watermark(), exactly
        # like Add Page Numbers' own page-selection state), a mode
        # toggle between "all pages" and "selected pages", and the
        # watermark's own options (text, position, font size, opacity,
        # rotation, color) -- see watermark_engine.py's module docstring.
        # Every option is held as the raw string/identifier the widget
        # shows and validated by watermark_engine's pure validators, so
        # the engine's API (stable position/color identifiers, degrees,
        # percent opacity), never the UI's display labels, is the
        # contract. Like Unlock PDF (Phase 19) and Add Page Numbers
        # (Phase 20), this tool has no output Save As dialog -- see
        # file_manager.generate_watermarked_output_path()'s own
        # docstring for why -- so there is no output-path state to track
        # here either; the resulting path is shown directly in
        # self.watermark_status_var once the operation completes.
        self.watermark_source: Optional[models.PDFFile] = None
        self.watermark_text_var = tk.StringVar(value=watermark_engine.DEFAULT_TEXT)
        self.watermark_all_pages_var = tk.BooleanVar(value=True)
        self.watermark_selection_var = tk.StringVar(value="")
        self.watermark_position_var = tk.StringVar(
            value=watermark_engine.DEFAULT_POSITION
        )
        self.watermark_font_size_var = tk.StringVar(
            value=f"{watermark_engine.DEFAULT_FONT_SIZE:g}"
        )
        self.watermark_opacity_var = tk.StringVar(
            value=f"{watermark_engine.DEFAULT_OPACITY:g}"
        )
        self.watermark_rotation_var = tk.StringVar(
            value=str(watermark_engine.DEFAULT_ROTATION)
        )
        # A preset key from watermark_engine.COLOR_PRESETS, or "custom"
        # (in which case self.watermark_custom_color holds the chosen
        # normalized RGB tuple).
        self.watermark_color_var = tk.StringVar(
            value=watermark_engine.DEFAULT_COLOR_NAME
        )
        self.watermark_custom_color = None
        self.watermark_status_var = tk.StringVar(value="Status: Ready")

        self._watermark_import_queue: "queue.Queue[dict]" = queue.Queue()
        self._watermark_import_in_progress = False
        self._watermark_queue: "queue.Queue[dict]" = queue.Queue()
        self.watermark_in_progress = False

        # Phase 22: Images -> PDF's own state, deliberately separate
        # from self.state (Merge & Compress's own file list) even
        # though both are ordered, reorderable lists with Move Up/Move
        # Down/Remove/Clear All controls -- images_to_pdf_files holds
        # models.ImageFile entries, not models.PDFFile ones, and -- the
        # one genuine behavioral difference from self.state -- the same
        # path may appear more than once: prepare_image_import() (see
        # above) never deduplicates, so a user who selects the same
        # image twice gets two independent ImageFile objects (and,
        # eventually, two output pages) rather than one being silently
        # skipped as a "duplicate" the way self.state.contains_path()
        # would. Per-row Move Up/Move Down/Remove therefore MUST use
        # identity (`is`), never value equality, to find a row's current
        # position -- see _find_image_index() below, the direct image
        # analogue of _find_index() above.
        self.images_to_pdf_files: List[models.ImageFile] = []
        self.images_to_pdf_page_size_var = tk.StringVar(
            value=images_to_pdf_engine.DEFAULT_PAGE_SIZE
        )
        self.images_to_pdf_margin_var = tk.StringVar(
            value=f"{images_to_pdf_engine.DEFAULT_MARGIN:g}"
        )
        self.images_to_pdf_status_var = tk.StringVar(value="Status: Ready")

        self._images_to_pdf_import_queue: "queue.Queue[dict]" = queue.Queue()
        self._images_to_pdf_import_in_progress = False
        self._images_to_pdf_queue: "queue.Queue[dict]" = queue.Queue()
        self.images_to_pdf_in_progress = False

        # Phase 23: PDF -> Images's own state -- a single source, like
        # Watermark/Page Numbers/Unlock (Phase 19-21), not an ordered
        # list like Images -> PDF/Merge & Compress, since this tool
        # renders pages OUT OF one PDF rather than combining several
        # inputs into one. All-pages/selected-pages page selection
        # mirrors Watermark's/Page Numbers' own toggle + range entry,
        # reusing pdf_to_images_engine.resolve_pages_to_render() (in
        # turn built on split_engine.parse_page_ranges(), exactly like
        # every other page-selecting tool in this project). Format,
        # DPI, and JPEG quality all use the engine's own stable
        # identifiers/values as the variable's value -- never a UI
        # display label -- exactly like Watermark's position/color
        # variables do.
        self.pdf_to_images_source: Optional[models.PDFFile] = None
        self.pdf_to_images_all_pages_var = tk.BooleanVar(value=True)
        self.pdf_to_images_selection_var = tk.StringVar(value="")
        self.pdf_to_images_format_var = tk.StringVar(
            value=pdf_to_images_engine.DEFAULT_FORMAT
        )
        self.pdf_to_images_dpi_var = tk.StringVar(
            value=f"{pdf_to_images_engine.DEFAULT_DPI:g}"
        )
        self.pdf_to_images_jpeg_quality_var = tk.StringVar(
            value=str(pdf_to_images_engine.DEFAULT_JPEG_QUALITY)
        )
        # The folder chosen via file_manager.select_output_folder() --
        # unlike every Save-As-dialog tool, this is picked ONCE (not on
        # every click of Convert to Images) and shown in the workspace,
        # since a multi-file batch output needs a persistent folder, not
        # a per-run prompt for a single filename. See
        # _on_pdf_to_images_choose_folder_clicked()'s own docstring.
        self.pdf_to_images_output_dir: Optional[Path] = None
        self.pdf_to_images_status_var = tk.StringVar(value="Status: Ready")

        self._pdf_to_images_import_queue: "queue.Queue[dict]" = queue.Queue()
        self._pdf_to_images_import_in_progress = False
        self._pdf_to_images_queue: "queue.Queue[dict]" = queue.Queue()
        self.pdf_to_images_in_progress = False
        self.image_compress_in_progress = False
        # Phase 24.1: tracks which page count the preview grid's items
        # currently reflect, so _update_pdf_to_images_feedback() only
        # rebuilds the grid's cards (destroy + recreate) when the
        # source actually changes, not on every keystroke in the range
        # entry -- a highlight-only update (set_selected_ids()) is all
        # that's needed for that.
        self._pdf_to_images_preview_page_count: Optional[int] = None

        # Phase 24.1: one shared, bounded thumbnail cache reused by
        # every tool's preview grid (Organize Pages, Images -> PDF,
        # PDF -> Images) -- see thumbnail_preview.py's own docstring.
        # One shared instance (rather than one per tool) is simplest and
        # is still bounded regardless of how many tools contribute to
        # it, per that module's own LRU eviction.
        self._shared_thumbnail_cache = thumbnail_preview.ThumbnailCache()

        self._configure_window()
        self._configure_styles()
        self._build_layout()

    # ------------------------------------------------------------------
    # Window / style setup
    # ------------------------------------------------------------------
   
    # ------------------------------------------------------------------
    # Settings and updates
    # ------------------------------------------------------------------

    def _color(self, light_color: str) -> str:
        return ui_theme.color(light_color, self._theme)

    def _open_settings(self) -> None:
        if self._settings_window is not None and self._settings_window.winfo_exists():
            self._settings_window.lift()
            self._settings_window.focus_set()
            return

        dialog = tk.Toplevel(self.root, bg=self._color(COLOR_BG))
        self._settings_window = dialog
        dialog.title("Settings")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.bind("<Escape>", lambda _event: dialog.destroy())

        content = tk.Frame(dialog, bg=self._color(COLOR_BG), padx=24, pady=20)
        content.pack(fill="both", expand=True)
        tk.Label(
            content, text="Appearance", font=("Segoe UI", 13, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        choices = tk.Frame(content, bg=self._color(COLOR_CARD), padx=10, pady=8)
        choices.pack(anchor="w", pady=(6, 18))
        self.theme_var = tk.StringVar(master=dialog, value=self._theme)
        for theme in ui_theme.THEMES:
            ttk.Radiobutton(
                choices, text=theme.title(), value=theme, variable=self.theme_var,
                style="Compression.TRadiobutton",
                command=lambda: self._set_appearance(self.theme_var.get()),
            ).pack(side="left", padx=(0, 12))

        tk.Label(
            content, text=f"{APP_NAME} · Version {APP_VERSION}",
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY), font=("Segoe UI", 10),
        ).pack(anchor="w", pady=(0, 7))
        self.settings_update_btn = ttk.Button(
            content, text="Check for Updates", style="Secondary.TButton",
            command=self._on_check_for_updates,
        )
        self.settings_update_btn.pack(anchor="w")
        dialog.focus_set()

    def _set_appearance(self, theme: str) -> None:
        if theme not in ui_theme.THEMES or theme == self._theme:
            return
        previous = self._theme
        self._file_drag.cancel()
        self._theme = theme
        previews = (
            self.organize_preview_grid,
            self.images_to_pdf_preview_grid,
            self.pdf_to_images_preview_grid,
        )
        ui_theme.recolor_widgets(
            self.root, previous, theme, exclude=(*previews, self.watermark_color_swatch),
        )
        for preview in previews:
            preview.set_theme(theme)
        self._configure_styles()
        settings = self._settings_window
        if settings is not None and settings.winfo_exists():
            self.theme_var.set(theme)
        else:
            settings = self.root
        if self._settings_path is not None:
            try:
                ui_theme.save_theme(self._settings_path, theme)
            except OSError:
                messagebox.showwarning(
                    "Appearance", "The theme is active for this session. It could not be saved.",
                    parent=settings,
                )

    def _on_check_for_updates(self) -> None:
        """Check GitHub for a newer published release."""
        parent = self._settings_window
        if parent is None or not parent.winfo_exists():
            parent = self.root
        try:
            result = update_checker.check_for_update()
        except update_checker.UpdateCheckError as exc:
            messagebox.showwarning(
                "Update Check",
                str(exc),
                parent=parent,
            )
            return

        if not result["update_available"]:
            messagebox.showinfo(
                "No Updates Available",
                f"You are using the latest version ({APP_VERSION}).",
                parent=parent,
            )
            return

        version = result["version"]
        release_url = result["release_url"]

        open_release = messagebox.askyesno(
            "Update Available",
            f"Version {version} is available.\n\n"
            "Open the official release page in your browser?",
            parent=parent,
        )

        if open_release:
            try:
                webbrowser.open(release_url)
            except Exception as exc:
                messagebox.showerror(
                    "Could Not Open Browser",
                    f"Open this release page manually:\n"
                    f"{release_url}\n\n{exc}",
                    parent=parent,
                )

    # ------------------------------------------------------------------
    # Window / style setup
    # ------------------------------------------------------------------

    def _configure_window(self) -> None:
        self.root.title(APP_NAME)
        # Phase 12: widened to fit the new tool navigation sidebar.
        # The Merge & Compress workspace keeps its original layout.
        self.root.geometry("960x820")
        self.root.minsize(860, 800)
        self.root.configure(bg=self._color(COLOR_BG))

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        color = self._color
        surface = color(COLOR_CARD)
        text = color(COLOR_TEXT_PRIMARY)
        muted = color(COLOR_TEXT_MUTED)
        border = color(COLOR_BORDER)
        accent = color(COLOR_ACCENT)
        control = color(COLOR_SECONDARY_BTN_BG)
        selection = color("#eef2ff")
        primary_text = "#10192a" if self._theme == "dark" else "#ffffff"

        style.configure(
            ".", background=surface, foreground=text, bordercolor=border,
            lightcolor=border, darkcolor=border, selectbackground=selection,
            selectforeground=text,
        )
        for name in ("TEntry", "TCombobox"):
            style.configure(
                name, background=control, fieldbackground=surface, foreground=text,
                insertcolor=text, arrowcolor=text,
            )
            style.map(
                name, fieldbackground=[("disabled", control), ("readonly", surface)],
                foreground=[("disabled", muted), ("readonly", text)],
                bordercolor=[("focus", accent)],
            )
        for name in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
            style.configure(name, background=control, troughcolor=color(COLOR_BG), arrowcolor=text)
            style.map(name, background=[("active", color("#e2e5ea"))])
        style.map(
            "TButton",
            background=[("disabled", surface), ("active", color("#e2e5ea"))],
            foreground=[("disabled", muted)],
        )
        for option, value in (
            ("background", surface), ("foreground", text),
            ("selectBackground", selection), ("selectForeground", text),
        ):
            self.root.option_add(f"*TCombobox*Listbox.{option}", value)

        style.configure(
            "Primary.TButton",
            background=accent,
            foreground=primary_text,
            font=("Segoe UI", 11, "bold"),
            padding=(18, 10),
            borderwidth=0,
        )
        style.map(
            "Primary.TButton",
            background=[
                ("disabled", color(COLOR_ACCENT_DISABLED)),
                ("active", color(COLOR_ACCENT_HOVER)),
            ],
            foreground=[("disabled", text if self._theme == "dark" else "#f0f4fe")],
        )

        style.configure(
            "Secondary.TButton",
            background=control,
            foreground=text,
            font=("Segoe UI", 10),
            padding=(14, 8),
            borderwidth=0,
        )
        style.map(
            "Secondary.TButton",
            background=[
                ("disabled", color(COLOR_BG)),
                ("active", color("#e2e5ea")),
            ],
            foreground=[("disabled", muted)],
        )

        # Outlined variant for the two non-primary action buttons (MERGE
        # ONLY / COMPRESS ONLY), visually distinct from both the solid
        # Primary style (used for MERGE + COMPRESS, the convenience
        # all-in-one action) and the small gray Secondary style (used for
        # Add More/Clear All/per-row Remove/Move).
        style.configure(
            "ActionSecondary.TButton",
            background=surface,
            foreground=accent,
            font=("Segoe UI", 11, "bold"),
            padding=(14, 10),
            borderwidth=1,
            relief="solid",
            bordercolor=accent,
        )
        style.map(
            "ActionSecondary.TButton",
            background=[
                ("disabled", color(COLOR_BG)),
                ("active", selection),
            ],
            foreground=[("disabled", muted)],
            bordercolor=[("disabled", border)],
        )

        style.configure(
            "Compression.TRadiobutton",
            background=surface,
            foreground=text,
            font=("Segoe UI", 10),
        )

        # Phase 18: first tool needing a checkbox (Protect PDF's
        # optional permission toggles) -- styled to match
        # Compression.TRadiobutton's card-background/body-font look
        # rather than inventing a visually distinct control family.
        style.configure(
            "Card.TCheckbutton",
            background=surface,
            foreground=text,
            font=("Segoe UI", 10),
        )

        style.configure(
            "Card.TFrame",
            background=surface,
        )

        style.configure(
            "App.Horizontal.TProgressbar",
            troughcolor=color("#e5e7eb"),
            background=accent,
            thickness=8,
            borderwidth=0,
        )
        for name in ("Compression.TRadiobutton", "Card.TCheckbutton"):
            style.map(
                name, background=[("active", surface)],
                foreground=[("disabled", muted)],
                indicatorcolor=[("selected", accent), ("!selected", surface)],
            )

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def _build_layout(self) -> None:
        # Phase 12: a persistent navigation sidebar on the left, and a
        # workspace area on the right whose content switches based on
        # the selected tool. The Merge & Compress workspace below is
        # built exactly as it always has been (same methods, same
        # widgets, same attribute names) -- it's just now placed inside
        # self.merge_compress_view instead of directly under the root.
        #
        # Bug fix (post-Phase 13): with enough imported files, the
        # Merge/Compress workspace's content (file list + summary +
        # compression card + action buttons + status) can grow taller
        # than the visible window, pushing MERGE ONLY / COMPRESS ONLY /
        # MERGE + COMPRESS below the bottom edge with no way to reach
        # them. The fix is the standard Tkinter "scrollable frame"
        # pattern: workspace_container (an existing attribute name, kept
        # exactly as other code already expects it) is now the inner
        # frame embedded in a Canvas via create_window(), with a
        # vertical Scrollbar alongside it. Nothing about what gets
        # packed INTO workspace_container changes -- merge_compress_view,
        # split_view, and coming_soon_view are still built and
        # shown/hidden exactly as before; only their ultimate container
        # gained scrolling. The sidebar built by _build_tool_navigation()
        # is a sibling of the scrollable area, not inside it, so it
        # never scrolls away.
        shell = tk.Frame(self.root, bg=self._color(COLOR_BG))
        shell.pack(fill="both", expand=True)

        self._build_tool_navigation(shell)
        self._build_scrollable_workspace(shell)

        self.merge_compress_view = tk.Frame(self.workspace_container, bg=self._color(COLOR_BG))

        outer = self.merge_compress_view
        self._build_header(outer)
        self._build_dropzone(outer)
        self._build_file_list(outer)
        self._build_summary_bar(outer)
        self._build_list_actions(outer)
        self._build_compression_controls(outer)
        self._build_action_buttons(outer)
        self._build_status_area(outer)

        self._build_coming_soon_view(self.workspace_container)
        self._build_split_workspace(self.workspace_container)
        self._build_remove_pages_workspace(self.workspace_container)
        self._build_extract_workspace(self.workspace_container)
        self._build_organize_workspace(self.workspace_container)
        self._build_rotate_workspace(self.workspace_container)
        self._build_protect_workspace(self.workspace_container)
        self._build_unlock_workspace(self.workspace_container)
        self._build_page_numbers_workspace(self.workspace_container)
        self._build_watermark_workspace(self.workspace_container)
        self._build_images_to_pdf_workspace(self.workspace_container)
        self._build_pdf_to_images_workspace(self.workspace_container)
        self._build_image_compress_workspace(self.workspace_container)

        self._select_tool(self.current_tool_id)

    def _build_scrollable_workspace(self, parent: tk.Widget) -> None:
        """Builds the Canvas + vertical Scrollbar + inner-frame structure
        that makes the workspace area vertically scrollable.

        self.workspace_container (the inner frame) is what every tool
        view is built into and packed/unpacked from -- exactly as
        before this fix. Only its parent changed, from being packed
        directly into `shell` to being embedded in a Canvas.
        """
        workspace_outer = tk.Frame(parent, bg=self._color(COLOR_BG))
        workspace_outer.pack(side="left", fill="both", expand=True)

        self.workspace_canvas = tk.Canvas(
            workspace_outer, bg=self._color(COLOR_BG), highlightthickness=0, bd=0,
        )
        self.workspace_scrollbar = ttk.Scrollbar(
            workspace_outer, orient="vertical",
            command=self.workspace_canvas.yview,
        )
        self.workspace_canvas.configure(yscrollcommand=self.workspace_scrollbar.set)
        self.workspace_canvas.pack(side="left", fill="both", expand=True)
        # The scrollbar is shown/hidden on demand by
        # _update_workspace_scrollbar_visibility() -- not packed here
        # unconditionally, so it doesn't appear when content already
        # fits (e.g. the empty-state screen, or just a couple of files).

        self.workspace_container = tk.Frame(self.workspace_canvas, bg=self._color(COLOR_BG))
        self._workspace_window_id = self.workspace_canvas.create_window(
            (0, 0), window=self.workspace_container, anchor="nw",
        )

        # Standard scrollregion-tracking pattern: whenever the inner
        # frame's actual required size changes (e.g. a file row was
        # added/removed, changing merge_compress_view's height), update
        # the canvas's scrollregion so scrolling range always matches
        # the real content -- no explicit "recalculate scrolling" calls
        # needed anywhere in the existing file-list/import/operation
        # code, since this fires automatically via Tkinter's own
        # geometry propagation.
        self.workspace_container.bind("<Configure>", self._on_workspace_content_configure)
        # Keep the embedded frame's width matched to the canvas's own
        # visible width, so content expands horizontally to fill the
        # available workspace width (only vertical scrolling is added).
        self.workspace_canvas.bind("<Configure>", self._on_workspace_canvas_configure)

        # Mouse wheel: bound only while the pointer is actually over the
        # workspace canvas (attached on <Enter>, detached on <Leave>),
        # never a permanently-global handler -- this is the standard
        # idiom for reliable cross-widget wheel scrolling in Tkinter
        # (a plain per-widget <MouseWheel> bind is not reliably
        # delivered when a child widget is under the pointer), and
        # because it's only active during hover, it cannot interfere
        # with scrolling in any other widget.
        self.workspace_canvas.bind("<Enter>", self._bind_workspace_mousewheel)
        self.workspace_canvas.bind("<Leave>", self._unbind_workspace_mousewheel)
        # Ensure the (hover-scoped) global wheel binding can never
        # outlive the canvas it was created for.
        self.workspace_canvas.bind("<Destroy>", self._unbind_workspace_mousewheel)

    def _on_workspace_content_configure(self, _event=None) -> None:
        self.workspace_canvas.configure(scrollregion=self.workspace_canvas.bbox("all"))
        self._update_workspace_scrollbar_visibility()

    def _on_workspace_canvas_configure(self, event) -> None:
        self.workspace_canvas.itemconfigure(self._workspace_window_id, width=event.width)
        self._update_workspace_scrollbar_visibility()

    def _update_workspace_scrollbar_visibility(self) -> None:
        """Shows the scrollbar only when the current content is
        genuinely taller than the visible workspace area, and hides it
        otherwise (e.g. the empty-state screen, or a short file list) --
        per the "hide/disable it when content fits" guidance. Purely
        cosmetic: scrolling itself (mouse wheel, dragging an already-
        visible scrollbar) works the same regardless of this.
        """
        bbox = self.workspace_canvas.bbox("all")
        if not bbox:
            return
        content_height = bbox[3] - bbox[1]
        canvas_height = self.workspace_canvas.winfo_height()
        needs_scrollbar = content_height > canvas_height
        # Deliberately NOT winfo_ismapped(): that reflects the native
        # window system's own map/unmap state, which on Windows is not
        # guaranteed to be in sync with Tk's internal pack bookkeeping
        # at the moment this runs. winfo_manager() reports Tk's own
        # geometry-manager registration for the widget -- exactly what
        # pack()/pack_forget() toggle below -- so it's the reliable,
        # synchronous source of truth for "is this widget currently
        # packed", regardless of platform.
        is_shown = self.workspace_scrollbar.winfo_manager() == "pack"
        if needs_scrollbar and not is_shown:
            self.workspace_scrollbar.pack(side="right", fill="y")
        elif not needs_scrollbar and is_shown:
            self.workspace_scrollbar.pack_forget()

    def _bind_workspace_mousewheel(self, _event=None) -> None:
        self.workspace_canvas.bind_all("<MouseWheel>", self._on_workspace_mousewheel)

    def _unbind_workspace_mousewheel(self, _event=None) -> None:
        self.workspace_canvas.unbind_all("<MouseWheel>")

    def _on_workspace_mousewheel(self, event) -> None:
        # Windows delivers <MouseWheel> with event.delta in multiples of
        # 120 (positive = wheel up, negative = wheel down); translate
        # that into a small number of scroll "units" for the canvas.
        self.workspace_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _build_tool_navigation(self, parent: tk.Widget) -> None:
        """A simple, always-visible sidebar listing every registered
        tool (tool_registry.get_all_tools()), so switching tools never
        means scattering tool names through ui.py -- this is the only
        place that reads the registry to build the tool list.
        """
        nav = tk.Frame(parent, bg=self._color(COLOR_CARD), width=200)
        nav.pack(side="left", fill="y")
        nav.pack_propagate(False)  # keep the fixed width regardless of content
        self._nav_frame = nav

        self.settings_btn = ttk.Button(
            nav, text="\u2699  Settings", style="Secondary.TButton", command=self._open_settings,
        )
        self.settings_btn.pack(side="bottom", fill="x", padx=13, pady=14)

        title = tk.Label(
            nav,
            text="TOOLS",
            font=("Segoe UI", 10, "bold"),
            bg=self._color(COLOR_CARD),
            fg=self._color(COLOR_TEXT_MUTED),
            anchor="w",
        )
        title.pack(fill="x", padx=16, pady=(20, 8))

        for tool in tool_registry.get_all_tools():
            self._build_tool_nav_button(nav, tool)

    def _build_tool_nav_button(self, parent: tk.Widget, tool: "tool_registry.Tool") -> None:
        is_selected = tool.id == self.current_tool_id
        fg = self._color(COLOR_ACCENT) if is_selected else (
            self._color(COLOR_TEXT_PRIMARY) if tool.is_available else self._color(COLOR_TEXT_MUTED)
        )
        bg = self._color("#eef2ff") if is_selected else self._color(COLOR_CARD)

        row = tk.Frame(parent, bg=bg)
        row.pack(fill="x")

        label_text = tool.name if tool.is_available else f"{tool.name}"
        btn = tk.Label(
            row,
            text=label_text,
            font=("Segoe UI", 10, "bold" if is_selected else "normal"),
            bg=bg,
            fg=fg,
            anchor="w",
            padx=16,
            pady=10,
            cursor="hand2",
        )
        btn.pack(fill="x")
        btn.bind("<Button-1>", lambda _event, tid=tool.id: self._select_tool(tid))

        if not tool.is_available:
            badge = tk.Label(
                row,
                text="Coming soon",
                font=("Segoe UI", 8),
                bg=bg,
                fg=self._color(COLOR_TEXT_MUTED),
                anchor="w",
                padx=16,
            )
            badge.pack(fill="x", pady=(0, 6))

        self.tool_nav_buttons[tool.id] = row

    def _build_coming_soon_view(self, parent: tk.Widget) -> None:
        """A single, generic placeholder view shared by every
        not-yet-implemented tool -- Phase 12 builds this once, per the
        instruction to create architecture/placeholders without
        implementing the future operations themselves. Its text is
        updated per-tool by _select_tool()/_update_coming_soon_view().
        """
        self.coming_soon_view = tk.Frame(parent, bg=self._color(COLOR_BG))

        inner = tk.Frame(self.coming_soon_view, bg=self._color(COLOR_BG))
        inner.pack(expand=True)

        self.coming_soon_title_label = tk.Label(
            inner,
            text="",
            font=("Segoe UI", 18, "bold"),
            bg=self._color(COLOR_BG),
            fg=self._color(COLOR_TEXT_PRIMARY),
        )
        self.coming_soon_title_label.pack(pady=(0, 8))

        self.coming_soon_desc_label = tk.Label(
            inner,
            text="",
            font=("Segoe UI", 11),
            bg=self._color(COLOR_BG),
            fg=self._color(COLOR_TEXT_SECONDARY),
            wraplength=420,
            justify="center",
        )
        self.coming_soon_desc_label.pack(pady=(0, 16))

        badge = tk.Label(
            inner,
            text="COMING SOON",
            font=("Segoe UI", 9, "bold"),
            bg="#eef0f3",
            fg=self._color(COLOR_TEXT_MUTED),
            padx=12,
            pady=6,
        )
        badge.pack()

    def _update_coming_soon_view(self, tool: "tool_registry.Tool") -> None:
        self.coming_soon_title_label.configure(text=tool.name)
        self.coming_soon_desc_label.configure(text=tool.description)

    def _build_split_workspace(self, parent: tk.Widget) -> None:
        """Phase 13: the Split PDF tool's dedicated workspace. Kept
        entirely separate from the Merge/Compress workspace's widgets
        and state (self.split_source, not self.state) -- Split operates
        on exactly one source file at a time, a genuinely different
        shape of state, not a one-file special case of the multi-file
        list. Visual style matches the existing cards/buttons so the
        app still feels like one consistent application.
        """
        self.split_view = tk.Frame(parent, bg=self._color(COLOR_BG))
        outer = self.split_view

        header = tk.Frame(outer, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header, text="SPLIT PDF", font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            header,
            text="Split one PDF into multiple files -- locally, no upload.",
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 0))

        # Source file card
        source_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        source_card.pack(fill="x", pady=(0, 16))
        source_inner = tk.Frame(source_card, bg=self._color(COLOR_CARD))
        source_inner.pack(fill="x", padx=18, pady=16)

        self.split_select_btn = ttk.Button(
            source_inner, text="Select PDF File", style="Primary.TButton",
            command=self._on_split_select_file_clicked,
        )
        self.split_select_btn.pack(side="left")

        self.split_source_label = tk.Label(
            source_inner, text="No file selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.split_source_label.pack(side="left", padx=(16, 0))

        # Split mode card
        mode_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        mode_card.pack(fill="x", pady=(0, 16))
        mode_inner = tk.Frame(mode_card, bg=self._color(COLOR_CARD))
        mode_inner.pack(fill="x", padx=18, pady=14)

        tk.Label(
            mode_inner, text="Split Mode", font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        self.split_individual_radio = ttk.Radiobutton(
            mode_inner, text="Individual pages (one PDF per page)",
            value="individual", variable=self.split_mode_var,
            style="Compression.TRadiobutton",
            command=self._update_split_mode_controls,
        )
        self.split_individual_radio.pack(anchor="w", pady=2)

        every_n_row = tk.Frame(mode_inner, bg=self._color(COLOR_CARD))
        every_n_row.pack(fill="x", pady=2)
        self.split_every_n_radio = ttk.Radiobutton(
            every_n_row, text="Every", value="every_n",
            variable=self.split_mode_var, style="Compression.TRadiobutton",
            command=self._update_split_mode_controls,
        )
        self.split_every_n_radio.pack(side="left")
        self.split_n_entry = ttk.Entry(
            every_n_row, textvariable=self.split_n_var, width=5,
        )
        self.split_n_entry.pack(side="left", padx=(6, 6))
        tk.Label(
            every_n_row, text="pages", font=("Segoe UI", 10),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(side="left")

        custom_row = tk.Frame(mode_inner, bg=self._color(COLOR_CARD))
        custom_row.pack(fill="x", pady=(2, 0))
        self.split_custom_radio = ttk.Radiobutton(
            custom_row, text="Custom ranges:", value="custom",
            variable=self.split_mode_var, style="Compression.TRadiobutton",
            command=self._update_split_mode_controls,
        )
        self.split_custom_radio.pack(side="left")
        self.split_ranges_entry = ttk.Entry(
            custom_row, textvariable=self.split_ranges_var, width=24,
        )
        self.split_ranges_entry.pack(side="left", padx=(6, 0))

        tk.Label(
            mode_inner,
            text="Example: 1-3, 5, 7-9  (each range becomes its own file)",
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED),
        ).pack(anchor="w", pady=(6, 0))

        # Action
        action_wrapper = tk.Frame(outer, bg=self._color(COLOR_BG))
        action_wrapper.pack(fill="x", pady=(0, 16))
        self.split_button = ttk.Button(
            action_wrapper, text="SPLIT PDF", style="Primary.TButton",
            command=self._on_split_execute_clicked, state="disabled",
        )
        self.split_button.pack(fill="x", ipady=4)

        # Status
        status_frame = tk.Frame(outer, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")
        self.split_status_label = tk.Label(
            status_frame, textvariable=self.split_status_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.split_status_label.pack(fill="x", pady=(0, 6))
        self.split_progress_bar = ttk.Progressbar(
            status_frame, style="App.Horizontal.TProgressbar",
            orient="horizontal", mode="determinate", value=0,
        )
        self.split_progress_bar.pack(fill="x")

        self._update_split_mode_controls()

    def _update_split_mode_controls(self) -> None:
        """Only the entry matching the currently-selected split mode is
        interactive -- avoids the confusing appearance of an "Every N
        pages" box that's editable while "Custom ranges" is selected.
        """
        mode = self.split_mode_var.get()
        self.split_n_entry.configure(state="normal" if mode == "every_n" else "disabled")
        self.split_ranges_entry.configure(state="normal" if mode == "custom" else "disabled")

    def _update_split_button_state(self) -> None:
        self.split_button.configure(
            state="normal" if self.split_source is not None else "disabled"
        )

    def _update_split_controls_state(self) -> None:
        """The single place that restores Split PDF's own controls to
        their correct enabled state once no operation is running --
        select-file button and mode radios are always re-enabled; the
        N/ranges entries follow whichever mode is currently selected
        (via _update_split_mode_controls()); the Split button depends
        on whether a source file is currently selected (via
        _update_split_button_state()). Mirrors the role
        _update_button_states() already plays for Merge/Compress's own
        select/add/clear buttons -- one consolidated place so a
        completion handler can't forget to re-enable one of these
        controls, which is exactly the bug this method fixes (Split's
        select-file button and mode radios were previously never
        explicitly re-enabled after an operation completed).
        """
        self.split_select_btn.configure(state="normal")
        self.split_individual_radio.configure(state="normal")
        self.split_every_n_radio.configure(state="normal")
        self.split_custom_radio.configure(state="normal")
        self._update_split_mode_controls()
        self._update_split_button_state()

    def _update_split_source_label(self) -> None:
        if self.split_source is None:
            self.split_source_label.configure(text="No file selected.")
        else:
            self.split_source_label.configure(
                text=(
                    f"{self.split_source.name}  \u2014  "
                    f"{self.split_source.page_count_display}, "
                    f"{self.split_source.size_display}"
                )
            )

    def _build_remove_pages_workspace(self, parent: tk.Widget) -> None:
        """Phase 14: the Remove Pages tool's dedicated workspace.

        Follows the exact same shape as _build_split_workspace() above
        (its own state, its own view frame, same cards/buttons/status
        styling) -- reusing the established visual language rather than
        inventing a new one, per the Phase 14 requirement. Like Split,
        this operates on exactly one source file at a time
        (self.remove_pages_source), kept separate from self.state.
        """
        self.remove_pages_view = tk.Frame(parent, bg=self._color(COLOR_BG))
        outer = self.remove_pages_view

        header = tk.Frame(outer, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header, text="REMOVE PAGES", font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            header,
            text="Remove selected pages from a PDF -- locally, no upload.",
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 0))

        # Source file card
        source_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        source_card.pack(fill="x", pady=(0, 16))
        source_inner = tk.Frame(source_card, bg=self._color(COLOR_CARD))
        source_inner.pack(fill="x", padx=18, pady=16)

        self.remove_pages_select_btn = ttk.Button(
            source_inner, text="Select PDF File", style="Primary.TButton",
            command=self._on_remove_pages_select_file_clicked,
        )
        self.remove_pages_select_btn.pack(side="left")

        self.remove_pages_source_label = tk.Label(
            source_inner, text="No file selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.remove_pages_source_label.pack(side="left", padx=(16, 0))

        # Page-selection card
        selection_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        selection_card.pack(fill="x", pady=(0, 16))
        selection_inner = tk.Frame(selection_card, bg=self._color(COLOR_CARD))
        selection_inner.pack(fill="x", padx=18, pady=14)

        tk.Label(
            selection_inner, text="Pages to Remove",
            font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        entry_row = tk.Frame(selection_inner, bg=self._color(COLOR_CARD))
        entry_row.pack(fill="x")
        self.remove_pages_selection_entry = ttk.Entry(
            entry_row, textvariable=self.remove_pages_selection_var, width=30,
        )
        self.remove_pages_selection_entry.pack(side="left")
        self.remove_pages_clear_btn = ttk.Button(
            entry_row, text="Clear Selection", style="Secondary.TButton",
            command=self._on_remove_pages_clear_selection_clicked,
        )
        self.remove_pages_clear_btn.pack(side="left", padx=(8, 0))

        tk.Label(
            selection_inner,
            text="Example: 1,3,5-7  (1-based page numbers, inclusive ranges)",
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED),
        ).pack(anchor="w", pady=(6, 10))

        # Live preview/summary -- Phase 14 requirement 7: no engine run
        # needed just to validate basic selection syntax, so this is
        # driven entirely by remove_pages_engine.resolve_pages_to_remove()
        # (pure parsing, no PDF write) via the StringVar trace below.
        self.remove_pages_feedback_var = tk.StringVar(value="")
        self.remove_pages_feedback_label = tk.Label(
            selection_inner, textvariable=self.remove_pages_feedback_var,
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
            justify="left", anchor="w",
        )
        self.remove_pages_feedback_label.pack(fill="x")

        self.remove_pages_error_var = tk.StringVar(value="")
        self.remove_pages_error_label = tk.Label(
            selection_inner, textvariable=self.remove_pages_error_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color("#c0392b"),
            justify="left", anchor="w", wraplength=520,
        )
        self.remove_pages_error_label.pack(fill="x", pady=(4, 0))

        # Action
        action_wrapper = tk.Frame(outer, bg=self._color(COLOR_BG))
        action_wrapper.pack(fill="x", pady=(0, 16))
        self.remove_pages_button = ttk.Button(
            action_wrapper, text="REMOVE PAGES", style="Primary.TButton",
            command=self._on_remove_pages_execute_clicked, state="disabled",
        )
        self.remove_pages_button.pack(fill="x", ipady=4)

        # Status
        status_frame = tk.Frame(outer, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")
        self.remove_pages_status_label = tk.Label(
            status_frame, textvariable=self.remove_pages_status_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.remove_pages_status_label.pack(fill="x", pady=(0, 6))
        self.remove_pages_progress_bar = ttk.Progressbar(
            status_frame, style="App.Horizontal.TProgressbar",
            orient="horizontal", mode="determinate", value=0,
        )
        self.remove_pages_progress_bar.pack(fill="x")

        # Live validation feedback as the user types -- never requires
        # the engine (the actual PDF write) to run just to show
        # "Pages to remove: ... / Pages selected: N / Pages remaining: X"
        # or a validation error for bad syntax.
        self.remove_pages_selection_var.trace_add(
            "write", self._on_remove_pages_selection_changed
        )
        self._update_remove_pages_feedback()

    def _on_remove_pages_selection_changed(self, *_args) -> None:
        self._update_remove_pages_feedback()

    def _update_remove_pages_feedback(self) -> None:
        """The single place that keeps the Pages-to-remove preview, the
        validation error message, and the REMOVE PAGES button's enabled
        state all in sync with the current selection text -- driven
        purely by remove_pages_engine.resolve_pages_to_remove() (no PDF
        write), so bad input is caught instantly and can never crash the
        UI (every PageRangeError is caught right here).
        """
        text = self.remove_pages_selection_var.get()
        self.remove_pages_error_var.set("")

        if self.remove_pages_source is None:
            self.remove_pages_feedback_var.set("Select a PDF file first.")
            self.remove_pages_button.configure(state="disabled")
            return

        page_count = self.remove_pages_source.page_count or 0

        if not text.strip():
            self.remove_pages_feedback_var.set(
                f"Pages remaining: {page_count} of {page_count}"
            )
            self.remove_pages_button.configure(state="disabled")
            return

        try:
            indices = remove_pages_engine.resolve_pages_to_remove(text, page_count)
        except split_engine.PageRangeError as exc:
            self.remove_pages_error_var.set(str(exc))
            self.remove_pages_feedback_var.set(f"Pages to remove: {text.strip()}")
            self.remove_pages_button.configure(state="disabled")
            return

        remaining = page_count - len(indices)
        self.remove_pages_feedback_var.set(
            f"Pages to remove: {text.strip()}\n"
            f"Pages selected: {len(indices)}\n"
            f"Pages remaining: {remaining}"
        )
        self.remove_pages_button.configure(
            state="disabled" if self._any_operation_in_progress() else "normal"
        )

    def _update_remove_pages_controls_state(self) -> None:
        """The single place that restores Remove Pages' own controls to
        their correct enabled state once no operation is running --
        mirrors _update_split_controls_state()'s role for Split PDF.
        """
        self.remove_pages_select_btn.configure(state="normal")
        self.remove_pages_clear_btn.configure(state="normal")
        self.remove_pages_selection_entry.configure(state="normal")
        self._update_remove_pages_feedback()

    def _update_remove_pages_source_label(self) -> None:
        if self.remove_pages_source is None:
            self.remove_pages_source_label.configure(text="No file selected.")
        else:
            self.remove_pages_source_label.configure(
                text=(
                    f"{self.remove_pages_source.name}  \u2014  "
                    f"{self.remove_pages_source.page_count_display}, "
                    f"{self.remove_pages_source.size_display}"
                )
            )

    def _build_extract_workspace(self, parent: tk.Widget) -> None:
        """Phase 15: the Extract Pages tool's dedicated workspace.

        Follows the exact same shape as _build_remove_pages_workspace()
        above (its own state, its own view frame, same cards/buttons/
        status styling) -- reusing the established visual language
        rather than inventing a new one. Like Split and Remove Pages,
        this operates on exactly one source file at a time
        (self.extract_source), kept separate from self.state.
        """
        self.extract_view = tk.Frame(parent, bg=self._color(COLOR_BG))
        outer = self.extract_view

        header = tk.Frame(outer, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header, text="EXTRACT PAGES", font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            header,
            text="Save specific pages of a PDF as a new file -- locally, no upload.",
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 0))

        # Source file card
        source_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        source_card.pack(fill="x", pady=(0, 16))
        source_inner = tk.Frame(source_card, bg=self._color(COLOR_CARD))
        source_inner.pack(fill="x", padx=18, pady=16)

        self.extract_select_btn = ttk.Button(
            source_inner, text="Select PDF File", style="Primary.TButton",
            command=self._on_extract_select_file_clicked,
        )
        self.extract_select_btn.pack(side="left")

        self.extract_source_label = tk.Label(
            source_inner, text="No file selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.extract_source_label.pack(side="left", padx=(16, 0))

        # Page-selection card
        selection_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        selection_card.pack(fill="x", pady=(0, 16))
        selection_inner = tk.Frame(selection_card, bg=self._color(COLOR_CARD))
        selection_inner.pack(fill="x", padx=18, pady=14)

        tk.Label(
            selection_inner, text="Pages to Extract",
            font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        entry_row = tk.Frame(selection_inner, bg=self._color(COLOR_CARD))
        entry_row.pack(fill="x")
        self.extract_selection_entry = ttk.Entry(
            entry_row, textvariable=self.extract_selection_var, width=30,
        )
        self.extract_selection_entry.pack(side="left")
        self.extract_clear_btn = ttk.Button(
            entry_row, text="Clear Selection", style="Secondary.TButton",
            command=self._on_extract_clear_selection_clicked,
        )
        self.extract_clear_btn.pack(side="left", padx=(8, 0))

        tk.Label(
            selection_inner,
            text=(
                "Example: 2,4  or  1-3,5,7-9  (1-based page numbers; "
                "pages are extracted in the order you list them)"
            ),
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED),
        ).pack(anchor="w", pady=(6, 10))

        # Live preview/summary -- no engine run needed just to validate
        # basic selection syntax, so this is driven entirely by
        # extract_engine.resolve_pages_to_extract() (pure parsing, no
        # PDF write) via the StringVar trace below.
        self.extract_feedback_var = tk.StringVar(value="")
        self.extract_feedback_label = tk.Label(
            selection_inner, textvariable=self.extract_feedback_var,
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
            justify="left", anchor="w",
        )
        self.extract_feedback_label.pack(fill="x")

        self.extract_error_var = tk.StringVar(value="")
        self.extract_error_label = tk.Label(
            selection_inner, textvariable=self.extract_error_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color("#c0392b"),
            justify="left", anchor="w", wraplength=520,
        )
        self.extract_error_label.pack(fill="x", pady=(4, 0))

        # Action
        action_wrapper = tk.Frame(outer, bg=self._color(COLOR_BG))
        action_wrapper.pack(fill="x", pady=(0, 16))
        self.extract_button = ttk.Button(
            action_wrapper, text="EXTRACT PAGES", style="Primary.TButton",
            command=self._on_extract_execute_clicked, state="disabled",
        )
        self.extract_button.pack(fill="x", ipady=4)

        # Status
        status_frame = tk.Frame(outer, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")
        self.extract_status_label = tk.Label(
            status_frame, textvariable=self.extract_status_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.extract_status_label.pack(fill="x", pady=(0, 6))
        self.extract_progress_bar = ttk.Progressbar(
            status_frame, style="App.Horizontal.TProgressbar",
            orient="horizontal", mode="determinate", value=0,
        )
        self.extract_progress_bar.pack(fill="x")

        # Live validation feedback as the user types -- never requires
        # the engine (the actual PDF write) to run just to show
        # "Pages to extract: ... / Pages selected: N" or a validation
        # error for bad syntax.
        self.extract_selection_var.trace_add(
            "write", self._on_extract_selection_changed
        )
        self._update_extract_feedback()

    def _on_extract_selection_changed(self, *_args) -> None:
        self._update_extract_feedback()

    def _update_extract_feedback(self) -> None:
        """The single place that keeps the Pages-to-extract preview, the
        validation error message, and the EXTRACT PAGES button's enabled
        state all in sync with the current selection text -- driven
        purely by extract_engine.resolve_pages_to_extract() (no PDF
        write), so bad input is caught instantly and can never crash the
        UI (every PageRangeError is caught right here).
        """
        text = self.extract_selection_var.get()
        self.extract_error_var.set("")

        if self.extract_source is None:
            self.extract_feedback_var.set("Select a PDF file first.")
            self.extract_button.configure(state="disabled")
            return

        page_count = self.extract_source.page_count or 0

        if not text.strip():
            self.extract_feedback_var.set("Enter at least one page or page range.")
            self.extract_button.configure(state="disabled")
            return

        try:
            indices = extract_engine.resolve_pages_to_extract(text, page_count)
        except split_engine.PageRangeError as exc:
            self.extract_error_var.set(str(exc))
            self.extract_feedback_var.set(f"Pages to extract: {text.strip()}")
            self.extract_button.configure(state="disabled")
            return

        self.extract_feedback_var.set(
            f"Pages to extract: {text.strip()}\n"
            f"Pages selected: {len(indices)}"
        )
        self.extract_button.configure(
            state="disabled" if self._any_operation_in_progress() else "normal"
        )

    def _update_extract_controls_state(self) -> None:
        """The single place that restores Extract Pages' own controls to
        their correct enabled state once no operation is running --
        mirrors _update_split_controls_state()'s and
        _update_remove_pages_controls_state()'s role for their own
        tools.
        """
        self.extract_select_btn.configure(state="normal")
        self.extract_clear_btn.configure(state="normal")
        self.extract_selection_entry.configure(state="normal")
        self._update_extract_feedback()

    def _update_extract_source_label(self) -> None:
        if self.extract_source is None:
            self.extract_source_label.configure(text="No file selected.")
        else:
            self.extract_source_label.configure(
                text=(
                    f"{self.extract_source.name}  \u2014  "
                    f"{self.extract_source.page_count_display}, "
                    f"{self.extract_source.size_display}"
                )
            )

    def _build_organize_workspace(self, parent: tk.Widget) -> None:
        """Phase 16: the Organize/Reorder Pages tool's dedicated
        workspace.

        Follows the same overall shape as _build_extract_workspace()
        above (its own state, its own view frame, same cards/buttons/
        status styling), with one addition: a read-only Listbox that
        mirrors the current order as "Page N" rows, driven by Move Up /
        Move Down / Reset, alongside the free-text order entry that
        Split/Remove Pages/Extract all already use for live-validated
        input. The text entry stays the single source of truth (it is
        what actually gets parsed and sent to the engine); the listbox
        is just a friendlier view onto it for the Move Up/Down/Reset
        controls this phase specifically requires, so there is no risk
        of the two ever silently disagreeing -- every edit, from either
        surface, always goes back through organize_order_var and
        _update_organize_feedback() (see there).
        """
        self.organize_view = tk.Frame(parent, bg=self._color(COLOR_BG))
        outer = self.organize_view

        header = tk.Frame(outer, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header, text="ORGANIZE PAGES", font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            header,
            text="Reorder the pages of a PDF and save as a new file -- locally, no upload.",
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 0))

        # Source file card
        source_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        source_card.pack(fill="x", pady=(0, 16))
        source_inner = tk.Frame(source_card, bg=self._color(COLOR_CARD))
        source_inner.pack(fill="x", padx=18, pady=16)

        self.organize_select_btn = ttk.Button(
            source_inner, text="Select PDF File", style="Primary.TButton",
            command=self._on_organize_select_file_clicked,
        )
        self.organize_select_btn.pack(side="left")

        self.organize_source_label = tk.Label(
            source_inner, text="No file selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.organize_source_label.pack(side="left", padx=(16, 0))

        # Order card: text entry (source of truth) + listbox preview +
        # Move Up / Move Down / Reset / Clear
        order_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        order_card.pack(fill="both", expand=True, pady=(0, 16))
        order_inner = tk.Frame(order_card, bg=self._color(COLOR_CARD))
        order_inner.pack(fill="both", expand=True, padx=18, pady=14)

        tk.Label(
            order_inner, text="Page Order",
            font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        entry_row = tk.Frame(order_inner, bg=self._color(COLOR_CARD))
        entry_row.pack(fill="x")
        self.organize_order_entry = ttk.Entry(
            entry_row, textvariable=self.organize_order_var, width=40,
        )
        self.organize_order_entry.pack(side="left", fill="x", expand=True)
        self.organize_reset_btn = ttk.Button(
            entry_row, text="Reset", style="Secondary.TButton",
            command=self._on_organize_reset_clicked,
        )
        self.organize_reset_btn.pack(side="left", padx=(8, 0))
        self.organize_clear_btn = ttk.Button(
            entry_row, text="Clear", style="Secondary.TButton",
            command=self._on_organize_clear_clicked,
        )
        self.organize_clear_btn.pack(side="left", padx=(8, 0))

        tk.Label(
            order_inner,
            text=(
                "Every page must appear exactly once, e.g. \"3,1,5,2,4\" "
                "for a 5-page document. No ranges -- list each page "
                "individually. Reset restores 1,2,3,...  (no change)."
            ),
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED),
        ).pack(anchor="w", pady=(6, 10))

        body_row = tk.Frame(order_inner, bg=self._color(COLOR_CARD))
        body_row.pack(fill="both", expand=True)

        # Phase 24.1: a visual thumbnail preview of the current order,
        # supporting click-to-select and drag-and-drop reordering.
        # organize_order_var (above) remains the single source of
        # truth: a drag here only ever calls organize_order_var.set(),
        # exactly the same as _organize_move_selected() already does
        # for Move Up/Move Down (see _on_organize_grid_reordered()
        # below) -- so this never becomes a second, competing model.
        # The listbox below it is kept exactly as it was (Phase 16) for
        # the existing Move Up/Move Down buttons and any existing
        # tests/keyboard workflow; the two stay in sync (see
        # _rebuild_organize_listbox()).
        preview_frame = tk.Frame(order_inner, bg=self._color(COLOR_CARD))
        preview_frame.pack(fill="x", pady=(0, 10))
        tk.Label(
            preview_frame, text="Drag pages to reorder:",
            font=("Segoe UI", 9, "bold"), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w")
        self.organize_preview_grid = thumbnail_preview.PreviewGrid(
            preview_frame, thumb_size=110, reorderable=True, multiselect=False,
            on_reorder=self._on_organize_grid_reordered,
            on_select=self._on_organize_grid_selected,
            cache=self._shared_thumbnail_cache, bg=self._color(COLOR_CARD), theme=self._theme,
        )
        self.organize_preview_grid.pack(fill="x", pady=(4, 0))
        self.organize_preview_grid.set_thumbnail_loader(self._organize_thumbnail_loader)

        listbox_frame = tk.Frame(body_row, bg=self._color(COLOR_CARD))
        listbox_frame.pack(side="left", fill="both", expand=True)
        tk.Label(
            listbox_frame, text="Resulting order:",
            font=("Segoe UI", 9, "bold"), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w")
        listbox_scroll = ttk.Scrollbar(listbox_frame, orient="vertical")
        self.organize_order_listbox = tk.Listbox(
            listbox_frame, height=8, exportselection=False,
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
            selectbackground=self._color("#eef2ff"), selectforeground=self._color(COLOR_TEXT_PRIMARY),
            highlightbackground=self._color(COLOR_BORDER), highlightcolor=self._color(COLOR_ACCENT),
            yscrollcommand=listbox_scroll.set,
        )
        listbox_scroll.configure(command=self.organize_order_listbox.yview)
        self.organize_order_listbox.pack(side="left", fill="both", expand=True, pady=(4, 0))
        listbox_scroll.pack(side="left", fill="y", pady=(4, 0))
        self.organize_order_listbox.bind(
            "<<ListboxSelect>>", self._on_organize_listbox_select
        )

        move_buttons = tk.Frame(body_row, bg=self._color(COLOR_CARD))
        move_buttons.pack(side="left", fill="y", padx=(12, 0))
        self.organize_move_up_btn = ttk.Button(
            move_buttons, text="Move Up", style="Secondary.TButton",
            command=self._on_organize_move_up_clicked, state="disabled",
        )
        self.organize_move_up_btn.pack(fill="x", pady=(4, 4))
        self.organize_move_down_btn = ttk.Button(
            move_buttons, text="Move Down", style="Secondary.TButton",
            command=self._on_organize_move_down_clicked, state="disabled",
        )
        self.organize_move_down_btn.pack(fill="x")

        self.organize_feedback_var = tk.StringVar(value="")
        self.organize_feedback_label = tk.Label(
            order_inner, textvariable=self.organize_feedback_var,
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
            justify="left", anchor="w",
        )
        self.organize_feedback_label.pack(fill="x", pady=(10, 0))

        self.organize_error_var = tk.StringVar(value="")
        self.organize_error_label = tk.Label(
            order_inner, textvariable=self.organize_error_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color("#c0392b"),
            justify="left", anchor="w", wraplength=520,
        )
        self.organize_error_label.pack(fill="x", pady=(4, 0))

        # Action
        action_wrapper = tk.Frame(outer, bg=self._color(COLOR_BG))
        action_wrapper.pack(fill="x", pady=(0, 16))
        self.organize_button = ttk.Button(
            action_wrapper, text="ORGANIZE PAGES", style="Primary.TButton",
            command=self._on_organize_execute_clicked, state="disabled",
        )
        self.organize_button.pack(fill="x", ipady=4)

        # Status
        status_frame = tk.Frame(outer, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")
        self.organize_status_label = tk.Label(
            status_frame, textvariable=self.organize_status_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.organize_status_label.pack(fill="x", pady=(0, 6))
        self.organize_progress_bar = ttk.Progressbar(
            status_frame, style="App.Horizontal.TProgressbar",
            orient="horizontal", mode="determinate", value=0,
        )
        self.organize_progress_bar.pack(fill="x")

        # Live validation feedback as the user types -- driven purely by
        # organize_engine.parse_page_order() (no PDF write), exactly
        # like Split/Remove Pages/Extract's own entry fields.
        self.organize_order_var.trace_add(
            "write", self._on_organize_order_changed
        )
        self._update_organize_feedback()

    def _on_organize_order_changed(self, *_args) -> None:
        self._update_organize_feedback()

    def _update_organize_feedback(self) -> None:
        """The single place that keeps the resulting-order listbox, the
        validation error message, the Move Up/Move Down button states,
        and the ORGANIZE PAGES button's enabled state all in sync with
        the current order text -- driven purely by
        organize_engine.parse_page_order() (no PDF write), so bad input
        is caught instantly and can never crash the UI (every
        OrganizeOrderError is caught right here).
        """
        text = self.organize_order_var.get()
        self.organize_error_var.set("")

        if self.organize_source is None:
            self._organize_current_order = None
            self._rebuild_organize_listbox(None)
            self.organize_feedback_var.set("Select a PDF file first.")
            self.organize_button.configure(state="disabled")
            self._update_organize_move_buttons_state()
            return

        page_count = self.organize_source.page_count or 0

        if not text.strip():
            self._organize_current_order = None
            self._rebuild_organize_listbox(None)
            self.organize_feedback_var.set("Enter a complete page order.")
            self.organize_button.configure(state="disabled")
            self._update_organize_move_buttons_state()
            return

        try:
            order = organize_engine.parse_page_order(text, page_count)
        except organize_engine.OrganizeOrderError as exc:
            self._organize_current_order = None
            self._rebuild_organize_listbox(None)
            self.organize_error_var.set(str(exc))
            self.organize_feedback_var.set(f"Requested order: {text.strip()}")
            self.organize_button.configure(state="disabled")
            self._update_organize_move_buttons_state()
            return

        self._organize_current_order = order
        self._rebuild_organize_listbox(order)
        is_identity = order == list(range(page_count))
        self.organize_feedback_var.set(
            f"Requested order: {text.strip()}\n"
            f"{page_count} page{'s' if page_count != 1 else ''} placed"
            + (" (no change from original order)" if is_identity else ".")
        )
        self.organize_button.configure(
            state="disabled" if self._any_operation_in_progress() else "normal"
        )
        self._update_organize_move_buttons_state()

    def _rebuild_organize_listbox(self, order: Optional[List[int]]) -> None:
        selection = self.organize_order_listbox.curselection()
        selected_index = selection[0] if selection else None

        self.organize_order_listbox.delete(0, tk.END)
        if not order:
            self.organize_preview_grid.set_items([])
            return
        for position, page_index in enumerate(order, start=1):
            self.organize_order_listbox.insert(
                tk.END, f"{position}.  Page {page_index + 1}"
            )
        if selected_index is not None and selected_index < len(order):
            self.organize_order_listbox.selection_set(selected_index)

        # Phase 24.1: the preview grid mirrors the exact same order,
        # using the (0-based) page index itself as the stable item id
        # -- unambiguous since a reorder is always a permutation (every
        # page appears exactly once; see organize_engine.py's own
        # docstring), so no two cards ever share an id.
        self.organize_preview_grid.set_items([
            thumbnail_preview.PreviewItem(
                item_id=page_index, label=f"Page {page_index + 1}",
                thumb_key=page_index,
            )
            for page_index in order
        ])
        if selected_index is not None and selected_index < len(order):
            self.organize_preview_grid.select(order[selected_index], notify=False)

    def _organize_thumbnail_loader(self, item: "thumbnail_preview.PreviewItem") -> bytes:
        """Runs on PreviewGrid's own background thread -- must not
        touch any tkinter widget. self.organize_source.path is only
        ever read here, never written to (thumbnail_preview.py's own
        render function opens it read-only).
        """
        source = self.organize_source
        if source is None:
            raise ValueError("no source selected")
        size = self.organize_preview_grid.thumb_size
        cache_key = ("organize", str(source.path), source.size, item.thumb_key, size)
        cached = self._shared_thumbnail_cache.get(cache_key)
        if cached is not None:
            return cached
        data = pdf_worker.submit(
            thumbnail_preview.render_pdf_page_thumbnail, source.path, item.thumb_key, size,
        ).result()
        self._shared_thumbnail_cache.put(cache_key, data)
        return data

    def _on_organize_grid_reordered(self, new_order_ids: List[int]) -> None:
        """`new_order_ids` is the full list of (0-based) page indices in
        their new, dragged order -- exactly what organize_order_var
        needs, 1-based and comma-joined. Setting it fires
        _on_organize_order_changed() -> _update_organize_feedback(),
        which re-parses this exact text and rebuilds both the listbox
        and this same preview grid from it -- the text entry remains
        the single source of truth even for a drag-driven change,
        exactly like Move Up/Move Down already ensure for themselves.
        """
        if self._any_operation_in_progress():
            return
        self.organize_order_var.set(",".join(str(i + 1) for i in new_order_ids))

    def _on_organize_grid_selected(self, page_index: int) -> None:
        """Keeps the existing listbox selection (and therefore Move Up/
        Move Down's own state) in sync with a click in the preview grid
        -- selection must work from either surface without the two ever
        disagreeing.
        """
        order = self._organize_current_order
        if order is None or page_index not in order:
            return
        position = order.index(page_index)
        self.organize_order_listbox.selection_clear(0, tk.END)
        self.organize_order_listbox.selection_set(position)
        self.organize_order_listbox.see(position)
        self._update_organize_move_buttons_state()

    def _on_organize_listbox_select(self, _event=None) -> None:
        self._update_organize_move_buttons_state()
        selection = self.organize_order_listbox.curselection()
        order = self._organize_current_order
        if selection and order is not None and selection[0] < len(order):
            self.organize_preview_grid.select(order[selection[0]], notify=False)

    def _update_organize_move_buttons_state(self) -> None:
        """Move Up/Move Down are only meaningful when the order is
        currently valid (there is a coherent list to move within) AND a
        row is selected AND no operation is running -- otherwise both
        are disabled. Being at the very top/bottom of the list disables
        just that one direction.
        """
        busy = self._any_operation_in_progress()
        selection = self.organize_order_listbox.curselection()
        order = self._organize_current_order

        if busy or order is None or not selection:
            self.organize_move_up_btn.configure(state="disabled")
            self.organize_move_down_btn.configure(state="disabled")
            return

        index = selection[0]
        self.organize_move_up_btn.configure(
            state="disabled" if index <= 0 else "normal"
        )
        self.organize_move_down_btn.configure(
            state="disabled" if index >= len(order) - 1 else "normal"
        )

    def _on_organize_move_up_clicked(self) -> None:
        self._organize_move_selected(-1)

    def _on_organize_move_down_clicked(self) -> None:
        self._organize_move_selected(1)

    def _organize_move_selected(self, delta: int) -> None:
        if self._any_operation_in_progress() or self._organize_current_order is None:
            return
        selection = self.organize_order_listbox.curselection()
        if not selection:
            return
        index = selection[0]
        new_index = index + delta
        order = list(self._organize_current_order)
        if new_index < 0 or new_index >= len(order):
            return

        order[index], order[new_index] = order[new_index], order[index]
        # Setting the StringVar fires _on_organize_order_changed(),
        # which re-parses this exact text, repopulates
        # self._organize_current_order, and rebuilds the listbox -- the
        # text entry stays the single source of truth even for a
        # button-driven change (see _build_organize_workspace()'s
        # docstring).
        self.organize_order_var.set(",".join(str(p + 1) for p in order))
        self.organize_order_listbox.selection_clear(0, tk.END)
        self.organize_order_listbox.selection_set(new_index)
        self.organize_order_listbox.see(new_index)
        self._update_organize_move_buttons_state()

    def _on_organize_reset_clicked(self) -> None:
        if self._any_operation_in_progress() or self.organize_source is None:
            return
        page_count = self.organize_source.page_count or 0
        self.organize_order_var.set(organize_engine.identity_order(page_count))

    def _on_organize_clear_clicked(self) -> None:
        if self._any_operation_in_progress():
            return
        # Only resets the order text, not the selected source PDF -- the
        # user most likely wants to try a different order against the
        # same file, not re-pick the file too (mirrors Extract Pages'
        # own Clear Selection behavior).
        self.organize_order_var.set("")

    def _update_organize_controls_state(self) -> None:
        """The single place that restores Organize Pages' own controls
        to their correct enabled state once no operation is running --
        mirrors _update_extract_controls_state()'s role for its own
        tool.
        """
        self.organize_select_btn.configure(state="normal")
        self.organize_reset_btn.configure(state="normal")
        self.organize_clear_btn.configure(state="normal")
        self.organize_order_entry.configure(state="normal")
        self.organize_order_listbox.configure(state="normal")
        # Phase 24.1: every completion path (this tool's own, or any
        # other tool's -- see the "shares the same app-wide busy lock"
        # comments throughout this file) calls this method, so this is
        # the one place that reliably re-enables dragging once nothing
        # is running anymore, matching organize_order_entry/_listbox
        # just above.
        self.organize_preview_grid.reorderable = True
        self._update_organize_feedback()

    def _update_organize_source_label(self) -> None:
        if self.organize_source is None:
            self.organize_source_label.configure(text="No file selected.")
        else:
            self.organize_source_label.configure(
                text=(
                    f"{self.organize_source.name}  \u2014  "
                    f"{self.organize_source.page_count_display}, "
                    f"{self.organize_source.size_display}"
                )
            )

    def _build_rotate_workspace(self, parent: tk.Widget) -> None:
        """Phase 17: the Rotate Pages tool's dedicated workspace.

        Follows the same overall shape as _build_remove_pages_workspace()/
        _build_extract_workspace() (own state, own view frame, same
        card/status/progress styling, a live-validated page-selection
        text entry reusing split_engine's range syntax via
        rotate_engine.resolve_pages_to_rotate()), plus a Rotation card
        with Direction/Angle radio buttons mirroring Split PDF's own
        Radiobutton pattern (self.split_individual_radio etc.) rather
        than inventing a new control style.
        """
        self.rotate_view = tk.Frame(parent, bg=self._color(COLOR_BG))
        outer = self.rotate_view

        header = tk.Frame(outer, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header, text="ROTATE PAGES", font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            header,
            text="Rotate selected pages of a PDF and save as a new file -- locally, no upload.",
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 0))

        # Source file card
        source_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        source_card.pack(fill="x", pady=(0, 16))
        source_inner = tk.Frame(source_card, bg=self._color(COLOR_CARD))
        source_inner.pack(fill="x", padx=18, pady=16)

        self.rotate_select_btn = ttk.Button(
            source_inner, text="Select PDF File", style="Primary.TButton",
            command=self._on_rotate_select_file_clicked,
        )
        self.rotate_select_btn.pack(side="left")

        self.rotate_source_label = tk.Label(
            source_inner, text="No file selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.rotate_source_label.pack(side="left", padx=(16, 0))

        # Page-selection card
        selection_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        selection_card.pack(fill="x", pady=(0, 16))
        selection_inner = tk.Frame(selection_card, bg=self._color(COLOR_CARD))
        selection_inner.pack(fill="x", padx=18, pady=14)

        tk.Label(
            selection_inner, text="Pages to Rotate",
            font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        entry_row = tk.Frame(selection_inner, bg=self._color(COLOR_CARD))
        entry_row.pack(fill="x")
        self.rotate_selection_entry = ttk.Entry(
            entry_row, textvariable=self.rotate_selection_var, width=30,
        )
        self.rotate_selection_entry.pack(side="left")
        self.rotate_clear_btn = ttk.Button(
            entry_row, text="Clear Selection", style="Secondary.TButton",
            command=self._on_rotate_clear_selection_clicked,
        )
        self.rotate_clear_btn.pack(side="left", padx=(8, 0))

        tk.Label(
            selection_inner,
            text="Example: 1,3,5-7  (1-based, inclusive ranges)",
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED),
        ).pack(anchor="w", pady=(6, 10))

        # Live preview/summary -- no engine run needed just to validate
        # basic selection syntax, driven entirely by rotate_engine.
        # resolve_pages_to_rotate() (pure parsing, no PDF write) via the
        # StringVar trace below.
        self.rotate_feedback_var = tk.StringVar(value="")
        self.rotate_feedback_label = tk.Label(
            selection_inner, textvariable=self.rotate_feedback_var,
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
            justify="left", anchor="w",
        )
        self.rotate_feedback_label.pack(fill="x")

        self.rotate_error_var = tk.StringVar(value="")
        self.rotate_error_label = tk.Label(
            selection_inner, textvariable=self.rotate_error_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color("#c0392b"),
            justify="left", anchor="w", wraplength=520,
        )
        self.rotate_error_label.pack(fill="x", pady=(4, 0))

        # Rotation card: Direction + Angle
        rotation_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        rotation_card.pack(fill="x", pady=(0, 16))
        rotation_inner = tk.Frame(rotation_card, bg=self._color(COLOR_CARD))
        rotation_inner.pack(fill="x", padx=18, pady=14)

        tk.Label(
            rotation_inner, text="Rotation", font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        direction_row = tk.Frame(rotation_inner, bg=self._color(COLOR_CARD))
        direction_row.pack(fill="x", pady=(0, 6))
        self.rotate_clockwise_radio = ttk.Radiobutton(
            direction_row, text="Clockwise", value=rotate_engine.CLOCKWISE,
            variable=self.rotate_direction_var,
            style="Compression.TRadiobutton",
            command=self._on_rotate_option_changed,
        )
        self.rotate_clockwise_radio.pack(side="left")
        self.rotate_counterclockwise_radio = ttk.Radiobutton(
            direction_row, text="Counter-clockwise",
            value=rotate_engine.COUNTERCLOCKWISE,
            variable=self.rotate_direction_var,
            style="Compression.TRadiobutton",
            command=self._on_rotate_option_changed,
        )
        self.rotate_counterclockwise_radio.pack(side="left", padx=(16, 0))

        angle_row = tk.Frame(rotation_inner, bg=self._color(COLOR_CARD))
        angle_row.pack(fill="x")
        self.rotate_angle_radios = {}
        for angle in rotate_engine.VALID_ANGLES:
            radio = ttk.Radiobutton(
                angle_row, text=f"{angle}\u00b0", value=angle,
                variable=self.rotate_angle_var,
                style="Compression.TRadiobutton",
                command=self._on_rotate_option_changed,
            )
            radio.pack(side="left", padx=(0 if angle == 90 else 16, 0))
            self.rotate_angle_radios[angle] = radio

        # Action
        action_wrapper = tk.Frame(outer, bg=self._color(COLOR_BG))
        action_wrapper.pack(fill="x", pady=(0, 16))
        self.rotate_button = ttk.Button(
            action_wrapper, text="ROTATE PAGES", style="Primary.TButton",
            command=self._on_rotate_execute_clicked, state="disabled",
        )
        self.rotate_button.pack(fill="x", ipady=4)

        # Status
        status_frame = tk.Frame(outer, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")
        self.rotate_status_label = tk.Label(
            status_frame, textvariable=self.rotate_status_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.rotate_status_label.pack(fill="x", pady=(0, 6))
        self.rotate_progress_bar = ttk.Progressbar(
            status_frame, style="App.Horizontal.TProgressbar",
            orient="horizontal", mode="determinate", value=0,
        )
        self.rotate_progress_bar.pack(fill="x")

        self.rotate_selection_var.trace_add(
            "write", self._on_rotate_selection_changed
        )
        self._update_rotate_feedback()

    def _on_rotate_selection_changed(self, *_args) -> None:
        self._update_rotate_feedback()

    def _on_rotate_option_changed(self) -> None:
        """Direction/Angle radio buttons don't change the page
        SELECTION, but the effective-rotation summary they're part of
        (see _update_rotate_feedback()) needs to be refreshed whenever
        either changes -- e.g. switching from Clockwise 90 to Counter-
        clockwise 270 doesn't change which pages are selected, but does
        change what "Rotation: ..." should say.
        """
        self._update_rotate_feedback()

    def _update_rotate_feedback(self) -> None:
        """The single place that keeps the Pages-to-rotate preview, the
        effective-rotation summary, the validation error message, and
        the ROTATE PAGES button's enabled state all in sync with the
        current selection text and direction/angle choice -- driven
        purely by rotate_engine.resolve_pages_to_rotate() (no PDF
        write), so bad input is caught instantly and can never crash
        the UI (every PageRangeError is caught right here).
        """
        text = self.rotate_selection_var.get()
        self.rotate_error_var.set("")

        direction = self.rotate_direction_var.get()
        angle = self.rotate_angle_var.get()
        direction_label = (
            "Clockwise" if direction == rotate_engine.CLOCKWISE
            else "Counter-clockwise"
        )
        rotation_summary = f"Rotation: {direction_label} {angle}\u00b0"

        if self.rotate_source is None:
            self.rotate_feedback_var.set("Select a PDF file first.")
            self.rotate_button.configure(state="disabled")
            return

        page_count = self.rotate_source.page_count or 0

        if not text.strip():
            self.rotate_feedback_var.set(
                f"Enter pages to rotate.\n{rotation_summary}"
            )
            self.rotate_button.configure(state="disabled")
            return

        try:
            indices = rotate_engine.resolve_pages_to_rotate(text, page_count)
        except split_engine.PageRangeError as exc:
            self.rotate_error_var.set(str(exc))
            self.rotate_feedback_var.set(
                f"Pages to rotate: {text.strip()}\n{rotation_summary}"
            )
            self.rotate_button.configure(state="disabled")
            return

        self.rotate_feedback_var.set(
            f"Pages to rotate: {text.strip()}\n"
            f"Pages selected: {len(indices)}\n"
            f"{rotation_summary}"
        )
        self.rotate_button.configure(
            state="disabled" if self._any_operation_in_progress() else "normal"
        )

    def _update_rotate_controls_state(self) -> None:
        """The single place that restores Rotate Pages' own controls to
        their correct enabled state once no operation is running --
        mirrors _update_extract_controls_state()'s role for its own
        tool.
        """
        self.rotate_select_btn.configure(state="normal")
        self.rotate_clear_btn.configure(state="normal")
        self.rotate_selection_entry.configure(state="normal")
        self.rotate_clockwise_radio.configure(state="normal")
        self.rotate_counterclockwise_radio.configure(state="normal")
        for radio in self.rotate_angle_radios.values():
            radio.configure(state="normal")
        self._update_rotate_feedback()

    def _update_rotate_source_label(self) -> None:
        if self.rotate_source is None:
            self.rotate_source_label.configure(text="No file selected.")
        else:
            self.rotate_source_label.configure(
                text=(
                    f"{self.rotate_source.name}  \u2014  "
                    f"{self.rotate_source.page_count_display}, "
                    f"{self.rotate_source.size_display}"
                )
            )

    def _build_protect_workspace(self, parent: tk.Widget) -> None:
        """Phase 18: the Protect PDF tool's dedicated workspace.

        Follows the same overall shape as every other single-source
        tool workspace (own state, own view frame, same card/status/
        progress styling), with a Password card in place of a page-
        selection card: two masked (show="*") entries -- password and
        confirm-password -- a show/hide toggle, and the three optional
        permission checkboxes protect_engine.py's own module docstring
        documents (printing/copying/modifying; the rest are always
        granted). See _update_protect_feedback() below for the password-
        never-echoed live validation, and every _on_protect_* handler's
        own docstring for exactly how long password data is kept in
        memory.
        """
        self.protect_view = tk.Frame(parent, bg=self._color(COLOR_BG))
        outer = self.protect_view

        header = tk.Frame(outer, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header, text="PROTECT PDF", font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            header,
            text="Add a password to a PDF and save as a new file -- locally, no upload.",
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 0))

        # Source file card
        source_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        source_card.pack(fill="x", pady=(0, 16))
        source_inner = tk.Frame(source_card, bg=self._color(COLOR_CARD))
        source_inner.pack(fill="x", padx=18, pady=16)

        self.protect_select_btn = ttk.Button(
            source_inner, text="Select PDF File", style="Primary.TButton",
            command=self._on_protect_select_file_clicked,
        )
        self.protect_select_btn.pack(side="left")

        self.protect_source_label = tk.Label(
            source_inner, text="No file selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.protect_source_label.pack(side="left", padx=(16, 0))

        # Password card
        password_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        password_card.pack(fill="x", pady=(0, 16))
        password_inner = tk.Frame(password_card, bg=self._color(COLOR_CARD))
        password_inner.pack(fill="x", padx=18, pady=14)

        tk.Label(
            password_inner, text="Set Password",
            font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        password_row = tk.Frame(password_inner, bg=self._color(COLOR_CARD))
        password_row.pack(fill="x", pady=(0, 6))
        tk.Label(
            password_row, text="Password:", width=14, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")
        self.protect_password_entry = ttk.Entry(
            password_row, textvariable=self.protect_password_var,
            show="*", width=28,
        )
        self.protect_password_entry.pack(side="left")

        confirm_row = tk.Frame(password_inner, bg=self._color(COLOR_CARD))
        confirm_row.pack(fill="x", pady=(0, 6))
        tk.Label(
            confirm_row, text="Confirm password:", width=14, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")
        self.protect_confirm_entry = ttk.Entry(
            confirm_row, textvariable=self.protect_confirm_var,
            show="*", width=28,
        )
        self.protect_confirm_entry.pack(side="left")

        show_password_row = tk.Frame(password_inner, bg=self._color(COLOR_CARD))
        show_password_row.pack(fill="x", pady=(2, 10))
        self.protect_show_password_check = ttk.Checkbutton(
            show_password_row, text="Show password",
            variable=self.protect_show_password_var,
            style="Card.TCheckbutton",
            command=self._on_protect_show_password_toggled,
        )
        self.protect_show_password_check.pack(side="left")
        self.protect_clear_btn = ttk.Button(
            show_password_row, text="Clear Password", style="Secondary.TButton",
            command=self._on_protect_clear_clicked,
        )
        self.protect_clear_btn.pack(side="left", padx=(16, 0))

        # Optional permissions -- see protect_engine.py's module
        # docstring ("PERMISSIONS" section) for exactly which flags
        # these map to and why only these three are exposed. All three
        # default to checked (allowed), matching
        # protect_engine.DEFAULT_PERMISSIONS.
        tk.Label(
            password_inner, text="Allow, once opened with the password:",
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(0, 4))
        permissions_row = tk.Frame(password_inner, bg=self._color(COLOR_CARD))
        permissions_row.pack(fill="x", pady=(0, 10))
        self.protect_allow_printing_check = ttk.Checkbutton(
            permissions_row, text="Printing",
            variable=self.protect_allow_printing_var,
            style="Card.TCheckbutton",
        )
        self.protect_allow_printing_check.pack(side="left")
        self.protect_allow_copying_check = ttk.Checkbutton(
            permissions_row, text="Copying / extraction",
            variable=self.protect_allow_copying_var,
            style="Card.TCheckbutton",
        )
        self.protect_allow_copying_check.pack(side="left", padx=(16, 0))
        self.protect_allow_modifying_check = ttk.Checkbutton(
            permissions_row, text="Modifying",
            variable=self.protect_allow_modifying_var,
            style="Card.TCheckbutton",
        )
        self.protect_allow_modifying_check.pack(side="left", padx=(16, 0))

        # Live preview/summary -- driven entirely by
        # protect_engine.validate_password() (pure validation, no PDF
        # write, and its messages are always fixed strings that never
        # contain the password itself -- see that function's docstring)
        # via the StringVar traces below. NEVER displays password
        # contents.
        self.protect_feedback_var = tk.StringVar(value="")
        self.protect_feedback_label = tk.Label(
            password_inner, textvariable=self.protect_feedback_var,
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
            justify="left", anchor="w",
        )
        self.protect_feedback_label.pack(fill="x")

        self.protect_error_var = tk.StringVar(value="")
        self.protect_error_label = tk.Label(
            password_inner, textvariable=self.protect_error_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color("#c0392b"),
            justify="left", anchor="w", wraplength=520,
        )
        self.protect_error_label.pack(fill="x", pady=(4, 0))

        # Action
        action_wrapper = tk.Frame(outer, bg=self._color(COLOR_BG))
        action_wrapper.pack(fill="x", pady=(0, 16))
        self.protect_button = ttk.Button(
            action_wrapper, text="PROTECT PDF", style="Primary.TButton",
            command=self._on_protect_execute_clicked, state="disabled",
        )
        self.protect_button.pack(fill="x", ipady=4)

        # Status
        status_frame = tk.Frame(outer, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")
        self.protect_status_label = tk.Label(
            status_frame, textvariable=self.protect_status_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.protect_status_label.pack(fill="x", pady=(0, 6))
        self.protect_progress_bar = ttk.Progressbar(
            status_frame, style="App.Horizontal.TProgressbar",
            orient="horizontal", mode="determinate", value=0,
        )
        self.protect_progress_bar.pack(fill="x")

        self.protect_password_var.trace_add(
            "write", self._on_protect_password_changed
        )
        self.protect_confirm_var.trace_add(
            "write", self._on_protect_password_changed
        )
        self._update_protect_feedback()

    def _on_protect_password_changed(self, *_args) -> None:
        self._update_protect_feedback()

    def _on_protect_show_password_toggled(self) -> None:
        show_char = "" if self.protect_show_password_var.get() else "*"
        self.protect_password_entry.configure(show=show_char)
        self.protect_confirm_entry.configure(show=show_char)

    def _update_protect_feedback(self) -> None:
        """The single place that keeps the password-readiness preview,
        the validation error message, and the PROTECT PDF button's
        enabled state all in sync with the current password/confirm-
        password text -- driven purely by protect_engine.
        validate_password() (pure validation, no PDF write, and its
        exceptions are always fixed, generic strings -- see that
        function's docstring), so bad input is caught instantly and can
        never crash the UI. NEVER reads password characters into any
        label, error message, or log -- only ever describes readiness
        in the abstract ("password required", "passwords do not
        match", "ready to protect").
        """
        password = self.protect_password_var.get()
        confirm = self.protect_confirm_var.get()
        self.protect_error_var.set("")

        if self.protect_source is None:
            self.protect_feedback_var.set("Select a PDF file first.")
            self.protect_button.configure(state="disabled")
            return

        try:
            protect_engine.validate_password(password)
        except protect_engine.PasswordError as exc:
            self.protect_error_var.set(str(exc))
            self.protect_feedback_var.set("Password required.")
            self.protect_button.configure(state="disabled")
            return

        if not confirm:
            self.protect_feedback_var.set("Confirm your password.")
            self.protect_button.configure(state="disabled")
            return

        if password != confirm:
            self.protect_error_var.set("Passwords do not match.")
            self.protect_feedback_var.set("Passwords do not match.")
            self.protect_button.configure(state="disabled")
            return

        self.protect_feedback_var.set("Ready to protect.")
        self.protect_button.configure(
            state="disabled" if self._any_operation_in_progress() else "normal"
        )

    def _update_protect_controls_state(self) -> None:
        """The single place that restores Protect PDF's own controls to
        their correct enabled state once no operation is running --
        mirrors _update_rotate_controls_state()'s role for its own
        tool.
        """
        self.protect_select_btn.configure(state="normal")
        self.protect_password_entry.configure(state="normal")
        self.protect_confirm_entry.configure(state="normal")
        self.protect_show_password_check.configure(state="normal")
        self.protect_clear_btn.configure(state="normal")
        self.protect_allow_printing_check.configure(state="normal")
        self.protect_allow_copying_check.configure(state="normal")
        self.protect_allow_modifying_check.configure(state="normal")
        self._update_protect_feedback()

    def _update_protect_source_label(self) -> None:
        if self.protect_source is None:
            self.protect_source_label.configure(text="No file selected.")
        else:
            self.protect_source_label.configure(
                text=(
                    f"{self.protect_source.name}  \u2014  "
                    f"{self.protect_source.page_count_display}, "
                    f"{self.protect_source.size_display}"
                )
            )

    def _build_unlock_workspace(self, parent: tk.Widget) -> None:
        """Phase 19: the Unlock PDF tool's dedicated workspace.

        Follows the same overall shape as _build_protect_workspace()
        (own state, own view frame, same card/status/progress styling,
        the same password-never-echoed live-validation discipline), but
        simpler: one password field (no confirmation -- there is
        nothing to confirm when unlocking, unlike setting a new
        password), no permission checkboxes (removing protection has no
        permissions to choose), and -- see
        _on_unlock_execute_clicked()'s own docstring -- no Save As
        dialog at all, since the output path is fully automatic and
        collision-safe (file_manager.generate_unlocked_output_path()).

        Also unlike every other single-source tool, the source here is
        EXPECTED to be encrypted -- see unlock_engine.get_source_info(),
        which (unlike pdf_engine.get_pdf_info()) does not reject one --
        and _update_unlock_feedback() below shows a clear, first-class
        message rather than silently proceeding if the selected file
        turns out not to be password-protected at all.
        """
        self.unlock_view = tk.Frame(parent, bg=self._color(COLOR_BG))
        outer = self.unlock_view

        header = tk.Frame(outer, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header, text="UNLOCK PDF", font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            header,
            text="Create an unlocked copy of a password-protected PDF -- locally, no upload.",
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 0))

        # Source file card
        source_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        source_card.pack(fill="x", pady=(0, 16))
        source_inner = tk.Frame(source_card, bg=self._color(COLOR_CARD))
        source_inner.pack(fill="x", padx=18, pady=16)

        self.unlock_select_btn = ttk.Button(
            source_inner, text="Select PDF File", style="Primary.TButton",
            command=self._on_unlock_select_file_clicked,
        )
        self.unlock_select_btn.pack(side="left")

        self.unlock_source_label = tk.Label(
            source_inner, text="No file selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.unlock_source_label.pack(side="left", padx=(16, 0))

        # Password card
        password_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        password_card.pack(fill="x", pady=(0, 16))
        password_inner = tk.Frame(password_card, bg=self._color(COLOR_CARD))
        password_inner.pack(fill="x", padx=18, pady=14)

        tk.Label(
            password_inner, text="Password",
            font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        password_row = tk.Frame(password_inner, bg=self._color(COLOR_CARD))
        password_row.pack(fill="x", pady=(0, 6))
        tk.Label(
            password_row, text="Password:", width=14, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")
        self.unlock_password_entry = ttk.Entry(
            password_row, textvariable=self.unlock_password_var,
            show="*", width=28,
        )
        self.unlock_password_entry.pack(side="left")

        show_password_row = tk.Frame(password_inner, bg=self._color(COLOR_CARD))
        show_password_row.pack(fill="x", pady=(2, 10))
        self.unlock_show_password_check = ttk.Checkbutton(
            show_password_row, text="Show password",
            variable=self.unlock_show_password_var,
            style="Card.TCheckbutton",
            command=self._on_unlock_show_password_toggled,
        )
        self.unlock_show_password_check.pack(side="left")
        self.unlock_clear_btn = ttk.Button(
            show_password_row, text="Clear Password", style="Secondary.TButton",
            command=self._on_unlock_clear_clicked,
        )
        self.unlock_clear_btn.pack(side="left", padx=(16, 0))

        # Live preview/summary -- driven purely by whether a source is
        # selected, whether it's actually encrypted (per
        # unlock_engine.is_source_encrypted()), and whether a non-empty
        # password has been typed. NEVER reads password characters into
        # any label, error message, or log -- same discipline as
        # Protect PDF's own _update_protect_feedback().
        self.unlock_feedback_var = tk.StringVar(value="")
        self.unlock_feedback_label = tk.Label(
            password_inner, textvariable=self.unlock_feedback_var,
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
            justify="left", anchor="w",
        )
        self.unlock_feedback_label.pack(fill="x")

        self.unlock_error_var = tk.StringVar(value="")
        self.unlock_error_label = tk.Label(
            password_inner, textvariable=self.unlock_error_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color("#c0392b"),
            justify="left", anchor="w", wraplength=520,
        )
        self.unlock_error_label.pack(fill="x", pady=(4, 0))

        # Action
        action_wrapper = tk.Frame(outer, bg=self._color(COLOR_BG))
        action_wrapper.pack(fill="x", pady=(0, 16))
        self.unlock_button = ttk.Button(
            action_wrapper, text="UNLOCK PDF", style="Primary.TButton",
            command=self._on_unlock_execute_clicked, state="disabled",
        )
        self.unlock_button.pack(fill="x", ipady=4)

        # Status
        status_frame = tk.Frame(outer, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")
        self.unlock_status_label = tk.Label(
            status_frame, textvariable=self.unlock_status_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.unlock_status_label.pack(fill="x", pady=(0, 6))
        self.unlock_progress_bar = ttk.Progressbar(
            status_frame, style="App.Horizontal.TProgressbar",
            orient="horizontal", mode="determinate", value=0,
        )
        self.unlock_progress_bar.pack(fill="x")

        self.unlock_password_var.trace_add(
            "write", self._on_unlock_password_changed
        )
        self._update_unlock_feedback()

    def _on_unlock_password_changed(self, *_args) -> None:
        self._update_unlock_feedback()

    def _on_unlock_show_password_toggled(self) -> None:
        show_char = "" if self.unlock_show_password_var.get() else "*"
        self.unlock_password_entry.configure(show=show_char)

    def _update_unlock_feedback(self) -> None:
        """The single place that keeps the readiness preview, the
        validation error message, and the UNLOCK PDF button's enabled
        state all in sync with the current source and password text.
        NEVER reads password characters into any label, error message,
        or log -- same discipline as Protect PDF's own
        _update_protect_feedback().

        Unlike every other tool's own feedback method, this one has an
        extra first-class branch: a selected source that turns out not
        to be encrypted at all (per self.unlock_source.is_encrypted,
        populated from unlock_engine.get_source_info() at import time)
        shows a clear, unambiguous message and disables the button --
        per the Phase 19 spec, this is never silently treated as
        "nothing to do, just proceed".
        """
        password = self.unlock_password_var.get()
        self.unlock_error_var.set("")

        if self.unlock_source is None:
            self.unlock_feedback_var.set("Select a PDF file first.")
            self.unlock_button.configure(state="disabled")
            return

        if not self.unlock_source.is_encrypted:
            self.unlock_feedback_var.set(
                "This PDF is not password protected."
            )
            self.unlock_button.configure(state="disabled")
            return

        if not password or not password.strip():
            self.unlock_feedback_var.set("Enter the password.")
            self.unlock_button.configure(state="disabled")
            return

        self.unlock_feedback_var.set("Ready to unlock.")
        self.unlock_button.configure(
            state="disabled" if self._any_operation_in_progress() else "normal"
        )

    def _update_unlock_controls_state(self) -> None:
        """The single place that restores Unlock PDF's own controls to
        their correct enabled state once no operation is running --
        mirrors _update_protect_controls_state()'s role for its own
        tool.
        """
        self.unlock_select_btn.configure(state="normal")
        self.unlock_password_entry.configure(state="normal")
        self.unlock_show_password_check.configure(state="normal")
        self.unlock_clear_btn.configure(state="normal")
        self._update_unlock_feedback()

    def _update_unlock_source_label(self) -> None:
        if self.unlock_source is None:
            self.unlock_source_label.configure(text="No file selected.")
        else:
            protection_note = (
                "Password protected" if self.unlock_source.is_encrypted
                else "Not password protected"
            )
            self.unlock_source_label.configure(
                text=(
                    f"{self.unlock_source.name}  \u2014  "
                    f"{self.unlock_source.page_count_display}, "
                    f"{self.unlock_source.size_display}  \u2014  "
                    f"{protection_note}"
                )
            )

    def _build_page_numbers_workspace(self, parent: tk.Widget) -> None:
        """Phase 20: the Add Page Numbers tool's dedicated workspace.

        Follows the same overall shape as every other single-source
        tool (own state, own view frame, same card/status/progress
        styling). Its page-selection card mirrors Split PDF's own
        mode-toggle pattern (_update_split_mode_controls) -- "All
        Pages" vs "Selected Pages", with the range entry only
        interactive in the latter mode -- rather than Remove/Extract/
        Rotate's single always-visible text entry, since "every page"
        is common enough here to deserve its own one-click option
        rather than requiring "1-N" to be typed out.

        Like Unlock PDF (Phase 19), this tool has no Save As dialog at
        all -- see _on_page_numbers_execute_clicked()'s own docstring
        and file_manager.generate_numbered_output_path()'s own
        docstring for why.
        """
        self.page_numbers_view = tk.Frame(parent, bg=self._color(COLOR_BG))
        outer = self.page_numbers_view

        header = tk.Frame(outer, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header, text="ADD PAGE NUMBERS", font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            header,
            text="Add page numbers to a PDF and save as a new file -- locally, no upload.",
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 0))

        # Source file card
        source_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        source_card.pack(fill="x", pady=(0, 16))
        source_inner = tk.Frame(source_card, bg=self._color(COLOR_CARD))
        source_inner.pack(fill="x", padx=18, pady=16)

        self.page_numbers_select_btn = ttk.Button(
            source_inner, text="Select PDF File", style="Primary.TButton",
            command=self._on_page_numbers_select_file_clicked,
        )
        self.page_numbers_select_btn.pack(side="left")

        self.page_numbers_source_label = tk.Label(
            source_inner, text="No file selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.page_numbers_source_label.pack(side="left", padx=(16, 0))

        # Page range card
        range_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        range_card.pack(fill="x", pady=(0, 16))
        range_inner = tk.Frame(range_card, bg=self._color(COLOR_CARD))
        range_inner.pack(fill="x", padx=18, pady=14)

        tk.Label(
            range_inner, text="Pages to Number", font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        self.page_numbers_all_pages_radio = ttk.Radiobutton(
            range_inner, text="All pages", value=True,
            variable=self.page_numbers_all_pages_var,
            style="Compression.TRadiobutton",
            command=self._update_page_numbers_mode_controls,
        )
        self.page_numbers_all_pages_radio.pack(anchor="w", pady=2)

        selected_row = tk.Frame(range_inner, bg=self._color(COLOR_CARD))
        selected_row.pack(fill="x", pady=2)
        self.page_numbers_selected_pages_radio = ttk.Radiobutton(
            selected_row, text="Selected pages:", value=False,
            variable=self.page_numbers_all_pages_var,
            style="Compression.TRadiobutton",
            command=self._update_page_numbers_mode_controls,
        )
        self.page_numbers_selected_pages_radio.pack(side="left")
        self.page_numbers_selection_entry = ttk.Entry(
            selected_row, textvariable=self.page_numbers_selection_var, width=24,
        )
        self.page_numbers_selection_entry.pack(side="left", padx=(6, 0))

        tk.Label(
            range_inner,
            text="Example: 1-3,5,8-10  (1-based, inclusive ranges)",
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED),
        ).pack(anchor="w", pady=(6, 0))

        # Options card
        options_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        options_card.pack(fill="x", pady=(0, 16))
        options_inner = tk.Frame(options_card, bg=self._color(COLOR_CARD))
        options_inner.pack(fill="x", padx=18, pady=14)

        tk.Label(
            options_inner, text="Options", font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        start_row = tk.Frame(options_inner, bg=self._color(COLOR_CARD))
        start_row.pack(fill="x", pady=(0, 8))
        tk.Label(
            start_row, text="Start number:", width=14, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")
        self.page_numbers_start_entry = ttk.Entry(
            start_row, textvariable=self.page_numbers_start_var, width=8,
        )
        self.page_numbers_start_entry.pack(side="left")

        font_row = tk.Frame(options_inner, bg=self._color(COLOR_CARD))
        font_row.pack(fill="x", pady=(0, 8))
        tk.Label(
            font_row, text="Font size:", width=14, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")
        self.page_numbers_font_size_entry = ttk.Entry(
            font_row, textvariable=self.page_numbers_font_size_var, width=8,
        )
        self.page_numbers_font_size_entry.pack(side="left")

        margin_row = tk.Frame(options_inner, bg=self._color(COLOR_CARD))
        margin_row.pack(fill="x", pady=(0, 10))
        tk.Label(
            margin_row, text="Margin:", width=14, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")
        self.page_numbers_margin_entry = ttk.Entry(
            margin_row, textvariable=self.page_numbers_margin_var, width=8,
        )
        self.page_numbers_margin_entry.pack(side="left")

        tk.Label(
            options_inner, text="Position:", font=("Segoe UI", 10),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(0, 4))

        position_labels = {
            "top_left": "Top Left", "top_center": "Top Center",
            "top_right": "Top Right", "bottom_left": "Bottom Left",
            "bottom_center": "Bottom Center", "bottom_right": "Bottom Right",
        }
        self.page_numbers_position_radios = {}
        top_row = tk.Frame(options_inner, bg=self._color(COLOR_CARD))
        top_row.pack(fill="x", pady=2)
        bottom_row = tk.Frame(options_inner, bg=self._color(COLOR_CARD))
        bottom_row.pack(fill="x", pady=2)
        for position in page_numbers_engine.POSITIONS:
            row = top_row if position.startswith("top_") else bottom_row
            radio = ttk.Radiobutton(
                row, text=position_labels[position], value=position,
                variable=self.page_numbers_position_var,
                style="Compression.TRadiobutton",
                command=self._update_page_numbers_feedback,
            )
            radio.pack(side="left", padx=(0, 16))
            self.page_numbers_position_radios[position] = radio

        # Live preview/summary -- no engine run needed just to validate
        # the configuration, driven entirely by page_numbers_engine's
        # pure validation functions (resolve_pages_to_number,
        # validate_start_number, validate_font_size, validate_margin)
        # via the StringVar traces below.
        self.page_numbers_feedback_var = tk.StringVar(value="")
        self.page_numbers_feedback_label = tk.Label(
            outer, textvariable=self.page_numbers_feedback_var,
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            justify="left", anchor="w",
        )
        self.page_numbers_feedback_label.pack(fill="x", pady=(0, 4))

        self.page_numbers_error_var = tk.StringVar(value="")
        self.page_numbers_error_label = tk.Label(
            outer, textvariable=self.page_numbers_error_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color("#c0392b"),
            justify="left", anchor="w", wraplength=520,
        )
        self.page_numbers_error_label.pack(fill="x", pady=(0, 10))

        # Action
        action_wrapper = tk.Frame(outer, bg=self._color(COLOR_BG))
        action_wrapper.pack(fill="x", pady=(0, 16))
        self.page_numbers_button = ttk.Button(
            action_wrapper, text="ADD PAGE NUMBERS", style="Primary.TButton",
            command=self._on_page_numbers_execute_clicked, state="disabled",
        )
        self.page_numbers_button.pack(fill="x", ipady=4)

        # Status
        status_frame = tk.Frame(outer, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")
        self.page_numbers_status_label = tk.Label(
            status_frame, textvariable=self.page_numbers_status_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.page_numbers_status_label.pack(fill="x", pady=(0, 6))
        self.page_numbers_progress_bar = ttk.Progressbar(
            status_frame, style="App.Horizontal.TProgressbar",
            orient="horizontal", mode="determinate", value=0,
        )
        self.page_numbers_progress_bar.pack(fill="x")

        for var in (
            self.page_numbers_selection_var, self.page_numbers_start_var,
            self.page_numbers_font_size_var, self.page_numbers_margin_var,
        ):
            var.trace_add("write", self._on_page_numbers_option_changed)

        self._update_page_numbers_mode_controls()
        self._update_page_numbers_feedback()

    def _on_page_numbers_option_changed(self, *_args) -> None:
        self._update_page_numbers_feedback()

    def _update_page_numbers_mode_controls(self) -> None:
        """Only the range entry is interactive in "Selected pages" mode
        -- mirrors Split PDF's own _update_split_mode_controls().
        """
        all_pages = self.page_numbers_all_pages_var.get()
        self.page_numbers_selection_entry.configure(
            state="disabled" if all_pages else "normal"
        )
        self._update_page_numbers_feedback()

    def _update_page_numbers_feedback(self) -> None:
        """The single place that keeps the pages/options preview, the
        validation error message, and the ADD PAGE NUMBERS button's
        enabled state all in sync with the current configuration --
        driven purely by page_numbers_engine's pure validation
        functions (no PDF write), so bad input is caught instantly and
        can never crash the UI.
        """
        self.page_numbers_error_var.set("")

        if self.page_numbers_source is None:
            self.page_numbers_feedback_var.set("Select a PDF file first.")
            self.page_numbers_button.configure(state="disabled")
            return

        page_count = self.page_numbers_source.page_count or 0

        if self.page_numbers_all_pages_var.get():
            pages_summary = f"Pages: All ({page_count})"
        else:
            text = self.page_numbers_selection_var.get()
            if not text.strip():
                self.page_numbers_feedback_var.set("Enter pages to number.")
                self.page_numbers_button.configure(state="disabled")
                return
            try:
                indices = page_numbers_engine.resolve_pages_to_number(
                    text, page_count,
                )
            except split_engine.PageRangeError as exc:
                self.page_numbers_error_var.set(str(exc))
                self.page_numbers_feedback_var.set(f"Pages: {text.strip()}")
                self.page_numbers_button.configure(state="disabled")
                return
            pages_summary = f"Pages: {text.strip()} ({len(indices)} selected)"

        try:
            page_numbers_engine.validate_start_number(
                self.page_numbers_start_var.get()
            )
            page_numbers_engine.validate_font_size(
                self.page_numbers_font_size_var.get()
            )
            page_numbers_engine.validate_margin(
                self.page_numbers_margin_var.get()
            )
        except page_numbers_engine.PageNumberOptionsError as exc:
            self.page_numbers_error_var.set(str(exc))
            self.page_numbers_feedback_var.set(pages_summary)
            self.page_numbers_button.configure(state="disabled")
            return

        self.page_numbers_feedback_var.set(f"{pages_summary} -- ready to number.")
        self.page_numbers_button.configure(
            state="disabled" if self._any_operation_in_progress() else "normal"
        )

    def _update_page_numbers_controls_state(self) -> None:
        """The single place that restores Add Page Numbers' own controls
        to their correct enabled state once no operation is running --
        mirrors _update_unlock_controls_state()'s role for its own
        tool.
        """
        self.page_numbers_select_btn.configure(state="normal")
        self.page_numbers_all_pages_radio.configure(state="normal")
        self.page_numbers_selected_pages_radio.configure(state="normal")
        self.page_numbers_start_entry.configure(state="normal")
        self.page_numbers_font_size_entry.configure(state="normal")
        self.page_numbers_margin_entry.configure(state="normal")
        for radio in self.page_numbers_position_radios.values():
            radio.configure(state="normal")
        self._update_page_numbers_mode_controls()
        self._update_page_numbers_feedback()

    def _update_page_numbers_source_label(self) -> None:
        if self.page_numbers_source is None:
            self.page_numbers_source_label.configure(text="No file selected.")
        else:
            self.page_numbers_source_label.configure(
                text=(
                    f"{self.page_numbers_source.name}  \u2014  "
                    f"{self.page_numbers_source.page_count_display}, "
                    f"{self.page_numbers_source.size_display}"
                )
            )

    # ------------------------------------------------------------------
    # Add Watermark workspace (Phase 21)
    # ------------------------------------------------------------------

    def _build_watermark_workspace(self, parent: tk.Widget) -> None:
        """Phase 21: the Add Watermark tool's dedicated workspace.

        Follows the same overall shape as every other single-source
        tool (own state, own view frame, same card/status/progress
        styling). Its page-selection card mirrors Add Page Numbers' own
        "All pages" / "Selected pages" mode toggle. Like Unlock PDF
        (Phase 19) and Add Page Numbers (Phase 20), this tool has no
        Save As dialog at all -- see _on_watermark_execute_clicked()'s
        own docstring and file_manager.generate_watermarked_output_path()'s
        own docstring for why.

        Every control's value is validated live, by
        watermark_engine's pure validation functions (see
        _update_watermark_feedback()), so the ADD WATERMARK button is
        only ever enabled for a configuration the worker can act on.
        """
        self.watermark_view = tk.Frame(parent, bg=self._color(COLOR_BG))
        outer = self.watermark_view

        header = tk.Frame(outer, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header, text="ADD WATERMARK", font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            header,
            text=(
                "Overlay a text watermark on a PDF and save as a new "
                "file -- locally, no upload."
            ),
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 0))

        def make_card(pady_inner: int = 14) -> tk.Frame:
            card = tk.Frame(
                outer, bg=self._color(COLOR_CARD),
                highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
            )
            card.pack(fill="x", pady=(0, 16))
            inner = tk.Frame(card, bg=self._color(COLOR_CARD))
            inner.pack(fill="x", padx=18, pady=pady_inner)
            return inner

        def make_row_label(row: tk.Frame, text: str) -> None:
            tk.Label(
                row, text=text, width=14, anchor="w",
                font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
            ).pack(side="left")

        # Source file card
        source_inner = make_card(pady_inner=16)
        self.watermark_select_btn = ttk.Button(
            source_inner, text="Select PDF File", style="Primary.TButton",
            command=self._on_watermark_select_file_clicked,
        )
        self.watermark_select_btn.pack(side="left")
        self.watermark_source_label = tk.Label(
            source_inner, text="No file selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.watermark_source_label.pack(side="left", padx=(16, 0))

        # Watermark text card
        text_inner = make_card()
        tk.Label(
            text_inner, text="Watermark Text", font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))
        self.watermark_text_entry = ttk.Entry(
            text_inner, textvariable=self.watermark_text_var, width=48,
        )
        self.watermark_text_entry.pack(anchor="w")
        tk.Label(
            text_inner,
            text="Example: CONFIDENTIAL, DRAFT, DO NOT COPY  (one line)",
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED),
        ).pack(anchor="w", pady=(6, 0))

        # Page range card
        range_inner = make_card()
        tk.Label(
            range_inner, text="Pages to Watermark",
            font=("Segoe UI", 11, "bold"), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        self.watermark_all_pages_radio = ttk.Radiobutton(
            range_inner, text="All pages", value=True,
            variable=self.watermark_all_pages_var,
            style="Compression.TRadiobutton",
            command=self._update_watermark_mode_controls,
        )
        self.watermark_all_pages_radio.pack(anchor="w", pady=2)

        selected_row = tk.Frame(range_inner, bg=self._color(COLOR_CARD))
        selected_row.pack(fill="x", pady=2)
        self.watermark_selected_pages_radio = ttk.Radiobutton(
            selected_row, text="Selected pages:", value=False,
            variable=self.watermark_all_pages_var,
            style="Compression.TRadiobutton",
            command=self._update_watermark_mode_controls,
        )
        self.watermark_selected_pages_radio.pack(side="left")
        self.watermark_selection_entry = ttk.Entry(
            selected_row, textvariable=self.watermark_selection_var, width=24,
        )
        self.watermark_selection_entry.pack(side="left", padx=(6, 0))

        tk.Label(
            range_inner,
            text="Example: 1-3,5,8-10  (1-based, inclusive ranges)",
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED),
        ).pack(anchor="w", pady=(6, 0))

        # Appearance card
        appearance_inner = make_card()
        tk.Label(
            appearance_inner, text="Appearance", font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        font_row = tk.Frame(appearance_inner, bg=self._color(COLOR_CARD))
        font_row.pack(fill="x", pady=(0, 8))
        make_row_label(font_row, "Font size:")
        self.watermark_font_size_entry = ttk.Entry(
            font_row, textvariable=self.watermark_font_size_var, width=8,
        )
        self.watermark_font_size_entry.pack(side="left")
        tk.Label(
            font_row, text="pt", font=("Segoe UI", 10),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left", padx=(6, 0))

        opacity_row = tk.Frame(appearance_inner, bg=self._color(COLOR_CARD))
        opacity_row.pack(fill="x", pady=(0, 8))
        make_row_label(opacity_row, "Opacity:")
        self.watermark_opacity_entry = ttk.Entry(
            opacity_row, textvariable=self.watermark_opacity_var, width=8,
        )
        self.watermark_opacity_entry.pack(side="left")
        tk.Label(
            opacity_row, text="%  (0 = invisible, 100 = solid)",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left", padx=(6, 0))

        rotation_row = tk.Frame(appearance_inner, bg=self._color(COLOR_CARD))
        rotation_row.pack(fill="x", pady=(0, 8))
        make_row_label(rotation_row, "Rotation:")
        self.watermark_rotation_combo = ttk.Combobox(
            rotation_row, textvariable=self.watermark_rotation_var,
            values=[str(r) for r in watermark_engine.ROTATIONS],
            state="readonly", width=6,
        )
        self.watermark_rotation_combo.pack(side="left")
        tk.Label(
            rotation_row, text="degrees, counter-clockwise",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left", padx=(6, 0))

        tk.Label(
            appearance_inner, text="Color:", font=("Segoe UI", 10),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 4))

        color_labels = {
            "black": "Black", "gray": "Gray", "red": "Red",
            "blue": "Blue", "green": "Green",
        }
        self.watermark_color_radios = {}
        color_row = tk.Frame(appearance_inner, bg=self._color(COLOR_CARD))
        color_row.pack(fill="x", pady=2)
        for color_name in watermark_engine.COLOR_PRESETS:
            radio = ttk.Radiobutton(
                color_row, text=color_labels[color_name], value=color_name,
                variable=self.watermark_color_var,
                style="Compression.TRadiobutton",
            )
            radio.pack(side="left", padx=(0, 16))
            self.watermark_color_radios[color_name] = radio

        custom_row = tk.Frame(appearance_inner, bg=self._color(COLOR_CARD))
        custom_row.pack(fill="x", pady=(4, 0))
        custom_radio = ttk.Radiobutton(
            custom_row, text="Custom", value="custom",
            variable=self.watermark_color_var,
            style="Compression.TRadiobutton",
        )
        custom_radio.pack(side="left", padx=(0, 8))
        self.watermark_color_radios["custom"] = custom_radio
        self.watermark_color_swatch = tk.Label(
            custom_row, text="", width=4, bg=self._color(COLOR_BORDER),
            highlightbackground=self._color(COLOR_TEXT_MUTED), highlightthickness=1,
        )
        self.watermark_color_swatch.pack(side="left", padx=(0, 8))
        self.watermark_color_choose_btn = ttk.Button(
            custom_row, text="Choose\u2026",
            command=self._on_watermark_choose_color_clicked,
        )
        self.watermark_color_choose_btn.pack(side="left")

        # Position card
        position_inner = make_card()
        tk.Label(
            position_inner, text="Position", font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        position_labels = {
            "top_left": "Top Left", "top_center": "Top Center",
            "top_right": "Top Right", "center_left": "Center Left",
            "center": "Center", "center_right": "Center Right",
            "bottom_left": "Bottom Left", "bottom_center": "Bottom Center",
            "bottom_right": "Bottom Right",
        }
        self.watermark_position_radios = {}
        grid = tk.Frame(position_inner, bg=self._color(COLOR_CARD))
        grid.pack(anchor="w")
        for index, position in enumerate(watermark_engine.POSITIONS):
            radio = ttk.Radiobutton(
                grid, text=position_labels[position], value=position,
                variable=self.watermark_position_var,
                style="Compression.TRadiobutton",
            )
            radio.grid(
                row=index // 3, column=index % 3, sticky="w",
                padx=(0, 24), pady=2,
            )
            self.watermark_position_radios[position] = radio

        # Live summary + validation message -- driven entirely by
        # watermark_engine's pure validation functions via the variable
        # traces below, so no PDF write is needed just to validate.
        self.watermark_feedback_var = tk.StringVar(value="")
        self.watermark_feedback_label = tk.Label(
            outer, textvariable=self.watermark_feedback_var,
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            justify="left", anchor="w",
        )
        self.watermark_feedback_label.pack(fill="x", pady=(0, 4))

        self.watermark_error_var = tk.StringVar(value="")
        self.watermark_error_label = tk.Label(
            outer, textvariable=self.watermark_error_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color("#c0392b"),
            justify="left", anchor="w", wraplength=520,
        )
        self.watermark_error_label.pack(fill="x", pady=(0, 10))

        # Action
        action_wrapper = tk.Frame(outer, bg=self._color(COLOR_BG))
        action_wrapper.pack(fill="x", pady=(0, 16))
        self.watermark_button = ttk.Button(
            action_wrapper, text="ADD WATERMARK", style="Primary.TButton",
            command=self._on_watermark_execute_clicked, state="disabled",
        )
        self.watermark_button.pack(fill="x", ipady=4)

        # Status
        status_frame = tk.Frame(outer, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")
        self.watermark_status_label = tk.Label(
            status_frame, textvariable=self.watermark_status_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.watermark_status_label.pack(fill="x", pady=(0, 6))
        self.watermark_progress_bar = ttk.Progressbar(
            status_frame, style="App.Horizontal.TProgressbar",
            orient="horizontal", mode="determinate", value=0,
        )
        self.watermark_progress_bar.pack(fill="x")

        for var in (
            self.watermark_text_var, self.watermark_selection_var,
            self.watermark_font_size_var, self.watermark_opacity_var,
            self.watermark_rotation_var, self.watermark_position_var,
            self.watermark_color_var,
        ):
            var.trace_add("write", self._on_watermark_option_changed)

        self._update_watermark_mode_controls()
        self._update_watermark_feedback()

    def _on_watermark_option_changed(self, *_args) -> None:
        self._update_watermark_feedback()

    def _update_watermark_mode_controls(self) -> None:
        """Only the range entry is interactive in "Selected pages" mode
        -- mirrors _update_page_numbers_mode_controls().
        """
        all_pages = self.watermark_all_pages_var.get()
        self.watermark_selection_entry.configure(
            state="disabled" if all_pages else "normal"
        )
        self._update_watermark_feedback()

    def _resolve_watermark_color(self):
        """Returns the currently selected color as the engine's
        normalized RGB tuple. Raises WatermarkOptionsError for an
        unknown selection or a "Custom" selection with no color chosen
        yet.
        """
        selection = self.watermark_color_var.get()
        if selection == "custom":
            if self.watermark_custom_color is None:
                raise watermark_engine.WatermarkOptionsError(
                    "Choose a custom color."
                )
            return watermark_engine.validate_color(self.watermark_custom_color)
        if selection not in watermark_engine.COLOR_PRESETS:
            raise watermark_engine.WatermarkOptionsError(
                "Choose a watermark color."
            )
        return watermark_engine.COLOR_PRESETS[selection]

    def _update_watermark_feedback(self) -> None:
        """The single place that keeps the pages/options summary, the
        validation error message, and the ADD WATERMARK button's enabled
        state all in sync with the current configuration -- driven
        purely by watermark_engine's pure validation functions (no PDF
        write), so bad input is caught before any worker starts and can
        never crash the UI.
        """
        self.watermark_error_var.set("")

        if self.watermark_source is None:
            self.watermark_feedback_var.set("Select a PDF file first.")
            self.watermark_button.configure(state="disabled")
            return

        page_count = self.watermark_source.page_count or 0

        if self.watermark_all_pages_var.get():
            pages_summary = f"Pages: All ({page_count})"
        else:
            text = self.watermark_selection_var.get()
            if not text.strip():
                self.watermark_feedback_var.set("Enter pages to watermark.")
                self.watermark_button.configure(state="disabled")
                return
            try:
                indices = watermark_engine.resolve_pages_to_watermark(
                    text, page_count,
                )
            except split_engine.PageRangeError as exc:
                self.watermark_error_var.set(str(exc))
                self.watermark_feedback_var.set(f"Pages: {text.strip()}")
                self.watermark_button.configure(state="disabled")
                return
            pages_summary = f"Pages: {text.strip()} ({len(indices)} selected)"

        try:
            watermark_engine.validate_text(self.watermark_text_var.get())
            watermark_engine.validate_font_size(self.watermark_font_size_var.get())
            watermark_engine.validate_opacity(self.watermark_opacity_var.get())
            watermark_engine.validate_rotation(self.watermark_rotation_var.get())
            watermark_engine.validate_position(self.watermark_position_var.get())
            self._resolve_watermark_color()
        except watermark_engine.WatermarkOptionsError as exc:
            self.watermark_error_var.set(str(exc))
            self.watermark_feedback_var.set(pages_summary)
            self.watermark_button.configure(state="disabled")
            return

        self.watermark_feedback_var.set(f"{pages_summary} -- ready to watermark.")
        self.watermark_button.configure(
            state="disabled" if self._any_operation_in_progress() else "normal"
        )

    def _update_watermark_controls_state(self) -> None:
        """The single place that restores Add Watermark's own controls
        to their correct enabled state once no operation is running --
        mirrors _update_page_numbers_controls_state()'s role for its own
        tool.
        """
        self.watermark_select_btn.configure(state="normal")
        self.watermark_text_entry.configure(state="normal")
        self.watermark_all_pages_radio.configure(state="normal")
        self.watermark_selected_pages_radio.configure(state="normal")
        self.watermark_font_size_entry.configure(state="normal")
        self.watermark_opacity_entry.configure(state="normal")
        self.watermark_rotation_combo.configure(state="readonly")
        for radio in self.watermark_position_radios.values():
            radio.configure(state="normal")
        for radio in self.watermark_color_radios.values():
            radio.configure(state="normal")
        self.watermark_color_choose_btn.configure(state="normal")
        self._update_watermark_mode_controls()
        self._update_watermark_feedback()

    def _update_watermark_source_label(self) -> None:
        if self.watermark_source is None:
            self.watermark_source_label.configure(text="No file selected.")
        else:
            self.watermark_source_label.configure(
                text=(
                    f"{self.watermark_source.name}  \u2014  "
                    f"{self.watermark_source.page_count_display}, "
                    f"{self.watermark_source.size_display}"
                )
            )

    def _on_watermark_choose_color_clicked(self) -> None:
        """Opens the native color chooser (tkinter.colorchooser -- no
        external dependency) and, if the user picks a color, stores it
        as the "Custom" color and selects it. Cancelling leaves the
        current selection untouched.
        """
        if self._any_operation_in_progress():
            return

        initial = None
        if self.watermark_custom_color is not None:
            initial = self._watermark_color_to_hex(self.watermark_custom_color)

        rgb, _hex_value = colorchooser.askcolor(
            color=initial, parent=self.root, title="Choose Watermark Color",
        )
        if rgb is None:
            return

        try:
            color = watermark_engine.color_from_rgb255(
                *(int(round(channel)) for channel in rgb)
            )
        except (watermark_engine.WatermarkOptionsError, TypeError, ValueError):
            return

        self.watermark_custom_color = color
        self.watermark_color_swatch.configure(
            bg=self._watermark_color_to_hex(color)
        )
        self.watermark_color_var.set("custom")
        self._update_watermark_feedback()

    @staticmethod
    def _watermark_color_to_hex(color) -> str:
        red, green, blue = (int(round(channel * 255)) for channel in color)
        return f"#{red:02x}{green:02x}{blue:02x}"

    # ------------------------------------------------------------------
    # Images -> PDF workspace (Phase 22)
    # ------------------------------------------------------------------

    def _build_images_to_pdf_workspace(self, parent: tk.Widget) -> None:
        """Phase 22: the Images -> PDF tool's dedicated workspace.

        Combines two existing UI patterns rather than inventing a third:
        the ordered, reorderable file list with per-row Move Up/Move
        Down/Remove controls established by Merge & Compress's own file
        list (_build_file_row()/_find_index()/_on_move_file_up() etc.,
        Phase 4/5) -- see _build_image_row()/_find_image_index()/
        _on_move_image_up() below for the direct Images -> PDF
        analogues -- and the compact single-workspace-method card style
        established by Add Page Numbers/Add Watermark (Phase 20/21).

        Unlike every other tool added since Phase 13, this one has NO
        single "source": self.images_to_pdf_files is an ordered list,
        like Merge & Compress's own self.state.files, not a single
        Optional[...] source. Its own Save As dialog (native, via
        file_manager.save_pdf_file() -- see _on_images_to_pdf_execute_
        clicked()'s own docstring) is why CREATE PDF's validation only
        needs to check "is the list non-empty and are the numeric
        options valid", not "and where should the output go" -- that
        question is asked, exactly once, at the moment CREATE PDF is
        clicked, the same way Merge Only/Compress Only ask it.
        """
        self.images_to_pdf_view = tk.Frame(parent, bg=self._color(COLOR_BG))
        outer = self.images_to_pdf_view

        header = tk.Frame(outer, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header, text="IMAGES \u2192 PDF", font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            header,
            text=(
                "Combine one or more images into a single new PDF, in "
                "the order shown below -- locally, no upload."
            ),
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 0))

        # Select
        select_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        select_card.pack(fill="x", pady=(0, 16))
        select_inner = tk.Frame(select_card, bg=self._color(COLOR_CARD))
        select_inner.pack(fill="x", padx=18, pady=16)

        self.images_to_pdf_select_btn = ttk.Button(
            select_inner, text="Select Images", style="Primary.TButton",
            command=self._on_images_to_pdf_select_clicked,
        )
        self.images_to_pdf_select_btn.pack(side="left")
        self.images_to_pdf_count_label = tk.Label(
            select_inner, text="No images selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.images_to_pdf_count_label.pack(side="left", padx=(16, 0))

        # Phase 24.1: a visual thumbnail preview of the current image
        # order, supporting click-to-select and drag-and-drop
        # reordering. self.images_to_pdf_files (below) remains the
        # single source of truth: a drag here reorders that SAME list
        # object in place (see _on_images_to_pdf_grid_reordered()), so
        # "visual order == internal ImageFile order == generated PDF
        # order" always holds without a second, competing model. The
        # ordered list further below (with its own per-row Move Up/
        # Move Down/Remove buttons, from Phase 22) is kept exactly as
        # it was; both stay in sync because _render_images_to_pdf_list()
        # rebuilds them together.
        preview_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        preview_card.pack(fill="x", pady=(0, 16))
        preview_inner = tk.Frame(preview_card, bg=self._color(COLOR_CARD))
        preview_inner.pack(fill="x", padx=18, pady=14)
        tk.Label(
            preview_inner, text="Drag thumbnails to reorder:",
            font=("Segoe UI", 9, "bold"), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w")
        self.images_to_pdf_preview_grid = thumbnail_preview.PreviewGrid(
            preview_inner, thumb_size=110, reorderable=True, multiselect=False,
            on_reorder=self._on_images_to_pdf_grid_reordered,
            on_select=self._on_images_to_pdf_grid_selected,
            on_delete=self._on_images_to_pdf_grid_delete_requested,
            cache=self._shared_thumbnail_cache, bg=self._color(COLOR_CARD), theme=self._theme,
        )
        self.images_to_pdf_preview_grid.pack(fill="x", pady=(4, 0))
        self.images_to_pdf_preview_grid.set_thumbnail_loader(
            self._images_to_pdf_thumbnail_loader
        )

        # Ordered list
        list_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        list_card.pack(fill="both", pady=(0, 16))

        header_row = tk.Frame(list_card, bg=self._color(COLOR_CARD))
        header_row.pack(fill="x", padx=16, pady=(14, 6))
        tk.Label(
            header_row, text="#", font=("Segoe UI", 9, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED), width=3, anchor="w",
        ).pack(side="left")
        tk.Label(
            header_row, text="FILENAME", font=("Segoe UI", 9, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED), anchor="w",
        ).pack(side="left", fill="x", expand=True)
        tk.Label(
            header_row, text="DIMENSIONS", font=("Segoe UI", 9, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED), width=12, anchor="w",
        ).pack(side="left")
        tk.Label(
            header_row, text="SIZE", font=("Segoe UI", 9, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED), width=10, anchor="w",
        ).pack(side="left")
        tk.Label(
            header_row, text="", font=("Segoe UI", 9, "bold"),
            bg=self._color(COLOR_CARD), width=16,
        ).pack(side="left")

        tk.Frame(list_card, bg=self._color(COLOR_BORDER), height=1).pack(fill="x", padx=16)

        # Rows are rendered into this container by
        # _render_images_to_pdf_list(). Shows the empty-state message
        # when self.images_to_pdf_files is empty, one row per
        # models.ImageFile otherwise -- exactly _render_file_list()'s
        # own shape.
        self.images_to_pdf_list_container = tk.Frame(list_card, bg=self._color(COLOR_CARD))
        self.images_to_pdf_list_container.pack(fill="both", padx=16, pady=8)

        clear_row = tk.Frame(outer, bg=self._color(COLOR_BG))
        clear_row.pack(fill="x", pady=(0, 16))
        self.images_to_pdf_clear_btn = ttk.Button(
            clear_row, text="Clear All", style="Secondary.TButton",
            command=self._on_images_to_pdf_clear_clicked, state="disabled",
        )
        self.images_to_pdf_clear_btn.pack(side="left")

        # Page size + margin
        options_inner = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        options_inner.pack(fill="x", pady=(0, 16))
        options_body = tk.Frame(options_inner, bg=self._color(COLOR_CARD))
        options_body.pack(fill="x", padx=18, pady=14)

        tk.Label(
            options_body, text="Page Size", font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        page_size_labels = {
            "a4": "A4", "letter": "Letter", "original": "Original Image Ratio",
        }
        self.images_to_pdf_page_size_radios = {}
        size_row = tk.Frame(options_body, bg=self._color(COLOR_CARD))
        size_row.pack(anchor="w", pady=(0, 12))
        for page_size in images_to_pdf_engine.PAGE_SIZE_CHOICES:
            radio = ttk.Radiobutton(
                size_row, text=page_size_labels[page_size], value=page_size,
                variable=self.images_to_pdf_page_size_var,
                style="Compression.TRadiobutton",
            )
            radio.pack(side="left", padx=(0, 20))
            self.images_to_pdf_page_size_radios[page_size] = radio

        margin_row = tk.Frame(options_body, bg=self._color(COLOR_CARD))
        margin_row.pack(fill="x")
        tk.Label(
            margin_row, text="Margin:", width=14, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")
        self.images_to_pdf_margin_entry = ttk.Entry(
            margin_row, textvariable=self.images_to_pdf_margin_var, width=8,
        )
        self.images_to_pdf_margin_entry.pack(side="left")
        tk.Label(
            margin_row, text="points  (1 inch = 72 points)",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left", padx=(6, 0))

        # Live summary + validation message.
        self.images_to_pdf_feedback_var = tk.StringVar(value="")
        self.images_to_pdf_feedback_label = tk.Label(
            outer, textvariable=self.images_to_pdf_feedback_var,
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            justify="left", anchor="w",
        )
        self.images_to_pdf_feedback_label.pack(fill="x", pady=(0, 4))

        self.images_to_pdf_error_var = tk.StringVar(value="")
        self.images_to_pdf_error_label = tk.Label(
            outer, textvariable=self.images_to_pdf_error_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color("#c0392b"),
            justify="left", anchor="w", wraplength=520,
        )
        self.images_to_pdf_error_label.pack(fill="x", pady=(0, 10))

        # Action
        action_wrapper = tk.Frame(outer, bg=self._color(COLOR_BG))
        action_wrapper.pack(fill="x", pady=(0, 16))
        self.images_to_pdf_button = ttk.Button(
            action_wrapper, text="CREATE PDF", style="Primary.TButton",
            command=self._on_images_to_pdf_execute_clicked, state="disabled",
        )
        self.images_to_pdf_button.pack(fill="x", ipady=4)

        # Status
        status_frame = tk.Frame(outer, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")
        self.images_to_pdf_status_label = tk.Label(
            status_frame, textvariable=self.images_to_pdf_status_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.images_to_pdf_status_label.pack(fill="x", pady=(0, 6))
        self.images_to_pdf_progress_bar = ttk.Progressbar(
            status_frame, style="App.Horizontal.TProgressbar",
            orient="horizontal", mode="determinate", value=0,
        )
        self.images_to_pdf_progress_bar.pack(fill="x")

        for var in (self.images_to_pdf_page_size_var, self.images_to_pdf_margin_var):
            var.trace_add("write", self._on_images_to_pdf_option_changed)

        self._render_images_to_pdf_list()
        self._update_images_to_pdf_feedback()

    def _on_images_to_pdf_option_changed(self, *_args) -> None:
        self._update_images_to_pdf_feedback()

    def _update_images_to_pdf_feedback(self) -> None:
        """The single place that keeps the image-count summary, the
        validation error message, and the CREATE PDF button's enabled
        state all in sync with the current configuration -- the direct
        Images -> PDF analogue of _update_watermark_feedback(), driven
        purely by images_to_pdf_engine's pure validation functions (no
        image decoding, no PDF write), so a bad margin/page size is
        caught before any worker starts.
        """
        self.images_to_pdf_error_var.set("")
        count = len(self.images_to_pdf_files)

        if count == 0:
            self.images_to_pdf_count_label.configure(text="No images selected.")
            self.images_to_pdf_feedback_var.set("Select one or more images first.")
            self.images_to_pdf_button.configure(state="disabled")
            return

        self.images_to_pdf_count_label.configure(
            text=f"{count} image{'s' if count != 1 else ''} selected."
        )

        try:
            images_to_pdf_engine.validate_page_size(self.images_to_pdf_page_size_var.get())
            margin = images_to_pdf_engine.validate_margin(self.images_to_pdf_margin_var.get())
        except images_to_pdf_engine.ImageOptionsError as exc:
            self.images_to_pdf_error_var.set(str(exc))
            self.images_to_pdf_feedback_var.set(f"Images: {count}")
            self.images_to_pdf_button.configure(state="disabled")
            return

        # A margin can also be invalid relative to the selected page
        # size, independent of any particular image's own dimensions
        # (see compute_page_geometry()'s own "no room to place the
        # image" rejection) -- checked here with a representative 1x1
        # image so the live feedback can catch it before any image is
        # even decoded.
        page_size = self.images_to_pdf_page_size_var.get()
        if page_size in images_to_pdf_engine.PAGE_SIZES:
            try:
                images_to_pdf_engine.compute_page_geometry(1, 1, page_size, margin)
            except images_to_pdf_engine.ImageOptionsError as exc:
                self.images_to_pdf_error_var.set(str(exc))
                self.images_to_pdf_feedback_var.set(f"Images: {count}")
                self.images_to_pdf_button.configure(state="disabled")
                return

        self.images_to_pdf_feedback_var.set(
            f"Images: {count} -- ready to create PDF."
        )
        self.images_to_pdf_button.configure(
            state="disabled" if self._any_operation_in_progress() else "normal"
        )

    def _update_images_to_pdf_controls_state(self) -> None:
        """The single place that restores Images -> PDF's own controls
        to their correct enabled state once no operation is running --
        the direct analogue of _update_watermark_controls_state().
        """
        self.images_to_pdf_select_btn.configure(state="normal")
        self.images_to_pdf_clear_btn.configure(
            state="normal" if self.images_to_pdf_files else "disabled"
        )
        self.images_to_pdf_margin_entry.configure(state="normal")
        for radio in self.images_to_pdf_page_size_radios.values():
            radio.configure(state="normal")
        # Phase 24.1: see the matching comment in
        # _update_organize_controls_state().
        self.images_to_pdf_preview_grid.reorderable = True
        self._render_images_to_pdf_list()
        self._update_images_to_pdf_feedback()

    # ------------------------------------------------------------------
    # Images -> PDF: ordered list rendering + mutation (Phase 22)
    # ------------------------------------------------------------------

    def _render_images_to_pdf_list(self) -> None:
        for child in self.images_to_pdf_list_container.winfo_children():
            child.destroy()

        # Phase 24.1: the preview grid uses each ImageFile object's own
        # identity (id()) as its stable item id -- the same "identity,
        # not value equality" convention _find_image_index() already
        # established, and the reason a duplicate-path selection (two
        # separate ImageFile instances for the same file) still shows
        # as two distinguishable thumbnails here.
        self.images_to_pdf_preview_grid.set_items([
            thumbnail_preview.PreviewItem(
                item_id=id(image_file), label=image_file.name, thumb_key=image_file,
            )
            for image_file in self.images_to_pdf_files
        ])

        if not self.images_to_pdf_files:
            tk.Label(
                self.images_to_pdf_list_container,
                text="No images added yet.\nUse Select Images above.",
                font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED),
                justify="center",
            ).pack(expand=True, pady=40)
            return

        for index, image_file in enumerate(self.images_to_pdf_files, start=1):
            self._build_image_row(self.images_to_pdf_list_container, index, image_file)

    def _images_to_pdf_thumbnail_loader(self, item: "thumbnail_preview.PreviewItem") -> bytes:
        """Runs on PreviewGrid's own background thread -- must not touch
        any tkinter widget. Only ever reads `image_file.path`.
        """
        image_file: models.ImageFile = item.thumb_key
        size = self.images_to_pdf_preview_grid.thumb_size
        cache_key = ("images_to_pdf", str(image_file.path), image_file.size, size)
        cached = self._shared_thumbnail_cache.get(cache_key)
        if cached is not None:
            return cached
        data = thumbnail_preview.render_image_file_thumbnail(image_file.path, size)
        self._shared_thumbnail_cache.put(cache_key, data)
        return data

    def _on_images_to_pdf_grid_reordered(self, new_id_order: List[int]) -> None:
        """`new_id_order` is the full list of id(image_file) values in
        their new, dragged order. self.images_to_pdf_files is
        reordered in place to match -- the SAME list object every other
        piece of this tool's state already refers to -- and then
        _render_images_to_pdf_list() is called to keep the ordered-list
        view (and, redundantly but harmlessly, this same grid -- a fast
        cache hit) in sync, exactly mirroring what _on_move_image_up()/
        _on_move_image_down() already do for their own reordering.
        """
        if self._any_operation_in_progress():
            return
        by_id = {id(f): f for f in self.images_to_pdf_files}
        try:
            self.images_to_pdf_files[:] = [by_id[i] for i in new_id_order]
        except KeyError:
            return  # a stale callback racing a concurrent list change
        self._render_images_to_pdf_list()
        self.images_to_pdf_status_var.set("Status: Reordered images.")

    def _on_images_to_pdf_grid_selected(self, item_id: int) -> None:
        pass  # visual selection only; no other UI state currently depends on it

    def _on_images_to_pdf_grid_delete_requested(self, item_id: int) -> None:
        for image_file in self.images_to_pdf_files:
            if id(image_file) == item_id:
                self._on_remove_image(image_file)
                return

    def _build_image_row(
        self, parent: tk.Widget, index: int, image_file: models.ImageFile,
    ) -> None:
        """The direct Images -> PDF analogue of _build_file_row(): same
        identity-via-default-argument binding, same is_first/is_last/
        busy-derived button states -- see that method's own comments
        for why each of those matters.
        """
        is_first = index == 1
        is_last = index == len(self.images_to_pdf_files)
        busy = self._any_operation_in_progress()

        row = tk.Frame(parent, bg=self._color(COLOR_CARD))
        row.pack(fill="x", pady=3)

        tk.Label(
            row, text=str(index), width=3, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")
        tk.Label(
            row, text=image_file.name, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(side="left", fill="x", expand=True)
        tk.Label(
            row, text=image_file.dimensions_display, width=12, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")
        tk.Label(
            row, text=image_file.size_display, width=10, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")

        up_btn = ttk.Button(
            row, text="\u25b2", style="Secondary.TButton", width=2,
            command=lambda imf=image_file: self._on_move_image_up(imf),
            state="disabled" if (is_first or busy) else "normal",
        )
        up_btn.pack(side="left", padx=(6, 0))
        down_btn = ttk.Button(
            row, text="\u25bc", style="Secondary.TButton", width=2,
            command=lambda imf=image_file: self._on_move_image_down(imf),
            state="disabled" if (is_last or busy) else "normal",
        )
        down_btn.pack(side="left", padx=(2, 0))
        remove_btn = ttk.Button(
            row, text="Remove", style="Secondary.TButton", width=8,
            command=lambda imf=image_file: self._on_remove_image(imf),
            state="disabled" if busy else "normal",
        )
        remove_btn.pack(side="left", padx=(6, 0))

    def _find_image_index(self, image_file: models.ImageFile) -> int:
        """Locates an image's current position by object identity
        (`is`), never value equality -- the direct analogue of
        _find_index() above, and for the identical reason: row indices
        shift on every reorder/remove. The extra reason this matters
        MORE here than for _find_index(): the same path can legitimately
        appear twice as two separate ImageFile objects (Phase 22's
        duplicate-selection requirement), so equality-based lookup
        wouldn't even be well-defined -- it could match either one.

        Raises ValueError if the image is no longer in the list (a
        stale click racing a concurrent removal); callers treat that as
        a no-op.
        """
        for i, f in enumerate(self.images_to_pdf_files):
            if f is image_file:
                return i
        raise ValueError("Image is no longer in the list.")

    def _on_remove_image(self, image_file: models.ImageFile) -> None:
        if self._any_operation_in_progress():
            return  # a safety net; the Remove button should already be disabled
        try:
            index = self._find_image_index(image_file)
        except ValueError:
            return
        removed_name = self.images_to_pdf_files[index].name
        del self.images_to_pdf_files[index]
        self._render_images_to_pdf_list()
        self._update_images_to_pdf_feedback()
        self.images_to_pdf_clear_btn.configure(
            state="normal" if self.images_to_pdf_files else "disabled"
        )
        self.images_to_pdf_status_var.set(f"Status: Removed '{removed_name}'.")

    def _on_move_image_up(self, image_file: models.ImageFile) -> None:
        if self._any_operation_in_progress():
            return
        try:
            index = self._find_image_index(image_file)
        except ValueError:
            return
        if index == 0:
            return
        files = self.images_to_pdf_files
        files[index - 1], files[index] = files[index], files[index - 1]
        self._render_images_to_pdf_list()
        self.images_to_pdf_status_var.set(f"Status: Moved '{image_file.name}' up.")

    def _on_move_image_down(self, image_file: models.ImageFile) -> None:
        if self._any_operation_in_progress():
            return
        try:
            index = self._find_image_index(image_file)
        except ValueError:
            return
        if index == len(self.images_to_pdf_files) - 1:
            return
        files = self.images_to_pdf_files
        files[index + 1], files[index] = files[index], files[index + 1]
        self._render_images_to_pdf_list()
        self.images_to_pdf_status_var.set(f"Status: Moved '{image_file.name}' down.")

    def _on_images_to_pdf_clear_clicked(self) -> None:
        if self._any_operation_in_progress():
            return
        if not self.images_to_pdf_files:
            return
        count = len(self.images_to_pdf_files)
        self.images_to_pdf_files.clear()
        self._render_images_to_pdf_list()
        self._update_images_to_pdf_feedback()
        self.images_to_pdf_clear_btn.configure(state="disabled")
        self.images_to_pdf_status_var.set(
            f"Status: Cleared all images ({count} removed)."
        )

    # ------------------------------------------------------------------
    # PDF -> Images workspace (Phase 23)
    # ------------------------------------------------------------------

    def _build_pdf_to_images_workspace(self, parent: tk.Widget) -> None:
        """Phase 23: the PDF -> Images tool's dedicated workspace.

        Follows the same compact, single-source-tool shape as Extract/
        Organize/Rotate/Protect/Unlock/Page Numbers/Watermark: its own
        state, its own view frame, the same card/status/progress
        styling. Page selection mirrors Watermark's/Page Numbers' own
        All Pages/Selected Pages toggle exactly.

        Unlike every auto-named-output tool since Unlock PDF (Phase 19)
        and unlike Images -> PDF's Save-As-a-single-PDF dialog (Phase
        22), this tool writes MULTIPLE files into a folder the person
        picks once, up front, via file_manager.select_output_folder()
        (already used by Compress-batch and Split) -- so the workspace
        shows a persistent "Output Folder" field rather than opening a
        dialog on every click of Convert to Images. See
        _on_pdf_to_images_choose_folder_clicked()'s own docstring.
        """
        self.pdf_to_images_view = tk.Frame(parent, bg=self._color(COLOR_BG))
        outer = self.pdf_to_images_view

        header = tk.Frame(outer, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))
        tk.Label(
            header, text="PDF \u2192 IMAGES", font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            header,
            text=(
                "Render pages of a PDF as PNG or JPEG image files -- "
                "locally, no upload."
            ),
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 0))

        def make_card(pady_inner: int = 14) -> tk.Frame:
            card = tk.Frame(
                outer, bg=self._color(COLOR_CARD),
                highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
            )
            card.pack(fill="x", pady=(0, 16))
            inner = tk.Frame(card, bg=self._color(COLOR_CARD))
            inner.pack(fill="x", padx=18, pady=pady_inner)
            return inner

        def make_row_label(row: tk.Frame, text: str) -> None:
            tk.Label(
                row, text=text, width=14, anchor="w",
                font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
            ).pack(side="left")

        # Source file card
        source_inner = make_card(pady_inner=16)
        self.pdf_to_images_select_btn = ttk.Button(
            source_inner, text="Select PDF File", style="Primary.TButton",
            command=self._on_pdf_to_images_select_file_clicked,
        )
        self.pdf_to_images_select_btn.pack(side="left")
        self.pdf_to_images_source_label = tk.Label(
            source_inner, text="No file selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.pdf_to_images_source_label.pack(side="left", padx=(16, 0))

        # Page range card
        range_inner = make_card()
        tk.Label(
            range_inner, text="Pages to Convert",
            font=("Segoe UI", 11, "bold"), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        self.pdf_to_images_all_pages_radio = ttk.Radiobutton(
            range_inner, text="All pages", value=True,
            variable=self.pdf_to_images_all_pages_var,
            style="Compression.TRadiobutton",
            command=self._update_pdf_to_images_mode_controls,
        )
        self.pdf_to_images_all_pages_radio.pack(anchor="w", pady=2)

        selected_row = tk.Frame(range_inner, bg=self._color(COLOR_CARD))
        selected_row.pack(fill="x", pady=2)
        self.pdf_to_images_selected_pages_radio = ttk.Radiobutton(
            selected_row, text="Selected pages:", value=False,
            variable=self.pdf_to_images_all_pages_var,
            style="Compression.TRadiobutton",
            command=self._update_pdf_to_images_mode_controls,
        )
        self.pdf_to_images_selected_pages_radio.pack(side="left")
        self.pdf_to_images_selection_entry = ttk.Entry(
            selected_row, textvariable=self.pdf_to_images_selection_var, width=24,
        )
        self.pdf_to_images_selection_entry.pack(side="left", padx=(6, 0))

        tk.Label(
            range_inner,
            text="Example: 1-3,5,8-10  (1-based, inclusive ranges)",
            font=("Segoe UI", 9), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED),
        ).pack(anchor="w", pady=(6, 0))

        # Phase 24.1: a read-only-ordered page preview for visual
        # confirmation of the current selection -- NOT reorderable
        # (PDF -> Images has no reordering concept: it renders pages in
        # the order resolve_pages_to_render() already establishes, per
        # that function's own documented semantics, which this preview
        # must not silently change). Clicking a thumbnail toggles that
        # page in/out of the SAME pdf_to_images_selection_var range text
        # that already drives everything else (validation, the actual
        # render call) -- the range text remains authoritative; the grid
        # only ever mirrors it (via set_selected_ids()) or edits it (via
        # a click), never maintains a separate selection of its own. See
        # _on_pdf_to_images_thumbnail_clicked().
        preview_card = tk.Frame(
            outer, bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER), highlightthickness=1,
        )
        preview_card.pack(fill="x", pady=(0, 16))
        preview_inner = tk.Frame(preview_card, bg=self._color(COLOR_CARD))
        preview_inner.pack(fill="x", padx=18, pady=14)
        tk.Label(
            preview_inner, text="Click a page to include/exclude it:",
            font=("Segoe UI", 9, "bold"), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w")
        self.pdf_to_images_preview_grid = thumbnail_preview.PreviewGrid(
            preview_inner, thumb_size=100, reorderable=False, multiselect=True,
            on_select=self._on_pdf_to_images_thumbnail_clicked,
            cache=self._shared_thumbnail_cache, bg=self._color(COLOR_CARD), theme=self._theme,
        )
        self.pdf_to_images_preview_grid.pack(fill="x", pady=(4, 0))
        self.pdf_to_images_preview_grid.set_thumbnail_loader(
            self._pdf_to_images_thumbnail_loader
        )

        # Format / DPI / quality card
        format_inner = make_card()
        tk.Label(
            format_inner, text="Image Settings", font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        format_row = tk.Frame(format_inner, bg=self._color(COLOR_CARD))
        format_row.pack(fill="x", pady=(0, 8))
        make_row_label(format_row, "Format:")
        format_labels = {"png": "PNG", "jpeg": "JPEG"}
        self.pdf_to_images_format_radios = {}
        for fmt in pdf_to_images_engine.FORMAT_CHOICES:
            radio = ttk.Radiobutton(
                format_row, text=format_labels[fmt], value=fmt,
                variable=self.pdf_to_images_format_var,
                style="Compression.TRadiobutton",
                command=self._update_pdf_to_images_format_controls,
            )
            radio.pack(side="left", padx=(0, 16))
            self.pdf_to_images_format_radios[fmt] = radio

        dpi_row = tk.Frame(format_inner, bg=self._color(COLOR_CARD))
        dpi_row.pack(fill="x", pady=(0, 8))
        make_row_label(dpi_row, "DPI:")
        self.pdf_to_images_dpi_combo = ttk.Combobox(
            dpi_row, textvariable=self.pdf_to_images_dpi_var,
            values=[str(d) for d in pdf_to_images_engine.DPI_CHOICES],
            state="normal", width=8,
        )
        self.pdf_to_images_dpi_combo.pack(side="left")
        tk.Label(
            dpi_row, text=f"(1\u2013{pdf_to_images_engine.MAX_DPI:g})",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left", padx=(6, 0))

        self.pdf_to_images_quality_row = tk.Frame(format_inner, bg=self._color(COLOR_CARD))
        self.pdf_to_images_quality_row.pack(fill="x")
        make_row_label(self.pdf_to_images_quality_row, "JPEG Quality:")
        self.pdf_to_images_quality_combo = ttk.Combobox(
            self.pdf_to_images_quality_row,
            textvariable=self.pdf_to_images_jpeg_quality_var,
            values=[str(q) for q in pdf_to_images_engine.JPEG_QUALITY_CHOICES],
            state="normal", width=8,
        )
        self.pdf_to_images_quality_combo.pack(side="left")
        tk.Label(
            self.pdf_to_images_quality_row, text="(1\u2013100)",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left", padx=(6, 0))

        # Output folder card
        folder_inner = make_card(pady_inner=16)
        self.pdf_to_images_folder_btn = ttk.Button(
            folder_inner, text="Choose Output Folder",
            style="Secondary.TButton",
            command=self._on_pdf_to_images_choose_folder_clicked,
        )
        self.pdf_to_images_folder_btn.pack(side="left")
        self.pdf_to_images_folder_label = tk.Label(
            folder_inner, text="No output folder selected.",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        self.pdf_to_images_folder_label.pack(side="left", padx=(16, 0))

        # Live summary + validation message.
        self.pdf_to_images_feedback_var = tk.StringVar(value="")
        self.pdf_to_images_feedback_label = tk.Label(
            outer, textvariable=self.pdf_to_images_feedback_var,
            font=("Segoe UI", 10), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            justify="left", anchor="w",
        )
        self.pdf_to_images_feedback_label.pack(fill="x", pady=(0, 4))

        self.pdf_to_images_error_var = tk.StringVar(value="")
        self.pdf_to_images_error_label = tk.Label(
            outer, textvariable=self.pdf_to_images_error_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color("#c0392b"),
            justify="left", anchor="w", wraplength=520,
        )
        self.pdf_to_images_error_label.pack(fill="x", pady=(0, 10))

        # Action
        action_wrapper = tk.Frame(outer, bg=self._color(COLOR_BG))
        action_wrapper.pack(fill="x", pady=(0, 16))
        self.pdf_to_images_button = ttk.Button(
            action_wrapper, text="CONVERT TO IMAGES", style="Primary.TButton",
            command=self._on_pdf_to_images_execute_clicked, state="disabled",
        )
        self.pdf_to_images_button.pack(fill="x", ipady=4)

        # Status
        status_frame = tk.Frame(outer, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")
        self.pdf_to_images_status_label = tk.Label(
            status_frame, textvariable=self.pdf_to_images_status_var,
            font=("Segoe UI", 9), bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.pdf_to_images_status_label.pack(fill="x", pady=(0, 6))
        self.pdf_to_images_progress_bar = ttk.Progressbar(
            status_frame, style="App.Horizontal.TProgressbar",
            orient="horizontal", mode="determinate", value=0,
        )
        self.pdf_to_images_progress_bar.pack(fill="x")

        for var in (
            self.pdf_to_images_selection_var, self.pdf_to_images_format_var,
            self.pdf_to_images_dpi_var, self.pdf_to_images_jpeg_quality_var,
        ):
            var.trace_add("write", self._on_pdf_to_images_option_changed)

        self._update_pdf_to_images_mode_controls()
        self._update_pdf_to_images_format_controls()
        self._update_pdf_to_images_feedback()

    def _on_pdf_to_images_option_changed(self, *_args) -> None:
        self._update_pdf_to_images_feedback()

    def _update_pdf_to_images_mode_controls(self) -> None:
        """Only the range entry is interactive in "Selected pages" mode
        -- mirrors _update_watermark_mode_controls()/
        _update_page_numbers_mode_controls().
        """
        all_pages = self.pdf_to_images_all_pages_var.get()
        self.pdf_to_images_selection_entry.configure(
            state="disabled" if all_pages else "normal"
        )
        self._update_pdf_to_images_feedback()

    def _update_pdf_to_images_format_controls(self) -> None:
        """JPEG quality is only meaningful for JPEG output -- disabled
        for PNG rather than hidden, so the workspace's layout doesn't
        jump around when switching formats (same reasoning Watermark's
        Custom-color row uses for its always-present swatch/Choose
        button).
        """
        is_jpeg = self.pdf_to_images_format_var.get() == "jpeg"
        self.pdf_to_images_quality_combo.configure(
            state="normal" if is_jpeg else "disabled"
        )
        self._update_pdf_to_images_feedback()

    def _sync_pdf_to_images_preview_items(self, page_count: int) -> None:
        """Rebuilds the preview grid's cards only when the page count
        it currently reflects has actually changed (a new/different
        source PDF) -- see _pdf_to_images_preview_page_count's own
        comment for why this check exists.
        """
        if self._pdf_to_images_preview_page_count == page_count:
            return
        self._pdf_to_images_preview_page_count = page_count
        self.pdf_to_images_preview_grid.set_items([
            thumbnail_preview.PreviewItem(
                item_id=page_index, label=f"Page {page_index + 1}",
                thumb_key=page_index,
            )
            for page_index in range(page_count)
        ])

    def _pdf_to_images_thumbnail_loader(self, item: "thumbnail_preview.PreviewItem") -> bytes:
        """Runs on PreviewGrid's own background thread -- must not
        touch any tkinter widget. Only ever reads self.pdf_to_images_
        source.path.
        """
        source = self.pdf_to_images_source
        if source is None:
            raise ValueError("no source selected")
        size = self.pdf_to_images_preview_grid.thumb_size
        cache_key = ("pdf_to_images", str(source.path), source.size, item.thumb_key, size)
        cached = self._shared_thumbnail_cache.get(cache_key)
        if cached is not None:
            return cached
        data = pdf_worker.submit(
            thumbnail_preview.render_pdf_page_thumbnail, source.path, item.thumb_key, size,
        ).result()
        self._shared_thumbnail_cache.put(cache_key, data)
        return data

    @staticmethod
    def _format_page_sequence(indices: List[int]) -> str:
        """Formats 0-based page indices as the existing 1-based range
        syntax, PRESERVING the given order and any duplicates exactly
        (per resolve_pages_to_render()'s own documented typed-order
        semantics). Only runs of 3+ strictly ascending consecutive pages
        are compressed to "a-b"; everything else is listed page by page,
        so this never reorders or deduplicates what the person typed.
        """
        parts: List[str] = []
        i = 0
        while i < len(indices):
            j = i
            while j + 1 < len(indices) and indices[j + 1] == indices[j] + 1:
                j += 1
            if j - i + 1 >= 3:
                parts.append(f"{indices[i] + 1}-{indices[j] + 1}")
            else:
                parts.extend(str(n + 1) for n in indices[i:j + 1])
            i = j + 1
        return ",".join(parts)

    def _on_pdf_to_images_thumbnail_clicked(self, page_index: int) -> None:
        """Toggles `page_index` in/out of the page-range text that
        remains authoritative for this tool -- see this workspace's own
        preview-card comment for why the grid never maintains a second,
        competing selection.

        Preserves the established selection semantics rather than
        inventing new ones: the current text is parsed with the SAME
        resolve_pages_to_render(), keeping the person's typed order and
        duplicates (that order IS the render order); toggling a page ON
        appends it at the end, toggling it OFF removes every occurrence.
        Clicking while in "All pages" mode starts a new "Selected pages"
        selection containing just that page, rather than silently doing
        nothing.

        The grid has already marked the card selected by the time this
        callback runs, so every path -- including the early returns --
        finishes by re-deriving the highlight from the authoritative
        text (via _update_pdf_to_images_feedback()) so the two can never
        disagree.
        """
        source = self.pdf_to_images_source
        if self._any_operation_in_progress() or source is None:
            self._update_pdf_to_images_feedback()
            return
        page_count = source.page_count or 0

        if self.pdf_to_images_all_pages_var.get():
            self.pdf_to_images_all_pages_var.set(False)
            self._update_pdf_to_images_mode_controls()
            self.pdf_to_images_selection_var.set(str(page_index + 1))
            self._update_pdf_to_images_feedback()
            return

        text = self.pdf_to_images_selection_var.get()
        try:
            current = (
                pdf_to_images_engine.resolve_pages_to_render(text, page_count)
                if text.strip() else []
            )
        except split_engine.PageRangeError:
            current = []

        if page_index in current:
            current = [i for i in current if i != page_index]
        else:
            current = current + [page_index]

        self.pdf_to_images_selection_var.set(self._format_page_sequence(current))
        self._update_pdf_to_images_feedback()

    def _update_pdf_to_images_feedback(self) -> None:
        """The single place that keeps the pages/options summary, the
        validation error message, and the CONVERT TO IMAGES button's
        enabled state all in sync with the current configuration --
        driven purely by pdf_to_images_engine's pure validation
        functions (no rendering, no file I/O), so bad input is caught
        before any worker starts.
        """
        self.pdf_to_images_error_var.set("")

        if self.pdf_to_images_source is None:
            if self._pdf_to_images_preview_page_count is not None:
                self.pdf_to_images_preview_grid.set_items([])
                self._pdf_to_images_preview_page_count = None
            self.pdf_to_images_feedback_var.set("Select a PDF file first.")
            self.pdf_to_images_button.configure(state="disabled")
            return

        page_count = self.pdf_to_images_source.page_count or 0
        self._sync_pdf_to_images_preview_items(page_count)

        if self.pdf_to_images_all_pages_var.get():
            pages_summary = f"Pages: All ({page_count})"
            self.pdf_to_images_preview_grid.set_selected_ids(range(page_count))
        else:
            text = self.pdf_to_images_selection_var.get()
            if not text.strip():
                self.pdf_to_images_preview_grid.set_selected_ids(())
                self.pdf_to_images_feedback_var.set("Enter pages to convert.")
                self.pdf_to_images_button.configure(state="disabled")
                return
            try:
                indices = pdf_to_images_engine.resolve_pages_to_render(
                    text, page_count,
                )
            except split_engine.PageRangeError as exc:
                self.pdf_to_images_preview_grid.set_selected_ids(())
                self.pdf_to_images_error_var.set(str(exc))
                self.pdf_to_images_feedback_var.set(f"Pages: {text.strip()}")
                self.pdf_to_images_button.configure(state="disabled")
                return
            pages_summary = f"Pages: {text.strip()} ({len(indices)} image(s))"
            self.pdf_to_images_preview_grid.set_selected_ids(indices)

        try:
            image_format = pdf_to_images_engine.validate_format(
                self.pdf_to_images_format_var.get()
            )
            pdf_to_images_engine.validate_dpi(self.pdf_to_images_dpi_var.get())
            if image_format == "jpeg":
                pdf_to_images_engine.validate_jpeg_quality(
                    self.pdf_to_images_jpeg_quality_var.get()
                )
        except pdf_to_images_engine.ImageOptionsError as exc:
            self.pdf_to_images_error_var.set(str(exc))
            self.pdf_to_images_feedback_var.set(pages_summary)
            self.pdf_to_images_button.configure(state="disabled")
            return

        if self.pdf_to_images_output_dir is None:
            self.pdf_to_images_feedback_var.set(
                f"{pages_summary} -- choose an output folder."
            )
            self.pdf_to_images_button.configure(state="disabled")
            return

        self.pdf_to_images_feedback_var.set(
            f"{pages_summary} -- ready to convert."
        )
        self.pdf_to_images_button.configure(
            state="disabled" if self._any_operation_in_progress() else "normal"
        )

    def _update_pdf_to_images_controls_state(self) -> None:
        """The single place that restores PDF -> Images' own controls
        to their correct enabled state once no operation is running --
        mirrors _update_watermark_controls_state().
        """
        self.pdf_to_images_select_btn.configure(state="normal")
        self.pdf_to_images_all_pages_radio.configure(state="normal")
        self.pdf_to_images_selected_pages_radio.configure(state="normal")
        for radio in self.pdf_to_images_format_radios.values():
            radio.configure(state="normal")
        self.pdf_to_images_dpi_combo.configure(state="normal")
        self.pdf_to_images_folder_btn.configure(state="normal")
        self._update_pdf_to_images_mode_controls()
        self._update_pdf_to_images_format_controls()
        self._update_pdf_to_images_feedback()

    def _update_pdf_to_images_source_label(self) -> None:
        if self.pdf_to_images_source is None:
            self.pdf_to_images_source_label.configure(text="No file selected.")
        else:
            self.pdf_to_images_source_label.configure(
                text=(
                    f"{self.pdf_to_images_source.name}  \u2014  "
                    f"{self.pdf_to_images_source.page_count_display}, "
                    f"{self.pdf_to_images_source.size_display}"
                )
            )

    def _update_pdf_to_images_folder_label(self) -> None:
        if self.pdf_to_images_output_dir is None:
            self.pdf_to_images_folder_label.configure(
                text="No output folder selected."
            )
        else:
            self.pdf_to_images_folder_label.configure(
                text=str(self.pdf_to_images_output_dir)
            )

    def _build_image_compress_workspace(self, parent: tk.Widget) -> None:
        self.image_compress_paths: List[Path] = []
        self.image_compress_folder: Optional[Path] = None
        self.image_compress_view = view = tk.Frame(parent, bg=self._color(COLOR_BG))
        tool = tool_registry.IMAGE_COMPRESS
        tk.Label(
            view, text=tool.name.upper(), font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        tk.Label(
            view, text=tool.description, bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(anchor="w", pady=(2, 18))

        actions = tk.Frame(view, bg=self._color(COLOR_BG))
        actions.pack(fill="x", pady=(0, 8))
        self.image_compress_add_btn = ttk.Button(
            actions, text="Add Images", style="Secondary.TButton", command=self._add_compress_images,
        )
        self.image_compress_add_btn.pack(side="left")
        self.image_compress_remove_btn = ttk.Button(
            actions, text="Remove Selected", style="Secondary.TButton", command=self._remove_compress_images,
        )
        self.image_compress_remove_btn.pack(side="left", padx=8)

        file_list = tk.Frame(view, bg=self._color(COLOR_CARD))
        file_list.pack(fill="x", pady=(0, 16))
        scrollbar = ttk.Scrollbar(file_list, orient="vertical")
        scrollbar.pack(side="right", fill="y")
        self.image_compress_list = tk.Listbox(
            file_list, height=7, font=("Segoe UI", 10), selectmode="extended", exportselection=False,
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY), yscrollcommand=scrollbar.set,
        )
        self.image_compress_list.pack(fill="x", expand=True)
        self.image_compress_list.bind("<<ListboxSelect>>", lambda _event: self._update_image_compress_controls())
        scrollbar.configure(command=self.image_compress_list.yview)

        tk.Label(
            view, text=image_compress_engine.QUALITY_LABEL, bg=self._color(COLOR_BG),
            fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w")
        self.image_compress_quality = ttk.Combobox(view, values=image_compress_engine.QUALITY_CHOICES, width=8)
        self.image_compress_quality.set(image_compress_engine.DEFAULT_QUALITY)
        self.image_compress_quality.pack(anchor="w", pady=(4, 12))
        self.image_compress_folder_btn = ttk.Button(
            view, text="Choose Output Folder", style="Secondary.TButton", command=self._choose_image_compress_folder,
        )
        self.image_compress_folder_btn.pack(anchor="w")
        self.image_compress_folder_label = tk.Label(
            view, text="No output folder selected.", bg=self._color(COLOR_BG), fg=self._color(COLOR_TEXT_MUTED),
            wraplength=560, justify="left",
        )
        self.image_compress_folder_label.pack(anchor="w", pady=(4, 12))
        self.image_compress_run_btn = ttk.Button(
            view, text="Compress Images", style="Primary.TButton", command=self._run_image_compress,
        )
        self.image_compress_run_btn.pack(anchor="w")
        self.image_compress_status = tk.StringVar(value="Select images to get started.")
        tk.Label(
            view, textvariable=self.image_compress_status, bg=self._color(COLOR_BG),
            fg=self._color(COLOR_TEXT_MUTED), wraplength=560, justify="left",
        ).pack(anchor="w", pady=(10, 0))
        self._update_image_compress_controls()

    def _update_image_compress_controls(self) -> None:
        ready = not self._any_operation_in_progress()
        state = "normal" if ready else "disabled"
        for widget in (self.image_compress_add_btn, self.image_compress_folder_btn,
                       self.image_compress_quality, self.image_compress_list):
            widget.configure(state=state)
        self.image_compress_remove_btn.configure(
            state="normal" if ready and self.image_compress_list.curselection() else "disabled",
        )
        self.image_compress_run_btn.configure(state="normal" if ready and self.image_compress_paths else "disabled")

    def _add_compress_images(self) -> None:
        pattern = " ".join(f"*{extension}" for extension in image_compress_engine.FORMATS)
        paths = file_manager.select_image_files(self.root, pattern=pattern)
        for path in paths:
            path = path.resolve()
            if path not in self.image_compress_paths:
                self.image_compress_paths.append(path)
                self.image_compress_list.insert("end", path.name)
        if paths:
            self.image_compress_status.set(f"{len(self.image_compress_paths)} images selected.")
        self._update_image_compress_controls()

    def _remove_compress_images(self) -> None:
        for index in reversed(self.image_compress_list.curselection()):
            del self.image_compress_paths[index]
            self.image_compress_list.delete(index)
        self.image_compress_status.set(f"{len(self.image_compress_paths)} images selected.")
        self._update_image_compress_controls()

    def _choose_image_compress_folder(self) -> None:
        folder = file_manager.select_output_folder(self.root)
        if folder is not None:
            self.image_compress_folder = folder
            self.image_compress_folder_label.configure(text=str(folder))

    def _run_image_compress(self) -> None:
        if self._any_operation_in_progress() or not self.image_compress_paths:
            return
        if self.image_compress_folder is None:
            self._choose_image_compress_folder()
        if self.image_compress_folder is None:
            return

        self.image_compress_in_progress = True
        self._set_controls_enabled(False)
        self.image_compress_status.set("Compressing images…")
        future = pdf_worker.submit(
            image_compress_engine.compress_images, self.image_compress_paths.copy(),
            self.image_compress_folder, self.image_compress_quality.get(),
        )

        def finish() -> None:
            if not future.done():
                self.root.after(80, finish)
                return
            self.image_compress_in_progress = False
            self._set_controls_enabled(True)
            try:
                result = future.result()
            except (pdf_engine.PDFEngineError, OSError) as exc:
                self.image_compress_status.set(str(exc))
                return
            messages = []
            if result["paths"]:
                before, after = map(models.format_file_size, result["sizes"])
                messages.append(f"Saved {len(result['paths'])} files. {before} → {after}")
            self.image_compress_status.set("\n".join(messages + result["notices"] + result["errors"]))

        self.root.after(80, finish)

    def _select_tool(self, tool_id: str) -> None:
        """Switches the workspace to show the given tool. Unknown tool
        ids are a safe no-op -- selecting a tool that doesn't exist
        (e.g. a stale id) must never crash or blank the workspace.
        """
        tool = tool_registry.get_tool(tool_id)
        if tool is None:
            return

        self.current_tool_id = tool_id

        self.merge_compress_view.pack_forget()
        self.split_view.pack_forget()
        self.remove_pages_view.pack_forget()
        self.extract_view.pack_forget()
        self.organize_view.pack_forget()
        self.rotate_view.pack_forget()
        self.protect_view.pack_forget()
        self.unlock_view.pack_forget()
        self.page_numbers_view.pack_forget()
        self.watermark_view.pack_forget()
        self.images_to_pdf_view.pack_forget()
        self.pdf_to_images_view.pack_forget()
        self.image_compress_view.pack_forget()
        self.coming_soon_view.pack_forget()

        if tool_id == "merge_compress":
            self.merge_compress_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "split":
            self.split_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "remove_pages":
            self.remove_pages_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "extract_pages":
            self.extract_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "organize_pages":
            self.organize_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "rotate":
            self.rotate_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "protect":
            self.protect_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "unlock":
            self.unlock_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "page_numbers":
            self.page_numbers_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "watermark":
            self.watermark_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "images_to_pdf":
            self.images_to_pdf_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "pdf_to_images":
            self.pdf_to_images_view.pack(fill="both", expand=True, padx=28, pady=24)
        elif tool_id == "image_compress":
            self.image_compress_view.pack(fill="both", expand=True, padx=28, pady=24)
        else:
            # Covers every coming_soon tool, and defensively covers a
            # future "available" tool that doesn't have its own
            # dedicated view wired up yet -- falling back to the
            # coming-soon placeholder is safer than showing a blank
            # workspace.
            self._update_coming_soon_view(tool)
            self.coming_soon_view.pack(fill="both", expand=True, padx=28, pady=24)

        self._refresh_tool_nav_highlight()

    def _refresh_tool_nav_highlight(self) -> None:
        """Rebuilds the sidebar so the currently-selected tool is
        visually highlighted. Simpler and less error-prone than trying
        to update colors on a variable number of already-built label
        widgets in place, and this sidebar is small/cheap to rebuild.
        """
        for row in self.tool_nav_buttons.values():
            row.destroy()
        self.tool_nav_buttons.clear()
        for tool in tool_registry.get_all_tools():
            self._build_tool_nav_button(self._nav_frame, tool)

    def _build_header(self, parent: tk.Widget) -> None:
        header = tk.Frame(parent, bg=self._color(COLOR_BG))
        header.pack(fill="x", pady=(0, 18))

        title = tk.Label(
            header,
            text=APP_NAME.upper(),
            font=("Segoe UI", 19, "bold"),
            bg=self._color(COLOR_BG),
            fg=self._color(COLOR_TEXT_PRIMARY),
        )
        title.pack(anchor="w")

        subtitle = tk.Label(
            header,
            text="Merge and compress PDF files locally -- no upload, no account.",
            font=("Segoe UI", 10),
            bg=self._color(COLOR_BG),
            fg=self._color(COLOR_TEXT_SECONDARY),
        )
        subtitle.pack(anchor="w", pady=(2, 0))

    def _build_dropzone(self, parent: tk.Widget) -> None:
        # The bordered frame is the intended drag-and-drop target, but
        # OS-level drag-and-drop registration is not implemented yet (see
        # module docstring) -- only the "Select PDF Files" button below
        # is functional in this phase.
        wrapper = tk.Frame(
            parent,
            bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_DROPZONE_BORDER),
            highlightthickness=2,
            bd=0,
        )
        wrapper.pack(fill="x", pady=(0, 16))

        inner = tk.Frame(wrapper, bg=self._color(COLOR_CARD))
        inner.pack(fill="both", expand=True, padx=20, pady=28)

        drop_label = tk.Label(
            inner,
            text="Choose your source PDFs",
            font=("Segoe UI", 12),
            bg=self._color(COLOR_CARD),
            fg=self._color(COLOR_TEXT_SECONDARY),
        )
        drop_label.pack()

        reorder_hint = tk.Label(
            inner,
            text="Drag file rows to reorder",
            font=("Segoe UI", 9, "bold"),
            bg=self._color(COLOR_CARD),
            fg=self._color(COLOR_TEXT_MUTED),
        )
        reorder_hint.pack(pady=(10, 10))

        self.select_files_btn = ttk.Button(
            inner,
            text="Select PDF Files",
            style="Primary.TButton",
            command=self._on_select_files_clicked,
        )
        self.select_files_btn.pack()

    def _build_file_list(self, parent: tk.Widget) -> None:
        card = tk.Frame(
            parent,
            bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER),
            highlightthickness=1,
            bd=0,
        )
        card.pack(fill="both", expand=True, pady=(0, 12))

        # Column header row. Real per-file rows (added below it in
        # _render_file_list) follow this same column layout.
        header_row = tk.Frame(card, bg=self._color(COLOR_CARD))
        header_row.pack(fill="x", padx=16, pady=(14, 6))

        tk.Label(
            header_row, text="#", font=("Segoe UI", 9, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED), width=3, anchor="w",
        ).pack(side="left")
        tk.Label(
            header_row, text="FILENAME", font=("Segoe UI", 9, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED), anchor="w",
        ).pack(side="left", fill="x", expand=True)
        tk.Label(
            header_row, text="SIZE", font=("Segoe UI", 9, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED), width=10, anchor="w",
        ).pack(side="left")
        tk.Label(
            header_row, text="PAGES", font=("Segoe UI", 9, "bold"),
            bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_MUTED), width=8, anchor="w",
        ).pack(side="left")
        tk.Label(
            header_row, text="", font=("Segoe UI", 9, "bold"),
            bg=self._color(COLOR_CARD), width=16,
        ).pack(side="left")

        separator = tk.Frame(card, bg=self._color(COLOR_BORDER), height=1)
        separator.pack(fill="x", padx=16)

        # Rows are rendered into this container by _render_file_list().
        # It shows the empty-state message when self.state.files is empty,
        # and one row per PDFFile otherwise.
        self.file_list_container = tk.Frame(card, bg=self._color(COLOR_CARD))
        self.file_list_container.pack(fill="both", expand=True, padx=16, pady=8)
        self._file_drag = FileRowDrag(
            self.file_list_container,
            can_reorder=lambda: not self._any_operation_in_progress(),
            commit=self._reorder_files,
            colors=lambda: (self._color("#eef2ff"), self._color(COLOR_ACCENT)),
        )

        self.empty_state_label = tk.Label(
            self.file_list_container,
            text="No PDF files added yet.\nUse Select PDF Files to add documents.",
            font=("Segoe UI", 10),
            bg=self._color(COLOR_CARD),
            fg=self._color(COLOR_TEXT_MUTED),
            justify="center",
        )
        self.empty_state_label.pack(expand=True, pady=40)

    def _build_summary_bar(self, parent: tk.Widget) -> None:
        summary = tk.Frame(parent, bg=self._color(COLOR_BG))
        summary.pack(fill="x", pady=(0, 12))

        for var in (self.files_count_var, self.pages_count_var, self.size_var):
            tk.Label(
                summary,
                textvariable=var,
                font=("Segoe UI", 10, "bold"),
                bg=self._color(COLOR_BG),
                fg=self._color(COLOR_TEXT_PRIMARY),
            ).pack(side="left", padx=(0, 24))

    def _build_list_actions(self, parent: tk.Widget) -> None:
        actions = tk.Frame(parent, bg=self._color(COLOR_BG))
        actions.pack(fill="x", pady=(0, 20))

        # Both start disabled (empty list) and are enabled by
        # _update_button_states() once at least one file is imported.
        # Add More is fully functional (Phase 4); Clear All's click
        # handler is still a stub -- real clearing is Phase 5.
        self.add_more_btn = ttk.Button(
            actions,
            text="Add More",
            style="Secondary.TButton",
            command=self._on_add_more_clicked,
            state="disabled",
        )
        self.add_more_btn.pack(side="left", padx=(0, 10))

        self.clear_all_btn = ttk.Button(
            actions,
            text="Clear All",
            style="Secondary.TButton",
            command=self._on_clear_all_clicked,
            state="disabled",
        )
        self.clear_all_btn.pack(side="left")

    def _build_compression_controls(self, parent: tk.Widget) -> None:
        card = tk.Frame(
            parent,
            bg=self._color(COLOR_CARD),
            highlightbackground=self._color(COLOR_BORDER),
            highlightthickness=1,
            bd=0,
        )
        card.pack(fill="x", pady=(0, 20))

        inner = tk.Frame(card, bg=self._color(COLOR_CARD))
        inner.pack(fill="x", padx=18, pady=14)

        tk.Label(
            inner,
            text="Compression Level",
            font=("Segoe UI", 11, "bold"),
            bg=self._color(COLOR_CARD),
            fg=self._color(COLOR_TEXT_PRIMARY),
        ).pack(anchor="w", pady=(0, 8))

        options_row = tk.Frame(inner, bg=self._color(COLOR_CARD))
        options_row.pack(fill="x")

        levels = [
            ("low", "Low"),
            ("recommended", "Recommended"),
            ("maximum", "Maximum"),
        ]
        for value, label in levels:
            ttk.Radiobutton(
                options_row,
                text=label,
                value=value,
                variable=self.compression_var,
                style="Compression.TRadiobutton",
            ).pack(side="left", padx=(0, 24))

    def _build_action_buttons(self, parent: tk.Widget) -> None:
        wrapper = tk.Frame(parent, bg=self._color(COLOR_BG))
        wrapper.pack(fill="x", pady=(0, 16))

        # Three independent buttons -- merging and compression are
        # separate operations (Phase 6 correction). Enabled state depends
        # on file count via _update_button_states():
        #   0 files -> all three disabled
        #   1 file  -> only Compress Only enabled (merging one file is
        #              meaningless)
        #   2+      -> all three enabled
        self.merge_only_btn = ttk.Button(
            wrapper,
            text="MERGE ONLY",
            style="ActionSecondary.TButton",
            command=self._on_merge_only_clicked,
            state="disabled",
        )
        self.merge_only_btn.pack(side="left", fill="x", expand=True, padx=(0, 8), ipady=4)

        # Click handler is still a stub -- real compression wiring is
        # Phase 8. Present and correctly enabled/disabled now per the
        # Phase 6 architecture requirement.
        self.compress_only_btn = ttk.Button(
            wrapper,
            text="COMPRESS ONLY",
            style="ActionSecondary.TButton",
            command=self._on_compress_only_clicked,
            state="disabled",
        )
        self.compress_only_btn.pack(side="left", fill="x", expand=True, padx=(0, 8), ipady=4)

        # Click handler is still a stub -- real merge_and_compress()
        # wiring is Phase 8.
        self.merge_compress_btn = ttk.Button(
            wrapper,
            text="MERGE + COMPRESS",
            style="Primary.TButton",
            command=self._on_merge_compress_clicked,
            state="disabled",
        )
        self.merge_compress_btn.pack(side="left", fill="x", expand=True, ipady=4)

    def _build_status_area(self, parent: tk.Widget) -> None:
        status_frame = tk.Frame(parent, bg=self._color(COLOR_BG))
        status_frame.pack(fill="x")

        self.status_label = tk.Label(
            status_frame,
            textvariable=self.status_var,
            font=("Segoe UI", 9),
            bg=self._color(COLOR_BG),
            fg=self._color(COLOR_TEXT_SECONDARY),
            anchor="w",
        )
        self.status_label.pack(fill="x", pady=(0, 6))

        # Determinate progress bar at 0. Real progress reporting (and the
        # decision between determinate/indeterminate per-operation) is
        # implemented in Phase 9 alongside the worker-thread wiring.
        self.progress_bar = ttk.Progressbar(
            status_frame,
            style="App.Horizontal.TProgressbar",
            orient="horizontal",
            mode="determinate",
            value=0,
        )
        self.progress_bar.pack(fill="x")

    # ------------------------------------------------------------------
    # File import (Phase 4)
    # ------------------------------------------------------------------

    def _any_operation_in_progress(self) -> bool:
        """True if import, merge, compress, merge+compress, a Split PDF
        operation, or a Remove Pages operation is currently running on a
        background thread. Used as a defense-in-depth guard in every
        click handler below -- the corresponding buttons are already
        disabled while an operation runs (see _set_controls_enabled), so
        this mainly protects against a stray double-click/Enter-key
        re-trigger or a direct programmatic call (as in tests) rather
        than something reachable through normal use.

        This is the single predicate every part of the UI (action
        buttons, per-row file-list controls, Clear All, Split PDF's own
        controls, Remove Pages' own controls -- Phase 14, Extract
        Pages' own controls -- Phase 15, Organize Pages' own controls
        -- Phase 16, Rotate Pages' own controls -- Phase 17, Protect
        PDF's own controls -- Phase 18, Unlock PDF's own controls --
        Phase 19, Add Page Numbers' own controls -- Phase 20, Add
        Watermark's own controls -- Phase 21, Images -> PDF's own
        controls -- Phase 22, and PDF -> Images' own controls -- Phase
        23)
        agrees on for "is anything running right now" across all
        tool workspaces. This controls when users can start another
        operation. The shared PDF worker serializes PyMuPDF access,
        including thumbnail renders.
        """
        return (
            self._import_in_progress
            or self._merge_in_progress
            or self._compress_in_progress
            or self._mergecompress_in_progress
            or self._split_import_in_progress
            or self.split_in_progress
            or self._remove_pages_import_in_progress
            or self.remove_pages_in_progress
            or self._extract_import_in_progress
            or self.extract_in_progress
            or self._organize_import_in_progress
            or self.organize_in_progress
            or self._rotate_import_in_progress
            or self.rotate_in_progress
            or self._protect_import_in_progress
            or self.protect_in_progress
            or self._unlock_import_in_progress
            or self.unlock_in_progress
            or self._page_numbers_import_in_progress
            or self.page_numbers_in_progress
            or self._watermark_import_in_progress
            or self.watermark_in_progress
            or self._images_to_pdf_import_in_progress
            or self.images_to_pdf_in_progress
            or self._pdf_to_images_import_in_progress
            or self.pdf_to_images_in_progress
            or self.image_compress_in_progress
        )

    def _assert_main_thread(self) -> None:
        """Defensive invariant: raises if called from any thread other
        than the one that created the Tk root.

        Every method that touches a tkinter widget must run on the main
        thread. Structurally, that's already guaranteed here -- worker
        threads (_import_worker, _merge_worker, _compress_single_worker,
        _compress_batch_worker, _merge_compress_worker) only ever call
        pdf_engine/file_manager functions and put plain dicts on a
        thread-safe queue.Queue; they never call a _apply_*_result or
        _poll_*_queue method directly, and those are the only methods
        that update widgets after a background operation. This assertion
        makes that invariant self-enforcing: if a future change
        accidentally has a worker call one of those methods directly
        instead of going through the queue, this fails loudly and
        immediately in testing rather than silently corrupting widget
        state or crashing unpredictably later.
        """
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError(
                "UI state was touched from a non-main thread. All widget "
                "updates must happen on the main thread via the "
                "queue + root.after() pattern."
            )

    def _on_select_files_clicked(self) -> None:
        self._open_picker_and_import()

    def _on_add_more_clicked(self) -> None:
        self._open_picker_and_import()

    def _open_picker_and_import(self) -> None:
        if self._any_operation_in_progress():
            # Buttons are disabled during any operation, so this is only
            # a safety net against, e.g., a stray Enter-key re-trigger.
            return

        paths = file_manager.select_pdf_files(parent=self.root)
        if not paths:
            # Cancelling the dialog is a normal outcome, not an error.
            self.status_var.set("Status: Ready")
            return

        self._start_import(paths)

    def _start_import(self, paths: List[Path]) -> None:
        self._import_in_progress = True
        self._set_controls_enabled(False)

        count = len(paths)
        self.status_var.set(
            f"Status: Validating {count} file{'s' if count != 1 else ''}..."
        )
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start(12)

        existing_paths = {f.path.resolve() for f in self.state.files}

        pdf_worker.submit(self._import_worker, paths, existing_paths)

        self.root.after(80, self._poll_import_queue)

    def _import_worker(
        self,
        paths: List[Path],
        existing_paths: Set[Path],
    ) -> None:
        """Runs on a background thread. Must not touch any tkinter widget
        -- only pdf_engine (pure/file-system work) and the thread-safe
        queue are used here.

        Phase 10: wraps prepare_import() in a top-level try/except as
        defense in depth. prepare_import() already catches every
        per-file failure internally (see its own docstring), but if a
        future change ever introduces a bug that lets something escape
        anyway, this is what stands between that and a permanently
        hung "Validating..." state: without it, an uncaught exception
        here would never reach the queue, _poll_import_queue would spin
        forever waiting for an item that never arrives, and
        _import_in_progress would stay True forever -- freezing the
        import-related buttons for the rest of the session.
        """
        try:
            results = prepare_import(paths, existing_paths)
        except Exception:
            results = {
                "added": [],
                "skipped_duplicates": [],
                "errors": [
                    (Path(str(p)), "An unexpected error occurred while importing this file.")
                    for p in paths
                ],
            }
        self._import_queue.put(results)

    def _poll_import_queue(self) -> None:
        try:
            results = self._import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_import_queue)
            return

        self._apply_import_results(results)

    def _apply_import_results(self, results: dict) -> None:
        self._assert_main_thread()
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate", value=0)

        added: List[models.PDFFile] = results["added"]
        skipped_duplicates: List[Path] = results["skipped_duplicates"]
        errors: List[Tuple[Path, str]] = results["errors"]

        for pdf_file in added:
            self.state.files.append(pdf_file)

        self._render_file_list()
        self._update_summary()

        self._import_in_progress = False
        self._update_button_states()  # also restores select/add-more state
        # Bug fix: import shares the single app-wide busy lock with
        # Split PDF and Remove Pages (_set_controls_enabled(False) at the
        # start of _start_import() disables their controls too), so
        # completion must restore both as well -- otherwise they stay
        # disabled until an operation of their own happens to run.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

        self.status_var.set(f"Status: {self._summarize_import(added, skipped_duplicates, errors)}")

        if errors:
            self._show_import_errors(errors)

    @staticmethod
    def _summarize_import(
        added: List[models.PDFFile],
        skipped_duplicates: List[Path],
        errors: List[Tuple[Path, str]],
    ) -> str:
        parts = []
        if added:
            parts.append(f"Added {len(added)} file{'s' if len(added) != 1 else ''}.")
        if skipped_duplicates:
            n = len(skipped_duplicates)
            parts.append(f"Skipped {n} duplicate{'s' if n != 1 else ''}.")
        if errors:
            n = len(errors)
            parts.append(f"{n} file{'s' if n != 1 else ''} could not be added.")
        if not parts:
            parts.append("No files added.")
        return " ".join(parts)

    def _show_import_errors(self, errors: List[Tuple[Path, str]]) -> None:
        # Native messagebox, not a raw traceback -- each line is the
        # human-readable message pdf_engine already produced (e.g.
        # "'x.pdf' is password-protected and cannot be processed.").
        lines = [f"- {reason}" for _path, reason in errors[:10]]
        if len(errors) > 10:
            lines.append(f"...and {len(errors) - 10} more.")
        messagebox.showwarning(
            title="Some files could not be added",
            message="\n".join(lines),
            parent=self.root,
        )

    # ------------------------------------------------------------------
    # File list rendering / summary / button state
    # ------------------------------------------------------------------

    def _render_file_list(self) -> None:
        self._file_drag.reset()
        for child in self.file_list_container.winfo_children():
            child.destroy()

        if not self.state.files:
            self.empty_state_label = tk.Label(
                self.file_list_container,
                text="No PDF files added yet.\nUse Select PDF Files to add documents.",
                font=("Segoe UI", 10),
                bg=self._color(COLOR_CARD),
                fg=self._color(COLOR_TEXT_MUTED),
                justify="center",
            )
            self.empty_state_label.pack(expand=True, pady=40)
            return

        # NOTE (known limitation): this container does not scroll. With a
        # large number of files, rows below the card's visible area will
        # be clipped. Preserving merge order is unaffected -- this is a
        # display-only limitation. Scrolling is reasonable to add in
        # Phase 12 (UI polish) rather than here.
        for index, pdf_file in enumerate(self.state.files, start=1):
            self._build_file_row(self.file_list_container, index, pdf_file)

    def _build_file_row(
        self,
        parent: tk.Widget,
        index: int,
        pdf_file: models.PDFFile,
    ) -> None:
        is_first = index == 1
        is_last = index == len(self.state.files)
        # Phase 9: while any long-running operation is in progress, every
        # file-list mutation control is disabled -- not because the
        # running operation would actually read live state.files (it
        # always works from the plain-Path snapshot captured before it
        # started; see _on_merge_only_clicked/_on_compress_only_clicked/
        # _on_merge_compress_clicked), but because letting the user edit
        # the displayed list while something is processing a now-stale
        # copy of it is confusing and is exactly what requirement 3/7
        # ask to prevent. The busy flag is the single source of truth
        # for this and is kept in sync by _set_controls_enabled().
        busy = self._any_operation_in_progress()

        row = tk.Frame(parent, bg=self._color(COLOR_CARD))
        row.pack(fill="x", pady=3)

        position = tk.Label(
            row, text=str(index), width=3, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        )
        position.pack(side="left")

        name = tk.Label(
            row, text=pdf_file.name, anchor="w", cursor="fleur" if not busy and len(self.state.files) > 1 else "",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_PRIMARY),
        )
        name.pack(side="left", fill="x", expand=True)
        self._file_drag.add(row, row, position, name)

        tk.Label(
            row, text=pdf_file.size_display, width=10, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")

        tk.Label(
            row, text=pdf_file.page_count_display, width=8, anchor="w",
            font=("Segoe UI", 10), bg=self._color(COLOR_CARD), fg=self._color(COLOR_TEXT_SECONDARY),
        ).pack(side="left")

        # Each control below is bound to `pdf_file` by identity via the
        # `pf=pdf_file` default-argument trick (required in a loop: without
        # it, every row's lambda would close over the same loop variable
        # and all buttons would end up acting on the last file in the
        # list). This is what guarantees Remove/Move act on the correct
        # file even after the list has been reordered and this row's
        # `index` has changed since the button was created.
        up_btn = ttk.Button(
            row, text="\u25b2", style="Secondary.TButton", width=2,
            command=lambda pf=pdf_file: self._on_move_file_up(pf),
            state="disabled" if (is_first or busy) else "normal",
        )
        up_btn.pack(side="left", padx=(6, 0))

        down_btn = ttk.Button(
            row, text="\u25bc", style="Secondary.TButton", width=2,
            command=lambda pf=pdf_file: self._on_move_file_down(pf),
            state="disabled" if (is_last or busy) else "normal",
        )
        down_btn.pack(side="left", padx=(2, 0))

        remove_btn = ttk.Button(
            row, text="Remove", style="Secondary.TButton", width=8,
            command=lambda pf=pdf_file: self._on_remove_file(pf),
            state="disabled" if busy else "normal",
        )
        remove_btn.pack(side="left", padx=(6, 0))

    def _reorder_files(self, source: int, destination: int) -> None:
        if self._any_operation_in_progress():
            return
        file = self.state.files.pop(source)
        self.state.files.insert(destination, file)
        self._render_file_list()
        self.status_var.set(f"Status: Moved '{file.name}' to position {destination + 1}.")

    def _update_summary(self) -> None:
        self.files_count_var.set(f"Files: {self.state.total_files}")
        self.pages_count_var.set(f"Pages: {self.state.total_pages}")
        self.size_var.set(f"Size: {self.state.total_size_display}")

    def _update_button_states(self) -> None:
        has_files = bool(self.state.files)
        count = len(self.state.files)

        self.select_files_btn.configure(state="normal")
        self.add_more_btn.configure(state="normal" if has_files else "disabled")
        self.clear_all_btn.configure(state="normal" if has_files else "disabled")

        # Per the Phase 6 requirement:
        #   0 files -> all three disabled
        #   1 file  -> only Compress Only enabled (merging a single file
        #              is meaningless, so Merge Only and Merge+Compress
        #              stay disabled)
        #   2+      -> all three enabled
        if count == 0:
            merge_only_state = "disabled"
            compress_only_state = "disabled"
            merge_compress_state = "disabled"
        elif count == 1:
            merge_only_state = "disabled"
            compress_only_state = "normal"
            merge_compress_state = "disabled"
        else:
            merge_only_state = "normal"
            compress_only_state = "normal"
            merge_compress_state = "normal"

        self.merge_only_btn.configure(state=merge_only_state)
        self.compress_only_btn.configure(state=compress_only_state)
        self.merge_compress_btn.configure(state=merge_compress_state)

        # Phase 9: this method is the one every operation's completion
        # handler calls to restore button state, so it's also the one
        # reliable place to refresh per-row file-list controls back to
        # enabled (they were disabled by _set_controls_enabled(False)
        # when the operation started, and their state is only
        # recomputed when a row is rebuilt).
        self._render_file_list()

    def _set_controls_enabled(self, enabled: bool) -> None:
        """Temporarily disables every top-level action button, plus every
        per-row file-list control (Remove/Move Up/Move Down) and Clear
        All, during an import or a merge/compress operation.

        This is the single place that toggles "is the app busy" for the
        whole UI (Phase 9 requirement 3's "one consistent operation-state
        mechanism"): every _on_*_clicked handler calls this at the start
        and end of its operation, and _any_operation_in_progress() (read
        by _build_file_row when it decides a row's button states) is the
        single predicate every part of the UI agrees on for "is anything
        running right now".
        """
        state = "normal" if enabled else "disabled"
        self._update_image_compress_controls()
        self.select_files_btn.configure(state=state)
        self.add_more_btn.configure(state=state)
        self.clear_all_btn.configure(state=state)
        self.merge_only_btn.configure(state=state)
        self.compress_only_btn.configure(state=state)
        self.merge_compress_btn.configure(state=state)

        # Phase 13: Split PDF's own controls are governed by the SAME
        # single busy flag -- a Merge/Compress operation disables Split's
        # controls too, and vice versa, per _any_operation_in_progress()'s
        # app-wide mutual-exclusion policy.
        self.split_select_btn.configure(state=state)
        self.split_individual_radio.configure(state=state)
        self.split_every_n_radio.configure(state=state)
        self.split_custom_radio.configure(state=state)
        self.split_n_entry.configure(state=state)
        self.split_ranges_entry.configure(state=state)

        # Phase 14: Remove Pages' own controls follow the same busy flag
        # too, for the same reason Split's do -- see the class docstring
        # above _any_operation_in_progress().
        self.remove_pages_select_btn.configure(state=state)
        self.remove_pages_clear_btn.configure(state=state)
        self.remove_pages_selection_entry.configure(state=state)

        # Phase 15: Extract Pages' own controls follow the same busy
        # flag too, for the same reason Split's and Remove Pages' do.
        self.extract_select_btn.configure(state=state)
        self.extract_clear_btn.configure(state=state)
        self.extract_selection_entry.configure(state=state)

        # Phase 16: Organize Pages' own controls follow the same busy
        # flag too, for the same reason every other tool's do. Move Up/
        # Move Down are additionally gated on selection + order validity
        # (see _update_organize_move_buttons_state()) -- setting them
        # blanket-disabled here while busy is still correct, since
        # _update_organize_controls_state() (called below when
        # re-enabling) re-derives their real state afterward rather than
        # leaving them blanket "normal".
        self.organize_select_btn.configure(state=state)
        self.organize_reset_btn.configure(state=state)
        self.organize_clear_btn.configure(state=state)
        self.organize_order_entry.configure(state=state)
        self.organize_move_up_btn.configure(state="disabled")
        self.organize_move_down_btn.configure(state="disabled")
        # Phase 24.1: dragging must not be able to start a reorder while
        # any operation (including Organize Pages' own) is running.
        self.organize_preview_grid.reorderable = enabled

        # Phase 17: Rotate Pages' own controls follow the same busy
        # flag too, for the same reason every other tool's do.
        self.rotate_select_btn.configure(state=state)
        self.rotate_clear_btn.configure(state=state)
        self.rotate_selection_entry.configure(state=state)
        self.rotate_clockwise_radio.configure(state=state)
        self.rotate_counterclockwise_radio.configure(state=state)
        for radio in self.rotate_angle_radios.values():
            radio.configure(state=state)

        # Phase 18: Protect PDF's own controls follow the same busy
        # flag too, for the same reason every other tool's do.
        self.protect_select_btn.configure(state=state)
        self.protect_password_entry.configure(state=state)
        self.protect_confirm_entry.configure(state=state)
        self.protect_show_password_check.configure(state=state)
        self.protect_clear_btn.configure(state=state)
        self.protect_allow_printing_check.configure(state=state)
        self.protect_allow_copying_check.configure(state=state)
        self.protect_allow_modifying_check.configure(state=state)

        # Phase 19: Unlock PDF's own controls follow the same busy flag
        # too, for the same reason every other tool's do.
        self.unlock_select_btn.configure(state=state)
        self.unlock_password_entry.configure(state=state)
        self.unlock_show_password_check.configure(state=state)
        self.unlock_clear_btn.configure(state=state)

        # Phase 20: Add Page Numbers' own controls follow the same busy
        # flag too, for the same reason every other tool's do. The
        # selection entry is additionally gated on the All/Selected
        # pages mode (see _update_page_numbers_mode_controls()) --
        # setting it blanket-disabled here while busy is still correct,
        # since _update_page_numbers_controls_state() (called below when
        # re-enabling) re-derives its real state afterward.
        self.page_numbers_select_btn.configure(state=state)
        self.page_numbers_all_pages_radio.configure(state=state)
        self.page_numbers_selected_pages_radio.configure(state=state)
        self.page_numbers_selection_entry.configure(state="disabled")
        self.page_numbers_start_entry.configure(state=state)
        self.page_numbers_font_size_entry.configure(state=state)
        self.page_numbers_margin_entry.configure(state=state)
        for radio in self.page_numbers_position_radios.values():
            radio.configure(state=state)

        # Phase 21: Add Watermark's own controls follow the same busy
        # flag too, for the same reason every other tool's do. The
        # selection entry is additionally gated on the All/Selected
        # pages mode (see _update_watermark_mode_controls()) -- setting
        # it blanket-disabled here while busy is still correct, since
        # _update_watermark_controls_state() (called below when
        # re-enabling) re-derives its real state afterward. The rotation
        # combobox is read-only (never free-typed) when enabled.
        self.watermark_select_btn.configure(state=state)
        self.watermark_text_entry.configure(state=state)
        self.watermark_all_pages_radio.configure(state=state)
        self.watermark_selected_pages_radio.configure(state=state)
        self.watermark_selection_entry.configure(state="disabled")
        self.watermark_font_size_entry.configure(state=state)
        self.watermark_opacity_entry.configure(state=state)
        self.watermark_rotation_combo.configure(
            state="readonly" if enabled else "disabled"
        )
        for radio in self.watermark_position_radios.values():
            radio.configure(state=state)
        for radio in self.watermark_color_radios.values():
            radio.configure(state=state)
        self.watermark_color_choose_btn.configure(state=state)

        # Phase 22: Images -> PDF's own controls follow the same busy
        # flag too, for the same reason every other tool's do. Clear
        # All is additionally gated on the list being non-empty (see
        # _update_images_to_pdf_controls_state()) -- setting it blanket-
        # disabled here while busy is still correct, since that method
        # (called below when re-enabling) re-derives its real state
        # afterward.
        self.images_to_pdf_select_btn.configure(state=state)
        self.images_to_pdf_clear_btn.configure(state="disabled")
        self.images_to_pdf_margin_entry.configure(state=state)
        for radio in self.images_to_pdf_page_size_radios.values():
            radio.configure(state=state)
        # Phase 24.1: dragging must not be able to start a reorder while
        # any operation is running.
        self.images_to_pdf_preview_grid.reorderable = enabled

        # Phase 23: PDF -> Images' own controls follow the same busy
        # flag too, for the same reason every other tool's do. The
        # selection entry and JPEG-quality combobox are additionally
        # gated on the page mode / selected format (see
        # _update_pdf_to_images_mode_controls()/
        # _update_pdf_to_images_format_controls()) -- setting them
        # blanket-disabled here while busy is still correct, since those
        # methods (called below when re-enabling) re-derive their real
        # state afterward.
        self.pdf_to_images_select_btn.configure(state=state)
        self.pdf_to_images_all_pages_radio.configure(state=state)
        self.pdf_to_images_selected_pages_radio.configure(state="disabled")
        self.pdf_to_images_selection_entry.configure(state="disabled")
        for radio in self.pdf_to_images_format_radios.values():
            radio.configure(state=state)
        self.pdf_to_images_dpi_combo.configure(state=state)
        self.pdf_to_images_quality_combo.configure(state="disabled")
        self.pdf_to_images_folder_btn.configure(state=state)

        if enabled:
            # Restore the file-count-dependent rules for the three
            # action buttons (a flat "enabled" isn't correct for them).
            # _update_button_states() also re-renders the file list so
            # per-row controls pick up the new busy state -- see there.
            self._update_button_states()
            # Re-disable whichever of split_n_entry/split_ranges_entry
            # doesn't match the currently selected mode -- the blanket
            # "normal" above would otherwise leave both entries active
            # regardless of which split mode is actually selected.
            self._update_split_controls_state()
            # Re-evaluate the current page selection -- the blanket
            # "normal" above would otherwise leave REMOVE PAGES enabled
            # even for an empty/invalid selection.
            self._update_remove_pages_controls_state()
            # Same re-evaluation for EXTRACT PAGES -- the blanket
            # "normal" above would otherwise leave it enabled even for
            # an empty/invalid selection or no source selected.
            self._update_extract_controls_state()
            # Same re-evaluation for ORGANIZE PAGES -- also re-derives
            # Move Up/Move Down's real state from the current selection
            # and order validity, rather than leaving them blanket
            # "disabled" forever.
            self._update_organize_controls_state()
            # Same re-evaluation for ROTATE PAGES -- the blanket
            # "normal" above would otherwise leave it enabled even for
            # an empty/invalid selection or no source selected.
            self._update_rotate_controls_state()
            # Same re-evaluation for PROTECT PDF -- the blanket "normal"
            # above would otherwise leave it enabled even for an empty/
            # mismatched password or no source selected.
            self._update_protect_controls_state()
            # Same re-evaluation for UNLOCK PDF -- the blanket "normal"
            # above would otherwise leave it enabled even for an empty
            # password, no source selected, or a non-encrypted source.
            self._update_unlock_controls_state()
            # Same re-evaluation for ADD PAGE NUMBERS -- also re-derives
            # the range entry's real state from the current All/Selected
            # pages mode, rather than leaving it blanket "disabled".
            self._update_page_numbers_controls_state()
            self._update_watermark_controls_state()
            self._update_images_to_pdf_controls_state()
            self._update_pdf_to_images_controls_state()
        else:
            # Re-render immediately so per-row Remove/Move Up/Move Down
            # become disabled the instant an operation starts (they read
            # _any_operation_in_progress() at row-build time).
            self._render_file_list()
            self._render_images_to_pdf_list()
            self.split_button.configure(state="disabled")
            self.remove_pages_button.configure(state="disabled")
            self.extract_button.configure(state="disabled")
            self.organize_button.configure(state="disabled")
            self.rotate_button.configure(state="disabled")
            self.protect_button.configure(state="disabled")
            self.unlock_button.configure(state="disabled")
            self.page_numbers_button.configure(state="disabled")
            self.watermark_button.configure(state="disabled")
            self.images_to_pdf_button.configure(state="disabled")
            self.pdf_to_images_button.configure(state="disabled")

    # ------------------------------------------------------------------
    # File list mutation (Phase 5: remove / reorder / clear)
    # ------------------------------------------------------------------

    def _find_index(self, pdf_file: models.PDFFile) -> int:
        """Locate a file's current position by object identity (`is`),
        not value equality and not a row index captured at render time.
        Row indices shift on every reorder/remove, so any control that
        instead remembered "row 3" at the moment it was built would
        silently act on the wrong file after the list changed under it --
        this is what the Phase 5 "must not accidentally remove another
        file after reordering" requirement is guarding against.

        Raises ValueError if the file is no longer in the list (e.g. a
        stale button click racing a concurrent removal); callers treat
        that as a no-op rather than crashing.
        """
        for i, f in enumerate(self.state.files):
            if f is pdf_file:
                return i
        raise ValueError("File is no longer in the list.")

    def _on_remove_file(self, pdf_file: models.PDFFile) -> None:
        if self._any_operation_in_progress():
            return  # a safety net; the Remove button should already be disabled

        try:
            index = self._find_index(pdf_file)
        except ValueError:
            return  # already removed (e.g. double-click race) -- no-op

        removed_name = self.state.files[index].name
        del self.state.files[index]

        self._render_file_list()
        self._update_summary()
        self._update_button_states()
        self.status_var.set(f"Status: Removed '{removed_name}'.")

    def _on_move_file_up(self, pdf_file: models.PDFFile) -> None:
        if self._any_operation_in_progress():
            return  # a safety net; the Up button should already be disabled

        try:
            index = self._find_index(pdf_file)
        except ValueError:
            return

        if index == 0:
            return  # already first -- button should be disabled anyway

        files = self.state.files
        files[index - 1], files[index] = files[index], files[index - 1]

        self._render_file_list()
        self.status_var.set(f"Status: Moved '{pdf_file.name}' up.")

    def _on_move_file_down(self, pdf_file: models.PDFFile) -> None:
        if self._any_operation_in_progress():
            return  # a safety net; the Down button should already be disabled

        try:
            index = self._find_index(pdf_file)
        except ValueError:
            return

        if index == len(self.state.files) - 1:
            return  # already last -- button should be disabled anyway

        files = self.state.files
        files[index + 1], files[index] = files[index], files[index + 1]

        self._render_file_list()
        self.status_var.set(f"Status: Moved '{pdf_file.name}' down.")

    def _on_clear_all_clicked(self) -> None:
        if self._any_operation_in_progress():
            return  # a safety net; Clear All should already be disabled

        if not self.state.files:
            return

        count = len(self.state.files)
        self.state.files.clear()

        self._render_file_list()
        self._update_summary()
        self._update_button_states()
        self.status_var.set(
            f"Status: Cleared all files ({count} removed)."
        )

    # ------------------------------------------------------------------
    # Merge Only (Phase 6)
    # ------------------------------------------------------------------

    def _on_merge_only_clicked(self) -> None:
        if self._any_operation_in_progress():
            return  # a safety net; the button should already be disabled

        # Defensive guard mirroring the button's enabled state (0/1 files
        # -> disabled) -- this can't normally be reached through the UI,
        # but _on_merge_only_clicked() must never merge a meaningless
        # single-file or empty selection if it is ever called directly.
        if len(self.state.files) < 2:
            return

        # Snapshot the exact displayed order as plain Path objects before
        # opening the dialog. The user can't mutate the list while a
        # native modal dialog is open, but capturing it now (rather than
        # re-reading self.state.files after the dialog returns) keeps the
        # two steps -- "what to merge" and "where to save it" -- cleanly
        # separated and makes the intent explicit in the code.
        input_paths = [f.path for f in self.state.files]

        output_path = file_manager.save_pdf_file(parent=self.root)
        if output_path is None:
            # Cancelling Save As is a normal outcome, not an error.
            self.status_var.set("Status: Ready")
            return

        self._start_merge(input_paths, output_path)

    def _start_merge(self, input_paths: List[Path], output_path: Path) -> None:
        self._merge_in_progress = True
        self._set_controls_enabled(False)

        self.status_var.set(
            f"Status: Merging {len(input_paths)} files..."
        )
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start(12)

        pdf_worker.submit(self._merge_worker, input_paths, output_path)

        self.root.after(80, self._poll_merge_queue)

    def _merge_worker(self, input_paths: List[Path], output_path: Path) -> None:
        """Runs on a background thread. Calls pdf_engine.merge_pdfs()
        directly -- never merge_and_compress() -- so a Merge Only run
        performs no compression whatsoever. Must not touch any tkinter
        widget; only the thread-safe queue is used to report back.

        progress_callback puts real per-file progress on the same queue
        (Phase 9: "report meaningful progress if practical" for Merge),
        using the same typed-item pattern ({"type": "progress"/"done"})
        already established for Compress Only and Merge + Compress, so
        _poll_merge_queue can use the identical drain-loop shape as the
        other three pollers.
        """
        def report(message: str) -> None:
            self._merge_queue.put({"type": "progress", "message": message})

        try:
            pdf_engine.merge_pdfs(input_paths, output_path, progress_callback=report)
            self._merge_queue.put({
                "type": "done",
                "success": True,
                "output_path": output_path,
                "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._merge_queue.put({
                "type": "done",
                "success": False,
                "output_path": output_path,
                "error": str(exc),
            })
        except Exception:
            # Defense in depth: never let an unexpected exception escape
            # the worker thread (it would otherwise be silently lost) or
            # surface a raw traceback to the user.
            self._merge_queue.put({
                "type": "done",
                "success": False,
                "output_path": output_path,
                "error": "An unexpected error occurred while merging.",
            })

    def _poll_merge_queue(self) -> None:
        try:
            while True:
                item = self._merge_queue.get_nowait()
                if item["type"] == "progress":
                    self.status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_merge_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_merge_queue)

    def _apply_merge_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate", value=0)

        self._merge_in_progress = False
        self._update_button_states()  # also restores select/add/clear state
        # Bug fix: see the matching comment in _apply_import_results().
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

        if result["success"]:
            output_path: Path = result["output_path"]
            self.status_var.set(
                f"Status: Merged {len(self.state.files)} files into "
                f"'{output_path.name}'."
            )
        else:
            self.status_var.set("Status: Merge failed.")
            messagebox.showerror(
                title="Merge Failed",
                message=result["error"],
                parent=self.root,
            )

    # ------------------------------------------------------------------
    # Compress Only (Phase 8)
    # ------------------------------------------------------------------
    #
    # Calls pdf_engine.compress_pdf() directly -- never merge_and_compress()
    # -- so Compress Only never merges files together, per the corrected
    # Phase 6 requirement. Two distinct output flows, chosen by file count:
    #   - Exactly 1 file:  native Save As dialog (default name
    #     "<stem>_compressed.pdf"), matching Merge Only's pattern of
    #     relying on the OS's own overwrite confirmation.
    #   - 2+ files: a single "select output folder" dialog, then each file
    #     is compressed independently to its own collision-safe
    #     "<stem>_compressed.pdf" (or " (1)", " (2)", ...) inside that
    #     folder, via file_manager.generate_compressed_output_path(). No
    #     per-file Save As dialogs, and no file is ever merged with
    #     another -- N inputs always produce N separate output files.

    def _on_compress_only_clicked(self) -> None:
        if self._any_operation_in_progress():
            return  # a safety net; the button should already be disabled

        if not self.state.files:
            return  # defensive guard; button is disabled at 0 files

        # Snapshot the current file list and compression level before any
        # dialog opens, for the same reason Merge Only does: keeps "what
        # to compress" cleanly separated from "where to put it".
        pdf_files = list(self.state.files)
        level = self.compression_var.get()

        if len(pdf_files) == 1:
            single = pdf_files[0]
            default_name = file_manager.ensure_pdf_extension(
                f"{Path(single.path).stem}_compressed"
            )
            output_path = file_manager.save_pdf_file(
                parent=self.root, default_name=default_name
            )
            if output_path is None:
                self.status_var.set("Status: Ready")
                return
            self._start_compress_single(single.path, output_path, level)
        else:
            output_dir = file_manager.select_output_folder(parent=self.root)
            if output_dir is None:
                self.status_var.set("Status: Ready")
                return
            self._start_compress_batch(
                [f.path for f in pdf_files], output_dir, level
            )

    def _start_compress_single(
        self, input_path: Path, output_path: Path, level: str
    ) -> None:
        self._compress_in_progress = True
        self._set_controls_enabled(False)

        self.status_var.set("Status: Compressing...")
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start(12)

        pdf_worker.submit(self._compress_single_worker, input_path, output_path, level)
        self.root.after(80, self._poll_compress_queue)

    def _compress_single_worker(
        self, input_path: Path, output_path: Path, level: str
    ) -> None:
        """Runs on a background thread. Calls pdf_engine.compress_pdf()
        directly -- never merge_and_compress() or merge_pdfs(). Must not
        touch any tkinter widget; only the thread-safe queue is used.
        """
        try:
            before_size = Path(input_path).stat().st_size
            pdf_engine.compress_pdf(input_path, output_path, level=level)
            after_size = Path(output_path).stat().st_size
            self._compress_queue.put({
                "type": "done_single",
                "success": True,
                "output_path": output_path,
                "before_size": before_size,
                "after_size": after_size,
                "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._compress_queue.put({
                "type": "done_single",
                "success": False,
                "output_path": output_path,
                "error": str(exc),
            })
        except Exception:
            self._compress_queue.put({
                "type": "done_single",
                "success": False,
                "output_path": output_path,
                "error": "An unexpected error occurred while compressing.",
            })

    def _start_compress_batch(
        self, input_paths: List[Path], output_dir: Path, level: str
    ) -> None:
        self._compress_in_progress = True
        self._set_controls_enabled(False)

        self.status_var.set(
            f"Status: Compressing {len(input_paths)} files..."
        )
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start(12)

        pdf_worker.submit(self._compress_batch_worker, input_paths, output_dir, level)
        self.root.after(80, self._poll_compress_queue)

    def _compress_batch_worker(
        self, input_paths: List[Path], output_dir: Path, level: str
    ) -> None:
        """Runs on a background thread. Compresses each file to its own
        output via pdf_engine.compress_pdf() -- never merging any of them
        together. One failing file does not abort the rest of the batch,
        mirroring the same resilience pattern used for Phase 4 import.

        Output paths are generated one at a time, immediately before each
        file is compressed (not all upfront) -- see
        file_manager.generate_compressed_output_path()'s module-level
        note on why this ordering matters for correct collision detection
        when two different source files share a filename.
        """
        total = len(input_paths)
        succeeded: List[dict] = []
        failed: List[Tuple[str, str]] = []

        for index, input_path in enumerate(input_paths, start=1):
            input_path = Path(input_path)
            self._compress_queue.put({
                "type": "progress",
                "message": f"Compressing file {index} of {total}...",
            })
            try:
                output_path = file_manager.generate_compressed_output_path(
                    input_path, output_dir
                )
                before_size = input_path.stat().st_size
                pdf_engine.compress_pdf(input_path, output_path, level=level)
                after_size = output_path.stat().st_size
                succeeded.append({
                    "name": input_path.name,
                    "output_path": output_path,
                    "before_size": before_size,
                    "after_size": after_size,
                    "reduced": after_size < before_size,
                })
            except pdf_engine.PDFEngineError as exc:
                failed.append((input_path.name, str(exc)))
            except Exception:
                failed.append((
                    input_path.name,
                    "An unexpected error occurred while compressing this file.",
                ))

        self._compress_queue.put({
            "type": "done_batch",
            "succeeded": succeeded,
            "failed": failed,
            "output_dir": output_dir,
        })

    def _poll_compress_queue(self) -> None:
        try:
            while True:
                item = self._compress_queue.get_nowait()
                if item["type"] == "progress":
                    self.status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done_single":
                    self._apply_compress_single_result(item)
                    return
                elif item["type"] == "done_batch":
                    self._apply_compress_batch_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_compress_queue)

    def _apply_compress_single_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate", value=0)

        self._compress_in_progress = False
        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results().
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

        if result["success"]:
            output_path: Path = result["output_path"]
            before = models.format_file_size(result["before_size"])
            after = models.format_file_size(result["after_size"])
            if result["after_size"] < result["before_size"]:
                self.status_var.set(
                    f"Status: Compressed '{output_path.name}' "
                    f"({before} -> {after})."
                )
            else:
                # Per the spec: never claim a guaranteed reduction. If
                # compression didn't shrink the file, say so plainly
                # rather than hiding it.
                self.status_var.set(
                    f"Status: Compressed '{output_path.name}', but the "
                    f"file did not get smaller ({before} -> {after})."
                )
        else:
            self.status_var.set("Status: Compression failed.")
            messagebox.showerror(
                title="Compression Failed",
                message=result["error"],
                parent=self.root,
            )

    def _apply_compress_batch_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate", value=0)

        self._compress_in_progress = False
        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results().
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

        succeeded: List[dict] = result["succeeded"]
        failed: List[Tuple[str, str]] = result["failed"]

        parts = []
        if succeeded:
            parts.append(
                f"Compressed {len(succeeded)} file"
                f"{'s' if len(succeeded) != 1 else ''}."
            )
            no_reduction = sum(1 for s in succeeded if not s["reduced"])
            if no_reduction:
                parts.append(
                    f"{no_reduction} did not get smaller."
                )
        if failed:
            parts.append(
                f"{len(failed)} file{'s' if len(failed) != 1 else ''} "
                f"could not be compressed."
            )
        if not parts:
            parts.append("No files compressed.")

        self.status_var.set("Status: " + " ".join(parts))

        if failed:
            lines = [f"- {name}: {reason}" for name, reason in failed[:10]]
            if len(failed) > 10:
                lines.append(f"...and {len(failed) - 10} more.")
            messagebox.showwarning(
                title="Some files could not be compressed",
                message="\n".join(lines),
                parent=self.root,
            )

    # ------------------------------------------------------------------
    # Merge + Compress (Phase 8)
    # ------------------------------------------------------------------
    #
    # Calls pdf_engine.merge_and_compress() directly -- the one operation
    # for which merging and compression are deliberately chained, per the
    # Phase 6 correction's explicit "convenience operation" carve-out.
    # Always produces exactly one output file, since merging always
    # collapses the input files into one document first.

    def _on_merge_compress_clicked(self) -> None:
        if self._any_operation_in_progress():
            return  # a safety net; the button should already be disabled

        if len(self.state.files) < 2:
            return  # defensive guard mirroring the button's enabled state

        input_paths = [f.path for f in self.state.files]
        level = self.compression_var.get()

        output_path = file_manager.save_pdf_file(
            parent=self.root, default_name="merged_compressed.pdf"
        )
        if output_path is None:
            self.status_var.set("Status: Ready")
            return

        self._start_merge_compress(input_paths, output_path, level)

    def _start_merge_compress(
        self, input_paths: List[Path], output_path: Path, level: str
    ) -> None:
        self._mergecompress_in_progress = True
        self._set_controls_enabled(False)

        self.status_var.set(
            f"Status: Merging {len(input_paths)} files..."
        )
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start(12)

        pdf_worker.submit(self._merge_compress_worker, input_paths, output_path, level)
        self.root.after(80, self._poll_merge_compress_queue)

    def _merge_compress_worker(
        self, input_paths: List[Path], output_path: Path, level: str
    ) -> None:
        """Runs on a background thread. Calls
        pdf_engine.merge_and_compress() directly, which internally merges
        to a temp file and then compresses that temp file to
        output_path -- both steps are pdf_engine's existing, already-
        tested implementation from Phase 2/7; nothing about the
        algorithm changes here, only its UI wiring.

        The progress_callback runs on this same background thread (it's
        called synchronously from inside merge_and_compress); it only
        puts a message on the thread-safe queue, never touching a
        tkinter widget directly.
        """
        def report(message: str) -> None:
            self._mergecompress_queue.put({
                "type": "progress",
                "message": message,
            })

        try:
            result = pdf_engine.merge_and_compress(
                input_paths, output_path, level=level,
                progress_callback=report,
            )
            self._mergecompress_queue.put({
                "type": "done",
                "success": True,
                "result": result,
                "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._mergecompress_queue.put({
                "type": "done",
                "success": False,
                "result": None,
                "error": str(exc),
            })
        except Exception:
            self._mergecompress_queue.put({
                "type": "done",
                "success": False,
                "result": None,
                "error": "An unexpected error occurred while merging and compressing.",
            })

    def _poll_merge_compress_queue(self) -> None:
        try:
            while True:
                item = self._mergecompress_queue.get_nowait()
                if item["type"] == "progress":
                    self.status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_merge_compress_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_merge_compress_queue)

    def _apply_merge_compress_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate", value=0)

        self._mergecompress_in_progress = False
        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results().
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

        if item["success"]:
            result: dict = item["result"]
            output_path: Path = result["output_path"]
            before = models.format_file_size(result["merged_size"])
            after = models.format_file_size(result["final_size"])
            if result["size_reduced"]:
                self.status_var.set(
                    f"Status: Merged and compressed "
                    f"{len(self.state.files)} files into "
                    f"'{output_path.name}' ({before} -> {after})."
                )
            else:
                self.status_var.set(
                    f"Status: Merged and compressed into "
                    f"'{output_path.name}', but the file did not get "
                    f"smaller ({before} -> {after})."
                )
        else:
            self.status_var.set("Status: Merge + Compress failed.")
            messagebox.showerror(
                title="Merge + Compress Failed",
                message=item["error"],
                parent=self.root,
            )

    # ------------------------------------------------------------------
    # Split PDF: source file selection (Phase 13)
    # ------------------------------------------------------------------
    #
    # Deliberately its own small import flow rather than reusing the
    # Merge/Compress multi-file import machinery (prepare_import(),
    # self.state) -- Split needs exactly one current source file, not a
    # list, and coupling it to Merge-specific state would tie two
    # genuinely different concerns together for no benefit. It reuses
    # the same underlying pieces that matter (pdf_engine.get_pdf_info()
    # for validation/metadata, the same background-thread+queue pattern,
    # file_manager for the native dialog) without duplicating any of
    # their logic.

    def _on_split_select_file_clicked(self) -> None:
        if self._any_operation_in_progress():
            return

        path = file_manager.select_single_pdf_file(parent=self.root)
        if path is None:
            self.split_status_var.set("Status: Ready")
            return

        self._start_split_import(path)

    def _start_split_import(self, path: Path) -> None:
        self._split_import_in_progress = True
        self._set_controls_enabled(False)

        self.split_status_var.set("Status: Validating file...")
        self.split_progress_bar.configure(mode="indeterminate")
        self.split_progress_bar.start(12)

        pdf_worker.submit(self._split_import_worker, path)
        self.root.after(80, self._poll_split_import_queue)

    def _split_import_worker(self, path: Path) -> None:
        """Runs on a background thread. Only calls pdf_engine (pure
        file-system work) and puts a plain dict on the thread-safe
        queue -- never touches a tkinter widget directly.
        """
        try:
            info = pdf_engine.get_pdf_info(path)
            self._split_import_queue.put({
                "success": True, "info": info, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._split_import_queue.put({
                "success": False, "info": None, "error": str(exc),
            })
        except Exception:
            self._split_import_queue.put({
                "success": False, "info": None,
                "error": "An unexpected error occurred while reading this file.",
            })

    def _poll_split_import_queue(self) -> None:
        try:
            result = self._split_import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_split_import_queue)
            return
        self._apply_split_import_result(result)

    def _apply_split_import_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.split_progress_bar.stop()
        self.split_progress_bar.configure(mode="determinate", value=0)
        self._split_import_in_progress = False

        if result["success"]:
            self.split_source = models.PDFFile(**result["info"])
            self._update_split_source_label()
            self.split_status_var.set(f"Status: Selected '{self.split_source.name}'.")
        else:
            self.split_source = None
            self._update_split_source_label()
            self.split_status_var.set("Status: Could not read that file.")
            messagebox.showerror(
                title="Invalid PDF", message=result["error"], parent=self.root,
            )

        self._update_button_states()
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # Split PDF: the actual split operation (Phase 13)
    # ------------------------------------------------------------------

    def _parse_split_n(self) -> int:
        text = self.split_n_var.get().strip()
        try:
            n = int(text)
        except ValueError:
            raise split_engine.PageRangeError(
                f"'{text}' is not a valid number of pages. Enter a "
                f"whole number of at least 1."
            ) from None
        if n < 1:
            raise split_engine.PageRangeError(
                "Enter a number of pages of at least 1."
            )
        return n

    def _on_split_execute_clicked(self) -> None:
        if self._any_operation_in_progress():
            return
        if self.split_source is None:
            return  # defensive; button should be disabled without a source

        mode = self.split_mode_var.get()
        page_count = self.split_source.page_count or 0

        try:
            if mode == "individual":
                groups = split_engine.compute_individual_page_groups(page_count)
                include_range_label = False
            elif mode == "every_n":
                n = self._parse_split_n()
                groups = split_engine.compute_every_n_page_groups(page_count, n)
                include_range_label = False
            else:  # "custom"
                groups = split_engine.parse_page_ranges(
                    self.split_ranges_var.get(), page_count
                )
                include_range_label = True
        except split_engine.PageRangeError as exc:
            self.split_status_var.set(f"Status: {exc}")
            messagebox.showerror(
                title="Invalid Split Settings", message=str(exc), parent=self.root,
            )
            return

        output_dir = file_manager.select_output_folder(parent=self.root)
        if output_dir is None:
            self.split_status_var.set("Status: Ready")
            return

        self._start_split(self.split_source.path, groups, include_range_label, output_dir)

    def _start_split(
        self,
        source_path: Path,
        groups: List[List[int]],
        include_range_label: bool,
        output_dir: Path,
    ) -> None:
        self.split_in_progress = True
        self._set_controls_enabled(False)

        self.split_status_var.set("Status: Preparing split...")
        self.split_progress_bar.configure(mode="indeterminate")
        self.split_progress_bar.start(12)

        pdf_worker.submit(self._split_worker, source_path, groups, include_range_label, output_dir)
        self.root.after(80, self._poll_split_queue)

    def _split_worker(
        self,
        source_path: Path,
        groups: List[List[int]],
        include_range_label: bool,
        output_dir: Path,
    ) -> None:
        """Runs on a background thread. Calls split_engine.split_pdf()
        directly. Must not touch any tkinter widget; only the
        thread-safe queue is used to report back.
        """
        def report(message: str) -> None:
            self._split_queue.put({"type": "progress", "message": message})

        try:
            result = split_engine.split_pdf(
                source_path, groups, output_dir,
                include_range_label=include_range_label,
                progress_callback=report,
            )
            self._split_queue.put({
                "type": "done", "success": True, "result": result, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._split_queue.put({
                "type": "done", "success": False, "result": None, "error": str(exc),
            })
        except Exception:
            self._split_queue.put({
                "type": "done", "success": False, "result": None,
                "error": "An unexpected error occurred while splitting.",
            })

    def _poll_split_queue(self) -> None:
        try:
            while True:
                item = self._split_queue.get_nowait()
                if item["type"] == "progress":
                    self.split_status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_split_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_split_queue)

    def _apply_split_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.split_progress_bar.stop()
        self.split_progress_bar.configure(mode="determinate", value=0)

        self.split_in_progress = False

        if item["success"]:
            result = item["result"]
            n = result["total_parts"]
            self.split_status_var.set(
                f"Status: Split completed successfully. Created {n} "
                f"file{'s' if n != 1 else ''}."
            )
            # Bug fix: a completed split has fully consumed its source.
            # Clear it (and its label) so the workspace returns to its
            # non-file-selected initial state -- otherwise the same
            # source stayed attached to the workspace after a
            # successful split, letting a user accidentally re-split
            # (or just be confused by) a file they already finished
            # with. Must happen before _update_split_controls_state()
            # below so the Split button correctly goes back to
            # "disabled" (it depends on self.split_source).
            self.split_source = None
            self._update_split_source_label()
        else:
            self.split_status_var.set("Status: Split failed.")
            messagebox.showerror(
                title="Split Failed", message=item["error"], parent=self.root,
            )

        self._update_button_states()
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # Remove Pages: source file import (Phase 14)
    # ------------------------------------------------------------------

    def _on_remove_pages_select_file_clicked(self) -> None:
        if self._any_operation_in_progress():
            return

        path = file_manager.select_single_pdf_file(parent=self.root)
        if path is None:
            self.remove_pages_status_var.set("Status: Ready")
            return

        self._start_remove_pages_import(path)

    def _start_remove_pages_import(self, path: Path) -> None:
        self._remove_pages_import_in_progress = True
        self._set_controls_enabled(False)

        self.remove_pages_status_var.set("Status: Validating file...")
        self.remove_pages_progress_bar.configure(mode="indeterminate")
        self.remove_pages_progress_bar.start(12)

        pdf_worker.submit(self._remove_pages_import_worker, path)
        self.root.after(80, self._poll_remove_pages_import_queue)

    def _remove_pages_import_worker(self, path: Path) -> None:
        """Runs on a background thread. Only calls pdf_engine (pure
        file-system work) and puts a plain dict on the thread-safe
        queue -- never touches a tkinter widget directly.
        """
        try:
            info = pdf_engine.get_pdf_info(path)
            self._remove_pages_import_queue.put({
                "success": True, "info": info, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._remove_pages_import_queue.put({
                "success": False, "info": None, "error": str(exc),
            })
        except Exception:
            self._remove_pages_import_queue.put({
                "success": False, "info": None,
                "error": "An unexpected error occurred while reading this file.",
            })

    def _poll_remove_pages_import_queue(self) -> None:
        try:
            result = self._remove_pages_import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_remove_pages_import_queue)
            return
        self._apply_remove_pages_import_result(result)

    def _apply_remove_pages_import_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.remove_pages_progress_bar.stop()
        self.remove_pages_progress_bar.configure(mode="determinate", value=0)
        self._remove_pages_import_in_progress = False

        if result["success"]:
            self.remove_pages_source = models.PDFFile(**result["info"])
            self._update_remove_pages_source_label()
            self.remove_pages_status_var.set(
                f"Status: Selected '{self.remove_pages_source.name}'."
            )
        else:
            self.remove_pages_source = None
            self._update_remove_pages_source_label()
            self.remove_pages_status_var.set("Status: Could not read that file.")
            messagebox.showerror(
                title="Invalid PDF", message=result["error"], parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Remove Pages' import shares the same app-wide busy lock, so its
        # completion must restore Split's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    def _on_remove_pages_clear_selection_clicked(self) -> None:
        if self._any_operation_in_progress():
            return
        # Only resets the page-selection text, not the selected source
        # PDF -- the user most likely wants to try a different selection
        # against the same file, not re-pick the file too. Setting the
        # StringVar fires the trace in _build_remove_pages_workspace(),
        # which refreshes the preview/error/button state automatically.
        self.remove_pages_selection_var.set("")

    # ------------------------------------------------------------------
    # Remove Pages: the actual remove-pages operation (Phase 14)
    # ------------------------------------------------------------------

    def _on_remove_pages_execute_clicked(self) -> None:
        if self._any_operation_in_progress():
            return
        if self.remove_pages_source is None:
            return  # defensive; button should be disabled without a source

        page_count = self.remove_pages_source.page_count or 0
        text = self.remove_pages_selection_var.get()

        try:
            indices = remove_pages_engine.resolve_pages_to_remove(text, page_count)
        except split_engine.PageRangeError as exc:
            self.remove_pages_error_var.set(str(exc))
            self.remove_pages_status_var.set(f"Status: {exc}")
            messagebox.showerror(
                title="Invalid Page Selection", message=str(exc), parent=self.root,
            )
            return

        # Sensible, project-consistent default filename for the native
        # Save As dialog -- reusing file_manager's existing sanitization/
        # extension helpers rather than inventing a second naming
        # mechanism (Phase 14 requirement 8).
        default_name = file_manager.ensure_pdf_extension(
            file_manager.sanitize_windows_filename(
                f"{self.remove_pages_source.path.stem}_without_pages"
            )
        )
        output_path = file_manager.save_pdf_file(
            parent=self.root,
            default_name=default_name,
            title="Save PDF Without Removed Pages As",
        )
        if output_path is None:
            self.remove_pages_status_var.set("Status: Ready")
            return

        self._start_remove_pages(self.remove_pages_source.path, indices, output_path)

    def _start_remove_pages(
        self, source_path: Path, pages_to_remove: List[int], output_path: Path,
    ) -> None:
        self.remove_pages_in_progress = True
        self._set_controls_enabled(False)

        self.remove_pages_status_var.set("Status: Removing pages...")
        self.remove_pages_progress_bar.configure(mode="indeterminate")
        self.remove_pages_progress_bar.start(12)

        pdf_worker.submit(self._remove_pages_worker, source_path, pages_to_remove, output_path)
        self.root.after(80, self._poll_remove_pages_queue)

    def _remove_pages_worker(
        self, source_path: Path, pages_to_remove: List[int], output_path: Path,
    ) -> None:
        """Runs on a background thread. Calls
        remove_pages_engine.remove_pages_from_pdf() directly. Must not
        touch any tkinter widget; only the thread-safe queue is used to
        report back.
        """
        def report(message: str) -> None:
            self._remove_pages_queue.put({"type": "progress", "message": message})

        try:
            result_path = remove_pages_engine.remove_pages_from_pdf(
                source_path, output_path, pages_to_remove,
                progress_callback=report,
            )
            self._remove_pages_queue.put({
                "type": "done", "success": True,
                "output_path": result_path, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._remove_pages_queue.put({
                "type": "done", "success": False,
                "output_path": None, "error": str(exc),
            })
        except Exception:
            self._remove_pages_queue.put({
                "type": "done", "success": False, "output_path": None,
                "error": "An unexpected error occurred while removing pages.",
            })

    def _poll_remove_pages_queue(self) -> None:
        try:
            while True:
                item = self._remove_pages_queue.get_nowait()
                if item["type"] == "progress":
                    self.remove_pages_status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_remove_pages_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_remove_pages_queue)

    def _apply_remove_pages_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.remove_pages_progress_bar.stop()
        self.remove_pages_progress_bar.configure(mode="determinate", value=0)

        self.remove_pages_in_progress = False

        if item["success"]:
            output_path = item["output_path"]
            self.remove_pages_status_var.set(
                f"Status: Pages removed successfully. Saved to "
                f"'{output_path.name}'."
            )
            # A completed removal has fully consumed its source, mirroring
            # Split PDF's own post-completion behavior (see
            # _apply_split_result): clear it (and the selection text) so
            # the workspace returns to its non-file-selected initial
            # state, rather than leaving a stale source attached that
            # invites an accidental repeat operation on a file that's
            # already been processed. Must happen before
            # _update_remove_pages_controls_state() below so REMOVE
            # PAGES correctly goes back to "disabled" (it depends on
            # self.remove_pages_source).
            self.remove_pages_source = None
            self._update_remove_pages_source_label()
            self.remove_pages_selection_var.set("")
        else:
            self.remove_pages_status_var.set("Status: Remove Pages failed.")
            messagebox.showerror(
                title="Remove Pages Failed", message=item["error"], parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Remove Pages shares the same app-wide busy lock, so its
        # completion must restore Split's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # Extract Pages: source file import (Phase 15)
    # ------------------------------------------------------------------

    def _on_extract_select_file_clicked(self) -> None:
        if self._any_operation_in_progress():
            return

        path = file_manager.select_single_pdf_file(parent=self.root)
        if path is None:
            self.extract_status_var.set("Status: Ready")
            return

        self._start_extract_import(path)

    def _start_extract_import(self, path: Path) -> None:
        self._extract_import_in_progress = True
        self._set_controls_enabled(False)

        self.extract_status_var.set("Status: Validating file...")
        self.extract_progress_bar.configure(mode="indeterminate")
        self.extract_progress_bar.start(12)

        pdf_worker.submit(self._extract_import_worker, path)
        self.root.after(80, self._poll_extract_import_queue)

    def _extract_import_worker(self, path: Path) -> None:
        """Runs on a background thread. Only calls pdf_engine (pure
        file-system work) and puts a plain dict on the thread-safe
        queue -- never touches a tkinter widget directly.
        """
        try:
            info = pdf_engine.get_pdf_info(path)
            self._extract_import_queue.put({
                "success": True, "info": info, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._extract_import_queue.put({
                "success": False, "info": None, "error": str(exc),
            })
        except Exception:
            self._extract_import_queue.put({
                "success": False, "info": None,
                "error": "An unexpected error occurred while reading this file.",
            })

    def _poll_extract_import_queue(self) -> None:
        try:
            result = self._extract_import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_extract_import_queue)
            return
        self._apply_extract_import_result(result)

    def _apply_extract_import_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.extract_progress_bar.stop()
        self.extract_progress_bar.configure(mode="determinate", value=0)
        self._extract_import_in_progress = False

        if result["success"]:
            self.extract_source = models.PDFFile(**result["info"])
            self._update_extract_source_label()
            self.extract_status_var.set(
                f"Status: Selected '{self.extract_source.name}'."
            )
        else:
            self.extract_source = None
            self._update_extract_source_label()
            self.extract_status_var.set("Status: Could not read that file.")
            messagebox.showerror(
                title="Invalid PDF", message=result["error"], parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Extract Pages' import shares the same app-wide busy lock, so
        # its completion must restore Split's and Remove Pages' controls
        # too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    def _on_extract_clear_selection_clicked(self) -> None:
        if self._any_operation_in_progress():
            return
        # Only resets the page-selection text, not the selected source
        # PDF -- the user most likely wants to try a different selection
        # against the same file, not re-pick the file too. Setting the
        # StringVar fires the trace in _build_extract_workspace(), which
        # refreshes the preview/error/button state automatically.
        self.extract_selection_var.set("")

    # ------------------------------------------------------------------
    # Extract Pages: the actual extract operation (Phase 15)
    # ------------------------------------------------------------------

    def _on_extract_execute_clicked(self) -> None:
        if self._any_operation_in_progress():
            return
        if self.extract_source is None:
            return  # defensive; button should be disabled without a source

        page_count = self.extract_source.page_count or 0
        text = self.extract_selection_var.get()

        try:
            indices = extract_engine.resolve_pages_to_extract(text, page_count)
        except split_engine.PageRangeError as exc:
            self.extract_error_var.set(str(exc))
            self.extract_status_var.set(f"Status: {exc}")
            messagebox.showerror(
                title="Invalid Page Selection", message=str(exc), parent=self.root,
            )
            return

        # Sensible, project-consistent default filename for the native
        # Save As dialog -- reusing file_manager's existing sanitization/
        # extension helpers rather than inventing a second naming
        # mechanism, exactly like Remove Pages does.
        default_name = file_manager.ensure_pdf_extension(
            file_manager.sanitize_windows_filename(
                f"{self.extract_source.path.stem}_extracted"
            )
        )
        output_path = file_manager.save_pdf_file(
            parent=self.root,
            default_name=default_name,
            title="Save Extracted Pages As",
        )
        if output_path is None:
            self.extract_status_var.set("Status: Ready")
            return

        self._start_extract(self.extract_source.path, indices, output_path)

    def _start_extract(
        self, source_path: Path, page_indices: List[int], output_path: Path,
    ) -> None:
        self.extract_in_progress = True
        self._set_controls_enabled(False)

        self.extract_status_var.set("Status: Extracting pages...")
        self.extract_progress_bar.configure(mode="indeterminate")
        self.extract_progress_bar.start(12)

        pdf_worker.submit(self._extract_worker, source_path, page_indices, output_path)
        self.root.after(80, self._poll_extract_queue)

    def _extract_worker(
        self, source_path: Path, page_indices: List[int], output_path: Path,
    ) -> None:
        """Runs on a background thread. Calls
        extract_engine.extract_pages_from_pdf() directly. Must not touch
        any tkinter widget; only the thread-safe queue is used to report
        back.
        """
        def report(message: str) -> None:
            self._extract_queue.put({"type": "progress", "message": message})

        try:
            result_path = extract_engine.extract_pages_from_pdf(
                source_path, output_path, page_indices,
                progress_callback=report,
            )
            self._extract_queue.put({
                "type": "done", "success": True,
                "output_path": result_path, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._extract_queue.put({
                "type": "done", "success": False,
                "output_path": None, "error": str(exc),
            })
        except Exception:
            self._extract_queue.put({
                "type": "done", "success": False, "output_path": None,
                "error": "An unexpected error occurred while extracting pages.",
            })

    def _poll_extract_queue(self) -> None:
        try:
            while True:
                item = self._extract_queue.get_nowait()
                if item["type"] == "progress":
                    self.extract_status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_extract_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_extract_queue)

    def _apply_extract_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.extract_progress_bar.stop()
        self.extract_progress_bar.configure(mode="determinate", value=0)

        self.extract_in_progress = False

        if item["success"]:
            output_path = item["output_path"]
            self.extract_status_var.set(
                f"Status: Pages extracted successfully. Saved to "
                f"'{output_path.name}'."
            )
            # A completed extraction has fully consumed its source,
            # mirroring Split PDF's and Remove Pages' own post-
            # completion behavior: clear it (and the selection text) so
            # the workspace returns to its non-file-selected initial
            # state, rather than leaving a stale source attached that
            # invites an accidental repeat operation on a file that's
            # already been processed. Must happen before
            # _update_extract_controls_state() below so EXTRACT PAGES
            # correctly goes back to "disabled" (it depends on
            # self.extract_source).
            self.extract_source = None
            self._update_extract_source_label()
            self.extract_selection_var.set("")
        else:
            self.extract_status_var.set("Status: Extract Pages failed.")
            messagebox.showerror(
                title="Extract Pages Failed", message=item["error"], parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Extract Pages shares the same app-wide busy lock, so its
        # completion must restore Split's and Remove Pages' controls
        # too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # Organize/Reorder Pages: source file import (Phase 16)
    # ------------------------------------------------------------------

    def _on_organize_select_file_clicked(self) -> None:
        if self._any_operation_in_progress():
            return

        path = file_manager.select_single_pdf_file(parent=self.root)
        if path is None:
            self.organize_status_var.set("Status: Ready")
            return

        self._start_organize_import(path)

    def _start_organize_import(self, path: Path) -> None:
        self._organize_import_in_progress = True
        self._set_controls_enabled(False)

        self.organize_status_var.set("Status: Validating file...")
        self.organize_progress_bar.configure(mode="indeterminate")
        self.organize_progress_bar.start(12)

        pdf_worker.submit(self._organize_import_worker, path)
        self.root.after(80, self._poll_organize_import_queue)

    def _organize_import_worker(self, path: Path) -> None:
        """Runs on a background thread. Only calls pdf_engine (pure
        file-system work) and puts a plain dict on the thread-safe
        queue -- never touches a tkinter widget directly.
        """
        try:
            info = pdf_engine.get_pdf_info(path)
            self._organize_import_queue.put({
                "success": True, "info": info, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._organize_import_queue.put({
                "success": False, "info": None, "error": str(exc),
            })
        except Exception:
            self._organize_import_queue.put({
                "success": False, "info": None,
                "error": "An unexpected error occurred while reading this file.",
            })

    def _poll_organize_import_queue(self) -> None:
        try:
            result = self._organize_import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_organize_import_queue)
            return
        self._apply_organize_import_result(result)

    def _apply_organize_import_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.organize_progress_bar.stop()
        self.organize_progress_bar.configure(mode="determinate", value=0)
        self._organize_import_in_progress = False

        if result["success"]:
            self.organize_source = models.PDFFile(**result["info"])
            self._update_organize_source_label()
            # Initial state (Phase 16 requirement 5): the order starts
            # as "1,2,3,...,N" -- i.e. "no change" -- which the user can
            # then modify via the entry, Move Up/Move Down, or Reset.
            self.organize_order_var.set(
                organize_engine.identity_order(self.organize_source.page_count or 0)
            )
            self.organize_status_var.set(
                f"Status: Selected '{self.organize_source.name}'."
            )
        else:
            self.organize_source = None
            self._update_organize_source_label()
            self.organize_order_var.set("")
            self.organize_status_var.set("Status: Could not read that file.")
            messagebox.showerror(
                title="Invalid PDF", message=result["error"], parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Organize Pages' import shares the same app-wide busy lock, so
        # its completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # Organize/Reorder Pages: the actual reorder operation (Phase 16)
    # ------------------------------------------------------------------

    def _on_organize_execute_clicked(self) -> None:
        if self._any_operation_in_progress():
            return
        if self.organize_source is None:
            return  # defensive; button should be disabled without a source

        page_count = self.organize_source.page_count or 0
        text = self.organize_order_var.get()

        try:
            order = organize_engine.parse_page_order(text, page_count)
        except organize_engine.OrganizeOrderError as exc:
            self.organize_error_var.set(str(exc))
            self.organize_status_var.set(f"Status: {exc}")
            messagebox.showerror(
                title="Invalid Page Order", message=str(exc), parent=self.root,
            )
            return

        # Sensible, project-consistent default filename for the native
        # Save As dialog -- reusing file_manager's existing sanitization/
        # extension helpers rather than inventing a second naming
        # mechanism, exactly like Extract Pages and Remove Pages do.
        default_name = file_manager.ensure_pdf_extension(
            file_manager.sanitize_windows_filename(
                f"{self.organize_source.path.stem}_organized"
            )
        )
        output_path = file_manager.save_pdf_file(
            parent=self.root,
            default_name=default_name,
            title="Save Reordered Pages As",
        )
        if output_path is None:
            self.organize_status_var.set("Status: Ready")
            return

        self._start_organize(self.organize_source.path, order, output_path)

    def _start_organize(
        self, source_path: Path, page_order: List[int], output_path: Path,
    ) -> None:
        self.organize_in_progress = True
        self._set_controls_enabled(False)

        self.organize_status_var.set("Status: Reordering pages...")
        self.organize_progress_bar.configure(mode="indeterminate")
        self.organize_progress_bar.start(12)

        pdf_worker.submit(self._organize_worker, source_path, page_order, output_path)
        self.root.after(80, self._poll_organize_queue)

    def _organize_worker(
        self, source_path: Path, page_order: List[int], output_path: Path,
    ) -> None:
        """Runs on a background thread. Calls
        organize_engine.organize_pages_from_pdf() directly. Must not
        touch any tkinter widget; only the thread-safe queue is used to
        report back.
        """
        def report(message: str) -> None:
            self._organize_queue.put({"type": "progress", "message": message})

        try:
            result_path = organize_engine.organize_pages_from_pdf(
                source_path, output_path, page_order,
                progress_callback=report,
            )
            self._organize_queue.put({
                "type": "done", "success": True,
                "output_path": result_path, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._organize_queue.put({
                "type": "done", "success": False,
                "output_path": None, "error": str(exc),
            })
        except Exception:
            self._organize_queue.put({
                "type": "done", "success": False, "output_path": None,
                "error": "An unexpected error occurred while reordering pages.",
            })

    def _poll_organize_queue(self) -> None:
        try:
            while True:
                item = self._organize_queue.get_nowait()
                if item["type"] == "progress":
                    self.organize_status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_organize_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_organize_queue)

    def _apply_organize_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.organize_progress_bar.stop()
        self.organize_progress_bar.configure(mode="determinate", value=0)

        self.organize_in_progress = False

        if item["success"]:
            output_path = item["output_path"]
            self.organize_status_var.set(
                f"Status: Pages reordered successfully. Saved to "
                f"'{output_path.name}'."
            )
            # A completed reorder has fully consumed its source,
            # mirroring Split PDF's, Remove Pages', and Extract Pages'
            # own post-completion behavior: clear it (and the order
            # text) so the workspace returns to its non-file-selected
            # initial state, rather than leaving a stale source attached
            # that invites an accidental repeat operation on a file
            # that's already been processed. Must happen before
            # _update_organize_controls_state() below so ORGANIZE PAGES
            # correctly goes back to "disabled" (it depends on
            # self.organize_source).
            self.organize_source = None
            self._update_organize_source_label()
            self.organize_order_var.set("")
        else:
            self.organize_status_var.set("Status: Organize Pages failed.")
            messagebox.showerror(
                title="Organize Pages Failed", message=item["error"], parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Organize Pages shares the same app-wide busy lock, so its
        # completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # Rotate Pages: source file import (Phase 17)
    # ------------------------------------------------------------------

    def _on_rotate_select_file_clicked(self) -> None:
        if self._any_operation_in_progress():
            return

        path = file_manager.select_single_pdf_file(parent=self.root)
        if path is None:
            self.rotate_status_var.set("Status: Ready")
            return

        self._start_rotate_import(path)

    def _start_rotate_import(self, path: Path) -> None:
        self._rotate_import_in_progress = True
        self._set_controls_enabled(False)

        self.rotate_status_var.set("Status: Validating file...")
        self.rotate_progress_bar.configure(mode="indeterminate")
        self.rotate_progress_bar.start(12)

        pdf_worker.submit(self._rotate_import_worker, path)
        self.root.after(80, self._poll_rotate_import_queue)

    def _rotate_import_worker(self, path: Path) -> None:
        """Runs on a background thread. Only calls pdf_engine (pure
        file-system work) and puts a plain dict on the thread-safe
        queue -- never touches a tkinter widget directly.
        """
        try:
            info = pdf_engine.get_pdf_info(path)
            self._rotate_import_queue.put({
                "success": True, "info": info, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._rotate_import_queue.put({
                "success": False, "info": None, "error": str(exc),
            })
        except Exception:
            self._rotate_import_queue.put({
                "success": False, "info": None,
                "error": "An unexpected error occurred while reading this file.",
            })

    def _poll_rotate_import_queue(self) -> None:
        try:
            result = self._rotate_import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_rotate_import_queue)
            return
        self._apply_rotate_import_result(result)

    def _apply_rotate_import_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.rotate_progress_bar.stop()
        self.rotate_progress_bar.configure(mode="determinate", value=0)
        self._rotate_import_in_progress = False

        if result["success"]:
            self.rotate_source = models.PDFFile(**result["info"])
            self._update_rotate_source_label()
            self.rotate_status_var.set(
                f"Status: Selected '{self.rotate_source.name}'."
            )
            # Phase 17 requirement 6: after import, page selection stays
            # empty (the user must explicitly choose which pages to
            # rotate -- pages are never auto-selected), while rotation
            # controls (direction/angle) are already enabled with their
            # existing default (Clockwise 90) ready to use.
            self.rotate_selection_var.set("")
        else:
            self.rotate_source = None
            self._update_rotate_source_label()
            self.rotate_selection_var.set("")
            self.rotate_status_var.set("Status: Could not read that file.")
            messagebox.showerror(
                title="Invalid PDF", message=result["error"], parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Rotate Pages' import shares the same app-wide busy lock, so
        # its completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    def _on_rotate_clear_selection_clicked(self) -> None:
        if self._any_operation_in_progress():
            return
        # Only resets the page-selection text, not the selected source
        # PDF or the direction/angle choice -- the user most likely
        # wants to try a different page selection against the same file
        # and rotation settings, not start over completely (mirrors
        # Remove Pages'/Extract Pages' own Clear Selection behavior).
        self.rotate_selection_var.set("")

    # ------------------------------------------------------------------
    # Rotate Pages: the actual rotate operation (Phase 17)
    # ------------------------------------------------------------------

    def _on_rotate_execute_clicked(self) -> None:
        if self._any_operation_in_progress():
            return
        if self.rotate_source is None:
            return  # defensive; button should be disabled without a source

        page_count = self.rotate_source.page_count or 0
        text = self.rotate_selection_var.get()

        try:
            indices = rotate_engine.resolve_pages_to_rotate(text, page_count)
        except split_engine.PageRangeError as exc:
            self.rotate_error_var.set(str(exc))
            self.rotate_status_var.set(f"Status: {exc}")
            messagebox.showerror(
                title="Invalid Page Selection", message=str(exc), parent=self.root,
            )
            return

        degrees = rotate_engine.resolve_clockwise_degrees(
            self.rotate_direction_var.get(), self.rotate_angle_var.get(),
        )
        rotations = rotate_engine.build_rotation_map(indices, degrees)

        # Sensible, project-consistent default filename for the native
        # Save As dialog -- reusing file_manager's existing sanitization/
        # extension helpers rather than inventing a second naming
        # mechanism, exactly like Remove/Extract/Organize Pages do.
        default_name = file_manager.ensure_pdf_extension(
            file_manager.sanitize_windows_filename(
                f"{self.rotate_source.path.stem}_rotated"
            )
        )
        output_path = file_manager.save_pdf_file(
            parent=self.root,
            default_name=default_name,
            title="Save Rotated PDF As",
        )
        if output_path is None:
            self.rotate_status_var.set("Status: Ready")
            return

        self._start_rotate(self.rotate_source.path, rotations, output_path)

    def _start_rotate(
        self, source_path: Path, rotations: Dict[int, int], output_path: Path,
    ) -> None:
        self.rotate_in_progress = True
        self._set_controls_enabled(False)

        self.rotate_status_var.set("Status: Rotating pages...")
        self.rotate_progress_bar.configure(mode="indeterminate")
        self.rotate_progress_bar.start(12)

        pdf_worker.submit(self._rotate_worker, source_path, rotations, output_path)
        self.root.after(80, self._poll_rotate_queue)

    def _rotate_worker(
        self, source_path: Path, rotations: Dict[int, int], output_path: Path,
    ) -> None:
        """Runs on a background thread. Calls
        rotate_engine.rotate_pages_in_pdf() directly. Must not touch any
        tkinter widget; only the thread-safe queue is used to report
        back.
        """
        def report(message: str) -> None:
            self._rotate_queue.put({"type": "progress", "message": message})

        try:
            result_path = rotate_engine.rotate_pages_in_pdf(
                source_path, output_path, rotations,
                progress_callback=report,
            )
            self._rotate_queue.put({
                "type": "done", "success": True,
                "output_path": result_path, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._rotate_queue.put({
                "type": "done", "success": False,
                "output_path": None, "error": str(exc),
            })
        except Exception:
            self._rotate_queue.put({
                "type": "done", "success": False, "output_path": None,
                "error": "An unexpected error occurred while rotating pages.",
            })

    def _poll_rotate_queue(self) -> None:
        try:
            while True:
                item = self._rotate_queue.get_nowait()
                if item["type"] == "progress":
                    self.rotate_status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_rotate_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_rotate_queue)

    def _apply_rotate_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.rotate_progress_bar.stop()
        self.rotate_progress_bar.configure(mode="determinate", value=0)

        self.rotate_in_progress = False

        if item["success"]:
            output_path = item["output_path"]
            self.rotate_status_var.set(
                f"Status: Pages rotated successfully. Saved to "
                f"'{output_path.name}'."
            )
            # A completed rotation has fully consumed its source,
            # mirroring Split PDF's/Remove Pages'/Extract Pages'/
            # Organize Pages' own post-completion behavior: clear it
            # (and the selection text) so the workspace returns to its
            # non-file-selected initial state, rather than leaving a
            # stale source attached that invites an accidental repeat
            # operation on a file that's already been processed. Must
            # happen before _update_rotate_controls_state() below so
            # ROTATE PAGES correctly goes back to "disabled" (it depends
            # on self.rotate_source).
            self.rotate_source = None
            self._update_rotate_source_label()
            self.rotate_selection_var.set("")
        else:
            self.rotate_status_var.set("Status: Rotate Pages failed.")
            messagebox.showerror(
                title="Rotate Pages Failed", message=item["error"], parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Rotate Pages shares the same app-wide busy lock, so its
        # completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # Protect PDF: source file import (Phase 18)
    # ------------------------------------------------------------------

    def _on_protect_select_file_clicked(self) -> None:
        if self._any_operation_in_progress():
            return

        path = file_manager.select_single_pdf_file(parent=self.root)
        if path is None:
            self.protect_status_var.set("Status: Ready")
            return

        self._start_protect_import(path)

    def _start_protect_import(self, path: Path) -> None:
        self._protect_import_in_progress = True
        self._set_controls_enabled(False)

        self.protect_status_var.set("Status: Validating file...")
        self.protect_progress_bar.configure(mode="indeterminate")
        self.protect_progress_bar.start(12)

        pdf_worker.submit(self._protect_import_worker, path)
        self.root.after(80, self._poll_protect_import_queue)

    def _protect_import_worker(self, path: Path) -> None:
        """Runs on a background thread. Only calls pdf_engine (pure
        file-system work) and puts a plain dict on the thread-safe
        queue -- never touches a tkinter widget directly. No password
        is involved at the import stage at all.
        """
        try:
            info = pdf_engine.get_pdf_info(path)
            self._protect_import_queue.put({
                "success": True, "info": info, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._protect_import_queue.put({
                "success": False, "info": None, "error": str(exc),
            })
        except Exception:
            self._protect_import_queue.put({
                "success": False, "info": None,
                "error": "An unexpected error occurred while reading this file.",
            })

    def _poll_protect_import_queue(self) -> None:
        try:
            result = self._protect_import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_protect_import_queue)
            return
        self._apply_protect_import_result(result)

    def _apply_protect_import_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.protect_progress_bar.stop()
        self.protect_progress_bar.configure(mode="determinate", value=0)
        self._protect_import_in_progress = False

        if result["success"]:
            self.protect_source = models.PDFFile(**result["info"])
            self._update_protect_source_label()
            self.protect_status_var.set(
                f"Status: Selected '{self.protect_source.name}'."
            )
        else:
            self.protect_source = None
            self._update_protect_source_label()
            self.protect_status_var.set("Status: Could not read that file.")
            messagebox.showerror(
                title="Invalid PDF", message=result["error"], parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Protect PDF's import shares the same app-wide busy lock, so
        # its completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    def _on_protect_clear_clicked(self) -> None:
        """Resets password/confirm-password (and the permission
        checkboxes back to their default-allowed state) but keeps the
        selected source PDF -- mirrors every other tool's own Clear
        Selection/Reset behavior: the user most likely wants to retype
        a password against the same file, not re-pick the file too.
        Setting the StringVars fires the traces in
        _build_protect_workspace(), which refresh the preview/error/
        button state automatically. This is also how password data is
        actively scrubbed from the UI (see the Phase 18 "password
        lifetime" notes throughout this section) any time the user
        explicitly asks to start over, not only after a completed
        operation.
        """
        if self._any_operation_in_progress():
            return
        self.protect_password_var.set("")
        self.protect_confirm_var.set("")
        self.protect_allow_printing_var.set(True)
        self.protect_allow_copying_var.set(True)
        self.protect_allow_modifying_var.set(True)

    # ------------------------------------------------------------------
    # Protect PDF: the actual protect operation (Phase 18)
    # ------------------------------------------------------------------

    def _on_protect_execute_clicked(self) -> None:
        if self._any_operation_in_progress():
            return
        if self.protect_source is None:
            return  # defensive; button should be disabled without a source

        password = self.protect_password_var.get()
        confirm = self.protect_confirm_var.get()

        try:
            protect_engine.validate_password(password)
        except protect_engine.PasswordError as exc:
            self.protect_error_var.set(str(exc))
            # Deliberately does not include the password (or anything
            # derived from it) in this status line -- str(exc) here is
            # always one of protect_engine.validate_password()'s fixed,
            # generic messages (see that function's docstring), never
            # anything containing the password itself.
            self.protect_status_var.set(f"Status: {exc}")
            messagebox.showerror(
                title="Invalid Password", message=str(exc), parent=self.root,
            )
            return

        if password != confirm:
            message = "Passwords do not match."
            self.protect_error_var.set(message)
            self.protect_status_var.set(f"Status: {message}")
            messagebox.showerror(
                title="Passwords Do Not Match", message=message, parent=self.root,
            )
            return

        permissions = protect_engine.build_permissions(
            allow_printing=self.protect_allow_printing_var.get(),
            allow_copying=self.protect_allow_copying_var.get(),
            allow_modifying=self.protect_allow_modifying_var.get(),
        )

        # Sensible, project-consistent default filename for the native
        # Save As dialog -- reusing file_manager's existing sanitization/
        # extension helpers rather than inventing a second naming
        # mechanism, exactly like every other tool does. Never derived
        # from the password.
        default_name = file_manager.ensure_pdf_extension(
            file_manager.sanitize_windows_filename(
                f"{self.protect_source.path.stem}_protected"
            )
        )
        output_path = file_manager.save_pdf_file(
            parent=self.root,
            default_name=default_name,
            title="Save Protected PDF As",
        )
        if output_path is None:
            self.protect_status_var.set("Status: Ready")
            return

        # The password is read from the StringVars exactly once, right
        # here, and passed directly into the worker thread's argument
        # tuple below -- it is not copied into any other attribute,
        # queue message, log call, or exception anywhere in this
        # method. _start_protect() and _protect_worker() below continue
        # that same discipline; see their own docstrings.
        self._start_protect(
            self.protect_source.path, password, permissions, output_path,
        )

    def _start_protect(
        self, source_path: Path, password: str, permissions: int,
        output_path: Path,
    ) -> None:
        self.protect_in_progress = True
        self._set_controls_enabled(False)

        self.protect_status_var.set("Status: Protecting PDF...")
        self.protect_progress_bar.configure(mode="indeterminate")
        self.protect_progress_bar.start(12)

        pdf_worker.submit(self._protect_worker, source_path, password, permissions, output_path)
        self.root.after(80, self._poll_protect_queue)

    def _protect_worker(
        self, source_path: Path, password: str, permissions: int,
        output_path: Path,
    ) -> None:
        """Runs on a background thread. Calls
        protect_engine.protect_pdf() directly, passing `password`
        straight through as a plain function argument. Must not touch
        any tkinter widget; only the thread-safe queue is used to
        report back -- and, per the Phase 18 "password lifetime"
        requirements, the queue messages below never include the
        password itself, only a success flag, the resulting path, or a
        (password-free) error string. `password` is not copied into any
        wider scope here; it goes out of scope with this function call
        once protect_engine.protect_pdf() returns.
        """
        def report(message: str) -> None:
            self._protect_queue.put({"type": "progress", "message": message})

        try:
            result_path = protect_engine.protect_pdf(
                source_path, output_path, password,
                permissions=permissions, progress_callback=report,
            )
            self._protect_queue.put({
                "type": "done", "success": True,
                "output_path": result_path, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            # str(exc) here is safe to put on the queue: every
            # PDFEngineError protect_engine.py raises is built from a
            # fixed message or from library/filesystem error text, never
            # from `password` -- see protect_engine.py's own docstrings
            # for exactly where each exception's text comes from.
            self._protect_queue.put({
                "type": "done", "success": False,
                "output_path": None, "error": str(exc),
            })
        except Exception:
            self._protect_queue.put({
                "type": "done", "success": False, "output_path": None,
                "error": "An unexpected error occurred while protecting the PDF.",
            })

    def _poll_protect_queue(self) -> None:
        try:
            while True:
                item = self._protect_queue.get_nowait()
                if item["type"] == "progress":
                    self.protect_status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_protect_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_protect_queue)

    def _apply_protect_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.protect_progress_bar.stop()
        self.protect_progress_bar.configure(mode="determinate", value=0)

        self.protect_in_progress = False

        if item["success"]:
            output_path = item["output_path"]
            self.protect_status_var.set(
                f"Status: PDF protected successfully. Saved to "
                f"'{output_path.name}'."
            )
            # A completed protection has fully consumed its source,
            # mirroring every other tool's own post-completion behavior:
            # clear it so the workspace returns to its non-file-selected
            # initial state. The password/confirm StringVars are ALSO
            # always cleared here -- on success AND on failure below --
            # per the Phase 18 "password lifetime" requirements: this is
            # the point where the password this UI was holding has
            # finished being used for anything, successful or not, so
            # there is no remaining reason to keep it in the Tk
            # variables (or, transitively, in Tk's own widget/entry
            # state) a moment longer than necessary. Must happen before
            # _update_protect_controls_state() below so PROTECT PDF
            # correctly goes back to "disabled" (it depends on
            # self.protect_source).
            self.protect_source = None
            self._update_protect_source_label()
        else:
            self.protect_status_var.set("Status: Protect PDF failed.")
            messagebox.showerror(
                title="Protect PDF Failed", message=item["error"], parent=self.root,
            )

        self.protect_password_var.set("")
        self.protect_confirm_var.set("")

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Protect PDF shares the same app-wide busy lock, so its
        # completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # Unlock PDF: source file import (Phase 19)
    # ------------------------------------------------------------------

    def _on_unlock_select_file_clicked(self) -> None:
        if self._any_operation_in_progress():
            return

        path = file_manager.select_single_pdf_file(parent=self.root)
        if path is None:
            self.unlock_status_var.set("Status: Ready")
            return

        self._start_unlock_import(path)

    def _start_unlock_import(self, path: Path) -> None:
        self._unlock_import_in_progress = True
        self._set_controls_enabled(False)

        self.unlock_status_var.set("Status: Validating file...")
        self.unlock_progress_bar.configure(mode="indeterminate")
        self.unlock_progress_bar.start(12)

        pdf_worker.submit(self._unlock_import_worker, path)
        self.root.after(80, self._poll_unlock_import_queue)

    def _unlock_import_worker(self, path: Path) -> None:
        """Runs on a background thread. Only calls unlock_engine (pure
        file-system work) and puts a plain dict on the thread-safe
        queue -- never touches a tkinter widget directly. No password
        is involved at the import stage at all. Uses
        unlock_engine.get_source_info() rather than
        pdf_engine.get_pdf_info(), since (unlike every other tool) the
        selected file is expected to be encrypted, and get_pdf_info()
        would reject it outright.
        """
        try:
            info = unlock_engine.get_source_info(path)
            self._unlock_import_queue.put({
                "success": True, "info": info, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._unlock_import_queue.put({
                "success": False, "info": None, "error": str(exc),
            })
        except Exception:
            self._unlock_import_queue.put({
                "success": False, "info": None,
                "error": "An unexpected error occurred while reading this file.",
            })

    def _poll_unlock_import_queue(self) -> None:
        try:
            result = self._unlock_import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_unlock_import_queue)
            return
        self._apply_unlock_import_result(result)

    def _apply_unlock_import_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.unlock_progress_bar.stop()
        self.unlock_progress_bar.configure(mode="determinate", value=0)
        self._unlock_import_in_progress = False

        if result["success"]:
            self.unlock_source = models.PDFFile(**result["info"])
            self._update_unlock_source_label()
            if self.unlock_source.is_encrypted:
                self.unlock_status_var.set(
                    f"Status: Selected '{self.unlock_source.name}'."
                )
            else:
                # First-class, up-front notice -- the same message
                # _update_unlock_feedback() shows, so the person sees it
                # immediately rather than only discovering it after
                # typing a password and pressing Unlock.
                self.unlock_status_var.set(
                    "Status: This PDF is not password protected."
                )
        else:
            self.unlock_source = None
            self._update_unlock_source_label()
            self.unlock_status_var.set("Status: Could not read that file.")
            messagebox.showerror(
                title="Invalid PDF", message=result["error"], parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Unlock PDF's import shares the same app-wide busy lock, so its
        # completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    def _on_unlock_clear_clicked(self) -> None:
        """Resets the password field but keeps the selected source PDF
        -- mirrors Protect PDF's own Clear Password behavior: the user
        most likely wants to retype a password against the same file,
        not re-pick the file too. Setting the StringVar fires the trace
        in _build_unlock_workspace(), which refreshes the preview/error/
        button state automatically. This is also how password data is
        actively scrubbed from the UI any time the user explicitly asks
        to start over, not only after a completed operation (see the
        Phase 19 "password lifetime" notes throughout this section).
        """
        if self._any_operation_in_progress():
            return
        self.unlock_password_var.set("")

    # ------------------------------------------------------------------
    # Unlock PDF: the actual unlock operation (Phase 19)
    # ------------------------------------------------------------------

    def _on_unlock_execute_clicked(self) -> None:
        """Unlike every other single-source tool's own *_execute_clicked
        handler, this one never opens a native Save As dialog: per the
        Phase 19 spec, Unlock's output path is fully automatic and
        collision-safe (file_manager.generate_unlocked_output_path(),
        writing next to the source), not something the user picks. See
        that function's own docstring for why this tool's UX differs
        from Remove/Extract/Organize/Rotate/Protect here.
        """
        if self._any_operation_in_progress():
            return
        if self.unlock_source is None:
            return  # defensive; button should be disabled without a source

        if not self.unlock_source.is_encrypted:
            # Defensive; the button should already be disabled for a
            # non-encrypted source (see _update_unlock_feedback()) --
            # this guards against a direct programmatic call (as in
            # tests) rather than something reachable through normal use.
            return

        password = self.unlock_password_var.get()
        if not password or not password.strip():
            message = "Enter the password."
            self.unlock_error_var.set(message)
            self.unlock_status_var.set(f"Status: {message}")
            messagebox.showerror(
                title="Password Required", message=message, parent=self.root,
            )
            return

        output_path = file_manager.generate_unlocked_output_path(
            self.unlock_source.path, self.unlock_source.path.parent,
        )

        # The password is read from the StringVar exactly once, right
        # here, and passed directly into the worker thread's argument
        # tuple below -- it is not copied into any other attribute,
        # queue message, log call, or exception anywhere in this
        # method, following the exact same discipline Protect PDF's own
        # _on_protect_execute_clicked() established in Phase 18.
        self._start_unlock(self.unlock_source.path, password, output_path)

    def _start_unlock(
        self, source_path: Path, password: str, output_path: Path,
    ) -> None:
        self.unlock_in_progress = True
        self._set_controls_enabled(False)

        self.unlock_status_var.set("Status: Unlocking PDF...")
        self.unlock_progress_bar.configure(mode="indeterminate")
        self.unlock_progress_bar.start(12)

        pdf_worker.submit(self._unlock_worker, source_path, password, output_path)
        self.root.after(80, self._poll_unlock_queue)

    def _unlock_worker(
        self, source_path: Path, password: str, output_path: Path,
    ) -> None:
        """Runs on a background thread. Calls
        unlock_engine.unlock_pdf() directly, passing `password` straight
        through as a plain function argument. Must not touch any
        tkinter widget; only the thread-safe queue is used to report
        back -- and, per the Phase 19 "password lifetime" requirements,
        the queue messages below never include the password itself,
        only a success flag, the resulting path, or a (password-free)
        error string. `password` is not copied into any wider scope
        here; it goes out of scope with this function call once
        unlock_engine.unlock_pdf() returns.
        """
        def report(message: str) -> None:
            self._unlock_queue.put({"type": "progress", "message": message})

        try:
            result_path = unlock_engine.unlock_pdf(
                source_path, output_path, password, progress_callback=report,
            )
            self._unlock_queue.put({
                "type": "done", "success": True,
                "output_path": result_path, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            # str(exc) here is safe to put on the queue: every
            # PDFEngineError unlock_engine.py raises is built from a
            # fixed message or from library/filesystem error text, never
            # from `password` -- see unlock_engine.py's own docstrings
            # for exactly where each exception's text comes from.
            self._unlock_queue.put({
                "type": "done", "success": False,
                "output_path": None, "error": str(exc),
            })
        except Exception:
            self._unlock_queue.put({
                "type": "done", "success": False, "output_path": None,
                "error": "An unexpected error occurred while unlocking the PDF.",
            })

    def _poll_unlock_queue(self) -> None:
        try:
            while True:
                item = self._unlock_queue.get_nowait()
                if item["type"] == "progress":
                    self.unlock_status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_unlock_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_unlock_queue)

    def _apply_unlock_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.unlock_progress_bar.stop()
        self.unlock_progress_bar.configure(mode="determinate", value=0)

        self.unlock_in_progress = False

        if item["success"]:
            output_path = item["output_path"]
            self.unlock_status_var.set(
                f"Status: PDF unlocked successfully. Saved to "
                f"'{output_path.name}'."
            )
            # A completed unlock has fully consumed its source,
            # mirroring every other tool's own post-completion behavior:
            # clear it so the workspace returns to its non-file-selected
            # initial state. The password StringVar is ALSO always
            # cleared here -- on success AND on failure below -- per the
            # Phase 19 "password lifetime" requirements: this is the
            # point where the password this UI was holding has finished
            # being used for anything, successful or not, so there is no
            # remaining reason to keep it a moment longer. Must happen
            # before _update_unlock_controls_state() below so UNLOCK PDF
            # correctly goes back to "disabled" (it depends on
            # self.unlock_source).
            self.unlock_source = None
            self._update_unlock_source_label()
        else:
            self.unlock_status_var.set("Status: Unlock PDF failed.")
            messagebox.showerror(
                title="Unlock PDF Failed", message=item["error"], parent=self.root,
            )

        self.unlock_password_var.set("")

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Unlock PDF shares the same app-wide busy lock, so its
        # completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # Add Page Numbers: source file import (Phase 20)
    # ------------------------------------------------------------------

    def _on_page_numbers_select_file_clicked(self) -> None:
        if self._any_operation_in_progress():
            return

        path = file_manager.select_single_pdf_file(parent=self.root)
        if path is None:
            self.page_numbers_status_var.set("Status: Ready")
            return

        self._start_page_numbers_import(path)

    def _start_page_numbers_import(self, path: Path) -> None:
        self._page_numbers_import_in_progress = True
        self._set_controls_enabled(False)

        self.page_numbers_status_var.set("Status: Validating file...")
        self.page_numbers_progress_bar.configure(mode="indeterminate")
        self.page_numbers_progress_bar.start(12)

        pdf_worker.submit(self._page_numbers_import_worker, path)
        self.root.after(80, self._poll_page_numbers_import_queue)

    def _page_numbers_import_worker(self, path: Path) -> None:
        """Runs on a background thread. Only calls pdf_engine (pure
        file-system work) and puts a plain dict on the thread-safe
        queue -- never touches a tkinter widget directly.
        """
        try:
            info = pdf_engine.get_pdf_info(path)
            self._page_numbers_import_queue.put({
                "success": True, "info": info, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._page_numbers_import_queue.put({
                "success": False, "info": None, "error": str(exc),
            })
        except Exception:
            self._page_numbers_import_queue.put({
                "success": False, "info": None,
                "error": "An unexpected error occurred while reading this file.",
            })

    def _poll_page_numbers_import_queue(self) -> None:
        try:
            result = self._page_numbers_import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_page_numbers_import_queue)
            return
        self._apply_page_numbers_import_result(result)

    def _apply_page_numbers_import_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.page_numbers_progress_bar.stop()
        self.page_numbers_progress_bar.configure(mode="determinate", value=0)
        self._page_numbers_import_in_progress = False

        if result["success"]:
            self.page_numbers_source = models.PDFFile(**result["info"])
            self._update_page_numbers_source_label()
            self.page_numbers_status_var.set(
                f"Status: Selected '{self.page_numbers_source.name}'."
            )
        else:
            self.page_numbers_source = None
            self._update_page_numbers_source_label()
            self.page_numbers_status_var.set("Status: Could not read that file.")
            messagebox.showerror(
                title="Invalid PDF", message=result["error"], parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Add Page Numbers' import shares the same app-wide busy lock, so
        # its completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # Add Page Numbers: the actual operation (Phase 20)
    # ------------------------------------------------------------------

    def _on_page_numbers_execute_clicked(self) -> None:
        """Unlike every Save-As-dialog tool (Remove/Extract/Organize/
        Rotate/Protect), this one never opens a native Save As dialog --
        per the Phase 20 spec, Add Page Numbers' output path is fully
        automatic and collision-safe
        (file_manager.generate_numbered_output_path(), writing next to
        the source), exactly like Unlock PDF's own equivalent design in
        Phase 19. See that function's own docstring for why.
        """
        if self._any_operation_in_progress():
            return
        if self.page_numbers_source is None:
            return  # defensive; button should be disabled without a source

        page_count = self.page_numbers_source.page_count or 0

        if self.page_numbers_all_pages_var.get():
            page_indices = list(range(page_count))
        else:
            text = self.page_numbers_selection_var.get()
            try:
                page_indices = page_numbers_engine.resolve_pages_to_number(
                    text, page_count,
                )
            except split_engine.PageRangeError as exc:
                self.page_numbers_error_var.set(str(exc))
                self.page_numbers_status_var.set(f"Status: {exc}")
                messagebox.showerror(
                    title="Invalid Page Selection", message=str(exc),
                    parent=self.root,
                )
                return

        try:
            start_number = page_numbers_engine.validate_start_number(
                self.page_numbers_start_var.get()
            )
            font_size = page_numbers_engine.validate_font_size(
                self.page_numbers_font_size_var.get()
            )
            margin = page_numbers_engine.validate_margin(
                self.page_numbers_margin_var.get()
            )
        except page_numbers_engine.PageNumberOptionsError as exc:
            self.page_numbers_error_var.set(str(exc))
            self.page_numbers_status_var.set(f"Status: {exc}")
            messagebox.showerror(
                title="Invalid Option", message=str(exc), parent=self.root,
            )
            return

        position = self.page_numbers_position_var.get()

        output_path = file_manager.generate_numbered_output_path(
            self.page_numbers_source.path, self.page_numbers_source.path.parent,
        )

        self._start_page_numbers(
            self.page_numbers_source.path, output_path, page_indices,
            start_number, position, font_size, margin,
        )

    def _start_page_numbers(
        self, source_path: Path, output_path: Path, page_indices: List[int],
        start_number: int, position: str, font_size: float, margin: float,
    ) -> None:
        self.page_numbers_in_progress = True
        self._set_controls_enabled(False)

        self.page_numbers_status_var.set("Status: Adding page numbers...")
        self.page_numbers_progress_bar.configure(mode="indeterminate")
        self.page_numbers_progress_bar.start(12)

        pdf_worker.submit(
            self._page_numbers_worker,
            source_path, output_path, page_indices, start_number,
            position, font_size, margin,
        )
        self.root.after(80, self._poll_page_numbers_queue)

    def _page_numbers_worker(
        self, source_path: Path, output_path: Path, page_indices: List[int],
        start_number: int, position: str, font_size: float, margin: float,
    ) -> None:
        """Runs on a background thread. Calls
        page_numbers_engine.add_page_numbers() directly. Must not touch
        any tkinter widget; only the thread-safe queue is used to
        report back.
        """
        def report(message: str) -> None:
            self._page_numbers_queue.put({"type": "progress", "message": message})

        try:
            result_path = page_numbers_engine.add_page_numbers(
                source_path, output_path, page_indices,
                start_number=start_number, position=position,
                font_size=font_size, margin=margin, progress_callback=report,
            )
            self._page_numbers_queue.put({
                "type": "done", "success": True,
                "output_path": result_path, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._page_numbers_queue.put({
                "type": "done", "success": False,
                "output_path": None, "error": str(exc),
            })
        except Exception:
            self._page_numbers_queue.put({
                "type": "done", "success": False, "output_path": None,
                "error": "An unexpected error occurred while adding page numbers.",
            })

    def _poll_page_numbers_queue(self) -> None:
        try:
            while True:
                item = self._page_numbers_queue.get_nowait()
                if item["type"] == "progress":
                    self.page_numbers_status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_page_numbers_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_page_numbers_queue)

    def _apply_page_numbers_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.page_numbers_progress_bar.stop()
        self.page_numbers_progress_bar.configure(mode="determinate", value=0)

        self.page_numbers_in_progress = False

        if item["success"]:
            output_path = item["output_path"]
            self.page_numbers_status_var.set(
                f"Status: Page numbers added successfully. Saved to "
                f"'{output_path.name}'."
            )
            # A completed operation has fully consumed its source,
            # mirroring every other tool's own post-completion behavior:
            # clear it so the workspace returns to its non-file-selected
            # initial state. Must happen before
            # _update_page_numbers_controls_state() below so ADD PAGE
            # NUMBERS correctly goes back to "disabled" (it depends on
            # self.page_numbers_source).
            self.page_numbers_source = None
            self._update_page_numbers_source_label()
            self.page_numbers_selection_var.set("")
        else:
            self.page_numbers_status_var.set("Status: Add Page Numbers failed.")
            messagebox.showerror(
                title="Add Page Numbers Failed", message=item["error"],
                parent=self.root,
            )

        self._update_button_states()
        # Bug fix: see the matching comment in _apply_import_results() --
        # Add Page Numbers shares the same app-wide busy lock, so its
        # completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()


    # ------------------------------------------------------------------
    # Add Watermark: source file import (Phase 21)
    # ------------------------------------------------------------------

    def _on_watermark_select_file_clicked(self) -> None:
        if self._any_operation_in_progress():
            return

        path = file_manager.select_single_pdf_file(parent=self.root)
        if path is None:
            self.watermark_status_var.set("Status: Ready")
            return

        self._start_watermark_import(path)

    def _start_watermark_import(self, path: Path) -> None:
        self._watermark_import_in_progress = True
        self._set_controls_enabled(False)

        self.watermark_status_var.set("Status: Validating file...")
        self.watermark_progress_bar.configure(mode="indeterminate")
        self.watermark_progress_bar.start(12)

        pdf_worker.submit(self._watermark_import_worker, path)
        self.root.after(80, self._poll_watermark_import_queue)

    def _watermark_import_worker(self, path: Path) -> None:
        """Runs on a background thread. Only calls pdf_engine (pure
        file-system work) and puts a plain dict on the thread-safe
        queue -- never touches a tkinter widget directly.
        """
        try:
            info = pdf_engine.get_pdf_info(path)
            self._watermark_import_queue.put({
                "success": True, "info": info, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._watermark_import_queue.put({
                "success": False, "info": None, "error": str(exc),
            })
        except Exception:
            self._watermark_import_queue.put({
                "success": False, "info": None,
                "error": "An unexpected error occurred while reading this file.",
            })

    def _poll_watermark_import_queue(self) -> None:
        try:
            result = self._watermark_import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_watermark_import_queue)
            return
        self._apply_watermark_import_result(result)

    def _apply_watermark_import_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.watermark_progress_bar.stop()
        self.watermark_progress_bar.configure(mode="determinate", value=0)
        self._watermark_import_in_progress = False

        if result["success"]:
            self.watermark_source = models.PDFFile(**result["info"])
            self._update_watermark_source_label()
            self.watermark_status_var.set(
                f"Status: Selected '{self.watermark_source.name}'."
            )
        else:
            self.watermark_source = None
            self._update_watermark_source_label()
            self.watermark_status_var.set("Status: Could not read that file.")
            messagebox.showerror(
                title="Invalid PDF", message=result["error"], parent=self.root,
            )

        self._update_button_states()
        # See the matching comment in _apply_import_results() -- Add
        # Watermark's import shares the same app-wide busy lock, so its
        # completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # Add Watermark: the actual operation (Phase 21)
    # ------------------------------------------------------------------

    def _on_watermark_execute_clicked(self) -> None:
        """Like Unlock PDF (Phase 19) and Add Page Numbers (Phase 20),
        and unlike every Save-As-dialog tool (Remove/Extract/Organize/
        Rotate/Protect), this one never opens a native Save As dialog --
        per the Phase 21 spec, Add Watermark's output path is fully
        automatic and collision-safe
        (file_manager.generate_watermarked_output_path(), writing next
        to the source). See that function's own docstring for why.

        Every option is re-validated here, on the main thread, before
        the worker starts -- the button is already disabled for an
        invalid configuration (see _update_watermark_feedback()), so
        this is defense in depth against a direct programmatic call.
        """
        if self._any_operation_in_progress():
            return
        if self.watermark_source is None:
            return  # defensive; button should be disabled without a source

        page_count = self.watermark_source.page_count or 0

        if self.watermark_all_pages_var.get():
            page_indices = None  # None = every page, resolved by the engine
        else:
            selection = self.watermark_selection_var.get()
            try:
                page_indices = watermark_engine.resolve_pages_to_watermark(
                    selection, page_count,
                )
            except split_engine.PageRangeError as exc:
                self.watermark_error_var.set(str(exc))
                self.watermark_status_var.set(f"Status: {exc}")
                messagebox.showerror(
                    title="Invalid Page Selection", message=str(exc),
                    parent=self.root,
                )
                return

        try:
            text = watermark_engine.validate_text(self.watermark_text_var.get())
            font_size = watermark_engine.validate_font_size(
                self.watermark_font_size_var.get()
            )
            opacity = watermark_engine.validate_opacity(
                self.watermark_opacity_var.get()
            )
            rotation = watermark_engine.validate_rotation(
                self.watermark_rotation_var.get()
            )
            position = watermark_engine.validate_position(
                self.watermark_position_var.get()
            )
            color = self._resolve_watermark_color()
        except watermark_engine.WatermarkOptionsError as exc:
            self.watermark_error_var.set(str(exc))
            self.watermark_status_var.set(f"Status: {exc}")
            messagebox.showerror(
                title="Invalid Option", message=str(exc), parent=self.root,
            )
            return

        output_path = file_manager.generate_watermarked_output_path(
            self.watermark_source.path, self.watermark_source.path.parent,
        )

        self._start_watermark(
            self.watermark_source.path, output_path, page_indices, text,
            position, font_size, opacity, rotation, color,
        )

    def _start_watermark(
        self, source_path: Path, output_path: Path,
        page_indices: Optional[List[int]], text: str, position: str,
        font_size: float, opacity: float, rotation: int, color,
    ) -> None:
        self.watermark_in_progress = True
        self._set_controls_enabled(False)

        self.watermark_status_var.set("Status: Adding watermark...")
        self.watermark_progress_bar.configure(mode="indeterminate")
        self.watermark_progress_bar.start(12)

        pdf_worker.submit(
            self._watermark_worker,
            source_path, output_path, page_indices, text, position,
            font_size, opacity, rotation, color,
        )
        self.root.after(80, self._poll_watermark_queue)

    def _watermark_worker(
        self, source_path: Path, output_path: Path,
        page_indices: Optional[List[int]], text: str, position: str,
        font_size: float, opacity: float, rotation: int, color,
    ) -> None:
        """Runs on a background thread. Calls
        watermark_engine.add_watermark() directly. Must not touch any
        tkinter widget; only the thread-safe queue is used to report
        back.
        """
        def report(message: str) -> None:
            self._watermark_queue.put({"type": "progress", "message": message})

        try:
            result_path = watermark_engine.add_watermark(
                source_path, output_path, page_indices,
                text=text, position=position, font_size=font_size,
                opacity=opacity, rotation=rotation, color=color,
                progress_callback=report,
            )
            self._watermark_queue.put({
                "type": "done", "success": True,
                "output_path": result_path, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._watermark_queue.put({
                "type": "done", "success": False,
                "output_path": None, "error": str(exc),
            })
        except Exception:
            self._watermark_queue.put({
                "type": "done", "success": False, "output_path": None,
                "error": "An unexpected error occurred while adding the watermark.",
            })

    def _poll_watermark_queue(self) -> None:
        try:
            while True:
                item = self._watermark_queue.get_nowait()
                if item["type"] == "progress":
                    self.watermark_status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_watermark_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_watermark_queue)

    def _apply_watermark_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.watermark_progress_bar.stop()
        self.watermark_progress_bar.configure(mode="determinate", value=0)

        self.watermark_in_progress = False

        if item["success"]:
            output_path = item["output_path"]
            self.watermark_status_var.set(
                f"Status: Watermark added successfully. Saved to "
                f"'{output_path.name}'."
            )
            # A completed operation has fully consumed its source,
            # mirroring every other tool's own post-completion behavior:
            # clear it so the workspace returns to its non-file-selected
            # initial state. Must happen before
            # _update_watermark_controls_state() below so ADD WATERMARK
            # correctly goes back to "disabled" (it depends on
            # self.watermark_source). The watermark's own settings (text,
            # position, ...) are deliberately kept, so watermarking
            # several files in a row with the same look is one click each.
            self.watermark_source = None
            self._update_watermark_source_label()
            self.watermark_selection_var.set("")
        else:
            self.watermark_status_var.set("Status: Add Watermark failed.")
            messagebox.showerror(
                title="Add Watermark Failed", message=item["error"],
                parent=self.root,
            )

        self._update_button_states()
        # See the matching comment in _apply_import_results() -- Add
        # Watermark shares the same app-wide busy lock, so its
        # completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()


    # ------------------------------------------------------------------
    # Images -> PDF: selecting images (Phase 22)
    # ------------------------------------------------------------------

    def _on_images_to_pdf_select_clicked(self) -> None:
        if self._any_operation_in_progress():
            return

        paths = file_manager.select_image_files(parent=self.root)
        if not paths:
            self.images_to_pdf_status_var.set("Status: Ready")
            return

        self._start_images_to_pdf_import(paths)

    def _start_images_to_pdf_import(self, paths: List[Path]) -> None:
        self._images_to_pdf_import_in_progress = True
        self._set_controls_enabled(False)

        count = len(paths)
        self.images_to_pdf_status_var.set(
            f"Status: Validating {count} image{'s' if count != 1 else ''}..."
        )
        self.images_to_pdf_progress_bar.configure(mode="indeterminate")
        self.images_to_pdf_progress_bar.start(12)

        worker = threading.Thread(
            target=self._images_to_pdf_import_worker, args=(paths,), daemon=True,
        )
        worker.start()
        self.root.after(80, self._poll_images_to_pdf_import_queue)

    def _images_to_pdf_import_worker(self, paths: List[Path]) -> None:
        """Runs on a background thread. Only calls prepare_image_import()
        (pure/file-system work) and puts a plain dict on the thread-safe
        queue -- never touches a tkinter widget directly. Mirrors
        _import_worker()'s own top-level try/except defense-in-depth.
        """
        try:
            results = prepare_image_import(paths)
        except Exception:
            results = {
                "added": [],
                "errors": [
                    (Path(str(p)), "An unexpected error occurred while importing this image.")
                    for p in paths
                ],
            }
        self._images_to_pdf_import_queue.put(results)

    def _poll_images_to_pdf_import_queue(self) -> None:
        try:
            results = self._images_to_pdf_import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_images_to_pdf_import_queue)
            return
        self._apply_images_to_pdf_import_results(results)

    def _apply_images_to_pdf_import_results(self, results: dict) -> None:
        self._assert_main_thread()
        self.images_to_pdf_progress_bar.stop()
        self.images_to_pdf_progress_bar.configure(mode="determinate", value=0)

        added: List[models.ImageFile] = results["added"]
        errors: List[Tuple[Path, str]] = results["errors"]

        for image_file in added:
            self.images_to_pdf_files.append(image_file)

        self._render_images_to_pdf_list()
        self._update_images_to_pdf_feedback()
        self.images_to_pdf_clear_btn.configure(
            state="normal" if self.images_to_pdf_files else "disabled"
        )

        self._images_to_pdf_import_in_progress = False
        # See the matching comment in _apply_import_results() -- Images
        # -> PDF's import shares the same app-wide busy lock, so
        # completion must restore every other tool's controls too.
        self._update_button_states()
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

        parts = []
        if added:
            parts.append(f"Added {len(added)} image{'s' if len(added) != 1 else ''}.")
        if errors:
            n = len(errors)
            parts.append(f"{n} file{'s' if n != 1 else ''} could not be added.")
        if not parts:
            parts.append("No images added.")
        self.images_to_pdf_status_var.set(f"Status: {' '.join(parts)}")

        if errors:
            lines = [f"- {reason}" for _path, reason in errors[:10]]
            if len(errors) > 10:
                lines.append(f"...and {len(errors) - 10} more.")
            messagebox.showwarning(
                title="Some images could not be added",
                message="\n".join(lines), parent=self.root,
            )

    # ------------------------------------------------------------------
    # Images -> PDF: Create PDF (Phase 22)
    # ------------------------------------------------------------------

    def _on_images_to_pdf_execute_clicked(self) -> None:
        """Opens a native Save As dialog (per the Phase 22 requirement
        that this tool -- unlike Watermark/Page Numbers/Unlock, which
        auto-name their output next to the source -- creates a new
        document from arbitrary images, so a Save As dialog is the
        right prompt) and, unless cancelled, starts the background
        conversion.

        Every option is re-validated here, on the main thread, before
        opening the dialog or starting the worker -- the button is
        already disabled for an empty list or invalid margin/page size
        (see _update_images_to_pdf_feedback()), so this is defense in
        depth against a direct programmatic call.
        """
        if self._any_operation_in_progress():
            return
        if not self.images_to_pdf_files:
            return  # defensive; button should be disabled without images

        try:
            page_size = images_to_pdf_engine.validate_page_size(
                self.images_to_pdf_page_size_var.get()
            )
            margin = images_to_pdf_engine.validate_margin(
                self.images_to_pdf_margin_var.get()
            )
            if page_size in images_to_pdf_engine.PAGE_SIZES:
                images_to_pdf_engine.compute_page_geometry(1, 1, page_size, margin)
        except images_to_pdf_engine.ImageOptionsError as exc:
            self.images_to_pdf_error_var.set(str(exc))
            self.images_to_pdf_status_var.set(f"Status: {exc}")
            messagebox.showerror(
                title="Invalid Option", message=str(exc), parent=self.root,
            )
            return

        # Snapshot the exact displayed order as plain Path objects
        # before opening the dialog -- same reasoning as
        # _on_merge_only_clicked()'s own snapshot-before-dialog comment.
        input_paths = [f.path for f in self.images_to_pdf_files]

        output_path = file_manager.save_pdf_file(
            parent=self.root, default_name="images.pdf", title="Save PDF As",
        )
        if output_path is None:
            self.images_to_pdf_status_var.set("Status: Ready")
            return

        self._start_images_to_pdf(input_paths, output_path, page_size, margin)

    def _start_images_to_pdf(
        self, input_paths: List[Path], output_path: Path, page_size: str, margin: float,
    ) -> None:
        self.images_to_pdf_in_progress = True
        self._set_controls_enabled(False)

        self.images_to_pdf_status_var.set(
            f"Status: Creating PDF from {len(input_paths)} image"
            f"{'s' if len(input_paths) != 1 else ''}..."
        )
        self.images_to_pdf_progress_bar.configure(mode="indeterminate")
        self.images_to_pdf_progress_bar.start(12)

        pdf_worker.submit(self._images_to_pdf_worker, input_paths, output_path, page_size, margin)
        self.root.after(80, self._poll_images_to_pdf_queue)

    def _images_to_pdf_worker(
        self, input_paths: List[Path], output_path: Path, page_size: str, margin: float,
    ) -> None:
        """Runs on a background thread. Calls
        images_to_pdf_engine.images_to_pdf() directly. Must not touch
        any tkinter widget; only the thread-safe queue is used to
        report back.
        """
        def report(message: str) -> None:
            self._images_to_pdf_queue.put({"type": "progress", "message": message})

        try:
            result_path = images_to_pdf_engine.images_to_pdf(
                input_paths, output_path, page_size=page_size, margin=margin,
                progress_callback=report,
            )
            self._images_to_pdf_queue.put({
                "type": "done", "success": True,
                "output_path": result_path, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._images_to_pdf_queue.put({
                "type": "done", "success": False,
                "output_path": None, "error": str(exc),
            })
        except Exception:
            self._images_to_pdf_queue.put({
                "type": "done", "success": False, "output_path": None,
                "error": "An unexpected error occurred while creating the PDF.",
            })

    def _poll_images_to_pdf_queue(self) -> None:
        try:
            while True:
                item = self._images_to_pdf_queue.get_nowait()
                if item["type"] == "progress":
                    self.images_to_pdf_status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_images_to_pdf_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_images_to_pdf_queue)

    def _apply_images_to_pdf_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.images_to_pdf_progress_bar.stop()
        self.images_to_pdf_progress_bar.configure(mode="determinate", value=0)

        self.images_to_pdf_in_progress = False

        if item["success"]:
            output_path = item["output_path"]
            self.images_to_pdf_status_var.set(
                f"Status: PDF created successfully. Saved to "
                f"'{output_path.name}'."
            )
            # A completed conversion has fully consumed its image list,
            # mirroring the "source consumed on success" convention
            # established by every single-source tool since Unlock PDF
            # (Phase 19) -- clear it so the workspace returns to its
            # initial, empty-list state. Page size/margin are
            # deliberately kept, so creating several PDFs in a row with
            # the same settings is one Select + one Create each.
            self.images_to_pdf_files.clear()
            self._render_images_to_pdf_list()
            self.images_to_pdf_clear_btn.configure(state="disabled")
        else:
            self.images_to_pdf_status_var.set("Status: Create PDF failed.")
            messagebox.showerror(
                title="Create PDF Failed", message=item["error"], parent=self.root,
            )

        self._update_button_states()
        # See the matching comment in _apply_import_results() -- Images
        # -> PDF shares the same app-wide busy lock, so its completion
        # must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()


    # ------------------------------------------------------------------
    # PDF -> Images: source file import (Phase 23)
    # ------------------------------------------------------------------

    def _on_pdf_to_images_select_file_clicked(self) -> None:
        if self._any_operation_in_progress():
            return

        path = file_manager.select_single_pdf_file(parent=self.root)
        if path is None:
            self.pdf_to_images_status_var.set("Status: Ready")
            return

        self._start_pdf_to_images_import(path)

    def _start_pdf_to_images_import(self, path: Path) -> None:
        self._pdf_to_images_import_in_progress = True
        self._set_controls_enabled(False)

        self.pdf_to_images_status_var.set("Status: Validating file...")
        self.pdf_to_images_progress_bar.configure(mode="indeterminate")
        self.pdf_to_images_progress_bar.start(12)

        pdf_worker.submit(self._pdf_to_images_import_worker, path)
        self.root.after(80, self._poll_pdf_to_images_import_queue)

    def _pdf_to_images_import_worker(self, path: Path) -> None:
        """Runs on a background thread. Only calls pdf_engine (pure
        file-system work) and puts a plain dict on the thread-safe
        queue -- never touches a tkinter widget directly.
        """
        try:
            info = pdf_engine.get_pdf_info(path)
            self._pdf_to_images_import_queue.put({
                "success": True, "info": info, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._pdf_to_images_import_queue.put({
                "success": False, "info": None, "error": str(exc),
            })
        except Exception:
            self._pdf_to_images_import_queue.put({
                "success": False, "info": None,
                "error": "An unexpected error occurred while reading this file.",
            })

    def _poll_pdf_to_images_import_queue(self) -> None:
        try:
            result = self._pdf_to_images_import_queue.get_nowait()
        except queue.Empty:
            self.root.after(80, self._poll_pdf_to_images_import_queue)
            return
        self._apply_pdf_to_images_import_result(result)

    def _apply_pdf_to_images_import_result(self, result: dict) -> None:
        self._assert_main_thread()
        self.pdf_to_images_progress_bar.stop()
        self.pdf_to_images_progress_bar.configure(mode="determinate", value=0)
        self._pdf_to_images_import_in_progress = False

        if result["success"]:
            self.pdf_to_images_source = models.PDFFile(**result["info"])
            self._update_pdf_to_images_source_label()
            self.pdf_to_images_status_var.set(
                f"Status: Selected '{self.pdf_to_images_source.name}'."
            )
        else:
            self.pdf_to_images_source = None
            self._update_pdf_to_images_source_label()
            self.pdf_to_images_status_var.set("Status: Could not read that file.")
            messagebox.showerror(
                title="Invalid PDF", message=result["error"], parent=self.root,
            )

        self._update_button_states()
        # See the matching comment in _apply_import_results() -- PDF ->
        # Images' import shares the same app-wide busy lock, so its
        # completion must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()

    # ------------------------------------------------------------------
    # PDF -> Images: output folder selection (Phase 23)
    # ------------------------------------------------------------------

    def _on_pdf_to_images_choose_folder_clicked(self) -> None:
        """Opens the native folder-selection dialog (file_manager.
        select_output_folder(), already used by Compress-batch and
        Split -- reused here rather than inventing a second one) and
        remembers the choice in self.pdf_to_images_output_dir, shown in
        the workspace, until the person picks a different one.

        Unlike Images -> PDF's Save As dialog (opened fresh on every
        click of Create PDF, because that tool produces exactly one new
        file whose name is the one open question), this tool produces
        MANY files -- the open question here is "which folder", asked
        once, up front, not "what do I name each of N files".
        """
        if self._any_operation_in_progress():
            return

        folder = file_manager.select_output_folder(parent=self.root)
        if folder is None:
            return

        self.pdf_to_images_output_dir = folder
        self._update_pdf_to_images_folder_label()
        self._update_pdf_to_images_feedback()

    # ------------------------------------------------------------------
    # PDF -> Images: the actual operation (Phase 23)
    # ------------------------------------------------------------------

    def _on_pdf_to_images_execute_clicked(self) -> None:
        """Every option is re-validated here, on the main thread, before
        the worker starts -- the button is already disabled for an
        invalid configuration (see _update_pdf_to_images_feedback()), so
        this is defense in depth against a direct programmatic call.
        """
        if self._any_operation_in_progress():
            return
        if self.pdf_to_images_source is None:
            return  # defensive; button should be disabled without a source
        if self.pdf_to_images_output_dir is None:
            return  # defensive; button should be disabled without a folder

        page_count = self.pdf_to_images_source.page_count or 0

        if self.pdf_to_images_all_pages_var.get():
            page_indices = None  # None = every page, resolved by the engine
        else:
            selection = self.pdf_to_images_selection_var.get()
            try:
                page_indices = pdf_to_images_engine.resolve_pages_to_render(
                    selection, page_count,
                )
            except split_engine.PageRangeError as exc:
                self.pdf_to_images_error_var.set(str(exc))
                self.pdf_to_images_status_var.set(f"Status: {exc}")
                messagebox.showerror(
                    title="Invalid Page Selection", message=str(exc),
                    parent=self.root,
                )
                return

        try:
            image_format = pdf_to_images_engine.validate_format(
                self.pdf_to_images_format_var.get()
            )
            dpi = pdf_to_images_engine.validate_dpi(
                self.pdf_to_images_dpi_var.get()
            )
            jpeg_quality = pdf_to_images_engine.DEFAULT_JPEG_QUALITY
            if image_format == "jpeg":
                jpeg_quality = pdf_to_images_engine.validate_jpeg_quality(
                    self.pdf_to_images_jpeg_quality_var.get()
                )
        except pdf_to_images_engine.ImageOptionsError as exc:
            self.pdf_to_images_error_var.set(str(exc))
            self.pdf_to_images_status_var.set(f"Status: {exc}")
            messagebox.showerror(
                title="Invalid Option", message=str(exc), parent=self.root,
            )
            return

        self._start_pdf_to_images(
            self.pdf_to_images_source.path, self.pdf_to_images_output_dir,
            page_indices, image_format, dpi, jpeg_quality,
        )

    def _start_pdf_to_images(
        self, source_path: Path, output_dir: Path,
        page_indices: Optional[List[int]], image_format: str, dpi: float,
        jpeg_quality: int,
    ) -> None:
        self.pdf_to_images_in_progress = True
        self._set_controls_enabled(False)

        self.pdf_to_images_status_var.set("Status: Rendering pages...")
        self.pdf_to_images_progress_bar.configure(mode="indeterminate")
        self.pdf_to_images_progress_bar.start(12)

        pdf_worker.submit(
            self._pdf_to_images_worker,
            source_path, output_dir, page_indices, image_format, dpi, jpeg_quality,
        )
        self.root.after(80, self._poll_pdf_to_images_queue)

    def _pdf_to_images_worker(
        self, source_path: Path, output_dir: Path,
        page_indices: Optional[List[int]], image_format: str, dpi: float,
        jpeg_quality: int,
    ) -> None:
        """Runs on a background thread. Calls
        pdf_to_images_engine.render_pdf_to_images() directly. Must not
        touch any tkinter widget; only the thread-safe queue is used to
        report back.
        """
        def report(message: str) -> None:
            self._pdf_to_images_queue.put({"type": "progress", "message": message})

        try:
            result = pdf_to_images_engine.render_pdf_to_images(
                source_path, output_dir, page_indices,
                image_format=image_format, dpi=dpi, jpeg_quality=jpeg_quality,
                progress_callback=report,
            )
            self._pdf_to_images_queue.put({
                "type": "done", "success": True, "result": result, "error": None,
            })
        except pdf_engine.PDFEngineError as exc:
            self._pdf_to_images_queue.put({
                "type": "done", "success": False, "result": None, "error": str(exc),
            })
        except Exception:
            self._pdf_to_images_queue.put({
                "type": "done", "success": False, "result": None,
                "error": "An unexpected error occurred while converting the PDF.",
            })

    def _poll_pdf_to_images_queue(self) -> None:
        try:
            while True:
                item = self._pdf_to_images_queue.get_nowait()
                if item["type"] == "progress":
                    self.pdf_to_images_status_var.set(f"Status: {item['message']}")
                elif item["type"] == "done":
                    self._apply_pdf_to_images_result(item)
                    return
        except queue.Empty:
            pass
        self.root.after(80, self._poll_pdf_to_images_queue)

    def _apply_pdf_to_images_result(self, item: dict) -> None:
        self._assert_main_thread()
        self.pdf_to_images_progress_bar.stop()
        self.pdf_to_images_progress_bar.configure(mode="determinate", value=0)

        self.pdf_to_images_in_progress = False

        if item["success"]:
            result = item["result"]
            count = result["total_images"]
            self.pdf_to_images_status_var.set(
                f"Status: Created {count} image{'s' if count != 1 else ''} "
                f"in '{self.pdf_to_images_output_dir}'."
            )
            # A completed conversion has fully consumed its source,
            # mirroring the "source consumed on success" convention
            # established since Unlock PDF (Phase 19) -- clear it so
            # the workspace returns to its non-file-selected initial
            # state. The output folder and image settings are
            # deliberately kept, so converting several PDFs in a row
            # into the same folder with the same settings is one
            # Select + one Convert each.
            self.pdf_to_images_source = None
            self._update_pdf_to_images_source_label()
            self.pdf_to_images_selection_var.set("")
        else:
            self.pdf_to_images_status_var.set("Status: Convert to Images failed.")
            messagebox.showerror(
                title="Convert to Images Failed", message=item["error"],
                parent=self.root,
            )

        self._update_button_states()
        # See the matching comment in _apply_import_results() -- PDF ->
        # Images shares the same app-wide busy lock, so its completion
        # must restore every other tool's controls too.
        self._update_split_controls_state()
        self._update_remove_pages_controls_state()
        self._update_extract_controls_state()
        self._update_organize_controls_state()
        self._update_rotate_controls_state()
        self._update_protect_controls_state()
        self._update_unlock_controls_state()
        self._update_page_numbers_controls_state()
        self._update_watermark_controls_state()
        self._update_images_to_pdf_controls_state()
        self._update_pdf_to_images_controls_state()


def run() -> None:
    """Entry point used by app.py to start the GUI event loop."""
    if sys.platform == "win32":
        import wpf_app

        wpf_app.run()
        return
    root = tk.Tk()
    MainWindow(root, settings_path=ui_theme.settings_path())
    root.mainloop()
