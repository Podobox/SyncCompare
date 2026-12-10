#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SyncCompare - compare deux dossiers et aide à les synchroniser à la main.

Dépendance : pip install PySide6
Usage      : python sync_compare.py [dossier_gauche dossier_droite]

Principe
--------
Rien n'est modifié sur le disque tant que tu n'as pas cliqué sur « Valider ».
Chaque clic sur une flèche prépare une modification (copie ou suppression) :
elle apparaît en violet / rouge et peut être annulée (Ctrl+Z) ou rétablie (Ctrl+Y).

* Vert   : fichier le plus récent (l'autre côté est en orange)
* Bleu   : élément présent d'un seul côté
* Rouge  : conflit (même date, contenu différent, ou fichier <-> dossier)
* Violet : modification en attente (copie)
* Rouge barré : suppression en attente
* Gris   : identique

Pour un élément présent d'un seul côté, l'autre flèche (rouge au survol, avec une
corbeille) prépare sa suppression.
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
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Callable, Optional

from PySide6.QtCore import QEvent, QRect, QSettings, QSize, Qt, QThread, QUrl, Signal
from PySide6.QtGui import (
    QAction, QBrush, QColor, QDesktopServices, QFont, QFontDatabase, QIcon,
    QKeySequence, QPainter, QPainterPath, QPalette, QPen, QPixmap,
    QTextCharFormat, QTextCursor,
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
JOB_WEIGHT = 64 * 1024        # poids d'une opération dans la barre de progression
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
    DELETED = "deleted"          # supprimé des deux côtés (en attente)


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
    """Un élément comparé (fichier ou dossier) présent à gauche et/ou à droite.

    left / right représentent l'état *virtuel* (modifications en attente incluses).
    pl / pr : modification en attente côté gauche / droit
              (None | "create" | "replace" | "delete").
    dl / dr : nœud supprimé en attente (pour pouvoir l'afficher barré).
    """
    __slots__ = ("key", "base", "left", "right", "is_dir", "mismatch", "cmp",
                 "status", "parent", "children", "counts", "item",
                 "pl", "pr", "dl", "dr")

    def __init__(self, key: str, left: Optional[Node], right: Optional[Node]):
        self.key = key
        self.base = left or right
        self.left = left
        self.right = right
        self.mismatch = False
        self.is_dir = False
        self.cmp = Status.IDENTICAL
        self.status = Status.IDENTICAL
        self.parent: Optional[Entry] = None
        self.children: list[Entry] = []
        # [g→d sûrs, g→d risqués, d→g sûrs, d→g risqués, différences, en attente]
        self.counts = [0, 0, 0, 0, 0, 0]
        self.item = None
        self.pl = self.pr = None
        self.dl = self.dr = None

    @property
    def name(self) -> str:
        return self.base.name

    @property
    def rel(self) -> str:
        return self.base.rel

    def depth(self) -> int:
        return 0 if self.key == "" else self.key.count("/") + 1

    def can(self, direction: str) -> bool:
        return (self.counts[0] + self.counts[1] > 0) if direction == "LR" \
            else (self.counts[2] + self.counts[3] > 0)

    def deletable(self, side: str) -> bool:
        """Élément présent d'un seul côté : on peut le supprimer de ce côté."""
        if self.mismatch or not self.key:
            return False
        return self.status is (Status.ONLY_LEFT if side == "L" else Status.ONLY_RIGHT)

    @property
    def pending(self) -> bool:
        return bool(self.pl or self.pr)


def button_action(e: Entry, which: str) -> Optional[str]:
    """Action du bouton gauche (« L », flèche ←) ou droit (« R », flèche →).

    LR / RL : copier ; DL / DR : supprimer à gauche / à droite."""
    if which == "L":
        if e.can("RL"):
            return "RL"
        if e.deletable("L"):
            return "DL"
    else:
        if e.can("LR"):
            return "LR"
        if e.deletable("R"):
            return "DR"
    return None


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
        elif e.left is None and e.right is None:
            e.status = Status.DELETED
        elif e.left and not e.right:
            e.status = Status.ONLY_LEFT
        elif e.right and not e.left:
            e.status = Status.ONLY_RIGHT
        elif not e.is_dir:
            e.status = e.cmp
        else:
            e.status = Status.IDENTICAL
        c = [0, 0, 0, 0, 0, 0]
        if e.is_dir and e.children:
            for ch in e.children:
                for i in range(6):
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
            if e.pending:
                c[5] = 1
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


# ── Plan d'opérations ───────────────────────────────────────────────────────
@dataclass
class Job:
    kind: str            # "file" | "mkdir" | "delete"
    direction: str       # "LR" | "RL" | "DL" | "DR"
    src: str
    dst: str             # pour "delete" : le chemin à supprimer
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
    name = e.base.name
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


def plan_deletes(selection: list[Entry], lroot: str, rroot: str) -> list[Job]:
    """Suppression des éléments présents d'un seul côté (dossier = tout son contenu)."""
    picked = [e for e in selection if e.deletable("L") or e.deletable("R")]
    ids = {id(e) for e in picked}
    jobs: list[Job] = []
    for e in picked:
        a, covered = e.parent, False
        while a is not None and a.key != "":
            if id(a) in ids:
                covered = True
                break
            a = a.parent
        if covered:
            continue
        left = e.deletable("L")
        node = e.left if left else e.right
        if node is None or not node.rel:
            continue
        root = lroot if left else rroot
        jobs.append(Job("delete", "DL" if left else "DR", "", abs_path(root, node.rel),
                        node.rel, 0, 0, False, True, e))
    jobs.sort(key=lambda j: (j.entry.key, j.direction))
    return jobs


def subtree(e: Entry) -> list[Entry]:
    out, stack = [], [e]
    while stack:
        x = stack.pop()
        out.append(x)
        stack.extend(x.children)
    return out


def touched_entries(jobs: list[Job]) -> list[Entry]:
    seen: dict[int, Entry] = {}
    for j in jobs:
        for x in (subtree(j.entry) if j.kind == "delete" else [j.entry]):
            seen[id(x)] = x
    return list(seen.values())


def apply_virtual(jobs: list[Job]) -> None:
    """Applique les opérations au modèle en mémoire (rien n'est écrit sur le disque)."""
    for j in jobs:
        e = j.entry
        if j.kind == "delete":
            left = j.direction == "DL"
            for x in subtree(e):
                node = x.left if left else x.right
                if node is None:
                    continue
                if left:
                    x.dl, x.left, x.pl = node, None, "delete"
                else:
                    x.dr, x.right, x.pr = node, None, "delete"
        else:
            lr = j.direction == "LR"
            src = e.left if lr else e.right
            node = Node(j.dst_rel, e.is_dir, 0 if e.is_dir else src.size,
                        0.0 if e.is_dir else src.mtime)
            flag = "replace" if j.overwrite else "create"
            if lr:
                e.right, e.pr, e.dr = node, flag, None
            else:
                e.left, e.pl, e.dl = node, flag, None
            if not e.is_dir:
                e.cmp = Status.IDENTICAL


def snapshot(entries: list[Entry]) -> list[tuple]:
    return [(e, e.left, e.right, e.cmp, e.pl, e.pr, e.dl, e.dr) for e in entries]


def restore(snap: list[tuple]) -> None:
    for e, l, r, c, pl, pr, dl, dr in snap:
        e.left, e.right, e.cmp, e.pl, e.pr, e.dl, e.dr = l, r, c, pl, pr, dl, dr


@dataclass
class Action:
    label: str
    jobs: list
    before: list = field(default_factory=list)
    after: list = field(default_factory=list)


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
    """Exécute réellement les opérations validées (copies, dossiers, suppressions)."""
    progress = Signal(int, str)
    finished_jobs = Signal(list)        # [(Job, erreur|None)]

    def __init__(self, jobs: list[Job]):
        super().__init__()
        self.jobs = jobs
        self._cancel = False
        self._last = 0.0
        self._done = 0
        self._total = 1

    def cancel(self):
        self._cancel = True

    def run(self):
        self._total = sum(j.size + JOB_WEIGHT for j in self.jobs) or 1
        results: list[tuple[Job, Optional[str]]] = []
        for idx, job in enumerate(self.jobs):
            if self._cancel:
                break
            try:
                self._tick(idx, job, force=True)
                if job.kind == "mkdir":
                    os.makedirs(job.dst, exist_ok=True)
                elif job.kind == "delete":
                    self._delete(job)
                else:
                    self._copy_file(job, idx)
                self._done += JOB_WEIGHT
                results.append((job, None))
            except Cancelled:
                break
            except Exception as exc:  # noqa: BLE001
                results.append((job, str(exc)))
        self.finished_jobs.emit(results)

    def _tick(self, idx: int, job: Job, force=False):
        now = time.monotonic()
        if force or now - self._last > 0.05:
            self._last = now
            verb = "Suppression" if job.kind == "delete" else "Copie"
            self.progress.emit(min(1000, int(self._done * 1000 / self._total)),
                               f"{verb}  {idx + 1} / {len(self.jobs)}  —  {job.entry.name}")

    @staticmethod
    def _delete(job: Job):
        p = job.dst
        if not os.path.lexists(p):
            return
        if os.path.isdir(p) and not os.path.islink(p):
            def fix(func, path, _exc):
                os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
                func(path)
            if sys.version_info >= (3, 12):
                shutil.rmtree(p, onexc=fix)
            else:
                shutil.rmtree(p, onerror=fix)
        else:
            try:
                os.remove(p)
            except PermissionError:
                os.chmod(p, stat.S_IREAD | stat.S_IWRITE)
                os.remove(p)

    def _copy_file(self, job: Job, idx: int):
        os.makedirs(os.path.dirname(job.dst), exist_ok=True)
        tmp = job.dst + ".syncpart"      # copie atomique : jamais de fichier à moitié écrit
        try:
            with open(job.src, "rb") as fs, open(tmp, "wb") as fd:
                while True:
                    if self._cancel:
                        raise Cancelled
                    buf = fs.read(COPY_CHUNK)
                    if not buf:
                        break
                    fd.write(buf)
                    self._done += len(buf)
                    self._tick(idx, job)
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
C_PEND = QColor(140, 100, 235, 85)      # copie en attente
C_DEL = QColor(218, 54, 51, 120)        # suppression en attente

# statut -> (teinte gauche, teinte droite, teinte état, gras gauche, gras droite)
STATUS_STYLE = {
    Status.IDENTICAL: (None, None, None, False, False),
    Status.CHILDREN: (None, None, None, False, False),
    Status.DELETED: (None, None, None, False, False),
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
              "mixed": QColor(77, 124, 200), "del": QColor(218, 54, 51)}
DEL_REST = QColor(218, 54, 51, 170)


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


def history_icon(kind: str, color: QColor) -> QIcon:
    """Flèche courbe « annuler » (←) ou « rétablir » (→)."""
    icon = QIcon()
    for mode, alpha in ((QIcon.Mode.Normal, 255), (QIcon.Mode.Disabled, 80)):
        pm = QPixmap(48, 48)
        pm.setDevicePixelRatio(2)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        c = QColor(color)
        c.setAlpha(alpha)
        p.setPen(QPen(c, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                      Qt.PenJoinStyle.RoundJoin))
        if kind == "redo":
            p.translate(24, 0)
            p.scale(-1, 1)
        path = QPainterPath()
        path.moveTo(6, 10)
        path.lineTo(14, 10)
        path.cubicTo(22, 10, 22, 19, 14, 19)
        path.lineTo(8, 19)
        p.drawPath(path)
        p.drawLine(6, 10, 10, 6)
        p.drawLine(6, 10, 10, 14)
        p.end()
        icon.addPixmap(pm, mode)
    return icon


def button_rects(cell: QRect) -> tuple[QRect, QRect]:
    """(bouton ← « gauche », bouton → « droite »)."""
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


def action_tooltip(e: Entry, act: str) -> str:
    if act in ("DL", "DR"):
        where = "à gauche" if act == "DL" else "à droite"
        if e.is_dir:
            return (f"Supprimer ce dossier {where} "
                    f"({plural(e.counts[4], 'élément', 'éléments')})\n"
                    "Appliqué seulement après « Valider »")
        return f"Supprimer ce fichier {where}\nAppliqué seulement après « Valider »"
    d = act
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


def state_text(e: Entry) -> tuple[str, Optional[QColor]]:
    """Texte et teinte de la colonne « État »."""
    if e.pending:
        parts = []
        if e.pr == "create":
            parts.append("Sera copié vers la droite")
        elif e.pr == "replace":
            parts.append("Sera remplacé à droite")
        elif e.pr == "delete":
            parts.append("Sera supprimé à droite")
        if e.pl == "create":
            parts.append("Sera copié vers la gauche")
        elif e.pl == "replace":
            parts.append("Sera remplacé à gauche")
        elif e.pl == "delete":
            parts.append("Sera supprimé à gauche")
        tint = C_DEL if "delete" in (e.pl, e.pr) else C_PEND
        return "● " + " · ".join(parts), tint
    s = e.status
    parts = []
    if s is Status.CHILDREN:
        parts.append(plural(e.counts[4], "différence", "différences"))
    if e.is_dir and e.counts[5]:
        parts.append(f"● {e.counts[5]} en attente")
    if parts:
        return "  ·  ".join(parts), None
    text = {
        Status.IDENTICAL: "Identique",
        Status.ONLY_LEFT: "Seulement à gauche",
        Status.ONLY_RIGHT: "Seulement à droite",
        Status.DIFFERENT: "Contenu différent, même date",
        Status.MISMATCH: "Dossier d'un côté, fichier de l'autre",
        Status.DELETED: "Supprimé",
    }.get(s, "")
    if s in (Status.LEFT_NEWER, Status.RIGHT_NEWER):
        side = "Gauche" if s is Status.LEFT_NEWER else "Droite"
        text = f"{side} plus récent (+{fmt_delta(e.left.mtime - e.right.mtime)})"
    return text, STATUS_STYLE[s][2]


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
QLabel#pending { color: #8b6fe0; font-weight: 600; }
QLineEdit { padding: 6px 8px; border: 1px solid palette(mid); border-radius: 6px; background: palette(base); }
QLineEdit:focus { border-color: #2f81f7; }
QLineEdit[invalid="true"] { border-color: #da3633; }
QPushButton, QToolButton#plain { padding: 6px 14px; border-radius: 6px; border: 1px solid palette(mid); background: palette(button); }
QPushButton:hover, QToolButton#plain:hover { background: palette(midlight); }
QPushButton:disabled { color: palette(placeholder-text); }
QPushButton#primary { background: #2f81f7; color: white; border: none; font-weight: 600; padding: 7px 20px; }
QPushButton#primary:hover { background: #1f6feb; }
QPushButton#danger { background: #da3633; color: white; border: none; font-weight: 600; padding: 7px 20px; }
QPushButton#validate { background: #2ea043; color: white; border: none; font-weight: 700; padding: 8px 26px; }
QPushButton#validate:hover { background: #2c974b; }
QPushButton#validate:disabled { background: palette(midlight); color: palette(placeholder-text); }
QToolButton#hist { padding: 4px 8px; border-radius: 6px; border: 1px solid palette(mid); background: palette(button); }
QToolButton#hist:hover { background: palette(midlight); border-color: #2f81f7; }
QToolButton#hist:disabled { background: transparent; border-color: palette(midlight); }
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

    @staticmethod
    def _pen(color: QColor) -> QPen:
        return QPen(color, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin)

    def _paint_buttons(self, painter, option, index):
        key = index.data(ROLE_KEY)
        e = self.view.entries.get(key) if key else None
        if e is None:
            return
        rl, lr = button_rects(option.rect)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for which, rect in (("L", rl), ("R", lr)):
            act = button_action(e, which)
            hover = act is not None and self.view.hover == (key, act)
            cx, cy = rect.center().x(), rect.center().y()
            if act is None:
                painter.setPen(self._pen(QColor(128, 133, 140, 70)))
                self._arrow(painter, which, cx, cy)
            elif act in ("DL", "DR"):
                if hover:                       # rouge + corbeille
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(BTN_COLORS["del"].lighter(110))
                    painter.drawRoundedRect(rect, 6, 6)
                    painter.setPen(QPen(QColor(255, 255, 255), 1.7, Qt.PenStyle.SolidLine,
                                        Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    self._trash(painter, cx, cy)
                else:                           # flèche rouge discrète au repos
                    painter.setPen(self._pen(DEL_REST))
                    self._arrow(painter, which, cx, cy)
            else:
                style = button_style(e, act)
                col = BTN_COLORS[style]
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(col.lighter(118) if hover else col)
                painter.drawRoundedRect(rect, 6, 6)
                painter.setPen(self._pen(QColor(255, 255, 255)))
                self._arrow(painter, which, cx, cy)
        painter.restore()

    @staticmethod
    def _arrow(p: QPainter, which: str, cx: int, cy: int, L: int = 7):
        p.drawLine(cx - L, cy, cx + L, cy)
        if which == "R":
            p.drawLine(cx + L, cy, cx + L - 5, cy - 5)
            p.drawLine(cx + L, cy, cx + L - 5, cy + 5)
        else:
            p.drawLine(cx - L, cy, cx - L + 5, cy - 5)
            p.drawLine(cx - L, cy, cx - L + 5, cy + 5)

    @staticmethod
    def _trash(p: QPainter, cx: int, cy: int):
        p.drawLine(cx - 6, cy - 4, cx + 6, cy - 4)           # couvercle
        p.drawLine(cx - 2, cy - 6, cx + 2, cy - 6)           # poignée
        body = QPainterPath()                                # corps
        body.moveTo(cx - 4.5, cy - 2)
        body.lineTo(cx - 3.6, cy + 6)
        body.lineTo(cx + 3.6, cy + 6)
        body.lineTo(cx + 4.5, cy - 2)
        p.drawPath(body)
        p.drawLine(cx, cy, cx, cy + 4)


class DiffTree(QTreeWidget):
    actionRequested = Signal(object, str)       # entry, "LR" | "RL" | "DL" | "DR"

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
                       (COL_DATE_R, 150), (COL_SIZE_R, 84), (COL_STATE, 260)):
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
        for which, rect in (("L", rl), ("R", lr)):
            if rect.contains(pos):
                act = button_action(e, which)
                if act:
                    return e, act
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
                self.hover = None
                self.actionRequested.emit(h[0], h[1])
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
        except (ValueError, OSError) as exc:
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
    BASE_TITLE = f"{APP_NAME} — Comparateur de dossiers"

    def __init__(self):
        super().__init__()
        self.setWindowTitle(self.BASE_TITLE)
        self.resize(1280, 800)
        self.settings = QSettings(APP_NAME, APP_NAME)
        self.entries: dict[str, Entry] = {}
        self.root: Optional[Entry] = None
        self.left_root = self.right_root = ""
        self.scan_worker: Optional[ScanWorker] = None
        self.copy_worker: Optional[CopyWorker] = None
        self.undo_stack: list[Action] = []
        self.redo_stack: list[Action] = []
        self.icons = QFileIconProvider()
        self.icon_dir = self.icons.icon(QFileIconProvider.IconType.Folder)
        self.icon_file = self.icons.icon(QFileIconProvider.IconType.File)
        self._build_ui()
        self._build_menus()
        self._load_settings()
        self.update_history_ui()

    # ── construction de l'interface ────────────────────────────────────────
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        v = QVBoxLayout(central)
        v.setContentsMargins(14, 10, 14, 8)
        v.setSpacing(10)

        # barre d'historique (haut gauche)
        self.hist = QWidget()
        hh = QHBoxLayout(self.hist)
        hh.setContentsMargins(0, 0, 0, 0)
        hh.setSpacing(6)
        self.undo_btn, self.redo_btn = QToolButton(), QToolButton()
        for b in (self.undo_btn, self.redo_btn):
            b.setObjectName("hist")
            b.setIconSize(QSize(22, 22))
            b.setFixedSize(40, 32)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        hint = QLabel("Rien n'est modifié sur le disque avant d'avoir cliqué sur « Valider ».")
        hint.setObjectName("hint")
        hh.addWidget(self.undo_btn)
        hh.addWidget(self.redo_btn)
        hh.addSpacing(8)
        hh.addWidget(hint)
        hh.addStretch(1)
        v.addWidget(self.hist)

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
        self.tree.actionRequested.connect(self.on_action_requested)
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
        self.sync_btn.setText("⇄  Préparer une synchronisation…")
        self.sync_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.pending_lbl = QLabel("")
        self.pending_lbl.setObjectName("pending")
        self.validate_btn = QPushButton("✔  Valider")
        self.validate_btn.setObjectName("validate")
        self.validate_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        h.addWidget(self.btn_to_left)
        h.addWidget(self.btn_to_right)
        h.addWidget(self.sync_btn)
        h.addStretch(1)
        h.addWidget(self.pending_lbl)
        h.addSpacing(6)
        h.addWidget(self.validate_btn)
        v.addWidget(self.bottom)

        # barre d'état
        self.status_lbl = QLabel("")
        self.summary = QLabel("")
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedWidth(160)
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.statusBar().addWidget(self.status_lbl, 1)
        self.statusBar().addPermanentWidget(self.summary)
        self.statusBar().addPermanentWidget(self.progress)

        # connexions
        b_l.clicked.connect(lambda: self.browse(self.left_edit))
        b_r.clicked.connect(lambda: self.browse(self.right_edit))
        self.left_edit.folderDropped.connect(lambda _p: self.auto_compare())
        self.right_edit.folderDropped.connect(lambda _p: self.auto_compare())
        self.left_edit.textChanged.connect(lambda: self.validate_path(self.left_edit))
        self.right_edit.textChanged.connect(lambda: self.validate_path(self.right_edit))
        self.left_edit.returnPressed.connect(self.start_compare)
        self.right_edit.returnPressed.connect(self.start_compare)
        self.swap_btn.clicked.connect(self.swap_sides)
        self.compare_btn.clicked.connect(self.start_compare)
        self.btn_to_right.clicked.connect(lambda: self.copy_selection("LR"))
        self.btn_to_left.clicked.connect(lambda: self.copy_selection("RL"))
        self.undo_btn.clicked.connect(self.undo)
        self.redo_btn.clicked.connect(self.redo)
        self.validate_btn.clicked.connect(self.validate_changes)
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

        m_edit = mb.addMenu("&Édition")
        self.act_undo = QAction("Annuler", self)
        self.act_undo.setShortcut(QKeySequence("Ctrl+Z"))
        self.act_redo = QAction("Rétablir", self)
        self.act_redo.setShortcuts([QKeySequence("Ctrl+Y"), QKeySequence("Ctrl+Shift+Z")])
        self.act_validate = QAction("Valider les modifications", self)
        self.act_validate.setShortcut(QKeySequence("Ctrl+S"))
        self.act_delete = QAction("Supprimer la sélection (éléments d'un seul côté)", self)
        self.act_delete.setShortcut(QKeySequence("Delete"))
        self.act_undo.triggered.connect(self.undo)
        self.act_redo.triggered.connect(self.redo)
        self.act_validate.triggered.connect(self.validate_changes)
        self.act_delete.triggered.connect(self.delete_selection)
        for a in (self.act_undo, self.act_redo):
            m_edit.addAction(a)
        m_edit.addSeparator()
        m_edit.addAction(self.act_delete)
        m_edit.addSeparator()
        m_edit.addAction(self.act_validate)

        self.sync_actions = [
            QAction("→  Tout copier vers la droite (nouveaux + plus récents)", self),
            QAction("←  Tout copier vers la gauche (nouveaux + plus récents)", self),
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
        act_right = QAction("Préparer la copie de la sélection vers la droite", self,
                            shortcut=QKeySequence("Ctrl+Right"))
        act_left = QAction("Préparer la copie de la sélection vers la gauche", self,
                           shortcut=QKeySequence("Ctrl+Left"))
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
        self.validate_path(self.left_edit)
        self.validate_path(self.right_edit)

    def closeEvent(self, ev):
        if self.undo_stack and not self._confirm_discard():
            ev.ignore()
            return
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
        self.update_history_ui()
        if self.root:
            self.build_tree()
            self.apply_filter()

    # ── chemins ────────────────────────────────────────────────────────────
    def validate_path(self, edit: PathEdit):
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

    def _confirm_discard(self) -> bool:
        n = self.root.counts[5] if self.root else len(self.undo_stack)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Modifications en attente")
        box.setText(f"{plural(n, 'modification en attente sera abandonnée', 'modifications en attente seront abandonnées')}."
                    "\nElles n'ont pas été validées : rien n'a été modifié sur le disque.")
        stay = box.addButton("Revenir", QMessageBox.ButtonRole.RejectRole)
        drop = box.addButton("Abandonner", QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(stay)
        box.exec()
        return box.clickedButton() is drop

    # ── comparaison ────────────────────────────────────────────────────────
    def set_busy(self, busy: bool):
        for w in (self.card, self.opts, self.bottom, self.tree, self.hist):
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
        if self.undo_stack and not self._confirm_discard():
            self.left_edit.setText(self.left_root)      # on revient à la comparaison en cours
            self.right_edit.setText(self.right_root)
            return
        self.undo_stack.clear()
        self.redo_stack.clear()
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
        self.update_history_ui()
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
        if it is None:
            return
        pend = e.pending
        gone = e.left is None and e.right is None
        it.setText(COL_NAME, e.name)
        it.setIcon(COL_NAME, self.icon_dir if e.is_dir else self.icon_file)
        tip = []
        if e.left or e.dl:
            tip.append("Gauche : " + abs_path(self.left_root, (e.left or e.dl).rel))
        if e.right or e.dr:
            tip.append("Droite : " + abs_path(self.right_root, (e.right or e.dr).rel))
        it.setToolTip(COL_NAME, "\n".join(tip))

        f = it.font(COL_NAME)
        f.setBold(False)
        f.setItalic(pend)
        f.setStrikeOut(gone)
        it.setFont(COL_NAME, f)

        tl, tr, _ts, bl, br = STATUS_STYLE[e.status]
        right_al = int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        for node, flag, tint, bold, cs, cd in (
                (e.left or e.dl, e.pl, tl, bl, COL_SIZE_L, COL_DATE_L),
                (e.right or e.dr, e.pr, tr, br, COL_SIZE_R, COL_DATE_R)):
            strike = False
            if flag in ("create", "replace"):
                tint, bold = C_PEND, False
            elif flag == "delete":
                tint, bold, strike = C_DEL, False, True
            file_node = node is not None and not node.is_dir
            it.setText(cs, fmt_size(node.size) if file_node else "")
            it.setText(cd, fmt_date(node.mtime) if file_node else "")
            it.setTextAlignment(cs, right_al)
            for col in (cs, cd):
                it.setData(col, ROLE_TINT, tint)
                ff = it.font(col)
                ff.setBold(bold)
                ff.setStrikeOut(strike)
                ff.setItalic(flag in ("create", "replace"))
                it.setFont(col, ff)

        text, tint = state_text(e)
        it.setText(COL_STATE, text)
        it.setData(COL_STATE, ROLE_TINT, tint)
        it.setData(COL_ACT, ROLE_TINT, None)

        dim = QBrush(QApplication.palette().color(QPalette.ColorRole.PlaceholderText))
        faded = e.status is Status.IDENTICAL and not pend and not e.counts[5]
        for col in range(7):
            it.setData(col, Qt.ItemDataRole.ForegroundRole, dim if faded else None)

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
        self.update_buttons()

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
            # une modification en attente reste toujours visible
            shown = e.pending or GROUP_OF.get(e.status) in allowed
            vis = shown and (not text or text in e.rel.casefold())
        if e.item is not None:
            e.item.setHidden(not vis)
        return vis

    def update_stats(self):
        counts = {c.group: 0 for c in self.chips}
        for e in self.entries.values():
            g = GROUP_OF.get(e.status)
            if e.key and not e.is_dir and g:
                counts[g] += 1
        for c in self.chips:
            c.set_count(counts[c.group])
        c = self.root.counts
        self.summary.setText(
            f"→ {c[0] + c[1]} à copier vers la droite    ← {c[2] + c[3]} vers la gauche    "
            f"⚠ {plural(counts['conflict'], 'conflit', 'conflits')}    "
            f"✓ {plural(counts['identical'], 'identique', 'identiques')}   ")

    def update_buttons(self):
        sel = self.selected_entries()
        busy = bool(self.copy_worker and self.copy_worker.isRunning())
        self.btn_to_right.setEnabled(not busy and any(e.can("LR") for e in sel))
        self.btn_to_left.setEnabled(not busy and any(e.can("RL") for e in sel))
        if hasattr(self, "act_delete"):          # les menus sont construits après l'UI
            self.act_delete.setEnabled(any(e.deletable("L") or e.deletable("R") for e in sel))

    def selected_entries(self) -> list[Entry]:
        out = []
        for it in self.tree.selectedItems():
            e = self.entries.get(it.data(COL_NAME, ROLE_KEY))
            if e:
                out.append(e)
        return out

    # ── historique (annuler / rétablir) ────────────────────────────────────
    def update_history_ui(self):
        n = self.root.counts[5] if self.root else 0
        pending = bool(self.undo_stack)
        self.validate_btn.setEnabled(pending)
        self.validate_btn.setText(f"✔  Valider  ({n})" if n else "✔  Valider")
        self.pending_lbl.setVisible(pending)
        if pending:
            self.pending_lbl.setText(
                f"● {plural(n, 'modification en attente', 'modifications en attente')}"
                "  —  rien n'est encore appliqué")
        self.setWindowTitle(("● " if pending else "") + self.BASE_TITLE)

        color = QApplication.palette().color(QPalette.ColorRole.WindowText)
        self.undo_btn.setIcon(history_icon("undo", color))
        self.redo_btn.setIcon(history_icon("redo", color))
        self.undo_btn.setEnabled(bool(self.undo_stack))
        self.redo_btn.setEnabled(bool(self.redo_stack))
        self.act_undo.setEnabled(bool(self.undo_stack))
        self.act_redo.setEnabled(bool(self.redo_stack))
        self.undo_btn.setToolTip(f"Annuler : {self.undo_stack[-1].label}   (Ctrl+Z)"
                                 if self.undo_stack else "Rien à annuler   (Ctrl+Z)")
        self.redo_btn.setToolTip(f"Rétablir : {self.redo_stack[-1].label}   (Ctrl+Y)"
                                 if self.redo_stack else "Rien à rétablir   (Ctrl+Y)")
        self.validate_btn.setToolTip("Appliquer toutes les modifications en attente sur le disque   (Ctrl+S)")

    def _busy_copy(self) -> bool:
        return bool(self.copy_worker and self.copy_worker.isRunning())

    def stage(self, label: str, jobs: list[Job]):
        """Prépare des opérations : modèle mis à jour en mémoire, disque intact."""
        if not jobs or self._busy_copy():
            if not jobs:
                self.statusBar().showMessage("Il n'y a rien à faire pour cette sélection.", 4000)
            return
        touched = touched_entries(jobs)
        before = snapshot(touched)
        apply_virtual(jobs)
        aggregate(self.entries)
        self.undo_stack.append(Action(label, jobs, before, snapshot(touched)))
        self.redo_stack.clear()
        self.refresh_entries(touched)
        self.update_history_ui()

    def undo(self):
        if not self.undo_stack or self._busy_copy():
            return
        a = self.undo_stack.pop()
        restore(a.before)
        aggregate(self.entries)
        self.redo_stack.append(a)
        self.refresh_entries([s[0] for s in a.before])
        self.update_history_ui()
        self.statusBar().showMessage(f"Annulé : {a.label}", 4000)

    def redo(self):
        if not self.redo_stack or self._busy_copy():
            return
        a = self.redo_stack.pop()
        restore(a.after)
        aggregate(self.entries)
        self.undo_stack.append(a)
        self.refresh_entries([s[0] for s in a.after])
        self.update_history_ui()
        self.statusBar().showMessage(f"Rétabli : {a.label}", 4000)

    # ── préparation des copies / suppressions ──────────────────────────────
    @staticmethod
    def _dir_word(d: str) -> str:
        return "droite" if d in ("LR", "DR") else "gauche"

    def on_action_requested(self, e: Entry, act: str):
        if act in ("LR", "RL"):
            self.stage(f"Copier « {e.name} » vers la {self._dir_word(act)}",
                       plan_jobs([e], act, self.left_root, self.right_root))
        else:
            self.stage_delete([e])

    def copy_selection(self, direction: str):
        sel = self.selected_entries()
        if not sel:
            return
        n = len(sel)
        what = f"« {sel[0].name} »" if n == 1 else plural(n, "élément", "éléments")
        self.stage(f"Copier {what} vers la {self._dir_word(direction)}",
                   plan_jobs(sel, direction, self.left_root, self.right_root))

    def delete_selection(self):
        sel = self.selected_entries()
        if sel:
            self.stage_delete(sel)

    def stage_delete(self, entries: list[Entry]):
        jobs = plan_deletes(entries, self.left_root, self.right_root)
        if not jobs:
            return
        if len(jobs) == 1:
            label = f"Supprimer « {jobs[0].entry.name} » à {'gauche' if jobs[0].direction == 'DL' else 'droite'}"
        else:
            label = f"Supprimer {plural(len(jobs), 'élément', 'éléments')}"
        self.stage(label, jobs)

    def sync_all(self, mode: str):
        if not self.root:
            return
        jobs: list[Job] = []
        for d in (("LR", "RL") if mode == "BOTH" else (mode,)):
            jobs += plan_jobs([self.root], d, self.left_root, self.right_root, only_safe=True)
        jobs.sort(key=lambda j: (j.entry.key, j.direction))
        label = {"LR": "Tout copier vers la droite", "RL": "Tout copier vers la gauche",
                 "BOTH": "Fusionner dans les deux sens"}[mode]
        self.stage(label, jobs)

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
        a_d = m.addAction("🗑  Supprimer (éléments d'un seul côté)")
        a_d.setEnabled(any(x.deletable("L") or x.deletable("R") for x in sel))
        a_d.triggered.connect(self.delete_selection)
        if len(sel) == 1:
            m.addSeparator()
            if not e.is_dir and e.left and e.right and not e.mismatch and e.status is not Status.IDENTICAL:
                m.addAction("Voir les différences…").triggered.connect(lambda: self.show_diff(e))
            if e.left and not e.pending:
                m.addAction("Ouvrir à gauche").triggered.connect(lambda: self.open_path(self.left_root, e.left))
                m.addAction("Afficher le dossier (gauche)").triggered.connect(
                    lambda: self.open_path(self.left_root, e.left, parent=True))
            if e.right and not e.pending:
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
        if e and not e.is_dir and e.left and e.right and not e.mismatch \
                and not e.pending and e.status is not Status.IDENTICAL:
            self.show_diff(e)

    def show_diff(self, e: Entry):
        DiffDialog(e, abs_path(self.left_root, e.left.rel),
                   abs_path(self.right_root, e.right.rel), self).exec()

    # ── validation : application réelle sur le disque ──────────────────────
    def _confirm(self, jobs: list[Job]) -> bool:
        files = [j for j in jobs if j.kind == "file"]
        dels = [j for j in jobs if j.kind == "delete"]
        n_risky = sum(1 for j in files if j.risky)
        if not dels and not n_risky:
            return True                      # simples copies : le clic sur Valider suffit
        total = sum(j.size for j in files)
        n_over = sum(1 for j in files if j.overwrite)
        lines = []
        if files:
            lines.append(f"{plural(len(files), 'fichier', 'fichiers')} à copier ({fmt_size(total)})"
                         + (f", dont {n_over} remplacent un fichier existant." if n_over else "."))
        if n_risky:
            lines.append(f"⚠ {plural(n_risky, 'écrase', 'écrasent')} une version plus récente ou de contenu différent.")
        if dels:
            lines.append(f"🗑 {plural(len(dels), 'élément sera supprimé', 'éléments seront supprimés')} "
                         "définitivement (les dossiers avec tout leur contenu).")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Valider les modifications")
        box.setText("\n".join(lines))
        box.setInformativeText("Cette opération est définitive.")
        detail = []
        for j in jobs[:400]:
            if j.kind == "file":
                detail.append(f"{'→' if j.direction == 'LR' else '←'}  {j.entry.rel}{'   ⚠' if j.risky else ''}")
            elif j.kind == "delete":
                detail.append(f"🗑  {j.entry.rel}   ({'gauche' if j.direction == 'DL' else 'droite'})")
        if len(jobs) > 400:
            detail.append(f"… et {len(jobs) - 400} autres")
        if detail:
            box.setDetailedText("\n".join(detail))
        ok = box.addButton("Appliquer", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Annuler", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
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

    def validate_changes(self):
        if self._busy_copy() or not self.undo_stack:
            return
        jobs = [j for a in self.undo_stack for j in a.jobs]
        if not self._confirm(jobs) or not self._enough_space(jobs):
            return
        dlg = QProgressDialog("Préparation…", "Annuler", 0, 1000, self)
        dlg.setWindowTitle("Application des modifications")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.setMinimumWidth(440)
        dlg.setValue(0)
        w = CopyWorker(jobs)
        w.progress.connect(lambda v, t: (dlg.setValue(v), dlg.setLabelText(t)))
        dlg.canceled.connect(w.cancel)
        w.finished_jobs.connect(lambda res: self._on_validate_done(res, dlg, len(jobs)))
        self.copy_worker = w
        self.update_buttons()
        w.start()

    def _on_validate_done(self, results: list, dlg: QProgressDialog, total: int):
        if self.copy_worker:
            self.copy_worker.wait()
        try:
            dlg.canceled.disconnect()
        except (RuntimeError, TypeError):
            pass
        dlg.close()
        dlg.deleteLater()
        errors = [f"{j.dst}\n    → {err}" for j, err in results if err]
        changed: dict[int, Entry] = {}
        for a in self.undo_stack:
            for snap in a.after:
                changed[id(snap[0])] = snap[0]
        ok = len(results) == total and not errors
        self.undo_stack.clear()            # on ne peut plus revenir avant la validation
        self.redo_stack.clear()
        if ok:
            self._commit_local(list(changed.values()))
            self.status_lbl.setText(f"✔ {plural(total, 'opération appliquée', 'opérations appliquées')}")
        else:
            if errors:
                box = QMessageBox(QMessageBox.Icon.Warning, APP_NAME,
                                  f"{plural(len(errors), 'opération a échoué', 'opérations ont échoué')}.",
                                  parent=self)
                box.setDetailedText("\n".join(errors[:300]))
                box.exec()
            self.status_lbl.setText("Validation interrompue : nouvelle comparaison…")
            self.start_compare()           # on relit l'état réel du disque
        self.update_history_ui()
        self.update_buttons()

    def _commit_local(self, changed: list[Entry]):
        """Les modifications sont réelles : on fige le modèle et on retire les éléments supprimés."""
        gone = [e for e in changed if e.left is None and e.right is None]
        gone_ids = {id(e) for e in gone}
        for e in changed:
            e.pl = e.pr = e.dl = e.dr = None
        parents: dict[int, Entry] = {}
        for e in gone:
            p = e.parent
            if p is not None:
                if e in p.children:
                    p.children.remove(e)
                parents[id(p)] = p
            if e.item is not None:
                holder = e.item.parent() or self.tree.invisibleRootItem()
                holder.removeChild(e.item)
                e.item = None
            self.entries.pop(e.key, None)
        aggregate(self.entries)
        keep = [e for e in changed if id(e) not in gone_ids]
        keep += [p for p in parents.values() if id(p) not in gone_ids and p.key]
        self.refresh_entries(keep)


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
