#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SyncCompare - compare deux dossiers et aide à les synchroniser à la main.

Dépendance : pip install PySide6
Usage      : python sync_compare.py [dossier_gauche dossier_droite]

Principe
--------
* Vert   : fichier le plus récent (l'autre côté est en orange)
* Bleu   : élément présent d'un seul côté
* Rouge  : conflit (même date mais contenu différent, ou fichier <-> dossier)
* Gris   : identique

Les flèches de la colonne centrale copient dans le sens indiqué. Sur un dossier,
elles copient tout son contenu qui diffère. Rien n'est jamais supprimé.
"""
from __future__ import annotations

import difflib
import fnmatch
import os
import re
import shutil
import stat
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Callable, Optional

from PySide6.QtCore import QEvent, QRect, QSettings, Qt, QThread, QUrl, Signal
from PySide6.QtGui import (
    QAction, QBrush, QColor, QDesktopServices, QFont, QFontDatabase, QIcon,
    QKeySequence, QPainter, QPalette, QPen, QPixmap, QTextCharFormat, QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QDialog, QFileDialog,
    QFileIconProvider, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressBar,
    QProgressDialog, QPushButton, QStackedWidget, QStyledItemDelegate,
    QToolButton, QToolTip, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

APP_NAME = "SyncCompare"
DEFAULT_IGNORE = ("Thumbs.db, desktop.ini, .DS_Store, $RECYCLE.BIN, "
                  "System Volume Information, .Trash-*, .Spotlight-V100, "
                  ".fseventsd, *.syncpart")
TIME_TOLERANCE = 2.0          # FAT/exFAT arrondissent les dates à 2 s
CASE_INSENSITIVE = sys.platform in ("win32", "darwin")
COPY_CHUNK = 1024 * 1024
MAX_DIFF_BYTES = 5 * 1024 * 1024


# ════════════════════════════════════════════════════════════════════════════
#  Cœur : analyse et comparaison (aucune dépendance à Qt)
# ════════════════════════════════════════════════════════════════════════════
class Cancelled(Exception):
    pass


class Status(Enum):
    IDENTICAL = "identical"
    ONLY_LEFT = "only_left"
    ONLY_RIGHT = "only_right"
    LEFT_NEWER = "left_newer"
    RIGHT_NEWER = "right_newer"
    DIFFERENT = "different"      # même date, contenu différent
    MISMATCH = "mismatch"        # fichier d'un côté, dossier de l'autre
    CHILDREN = "children"        # dossier commun dont le contenu diffère


@dataclass
class Node:
    rel: str                     # chemin relatif, séparateur "/"
    is_dir: bool
    size: int = 0
    mtime: float = 0.0

    @property
    def name(self) -> str:
        return self.rel.rsplit("/", 1)[-1]


class Entry:
    """Un élément comparé (fichier ou dossier) présent à gauche et/ou à droite."""
    __slots__ = ("key", "left", "right", "is_dir", "mismatch", "cmp", "status",
                 "parent", "children", "counts", "item")

    def __init__(self, key: str, left: Optional[Node], right: Optional[Node]):
        self.key = key
        self.left = left
        self.right = right
        self.mismatch = False
        self.is_dir = False
        self.cmp = Status.IDENTICAL
        self.status = Status.IDENTICAL
        self.parent: Optional[Entry] = None
        self.children: list[Entry] = []
        # [gauche→droite sûrs, g→d risqués, d→g sûrs, d→g risqués, nb de différences]
        self.counts = [0, 0, 0, 0, 0]
        self.item = None

    @property
    def name(self) -> str:
        return (self.left or self.right).name

    @property
    def rel(self) -> str:
        return (self.left or self.right).rel

    def depth(self) -> int:
        return 0 if self.key == "" else self.key.count("/") + 1

    def can(self, direction: str) -> bool:
        return (self.counts[0] + self.counts[1] > 0) if direction == "LR" \
            else (self.counts[2] + self.counts[3] > 0)


def norm_key(rel: str) -> str:
    return rel.casefold() if CASE_INSENSITIVE else rel


def abs_path(root: str, rel: str) -> str:
    return os.path.join(root, *rel.split("/")) if rel else root


def parse_ignore(text: str) -> list[str]:
    return [p.strip().lower() for p in re.split(r"[,;\n]", text) if p.strip()]


def is_ignored(name: str, patterns: list[str]) -> bool:
    n = name.lower()
    return any(fnmatch.fnmatchcase(n, p) for p in patterns)


def scan_tree(root: str, ignore: list[str], cancel: Callable[[], bool],
              on_progress: Callable[[int], None]) -> tuple[dict[str, Node], list[str]]:
    nodes: dict[str, Node] = {}
    errors: list[str] = []
    stack = [""]
    count = 0
    while stack:
        if cancel():
            raise Cancelled
        rel_dir = stack.pop()
        try:
            with os.scandir(abs_path(root, rel_dir)) as it:
                for de in it:
                    if is_ignored(de.name, ignore):
                        continue
                    rel = f"{rel_dir}/{de.name}" if rel_dir else de.name
                    try:
                        if de.is_symlink():
                            continue
                        if de.is_dir(follow_symlinks=False):
                            nodes[norm_key(rel)] = Node(rel, True)
                            stack.append(rel)
                        elif de.is_file(follow_symlinks=False):
                            st = de.stat(follow_symlinks=False)
                            nodes[norm_key(rel)] = Node(rel, False, st.st_size, st.st_mtime)
                    except OSError as exc:
                        errors.append(f"{rel} : {exc}")
                    count += 1
                    if count % 250 == 0:
                        on_progress(count)
        except OSError as exc:
            errors.append(f"{rel_dir or root} : {exc}")
    on_progress(count)
    return nodes, errors


def files_equal(a: str, b: str, cancel: Callable[[], bool]) -> bool:
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                if cancel():
                    raise Cancelled
                ca, cb = fa.read(COPY_CHUNK), fb.read(COPY_CHUNK)
                if ca != cb:
                    return False
                if not ca:
                    return True
    except OSError:
        return False


def compare_files(l: Node, r: Node, lroot: str, rroot: str, deep: bool,
                  cancel: Callable[[], bool] = lambda: False) -> Status:
    dt = l.mtime - r.mtime
    same_time = abs(dt) <= TIME_TOLERANCE + 0.001
    if l.size == r.size:
        if same_time and not deep:
            return Status.IDENTICAL
        # Même taille mais date différente (ou mode « contenu ») : on vérifie vraiment.
        if files_equal(abs_path(lroot, l.rel), abs_path(rroot, r.rel), cancel):
            return Status.IDENTICAL
    if same_time:
        return Status.DIFFERENT
    return Status.LEFT_NEWER if dt > 0 else Status.RIGHT_NEWER


def natural_key(s: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s.casefold())]


def aggregate(entries: dict[str, Entry]) -> None:
    """Calcule statuts et compteurs, des feuilles vers la racine."""
    for e in sorted(entries.values(), key=lambda x: x.depth(), reverse=True):
        if e.mismatch:
            e.status = Status.MISMATCH
        elif e.left and not e.right:
            e.status = Status.ONLY_LEFT
        elif e.right and not e.left:
            e.status = Status.ONLY_RIGHT
        elif not e.is_dir:
            e.status = e.cmp
        else:
            e.status = Status.IDENTICAL
        c = [0, 0, 0, 0, 0]
        if e.is_dir and e.children:
            for ch in e.children:
                for i in range(5):
                    c[i] += ch.counts[i]
            if e.left and e.right:
                e.status = Status.CHILDREN if c[4] else Status.IDENTICAL
        else:
            s = e.status
            if s is Status.ONLY_LEFT:
                c[0], c[4] = 1, 1
            elif s is Status.ONLY_RIGHT:
                c[2], c[4] = 1, 1
            elif s is Status.LEFT_NEWER:
                c[0], c[3], c[4] = 1, 1, 1
            elif s is Status.RIGHT_NEWER:
                c[2], c[1], c[4] = 1, 1, 1
            elif s is Status.DIFFERENT:
                c[1], c[3], c[4] = 1, 1, 1
            elif s is Status.MISMATCH:
                c[4] = 1
        e.counts = c


def build_entries(lnodes: dict[str, Node], rnodes: dict[str, Node], lroot: str,
                  rroot: str, deep: bool, cancel: Callable[[], bool],
                  progress: Callable[[int, int], None]) -> dict[str, Entry]:
    keys = set(lnodes) | set(rnodes)
    mism = {k for k in keys if k in lnodes and k in rnodes
            and lnodes[k].is_dir != rnodes[k].is_dir}

    def under_mismatch(k: str) -> bool:
        while "/" in k:
            k = k.rsplit("/", 1)[0]
            if k in mism:
                return True
        return False

    root = Entry("", Node("", True), Node("", True))
    root.is_dir = True
    entries: dict[str, Entry] = {"": root}
    todo: list[Entry] = []
    for k in sorted(keys):
        if mism and under_mismatch(k):
            continue
        l, r = lnodes.get(k), rnodes.get(k)
        e = Entry(k, l, r)
        e.mismatch = k in mism
        e.is_dir = (not e.mismatch) and (l or r).is_dir
        entries[k] = e
        if l and r and not e.is_dir and not e.mismatch:
            todo.append(e)
    for i, e in enumerate(todo):
        if cancel():
            raise Cancelled
        e.cmp = compare_files(e.left, e.right, lroot, rroot, deep, cancel)
        progress(i + 1, len(todo))
    for k, e in entries.items():
        if k == "":
            continue
        pk = k.rsplit("/", 1)[0] if "/" in k else ""
        p = entries.get(pk, root)
        e.parent = p
        p.children.append(e)
    for e in entries.values():
        e.children.sort(key=lambda c: (not c.is_dir, natural_key(c.name)))
    aggregate(entries)
    return entries


# ── Plan de copie ───────────────────────────────────────────────────────────
@dataclass
class Job:
    kind: str            # "file" | "mkdir"
    direction: str       # "LR" | "RL"
    src: str
    dst: str
    dst_rel: str
    size: int
    dst_size: int
    overwrite: bool
    risky: bool          # écrase une version plus récente ou différente
    entry: Entry


def dest_rel(e: Entry, side: str) -> str:
    node = getattr(e, side)
    if node:
        return node.rel
    name = (e.left or e.right).name
    p = e.parent
    if p is None or p.key == "":
        return name
    return dest_rel(p, side) + "/" + name


def plan_jobs(selection: list[Entry], direction: str, lroot: str, rroot: str,
              only_safe: bool = False) -> list[Job]:
    lr = direction == "LR"
    src_root, dst_root = (lroot, rroot) if lr else (rroot, lroot)
    dst_side = "right" if lr else "left"
    safe_status = (Status.ONLY_LEFT, Status.LEFT_NEWER) if lr \
        else (Status.ONLY_RIGHT, Status.RIGHT_NEWER)
    jobs: list[Job] = []
    seen: set[int] = set()
    stack = list(selection)
    while stack:
        e = stack.pop()
        if id(e) in seen:
            continue
        seen.add(id(e))
        src = e.left if lr else e.right
        dst = e.right if lr else e.left
        if src is None or e.mismatch:
            continue
        rel = dest_rel(e, dst_side)
        if e.is_dir:
            if dst is None:
                jobs.append(Job("mkdir", direction, abs_path(src_root, src.rel),
                                abs_path(dst_root, rel), rel, 0, 0, False, False, e))
            stack.extend(e.children)
            continue
        if e.status is Status.IDENTICAL:
            continue
        safe = e.status in safe_status
        if only_safe and not safe:
            continue
        jobs.append(Job("file", direction, abs_path(src_root, src.rel),
                        abs_path(dst_root, rel), rel, src.size,
                        dst.size if dst else 0, dst is not None, not safe, e))
    jobs.sort(key=lambda j: (j.entry.key, j.direction))
    return jobs


# ════════════════════════════════════════════════════════════════════════════
#  Threads
# ════════════════════════════════════════════════════════════════════════════
class ScanWorker(QThread):
    progress = Signal(str)
    done = Signal(object, object)       # entries, erreurs
    cancelled = Signal()
    failed = Signal(str)

    def __init__(self, left: str, right: str, ignore: list[str], deep: bool):
        super().__init__()
        self.left, self.right, self.ignore, self.deep = left, right, ignore, deep
        self._cancel = False
        self._last = 0.0

    def cancel(self):
        self._cancel = True

    def _emit(self, msg: str):
        now = time.monotonic()
        if now - self._last > 0.1:
            self._last = now
            self.progress.emit(msg)

    def run(self):
        try:
            def cancel(): return self._cancel
            lnodes, el = scan_tree(self.left, self.ignore, cancel, lambda n: self._emit(
                f"Analyse du dossier de gauche… {n:,} éléments".replace(",", " ")))
            rnodes, er = scan_tree(self.right, self.ignore, cancel, lambda n: self._emit(
                f"Analyse du dossier de droite… {n:,} éléments".replace(",", " ")))
            entries = build_entries(lnodes, rnodes, self.left, self.right, self.deep, cancel,
                                    lambda i, n: self._emit(f"Comparaison du contenu… {i}/{n}"))
            self.done.emit(entries, el + er)
        except Cancelled:
            self.cancelled.emit()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class CopyWorker(QThread):
    progress = Signal(int, str)
    finished_jobs = Signal(list)        # [(Job, erreur|None)]

    def __init__(self, jobs: list[Job]):
        super().__init__()
        self.jobs = jobs
        self._cancel = False
        self._last = 0.0

    def cancel(self):
        self._cancel = True

    def run(self):
        total = sum(j.size for j in self.jobs) or 1
        done = 0
        results: list[tuple[Job, Optional[str]]] = []
        for idx, job in enumerate(self.jobs):
            if self._cancel:
                break
            try:
                if job.kind == "mkdir":
                    os.makedirs(job.dst, exist_ok=True)
                else:
                    done = self._copy_file(job, done, total, idx)
                results.append((job, None))
            except Cancelled:
                break
            except Exception as exc:  # noqa: BLE001
                results.append((job, str(exc)))
        self.finished_jobs.emit(results)

    def _tick(self, done: int, total: int, idx: int, job: Job, force=False):
        now = time.monotonic()
        if force or now - self._last > 0.05:
            self._last = now
            self.progress.emit(int(done * 1000 / total),
                               f"{idx + 1} / {len(self.jobs)}  —  {job.entry.name}")

    def _copy_file(self, job: Job, done: int, total: int, idx: int) -> int:
        os.makedirs(os.path.dirname(job.dst), exist_ok=True)
        tmp = job.dst + ".syncpart"      # copie atomique : jamais de fichier à moitié écrit
        self._tick(done, total, idx, job, force=True)
        try:
            with open(job.src, "rb") as fs, open(tmp, "wb") as fd:
                while True:
                    if self._cancel:
                        raise Cancelled
                    buf = fs.read(COPY_CHUNK)
                    if not buf:
                        break
                    fd.write(buf)
                    done += len(buf)
                    self._tick(done, total, idx, job)
            st = os.stat(job.src)
            try:
                shutil.copymode(job.src, tmp)
            except OSError:
                pass
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            try:
                os.replace(tmp, job.dst)
            except PermissionError:
                os.chmod(job.dst, stat.S_IREAD | stat.S_IWRITE)
                os.replace(tmp, job.dst)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        return done


# ════════════════════════════════════════════════════════════════════════════
#  Formatage et styles
# ════════════════════════════════════════════════════════════════════════════
def fmt_size(n: int) -> str:
    f, i = float(n), 0
    units = ["o", "Ko", "Mo", "Go", "To"]
    while f >= 1024 and i < len(units) - 1:
        f /= 1024
        i += 1
    return f"{int(f)} o" if i == 0 else f"{f:.1f} {units[i]}".replace(".", ",")


def fmt_date(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).strftime("%d/%m/%Y  %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return "?"


def fmt_delta(sec: float) -> str:
    s = abs(int(sec))
    if s < 60:
        return f"{s} s"
    m = s // 60
    if m < 60:
        return f"{m} min"
    h = m // 60
    if h < 48:
        return f"{h} h {m % 60:02d}" if m % 60 else f"{h} h"
    d = h // 24
    return f"{d} j {h % 24} h" if h % 24 else f"{d} j"


def plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n <= 1 else many}"


C_GREEN = QColor(46, 160, 67, 90)
C_AMBER = QColor(219, 148, 38, 75)
C_BLUE = QColor(56, 139, 253, 75)
C_RED = QColor(218, 54, 51, 85)

# statut -> (teinte gauche, teinte droite, teinte état, gras gauche, gras droite)
STATUS_STYLE = {
    Status.IDENTICAL: (None, None, None, False, False),
    Status.CHILDREN: (None, None, None, False, False),
    Status.ONLY_LEFT: (C_BLUE, None, C_BLUE, False, False),
    Status.ONLY_RIGHT: (None, C_BLUE, C_BLUE, False, False),
    Status.LEFT_NEWER: (C_GREEN, C_AMBER, C_GREEN, True, False),
    Status.RIGHT_NEWER: (C_AMBER, C_GREEN, C_GREEN, False, True),
    Status.DIFFERENT: (C_RED, C_RED, C_RED, False, False),
    Status.MISMATCH: (C_RED, C_RED, C_RED, False, False),
}

GROUP_OF = {
    Status.IDENTICAL: "identical", Status.CHILDREN: "identical",
    Status.ONLY_LEFT: "only_left", Status.ONLY_RIGHT: "only_right",
    Status.LEFT_NEWER: "left_newer", Status.RIGHT_NEWER: "right_newer",
    Status.DIFFERENT: "conflict", Status.MISMATCH: "conflict",
}

CHIPS = [
    ("identical", "Identiques", QColor(140, 145, 152), False,
     "Éléments identiques des deux côtés"),
    ("only_left", "Gauche seulement", QColor(56, 139, 253), True,
     "Présents uniquement dans le dossier de gauche"),
    ("only_right", "Droite seulement", QColor(56, 139, 253), True,
     "Présents uniquement dans le dossier de droite"),
    ("left_newer", "Gauche plus récent", QColor(46, 160, 67), True,
     "Présents des deux côtés, la version de gauche est plus récente"),
    ("right_newer", "Droite plus récent", QColor(46, 160, 67), True,
     "Présents des deux côtés, la version de droite est plus récente"),
    ("conflict", "Conflits", QColor(218, 54, 51), True,
     "Même date mais contenu différent, ou fichier d'un côté et dossier de l'autre"),
]

# colonnes
(COL_NAME, COL_SIZE_L, COL_DATE_L, COL_ACT, COL_DATE_R, COL_SIZE_R, COL_STATE) = range(7)
ROLE_KEY = 0x0100        # Qt.UserRole
ROLE_TINT = 0x0101

BTN_W, BTN_GAP = 30, 6
BTN_COLORS = {"good": QColor(46, 160, 67), "warn": QColor(212, 140, 24),
              "mixed": QColor(77, 124, 200)}


def dot_icon(color: QColor, size: int = 12) -> QIcon:
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(color)
    p.setPen(Qt.PenStyle.NoPen)
    p.drawEllipse(1, 1, size - 2, size - 2)
    p.end()
    return QIcon(pm)


def button_rects(cell: QRect) -> tuple[QRect, QRect]:
    """(bouton ← « droite vers gauche », bouton → « gauche vers droite »)."""
    h = min(cell.height() - 6, 22)
    x0 = cell.center().x() - (BTN_W * 2 + BTN_GAP) // 2
    y = cell.center().y() - h // 2
    return QRect(x0, y, BTN_W, h), QRect(x0 + BTN_W + BTN_GAP, y, BTN_W, h)


def button_style(e: Entry, d: str) -> str:
    safe, risky = (e.counts[0], e.counts[1]) if d == "LR" else (e.counts[2], e.counts[3])
    if safe + risky == 0:
        return "off"
    if risky == 0:
        return "good"
    if safe == 0:
        return "warn"
    return "mixed"


def action_tooltip(e: Entry, d: str) -> str:
    frm, to = ("gauche", "droite") if d == "LR" else ("droite", "gauche")
    safe, risky = (e.counts[0], e.counts[1]) if d == "LR" else (e.counts[2], e.counts[3])
    n = safe + risky
    if e.is_dir:
        txt = f"Copier {plural(n, 'élément', 'éléments')} de {frm} vers la {to}"
        if risky:
            txt += f"\n⚠ {plural(risky, 'écrasera', 'écraseront')} une version plus récente ou différente"
        return txt
    if risky:
        return (f"⚠ Écraser la version de {to} (plus récente ou différente) "
                f"par celle de {frm}")
    if e.status in (Status.ONLY_LEFT, Status.ONLY_RIGHT):
        return f"Copier vers la {to} (nouveau fichier)"
    return f"Remplacer la version de {to} par la version plus récente de {frm}"


def apply_theme(app: QApplication, dark: bool) -> None:
    app.setStyle("Fusion")
    R, G = QPalette.ColorRole, QPalette.ColorGroup
    pal = QPalette()
    if dark:
        c = {R.Window: (36, 37, 41), R.WindowText: (228, 230, 234), R.Base: (28, 29, 32),
             R.AlternateBase: (36, 37, 41), R.Text: (228, 230, 234), R.Button: (50, 52, 58),
             R.ButtonText: (228, 230, 234), R.ToolTipBase: (50, 52, 58),
             R.ToolTipText: (228, 230, 234), R.Highlight: (47, 129, 247),
             R.HighlightedText: (255, 255, 255), R.PlaceholderText: (128, 133, 140),
             R.Mid: (72, 75, 82), R.Midlight: (58, 60, 66), R.Light: (80, 83, 90),
             R.Dark: (20, 21, 23), R.Link: (88, 166, 255), R.BrightText: (255, 90, 90)}
        dis = (120, 124, 130)
    else:
        c = {R.Window: (243, 244, 246), R.WindowText: (30, 32, 36), R.Base: (255, 255, 255),
             R.AlternateBase: (248, 249, 250), R.Text: (30, 32, 36), R.Button: (250, 250, 251),
             R.ButtonText: (30, 32, 36), R.ToolTipBase: (255, 255, 235),
             R.ToolTipText: (30, 32, 36), R.Highlight: (47, 129, 247),
             R.HighlightedText: (255, 255, 255), R.PlaceholderText: (140, 145, 152),
             R.Mid: (200, 203, 210), R.Midlight: (228, 230, 235), R.Light: (255, 255, 255),
             R.Dark: (150, 154, 162), R.Link: (9, 105, 218), R.BrightText: (200, 30, 30)}
        dis = (160, 164, 170)
    for role, rgb in c.items():
        pal.setColor(role, QColor(*rgb))
    for role in (R.Text, R.WindowText, R.ButtonText):
        pal.setColor(G.Disabled, role, QColor(*dis))
    app.setPalette(pal)


STYLESHEET = """
QFrame#card { background: palette(base); border: 1px solid palette(mid); border-radius: 10px; }
QLabel#caption { font-weight: 600; }
QLabel#hint { color: palette(placeholder-text); }
QLineEdit { padding: 6px 8px; border: 1px solid palette(mid); border-radius: 6px; background: palette(base); }
QLineEdit:focus { border-color: #2f81f7; }
QLineEdit[invalid="true"] { border-color: #da3633; }
QPushButton, QToolButton#plain { padding: 6px 14px; border-radius: 6px; border: 1px solid palette(mid); background: palette(button); }
QPushButton:hover, QToolButton#plain:hover { background: palette(midlight); }
QPushButton:disabled { color: palette(placeholder-text); }
QPushButton#primary { background: #2f81f7; color: white; border: none; font-weight: 600; padding: 7px 20px; }
QPushButton#primary:hover { background: #1f6feb; }
QPushButton#danger { background: #da3633; color: white; border: none; font-weight: 600; padding: 7px 20px; }
QToolButton#plain::menu-indicator { subcontrol-position: right center; right: 6px; }
QToolButton#chip { padding: 4px 11px; border-radius: 13px; border: 1px solid palette(mid); background: transparent; }
QToolButton#chip:checked { background: rgba(47,129,247,0.20); border-color: #2f81f7; }
QToolButton#chip:hover { border-color: #2f81f7; }
QTreeWidget { border: 1px solid palette(mid); border-radius: 8px; }
QHeaderView::section { padding: 6px 8px; border: none; border-bottom: 1px solid palette(mid); background: palette(window); font-weight: 600; }
QProgressBar { border: 1px solid palette(mid); border-radius: 5px; max-height: 10px; }
QProgressBar::chunk { background: #2f81f7; border-radius: 4px; }
"""


# ════════════════════════════════════════════════════════════════════════════
#  Widgets
# ════════════════════════════════════════════════════════════════════════════
class PathEdit(QLineEdit):
    folderDropped = Signal(str)

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)
        self.setClearButtonEnabled(True)
        self.setProperty("invalid", False)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
        else:
            super().dragEnterEvent(e)

    def dragMoveEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
        else:
            super().dragMoveEvent(e)

    def dropEvent(self, e):
        if e.mimeData().hasUrls():
            p = e.mimeData().urls()[0].toLocalFile()
            if os.path.isfile(p):
                p = os.path.dirname(p)
            self.setText(os.path.normpath(p))
            self.folderDropped.emit(self.text())
            e.acceptProposedAction()
        else:
            super().dropEvent(e)


class Chip(QToolButton):
    def __init__(self, group: str, label: str, color: QColor, checked: bool, tip: str):
        super().__init__()
        self.group, self.label = group, label
        self.setObjectName("chip")
        self.setCheckable(True)
        self.setChecked(checked)
        self.setIcon(dot_icon(color))
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tip)
        self.set_count(0)

    def set_count(self, n: int):
        self.setText(f"{self.label}  {n}")


class RowDelegate(QStyledItemDelegate):
    """Hauteur de ligne confortable, teintes de statut et boutons-flèches."""

    def __init__(self, view: "DiffTree"):
        super().__init__(view)
        self.view = view

    def sizeHint(self, option, index):
        s = super().sizeHint(option, index)
        s.setHeight(max(s.height(), 30))
        return s

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        tint = index.data(ROLE_TINT)
        if isinstance(tint, QColor) and tint.isValid():
            painter.save()
            painter.fillRect(option.rect, tint)
            painter.restore()
        if index.column() == COL_ACT:
            self._paint_buttons(painter, option, index)

    def _paint_buttons(self, painter, option, index):
        key = index.data(ROLE_KEY)
        e = self.view.entries.get(key) if key else None
        if e is None:
            return
        rl, lr = button_rects(option.rect)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for d, rect in (("RL", rl), ("LR", lr)):
            style = button_style(e, d)
            hover = self.view.hover == (key, d)
            if style == "off":
                pen = QPen(QColor(128, 133, 140, 70), 2, Qt.PenStyle.SolidLine,
                           Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            else:
                col = BTN_COLORS[style]
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(col.lighter(118) if hover else col)
                painter.drawRoundedRect(rect, 6, 6)
                pen = QPen(QColor(255, 255, 255), 2, Qt.PenStyle.SolidLine,
                           Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            cx, cy, L = rect.center().x(), rect.center().y(), 7
            if d == "LR":
                painter.drawLine(cx - L, cy, cx + L, cy)
                painter.drawLine(cx + L, cy, cx + L - 5, cy - 5)
                painter.drawLine(cx + L, cy, cx + L - 5, cy + 5)
            else:
                painter.drawLine(cx - L, cy, cx + L, cy)
                painter.drawLine(cx - L, cy, cx - L + 5, cy - 5)
                painter.drawLine(cx - L, cy, cx - L + 5, cy + 5)
        painter.restore()


class DiffTree(QTreeWidget):
    copyRequested = Signal(object, str)         # entry, "LR" | "RL"

    def __init__(self):
        super().__init__()
        self.entries: dict[str, Entry] = {}
        self.hover: Optional[tuple[str, str]] = None
        self._press: Optional[tuple[str, str]] = None
        self.setMouseTracking(True)
        self.setUniformRowHeights(True)
        self.setIndentation(20)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setHeaderLabels(["Nom", "Taille  G", "Modifié  G", "⇄", "Modifié  D",
                              "Taille  D", "État"])
        self.setItemDelegate(RowDelegate(self))
        hdr = self.header()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        for col, w in ((COL_SIZE_L, 84), (COL_DATE_L, 150), (COL_ACT, 92),
                       (COL_DATE_R, 150), (COL_SIZE_R, 84), (COL_STATE, 250)):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            hdr.resizeSection(col, w)
        hdr.setSectionResizeMode(COL_ACT, QHeaderView.ResizeMode.Fixed)

    def hit(self, pos) -> Optional[tuple[Entry, str]]:
        idx = self.indexAt(pos)
        if not idx.isValid() or idx.column() != COL_ACT:
            return None
        e = self.entries.get(idx.data(ROLE_KEY))
        if e is None:
            return None
        rl, lr = button_rects(self.visualRect(idx))
        if rl.contains(pos) and e.can("RL"):
            return e, "RL"
        if lr.contains(pos) and e.can("LR"):
            return e, "LR"
        return None

    def mouseMoveEvent(self, ev):
        h = self.hit(ev.position().toPoint())
        new = (h[0].key, h[1]) if h else None
        if new != self.hover:
            self.hover = new
            self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if new
                                      else Qt.CursorShape.ArrowCursor)
            self.viewport().update()
        super().mouseMoveEvent(ev)

    def leaveEvent(self, ev):
        self.hover = None
        self.viewport().update()
        super().leaveEvent(ev)

    def mousePressEvent(self, ev):
        h = self.hit(ev.position().toPoint()) if ev.button() == Qt.MouseButton.LeftButton else None
        if h:
            self._press = (h[0].key, h[1])
            ev.accept()
            return
        self._press = None
        super().mousePressEvent(ev)

    def mouseReleaseEvent(self, ev):
        if self._press is not None and ev.button() == Qt.MouseButton.LeftButton:
            h = self.hit(ev.position().toPoint())
            press, self._press = self._press, None
            if h and (h[0].key, h[1]) == press:
                self.copyRequested.emit(h[0], h[1])
            ev.accept()
            return
        super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        if self.hit(ev.position().toPoint()):
            ev.accept()
            return
        super().mouseDoubleClickEvent(ev)

    def viewportEvent(self, ev):
        if ev.type() == QEvent.Type.ToolTip:
            h = self.hit(ev.pos())
            if h:
                QToolTip.showText(ev.globalPos(), action_tooltip(*h), self.viewport())
                return True
        return super().viewportEvent(ev)


class DiffDialog(QDialog):
    """Différences ligne à ligne entre deux versions d'un fichier texte."""

    def __init__(self, e: Entry, lpath: str, rpath: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Différences — {e.name}")
        self.resize(1000, 700)
        lay = QVBoxLayout(self)
        info = QLabel(
            f"<b>Gauche</b> : {fmt_size(e.left.size)} · {fmt_date(e.left.mtime)}"
            f"&nbsp;&nbsp;&nbsp;&nbsp;<b>Droite</b> : {fmt_size(e.right.size)} · {fmt_date(e.right.mtime)}")
        legend = QLabel("<span style='color:#da3633'>■</span> ligne seulement à gauche   "
                        "<span style='color:#2ea043'>■</span> ligne seulement à droite")
        legend.setObjectName("hint")
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        lay.addWidget(info)
        lay.addWidget(legend)
        lay.addWidget(view, 1)
        try:
            a, b = self._load(lpath), self._load(rpath)
        except ValueError as exc:
            view.setPlainText(str(exc))
            return
        cur = view.textCursor()
        any_line = False
        for line in difflib.unified_diff(a, b, "Gauche", "Droite", lineterm="", n=3):
            fmt = QTextCharFormat()
            if line.startswith(("---", "+++")):
                fmt.setFontWeight(QFont.Weight.Bold)
            elif line.startswith("@@"):
                fmt.setForeground(QColor(88, 140, 230))
            elif line.startswith("-"):
                fmt.setBackground(QColor(218, 54, 51, 80))
                any_line = True
            elif line.startswith("+"):
                fmt.setBackground(QColor(46, 160, 67, 80))
                any_line = True
            cur.insertText(line + "\n", fmt)
        if not any_line:
            view.setPlainText("Aucune différence dans le texte (fins de ligne ou encodage ?).")
        view.moveCursor(QTextCursor.MoveOperation.Start)

    @staticmethod
    def _load(path: str) -> list[str]:
        with open(path, "rb") as f:
            data = f.read(MAX_DIFF_BYTES + 1)
        if len(data) > MAX_DIFF_BYTES:
            raise ValueError("Fichier trop volumineux pour l'affichage des différences.")
        if b"\0" in data[:8192]:
            raise ValueError("Fichier binaire : l'affichage ligne à ligne n'est pas possible.")
        for enc in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                return data.decode(enc).splitlines()
            except UnicodeDecodeError:
                continue
        return data.decode("utf-8", errors="replace").splitlines()


# ════════════════════════════════════════════════════════════════════════════
#  Fenêtre principale
# ════════════════════════════════════════════════════════════════════════════
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} — Comparateur de dossiers")
        self.resize(1280, 780)
        self.settings = QSettings(APP_NAME, APP_NAME)
        self.entries: dict[str, Entry] = {}
        self.root: Optional[Entry] = None
        self.left_root = self.right_root = ""
        self.scan_worker: Optional[ScanWorker] = None
        self.copy_worker: Optional[CopyWorker] = None
        self.icons = QFileIconProvider()
        self.icon_dir = self.icons.icon(QFileIconProvider.IconType.Folder)
        self.icon_file = self.icons.icon(QFileIconProvider.IconType.File)
        self._build_ui()
        self._build_menus()
        self._load_settings()

    # ── construction de l'interface ────────────────────────────────────────
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        v = QVBoxLayout(central)
        v.setContentsMargins(14, 12, 14, 8)
        v.setSpacing(10)

        # chemins
        self.card = QFrame()
        self.card.setObjectName("card")
        g = QGridLayout(self.card)
        g.setContentsMargins(14, 12, 14, 12)
        g.setHorizontalSpacing(8)
        g.setVerticalSpacing(6)
        cap_l, cap_r = QLabel("📁  Dossier de gauche"), QLabel("📁  Dossier de droite")
        cap_l.setObjectName("caption")
        cap_r.setObjectName("caption")
        self.left_edit, self.right_edit = PathEdit(), PathEdit()
        self.left_edit.setPlaceholderText("Choisissez ou déposez un dossier ici (ex. sur le PC)")
        self.right_edit.setPlaceholderText("Choisissez ou déposez un dossier ici (ex. la clé USB)")
        b_l, b_r = QPushButton("Parcourir…"), QPushButton("Parcourir…")
        self.swap_btn = QToolButton()
        self.swap_btn.setObjectName("plain")
        self.swap_btn.setText("⇄")
        self.swap_btn.setToolTip("Inverser gauche et droite")
        self.swap_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        g.addWidget(cap_l, 0, 0, 1, 2)
        g.addWidget(cap_r, 0, 3, 1, 2)
        g.addWidget(self.left_edit, 1, 0)
        g.addWidget(b_l, 1, 1)
        g.addWidget(self.swap_btn, 1, 2)
        g.addWidget(self.right_edit, 1, 3)
        g.addWidget(b_r, 1, 4)
        g.setColumnStretch(0, 1)
        g.setColumnStretch(3, 1)
        v.addWidget(self.card)

        # options + bouton comparer
        self.opts = QWidget()
        o = QHBoxLayout(self.opts)
        o.setContentsMargins(0, 0, 0, 0)
        o.setSpacing(10)
        lbl = QLabel("Ignorer :")
        lbl.setObjectName("hint")
        self.ignore_edit = QLineEdit(DEFAULT_IGNORE)
        self.ignore_edit.setToolTip("Noms ou motifs à ignorer, séparés par des virgules (jokers * ? acceptés)")
        self.deep_check = QCheckBox("Comparer aussi le contenu des fichiers de même taille et même date")
        self.deep_check.setToolTip("Plus lent, mais détecte les fichiers modifiés sans changement de date")
        o.addWidget(lbl)
        o.addWidget(self.ignore_edit, 1)
        o.addWidget(self.deep_check)
        self.compare_btn = QPushButton("🔍  Comparer   (F5)")
        self.compare_btn.setObjectName("primary")
        self.compare_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        row = QHBoxLayout()
        row.addWidget(self.opts, 1)
        row.addWidget(self.compare_btn)
        v.addLayout(row)

        # filtres
        f = QHBoxLayout()
        f.setSpacing(6)
        self.chips = [Chip(*c) for c in CHIPS]
        for c in self.chips:
            f.addWidget(c)
            c.toggled.connect(self.apply_filter)
        f.addStretch(1)
        self.search = QLineEdit()
        self.search.setPlaceholderText("🔎  Filtrer par nom…   (Ctrl+F)")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedWidth(260)
        self.search.textChanged.connect(self.apply_filter)
        f.addWidget(self.search)
        b_exp, b_col = QToolButton(), QToolButton()
        for b, t, tip in ((b_exp, "＋", "Tout déplier"), (b_col, "－", "Tout replier")):
            b.setObjectName("plain")
            b.setText(t)
            b.setToolTip(tip)
        b_exp.clicked.connect(lambda: self.tree.expandAll())
        b_col.clicked.connect(lambda: self.tree.collapseAll())
        f.addWidget(b_exp)
        f.addWidget(b_col)
        v.addLayout(f)

        # arbre / message
        self.tree = DiffTree()
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.on_context_menu)
        self.tree.copyRequested.connect(self.on_copy_requested)
        self.tree.itemDoubleClicked.connect(self.on_double_click)
        self.empty = QLabel("Choisissez deux dossiers puis cliquez sur « Comparer ».")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setObjectName("hint")
        f2 = self.empty.font()
        f2.setPointSize(f2.pointSize() + 3)
        self.empty.setFont(f2)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.tree)
        v.addWidget(self.stack, 1)

        # barre d'actions
        self.bottom = QWidget()
        h = QHBoxLayout(self.bottom)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        self.btn_to_left = QPushButton("←  Copier la sélection vers la gauche")
        self.btn_to_right = QPushButton("Copier la sélection vers la droite  →")
        self.sync_btn = QToolButton()
        self.sync_btn.setObjectName("plain")
        self.sync_btn.setText("⇄  Synchroniser tout…")
        self.sync_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.summary = QLabel("")
        h.addWidget(self.btn_to_left)
        h.addWidget(self.btn_to_right)
        h.addWidget(self.sync_btn)
        h.addStretch(1)
        h.addWidget(self.summary)
        v.addWidget(self.bottom)

        # barre d'état
        self.status_lbl = QLabel("")
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedWidth(160)
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.statusBar().addWidget(self.status_lbl, 1)
        self.statusBar().addPermanentWidget(self.progress)

        # connexions
        b_l.clicked.connect(lambda: self.browse(self.left_edit))
        b_r.clicked.connect(lambda: self.browse(self.right_edit))
        self.left_edit.folderDropped.connect(lambda _p: self.auto_compare())
        self.right_edit.folderDropped.connect(lambda _p: self.auto_compare())
        self.left_edit.textChanged.connect(lambda: self.validate(self.left_edit))
        self.right_edit.textChanged.connect(lambda: self.validate(self.right_edit))
        self.left_edit.returnPressed.connect(self.start_compare)
        self.right_edit.returnPressed.connect(self.start_compare)
        self.swap_btn.clicked.connect(self.swap_sides)
        self.compare_btn.clicked.connect(self.start_compare)
        self.btn_to_right.clicked.connect(lambda: self.copy_selection("LR"))
        self.btn_to_left.clicked.connect(lambda: self.copy_selection("RL"))
        self.tree.itemSelectionChanged.connect(self.update_buttons)
        self.update_buttons()

    def _build_menus(self):
        mb = self.menuBar()
        m_file = mb.addMenu("&Fichier")
        self.act_compare = QAction("Comparer", self, shortcut=QKeySequence("F5"))
        self.act_compare.triggered.connect(self.start_compare)
        act_quit = QAction("Quitter", self, shortcut=QKeySequence("Ctrl+Q"))
        act_quit.triggered.connect(self.close)
        m_file.addAction(self.act_compare)
        m_file.addSeparator()
        m_file.addAction(act_quit)

        self.sync_actions = [
            QAction("→  Copier tout vers la droite (nouveaux + plus récents)", self),
            QAction("←  Copier tout vers la gauche (nouveaux + plus récents)", self),
            QAction("⇄  Fusionner dans les deux sens (le plus récent gagne)", self),
        ]
        self.sync_actions[0].triggered.connect(lambda: self.sync_all("LR"))
        self.sync_actions[1].triggered.connect(lambda: self.sync_all("RL"))
        self.sync_actions[2].triggered.connect(lambda: self.sync_all("BOTH"))
        for build in (mb.addMenu("&Synchroniser"), QMenu(self)):
            for a in self.sync_actions:
                build.addAction(a)
            if build.parent() is self:
                self.sync_btn.setMenu(build)

        m_view = mb.addMenu("&Affichage")
        self.act_dark = QAction("Thème sombre", self, checkable=True)
        self.act_dark.toggled.connect(self.set_dark)
        act_find = QAction("Filtrer par nom", self, shortcut=QKeySequence("Ctrl+F"))
        act_find.triggered.connect(lambda: (self.search.setFocus(), self.search.selectAll()))
        act_right = QAction("Copier la sélection vers la droite", self, shortcut=QKeySequence("Ctrl+Right"))
        act_left = QAction("Copier la sélection vers la gauche", self, shortcut=QKeySequence("Ctrl+Left"))
        act_right.triggered.connect(lambda: self.copy_selection("LR"))
        act_left.triggered.connect(lambda: self.copy_selection("RL"))
        m_view.addAction(self.act_dark)
        m_view.addAction(act_find)
        m_view.addSeparator()
        m_view.addAction(act_right)
        m_view.addAction(act_left)

    # ── réglages ───────────────────────────────────────────────────────────
    def _load_settings(self):
        self.left_edit.setText(self.settings.value("left", "", str))
        self.right_edit.setText(self.settings.value("right", "", str))
        self.ignore_edit.setText(self.settings.value("ignore", DEFAULT_IGNORE, str))
        self.deep_check.setChecked(self.settings.value("deep", False, bool))
        self.act_dark.setChecked(self.settings.value("dark", False, bool))
        geo = self.settings.value("geometry")
        if geo:
            self.restoreGeometry(geo)
        self.validate(self.left_edit)
        self.validate(self.right_edit)

    def closeEvent(self, ev):
        for w in (self.scan_worker, self.copy_worker):
            if w and w.isRunning():
                w.cancel()
                w.wait(3000)
        s = self.settings
        s.setValue("left", self.left_edit.text())
        s.setValue("right", self.right_edit.text())
        s.setValue("ignore", self.ignore_edit.text())
        s.setValue("deep", self.deep_check.isChecked())
        s.setValue("dark", self.act_dark.isChecked())
        s.setValue("geometry", self.saveGeometry())
        super().closeEvent(ev)

    def set_dark(self, dark: bool):
        app = QApplication.instance()
        apply_theme(app, dark)
        app.setStyleSheet("")            # force le recalcul des couleurs palette(...)
        app.setStyleSheet(STYLESHEET)
        if self.root:
            self.build_tree()
            self.apply_filter()

    # ── chemins ────────────────────────────────────────────────────────────
    def validate(self, edit: PathEdit):
        txt = edit.text().strip()
        bad = bool(txt) and not os.path.isdir(txt)
        if edit.property("invalid") != bad:
            edit.setProperty("invalid", bad)
            edit.style().unpolish(edit)
            edit.style().polish(edit)
        edit.setToolTip("Dossier introuvable" if bad else "")

    def browse(self, edit: PathEdit):
        start = edit.text().strip() or os.path.expanduser("~")
        d = QFileDialog.getExistingDirectory(self, "Choisir un dossier", start)
        if d:
            edit.setText(os.path.normpath(d))
            self.auto_compare()

    def auto_compare(self):
        if os.path.isdir(self.left_edit.text().strip()) and os.path.isdir(self.right_edit.text().strip()):
            self.start_compare()

    def swap_sides(self):
        l, r = self.left_edit.text(), self.right_edit.text()
        self.left_edit.setText(r)
        self.right_edit.setText(l)
        self.auto_compare()

    def set_paths(self, left: str, right: str, compare: bool = True):
        self.left_edit.setText(left)
        self.right_edit.setText(right)
        if compare:
            self.start_compare()

    # ── comparaison ────────────────────────────────────────────────────────
    def set_busy(self, busy: bool):
        for w in (self.card, self.opts, self.bottom, self.tree):
            w.setEnabled(not busy)
        self.progress.setVisible(busy)
        self.compare_btn.setText("✖  Annuler" if busy else "🔍  Comparer   (F5)")
        self.compare_btn.setObjectName("danger" if busy else "primary")
        self.compare_btn.style().unpolish(self.compare_btn)
        self.compare_btn.style().polish(self.compare_btn)

    def start_compare(self):
        if self.scan_worker and self.scan_worker.isRunning():
            self.scan_worker.cancel()
            return
        if self.copy_worker and self.copy_worker.isRunning():
            return
        left, right = self.left_edit.text().strip(), self.right_edit.text().strip()
        if not (os.path.isdir(left) and os.path.isdir(right)):
            QMessageBox.warning(self, APP_NAME, "Choisissez deux dossiers existants.")
            return
        if os.path.realpath(left) == os.path.realpath(right):
            QMessageBox.warning(self, APP_NAME, "Les deux dossiers choisis sont identiques.")
            return
        self.left_root, self.right_root = left, right
        w = ScanWorker(left, right, parse_ignore(self.ignore_edit.text()), self.deep_check.isChecked())
        w.progress.connect(self.status_lbl.setText)
        w.done.connect(self._on_scan_done)
        w.cancelled.connect(self._on_scan_cancelled)
        w.failed.connect(self._on_scan_failed)
        self.scan_worker = w
        self.status_lbl.setText("Analyse en cours…")
        self.set_busy(True)
        w.start()

    def _on_scan_cancelled(self):
        self.set_busy(False)
        self.status_lbl.setText("Comparaison annulée.")

    def _on_scan_failed(self, msg: str):
        self.set_busy(False)
        self.status_lbl.setText("Erreur pendant la comparaison.")
        QMessageBox.critical(self, APP_NAME, f"La comparaison a échoué :\n{msg}")

    def _on_scan_done(self, entries: dict, errors: list):
        self.entries = entries
        self.root = entries[""]
        self.tree.entries = entries
        self.set_busy(False)
        self.build_tree()
        self.tree.expandAll()
        self.apply_filter()
        self.status_lbl.setText(
            "Comparaison terminée" + (f"  ·  ⚠ {plural(len(errors), 'élément illisible', 'éléments illisibles')}"
                                       if errors else ""))
        if errors:
            box = QMessageBox(QMessageBox.Icon.Warning, APP_NAME,
                              f"{plural(len(errors), 'élément n’a pas pu être lu', 'éléments n’ont pas pu être lus')} "
                              "(droits d'accès, disque retiré…). Ils sont absents de la comparaison.", parent=self)
            box.setDetailedText("\n".join(errors[:500]))
            box.exec()

    # ── arbre ──────────────────────────────────────────────────────────────
    def build_tree(self):
        self.tree.setUpdatesEnabled(False)
        self.tree.clear()
        top = self.tree.invisibleRootItem()

        def add(e: Entry, parent_item):
            it = QTreeWidgetItem(parent_item)
            e.item = it
            it.setData(COL_NAME, ROLE_KEY, e.key)
            it.setData(COL_ACT, ROLE_KEY, e.key)
            self.fill_item(e)
            for c in e.children:
                add(c, it)

        for c in self.root.children:
            add(c, top)
        self.tree.setUpdatesEnabled(True)
        self.update_stats()

    def fill_item(self, e: Entry):
        it = e.item
        it.setText(COL_NAME, e.name)
        it.setIcon(COL_NAME, self.icon_dir if e.is_dir else self.icon_file)
        tip = []
        if e.left:
            tip.append("Gauche : " + abs_path(self.left_root, e.left.rel))
        if e.right:
            tip.append("Droite : " + abs_path(self.right_root, e.right.rel))
        it.setToolTip(COL_NAME, "\n".join(tip))

        s = e.status
        tl, tr, ts, bl, br = STATUS_STYLE[s]
        right_al = int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        for node, cs, cd, tint, bold in ((e.left, COL_SIZE_L, COL_DATE_L, tl, bl),
                                         (e.right, COL_SIZE_R, COL_DATE_R, tr, br)):
            file_node = node is not None and not node.is_dir
            it.setText(cs, fmt_size(node.size) if file_node else "")
            it.setText(cd, fmt_date(node.mtime) if file_node else "")
            it.setTextAlignment(cs, right_al)
            for col in (cs, cd):
                it.setData(col, ROLE_TINT, tint)
                f = it.font(col)
                f.setBold(bold)
                it.setFont(col, f)

        state = ""
        if s is Status.IDENTICAL:
            state = "Identique"
        elif s is Status.ONLY_LEFT:
            state = "Seulement à gauche"
        elif s is Status.ONLY_RIGHT:
            state = "Seulement à droite"
        elif s in (Status.LEFT_NEWER, Status.RIGHT_NEWER):
            side = "Gauche" if s is Status.LEFT_NEWER else "Droite"
            state = f"{side} plus récent (+{fmt_delta(e.left.mtime - e.right.mtime)})"
        elif s is Status.DIFFERENT:
            state = "Contenu différent, même date"
        elif s is Status.MISMATCH:
            state = "Dossier d'un côté, fichier de l'autre"
        elif s is Status.CHILDREN:
            state = plural(e.counts[4], "différence", "différences")
        it.setText(COL_STATE, state)
        it.setData(COL_STATE, ROLE_TINT, ts)
        it.setData(COL_ACT, ROLE_TINT, None)

        dim = QBrush(QApplication.palette().color(QPalette.ColorRole.PlaceholderText))
        for col in range(7):
            it.setData(col, Qt.ItemDataRole.ForegroundRole, dim if s is Status.IDENTICAL else None)

    def refresh_entries(self, touched: list[Entry]):
        seen: dict[int, Entry] = {}
        for e in touched:
            x = e
            while x is not None and x.key != "":
                seen[id(x)] = x
                x = x.parent
        self.tree.setUpdatesEnabled(False)
        for x in seen.values():
            self.fill_item(x)
        self.tree.setUpdatesEnabled(True)
        self.tree.viewport().update()
        self.update_stats()
        self.apply_filter()

    def apply_filter(self, *_):
        if not self.root:
            return
        allowed = {c.group for c in self.chips if c.isChecked()}
        text = self.search.text().strip().casefold()
        self.tree.setUpdatesEnabled(False)
        any_vis = False
        for c in self.root.children:
            if self._filter_entry(c, allowed, text):
                any_vis = True
        self.tree.setUpdatesEnabled(True)
        if any_vis:
            self.stack.setCurrentWidget(self.tree)
        else:
            if self.root.counts[4] == 0:
                self.empty.setText("✅  Les deux dossiers sont identiques.")
            else:
                self.empty.setText("Aucun élément ne correspond aux filtres actuels.")
            self.stack.setCurrentWidget(self.empty)

    def _filter_entry(self, e: Entry, allowed: set, text: str) -> bool:
        if e.is_dir and e.children:
            vis = False
            for c in e.children:
                if self._filter_entry(c, allowed, text):
                    vis = True
        else:
            vis = GROUP_OF[e.status] in allowed and (not text or text in e.rel.casefold())
        e.item.setHidden(not vis)
        return vis

    def update_stats(self):
        counts = {c.group: 0 for c in self.chips}
        for e in self.entries.values():
            if e.key and not e.is_dir:
                counts[GROUP_OF[e.status]] += 1
        for c in self.chips:
            c.set_count(counts[c.group])
        c = self.root.counts
        self.summary.setText(
            f"→ {c[0] + c[1]} à copier vers la droite    ← {c[2] + c[3]} vers la gauche    "
            f"⚠ {plural(counts['conflict'], 'conflit', 'conflits')}    "
            f"✓ {plural(counts['identical'], 'identique', 'identiques')}")

    def update_buttons(self):
        sel = self.selected_entries()
        self.btn_to_right.setEnabled(any(e.can("LR") for e in sel))
        self.btn_to_left.setEnabled(any(e.can("RL") for e in sel))

    def selected_entries(self) -> list[Entry]:
        out = []
        for it in self.tree.selectedItems():
            e = self.entries.get(it.data(COL_NAME, ROLE_KEY))
            if e:
                out.append(e)
        return out

    # ── menu contextuel, ouverture, diff ───────────────────────────────────
    def on_context_menu(self, pos):
        sel = self.selected_entries()
        if not sel:
            return
        e = sel[0]
        m = QMenu(self)
        a_r = m.addAction("Copier vers la droite  →")
        a_l = m.addAction("←  Copier vers la gauche")
        a_r.setEnabled(any(x.can("LR") for x in sel))
        a_l.setEnabled(any(x.can("RL") for x in sel))
        a_r.triggered.connect(lambda: self.copy_selection("LR"))
        a_l.triggered.connect(lambda: self.copy_selection("RL"))
        if len(sel) == 1:
            m.addSeparator()
            if not e.is_dir and e.left and e.right and not e.mismatch and e.status is not Status.IDENTICAL:
                m.addAction("Voir les différences…").triggered.connect(lambda: self.show_diff(e))
            if e.left:
                m.addAction("Ouvrir à gauche").triggered.connect(lambda: self.open_path(self.left_root, e.left))
                m.addAction("Afficher le dossier (gauche)").triggered.connect(
                    lambda: self.open_path(self.left_root, e.left, parent=True))
            if e.right:
                m.addAction("Ouvrir à droite").triggered.connect(lambda: self.open_path(self.right_root, e.right))
                m.addAction("Afficher le dossier (droite)").triggered.connect(
                    lambda: self.open_path(self.right_root, e.right, parent=True))
        m.exec(self.tree.viewport().mapToGlobal(pos))

    def open_path(self, root: str, node: Node, parent: bool = False):
        p = abs_path(root, node.rel)
        if parent:
            p = os.path.dirname(p)
        QDesktopServices.openUrl(QUrl.fromLocalFile(p))

    def on_double_click(self, item, column):
        e = self.entries.get(item.data(COL_NAME, ROLE_KEY))
        if e and not e.is_dir and e.left and e.right and not e.mismatch and e.status is not Status.IDENTICAL:
            self.show_diff(e)

    def show_diff(self, e: Entry):
        DiffDialog(e, abs_path(self.left_root, e.left.rel),
                   abs_path(self.right_root, e.right.rel), self).exec()

    # ── copie ──────────────────────────────────────────────────────────────
    def on_copy_requested(self, entry: Entry, direction: str):
        self.run_jobs(plan_jobs([entry], direction, self.left_root, self.right_root), direction)

    def copy_selection(self, direction: str):
        sel = self.selected_entries()
        if sel:
            self.run_jobs(plan_jobs(sel, direction, self.left_root, self.right_root), direction)

    def sync_all(self, mode: str):
        if not self.root:
            return
        jobs: list[Job] = []
        for d in (("LR", "RL") if mode == "BOTH" else (mode,)):
            jobs += plan_jobs([self.root], d, self.left_root, self.right_root, only_safe=True)
        jobs.sort(key=lambda j: (j.entry.key, j.direction))
        self.run_jobs(jobs, mode)

    def _confirm(self, jobs: list[Job], mode: str) -> bool:
        files = [j for j in jobs if j.kind == "file"]
        total = sum(j.size for j in files)
        n_over = sum(1 for j in files if j.overwrite)
        n_risky = sum(1 for j in files if j.risky)
        where = {"LR": "vers la droite", "RL": "vers la gauche"}.get(mode, "dans les deux sens")
        lines = [f"{plural(len(files), 'fichier', 'fichiers')} ({fmt_size(total)}) à copier {where}."]
        if n_over:
            lines.append(f"• {plural(n_over, 'remplace', 'remplacent')} un fichier existant")
        if n_risky:
            lines.append(f"⚠ {plural(n_risky, 'écrase', 'écrasent')} une version plus récente ou de contenu différent !")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning if n_risky else QMessageBox.Icon.Question)
        box.setWindowTitle("Confirmer la copie")
        box.setText("\n".join(lines))
        arrows = {"LR": "→", "RL": "←"}
        detail = [f"{arrows[j.direction]}  {j.entry.rel}{'   ⚠' if j.risky else ''}" for j in files[:400]]
        if len(files) > 400:
            detail.append(f"… et {len(files) - 400} autres")
        if detail:
            box.setDetailedText("\n".join(detail))
        ok = box.addButton("Copier", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Annuler", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel if n_risky else ok)
        box.exec()
        return box.clickedButton() is ok

    def _enough_space(self, jobs: list[Job]) -> bool:
        need: dict[str, int] = {}
        for j in jobs:
            if j.kind != "file":
                continue
            root = self.right_root if j.direction == "LR" else self.left_root
            need[root] = need.get(root, 0) + max(0, j.size - j.dst_size)
        for root, n in need.items():
            try:
                free = shutil.disk_usage(root).free
            except OSError:
                continue
            if n > free:
                QMessageBox.critical(self, APP_NAME,
                                     f"Espace insuffisant sur la destination :\n{root}\n\n"
                                     f"Nécessaire : {fmt_size(n)}  ·  Disponible : {fmt_size(free)}")
                return False
        return True

    def run_jobs(self, jobs: list[Job], mode: str):
        if self.copy_worker and self.copy_worker.isRunning():
            return
        if not jobs:
            QMessageBox.information(self, APP_NAME, "Il n'y a rien à copier.")
            return
        files = [j for j in jobs if j.kind == "file"]
        if (len(files) > 1 or any(j.risky for j in files)) and not self._confirm(jobs, mode):
            return
        if not self._enough_space(jobs):
            return
        dlg = QProgressDialog("Préparation…", "Annuler", 0, 1000, self)
        dlg.setWindowTitle("Copie en cours")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.setMinimumWidth(420)
        dlg.setValue(0)
        w = CopyWorker(jobs)
        w.progress.connect(lambda v, t: (dlg.setValue(v), dlg.setLabelText(t)))
        dlg.canceled.connect(w.cancel)
        w.finished_jobs.connect(lambda res: self._on_copy_done(res, dlg, len(jobs)))
        self.copy_worker = w
        w.start()

    def _on_copy_done(self, results: list, dlg: QProgressDialog, total: int):
        try:
            dlg.canceled.disconnect()
        except (RuntimeError, TypeError):
            pass
        dlg.close()
        dlg.deleteLater()
        touched: list[Entry] = []
        errors: list[str] = []
        for job, err in results:
            if err:
                errors.append(f"{job.src}\n    → {err}")
                continue
            e = job.entry
            try:
                st = os.stat(job.dst)
            except OSError as exc:
                errors.append(f"{job.dst}\n    → {exc}")
                continue
            node = Node(job.dst_rel, e.is_dir, 0 if e.is_dir else st.st_size,
                        0.0 if e.is_dir else st.st_mtime)
            setattr(e, "right" if job.direction == "LR" else "left", node)
            if not e.is_dir and e.left and e.right:
                e.cmp = compare_files(e.left, e.right, self.left_root, self.right_root, False)
            touched.append(e)
        aggregate(self.entries)
        self.refresh_entries(touched)
        self.update_buttons()
        done = len(touched)
        msg = f"{plural(done, 'élément copié', 'éléments copiés')}"
        if done + len(errors) < total and not errors:
            msg += f"  (copie interrompue, {total - done} restants)"
        self.status_lbl.setText(msg)
        if errors:
            box = QMessageBox(QMessageBox.Icon.Warning, APP_NAME,
                              f"{plural(len(errors), 'copie a échoué', 'copies ont échoué')}.", parent=self)
            box.setDetailedText("\n".join(errors[:300]))
            box.exec()


# ════════════════════════════════════════════════════════════════════════════
def main():
    sys.setrecursionlimit(10000)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(APP_NAME)
    dark = QSettings(APP_NAME, APP_NAME).value("dark", False, bool)
    apply_theme(app, dark)
    app.setStyleSheet(STYLESHEET)
    w = MainWindow()
    w.show()
    if len(sys.argv) >= 3:
        w.set_paths(sys.argv[1], sys.argv[2])
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
