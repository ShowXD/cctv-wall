"""Site navigation view.  It presents navigation only and delegates all decisions upward."""
from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu,
                               QPushButton, QTreeWidgetItem, QVBoxLayout)

from cctv_wall.i18n import Translator
from cctv_wall.models import Camera, Workspace
from cctv_wall.ui.flat_tree import FOLDABLE_ROLE, FlatTree, fold_button

# (site name, camera index) — the camera index is None on a site row. A group row has none.
ItemReference = tuple[str, "int | None"]
GROUP_SEPARATORS = ("－", "-")


def site_group(name: str) -> tuple[str, str] | None:
    """("台中市", "中區") for "台中市－中區": the part before the first separator names the group."""
    for separator in GROUP_SEPARATORS:
        prefix, found, rest = name.partition(separator)
        if found and prefix.strip() and rest.strip():
            return prefix.strip(), rest.strip()
    return None


def grouped_sites(names: list[str] | tuple[str, ...]) -> list[tuple[str | None, list[str]]]:
    """Sites folded under their group, in the order each group first appears. A prefix only one
    site has stays a plain site: a group of one is just an extra click."""
    prefixes = [group[0] if (group := site_group(name)) else None for name in names]
    entries: list[tuple[str | None, list[str]]] = []
    seen: dict[str, list[str]] = {}
    for name, prefix in zip(names, prefixes):
        if prefix is None or prefixes.count(prefix) < 2:
            entries.append((None, [name]))
        elif prefix in seen:
            seen[prefix].append(name)
        else:
            seen[prefix] = [name]
            entries.append((prefix, seen[prefix]))
    return entries


# Every site in its new place, each with its cameras listed by their present index. Only the
# order travels: the list's copy of the workspace can be older than the window's (the site on
# screen, a stream switched from a tile), and handing the whole copy back would undo those.
Order = tuple[tuple[str, tuple[int, ...]], ...]


def apply_order(workspace: Workspace, order: Order) -> Workspace | None:
    """The workspace in this order with every other setting untouched; None when the order no
    longer fits it."""
    sites = []
    for name, indices in order:
        site = workspace.site(name)
        if site is None or sorted(indices) != list(range(len(site.cameras))):
            return None
        sites.append(site.with_cameras([site.cameras[index] for index in indices]))
    return workspace.with_sites(sites) if len(sites) == len(workspace.sites) else None


def _reference(item: QTreeWidgetItem) -> ItemReference | None:
    return item.data(0, Qt.ItemDataRole.UserRole)


def _is_site(item: QTreeWidgetItem) -> bool:
    reference = _reference(item)
    return reference is not None and reference[1] is None


def _is_camera(item: QTreeWidgetItem) -> bool:
    reference = _reference(item)
    return reference is not None and reference[1] is not None


def _children(item: QTreeWidgetItem) -> list[QTreeWidgetItem]:
    return [item.child(index) for index in range(item.childCount())]


def _camera_rows(item: QTreeWidgetItem) -> list[QTreeWidgetItem]:
    """The camera itself, or every camera of a site or group row."""
    if _is_camera(item):
        return [item]
    return [camera for child in _children(item) for camera in _camera_rows(child)]


class _SiteTree(FlatTree):
    """Sites with their cameras, reorderable by drag inside one level only."""

    def __init__(self, on_reorder: Callable[[], None],
                 on_reselect: Callable[[QTreeWidgetItem], None],
                 on_pick: Callable[[QTreeWidgetItem], None],
                 on_pick_range: Callable[[QTreeWidgetItem, QTreeWidgetItem], None]) -> None:
        super().__init__()
        self._on_reorder = on_reorder
        self._on_reselect = on_reselect
        self._on_pick = on_pick
        self._on_pick_range = on_pick_range
        self._pressed_current: QTreeWidgetItem | None = None
        # Where a Shift+click range starts: the row clicked last, with or without Ctrl.
        self._anchor: QTreeWidgetItem | None = None
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDragDropOverwriteMode(False)
        # Extended only so that several picked cameras can show as selected at once; picking
        # itself is handled in mousePressEvent, and a plain click still selects a single row.
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            # Qt makes the pressed row current, which switches the wall and connects it; the
            # menu acts on the row under the cursor, so a right-click must not change anything.
            event.accept()
            return
        item = self.itemAt(event.position().toPoint())
        modifiers = event.modifiers()
        if item is not None and event.button() == Qt.MouseButton.LeftButton:
            if modifiers & Qt.KeyboardModifier.ShiftModifier:
                self._on_pick_range(self._anchor or self.currentItem() or item, item)
                event.accept()
                return
            self._anchor = item
            if modifiers & Qt.KeyboardModifier.ControlModifier:
                self._on_pick(item)
                event.accept()
                return
        self._pressed_current = item if item is not None and item is self.currentItem() else None
        super().mousePressEvent(event)

    def clear(self) -> None:
        self._anchor = None   # its row is about to be deleted
        super().clear()

    def mouseReleaseEvent(self, event) -> None:
        # currentItemChanged stays silent when the selected row is clicked again, so that
        # click — "put the enlarged camera back" — is reported here. Acting on release, and
        # only on the same row, keeps a drag that starts on the selected row from firing it.
        super().mouseReleaseEvent(event)
        item = self.itemAt(event.position().toPoint())
        if (item is not None and item is self._pressed_current
                and event.button() == Qt.MouseButton.LeftButton):
            self._on_reselect(item)
        self._pressed_current = None

    def dropEvent(self, event) -> None:
        # A camera dropped onto another site would silently move it between locations;
        # that belongs in the editor, where it can be reviewed before saving. Several picked
        # cameras are a viewing choice, not something to drag.
        if (len(self.selectedItems()) > 1
                or not self._is_same_level_reorder(event.position().toPoint())):
            event.ignore()
            return
        super().dropEvent(event)
        self._on_reorder()

    def _is_same_level_reorder(self, position) -> bool:
        source = self.currentItem()
        if source is None:
            return False
        if self.dropIndicatorPosition() == QAbstractItemView.DropIndicatorPosition.OnItem:
            return False
        target = self.itemAt(position)
        if target is None:
            return source.parent() is None
        return source.parent() is target.parent()


class SiteNavigation(QFrame):
    """Persistent, readable site selector with an explicit configuration entry point."""

    def __init__(self, on_site_selected: Callable[[str], None],
                 on_settings_requested: Callable[[], None],
                 on_site_action: Callable[[str, str], None], translator: Translator,
                 on_camera_selected: Callable[[str, Camera], None],
                 on_reorder: Callable[[Order], None],
                 on_camera_action: Callable[[str, str, int], None],
                 on_cameras_picked: Callable[[tuple[tuple[str, int], ...]], None],
                 on_delete: Callable[[tuple[str, ...], tuple[ItemReference, ...]], None]
                 = lambda _sites, _cameras: None) -> None:
        super().__init__()
        self._on_delete = on_delete
        self.setObjectName("siteNavigation")
        self.setMinimumWidth(160)
        self._on_site_selected = on_site_selected
        self._on_camera_action = on_camera_action
        self._on_cameras_picked = on_cameras_picked
        self._translator = translator
        self._on_site_action = on_site_action
        self._on_camera_selected = on_camera_selected
        self._on_reorder = on_reorder
        self._workspace = Workspace()
        self._shown_site: str | None = None   # the site whose group was last opened for it
        # The folding to restore when the search box is cleared; None while not searching.
        self._fold_before_search: tuple[frozenset[str], frozenset[str]] | None = None
        self._build_ui(on_settings_requested)

    def _build_ui(self, on_settings_requested: Callable[[], None]) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 20, 16, 16)
        layout.setSpacing(12)
        product = QLabel("CCTV  WALL")
        product.setObjectName("productName")
        layout.addWidget(product)
        layout.addSpacing(6)
        section = QHBoxLayout()
        label = QLabel(self._translator.t("sites"))
        label.setObjectName("navigationLabel")
        section.addWidget(label)
        section.addStretch(1)
        self._sites = _SiteTree(self._apply_reorder, lambda item: self._item_changed(item, item),
                                self._pick, self._pick_range)
        section.addWidget(fold_button(self._sites, self._translator.t("fold_tip"), self))
        self._count = QLabel("0")
        self._count.setObjectName("countBadge")
        self._count.setAlignment(Qt.AlignmentFlag.AlignCenter)
        section.addWidget(self._count)
        layout.addLayout(section)
        self._search = QLineEdit()
        self._search.setObjectName("siteSearch")
        self._search.setPlaceholderText(self._translator.t("search_sites"))
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._apply_filter)
        layout.addWidget(self._search)
        self._sites.setObjectName("siteList")
        self._sites.currentItemChanged.connect(self._item_changed)
        self._sites.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._sites.customContextMenuRequested.connect(self._show_context_menu)
        # Bound methods, not lambdas holding self: see ai_feed_editor._CodePicker.
        for keys, action in (("Delete", self._delete_selected), ("Alt+Up", self._move_up),
                             ("Alt+Down", self._move_down), ("Ctrl+V", self._paste)):
            shortcut = QShortcut(QKeySequence(keys), self._sites)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(action)
        layout.addWidget(self._sites, 1)
        # Two plain entries instead of one "manage" button: someone looking for the AI
        # connections should not have to guess that they live behind a right-click.
        settings = QPushButton(self._translator.t("manage"))
        settings.setObjectName("settingsButton")
        settings.clicked.connect(on_settings_requested)
        layout.addWidget(settings)
        self._ai_button = QPushButton(self._translator.t("ai_feeds_button"))
        self._ai_button.setObjectName("settingsButton")
        self._ai_button.clicked.connect(self._edit_ai_feeds)
        layout.addWidget(self._ai_button)

    def set_workspace(self, workspace: Workspace) -> None:
        self._workspace = workspace
        current = workspace.active_site.name if workspace.active_site else ""
        open_groups, closed_sites = self._fold_before_search or self._folding()
        self._sites.blockSignals(True)
        self._sites.clear()
        for group, names in grouped_sites(workspace.site_names):
            parent = None
            if group is not None:
                # Groups start folded, except the one holding the site just put on screen.
                parent = QTreeWidgetItem([group])
                parent.setToolTip(0, f"{group}\n{self._translator.t('group_tip', count=len(names))}")
                self._sites.addTopLevelItem(parent)
                parent.setExpanded(group in open_groups or (current in names and current != self._shown_site))
            for name in names:
                item = self._site_item(workspace.site(name), group is not None)
                if parent is None:
                    self._sites.addTopLevelItem(item)
                else:
                    parent.addChild(item)
                item.setExpanded(name not in closed_sites)
                if name == current:
                    self._sites.setCurrentItem(item)
        self._shown_site = current
        self._sites.blockSignals(False)
        if self._fold_before_search is not None:
            self._apply_filter()
        self._count.setText(str(len(workspace.sites)))
        self._ai_button.setEnabled(bool(workspace.sites))

    def _site_item(self, site, grouped: bool) -> QTreeWidgetItem:
        # Inside its group a site shows only its own part: "中區" under "台中市".
        item = QTreeWidgetItem([site_group(site.name)[1] if grouped else site.name])
        item.setData(0, Qt.ItemDataRole.UserRole, (site.name, None))
        item.setData(0, FOLDABLE_ROLE, True)
        count = len(site.cameras)
        # The narrow list elides long names, so hovering shows the whole one.
        item.setToolTip(0, site.name + "\n" + self._translator.t(
            "camera" if count == 1 else "cameras", count=count))
        for index, camera in enumerate(site.cameras):
            child = QTreeWidgetItem([camera.label])
            child.setData(0, Qt.ItemDataRole.UserRole, (site.name, index))
            child.setToolTip(0, camera.label)
            item.addChild(child)
        return item

    def _rows(self) -> list[QTreeWidgetItem]:
        """Every row, groups, sites and cameras, in list order."""
        def walk(item: QTreeWidgetItem) -> list[QTreeWidgetItem]:
            return [item, *(row for child in _children(item) for row in walk(child))]
        return [row for index in range(self._sites.topLevelItemCount())
                for row in walk(self._sites.topLevelItem(index))]

    def _site_rows(self) -> list[QTreeWidgetItem]:
        return [row for row in self._rows() if _is_site(row)]

    def _folding(self) -> tuple[frozenset[str], frozenset[str]]:
        """(open groups, closed sites): a rebuild keeps them, and new rows open as before."""
        rows = self._rows()
        return (frozenset(row.text(0) for row in rows if _reference(row) is None and row.isExpanded()),
                frozenset(_reference(row)[0] for row in rows if _is_site(row) and not row.isExpanded()))

    def _apply_filter(self) -> None:
        """Show only rows whose name holds the search text, with what leads to them and, for
        a matching site or group, everything under it."""
        text = self._search.text().strip().casefold()
        if text and self._fold_before_search is None:
            self._fold_before_search = self._folding()
        # Folding moves the current row off a hidden camera, which would read as picking a site.
        blocked = self._sites.blockSignals(True)
        if not text:
            folding, self._fold_before_search = self._fold_before_search, None
            for row in self._rows():
                row.setHidden(False)
            if folding is not None:
                open_groups, closed_sites = folding
                for row in self._rows():
                    if _reference(row) is None:
                        row.setExpanded(row.text(0) in open_groups)
                    elif _is_site(row):
                        row.setExpanded(_reference(row)[0] not in closed_sites)
            self._sites.blockSignals(blocked)
            return

        def show(row: QTreeWidgetItem, inside_match: bool) -> bool:
            reference = _reference(row)
            name = reference[0] if reference is not None and reference[1] is None else row.text(0)
            matched = text in name.casefold()
            below = [show(child, inside_match or matched) for child in _children(row)]
            if any(below):
                row.setExpanded(True)
            visible = matched or inside_match or any(below)
            row.setHidden(not visible)
            return visible
        for index in range(self._sites.topLevelItemCount()):
            show(self._sites.topLevelItem(index), False)
        self._sites.blockSignals(blocked)

    def _item_changed(self, current: QTreeWidgetItem | None,
                      _previous: QTreeWidgetItem | None) -> None:
        if current is None or _reference(current) is None:
            return   # a group row only folds
        site_name, camera_index = _reference(current)
        if camera_index is None:
            self._on_site_selected(site_name)
            return
        camera = self._camera(site_name, camera_index)
        if camera is not None:
            self._on_camera_selected(site_name, camera)

    def _pick(self, item: QTreeWidgetItem) -> None:
        """Ctrl+click: toggle one camera, or every camera of a site, in the selection; it may
        span several sites. Only selects — the right-click menu plays them together."""
        cameras = _camera_rows(item)
        adding = not all(row.isSelected() for row in cameras)
        for row in self._sites.selectedItems():
            if not _is_camera(row):
                row.setSelected(False)   # a site or group row is a place, not a camera to watch
        for row in cameras:
            row.setSelected(adding)

    def _pick_range(self, anchor: QTreeWidgetItem, item: QTreeWidgetItem) -> None:
        """Shift+click: every camera from the anchor row to this one, in list order. A site row
        brings all its cameras when it is an end of the range or collapsed (its cameras out of
        sight); an expanded one in between adds only its camera rows that lie in the range."""
        rows = [row for row in self._rows() if not row.isHidden()]
        if anchor not in rows:
            anchor = item   # the anchor was filtered out of sight
        first, last = sorted((rows.index(anchor), rows.index(item)))
        self._sites.clearSelection()
        for row in rows[first:last + 1]:
            whole_site = row in (anchor, item) or not row.isExpanded()
            for camera in _camera_rows(row) if _is_camera(row) or whole_site else ():
                if not camera.isHidden():
                    camera.setSelected(True)

    def _selected_cameras(self) -> tuple[ItemReference, ...]:
        names = self._workspace.site_names
        picked = sorted((i for i in self._sites.selectedItems() if _is_camera(i)),
                        key=lambda i: (names.index(_reference(i)[0]), _reference(i)[1]))
        return tuple(_reference(i) for i in picked)

    def _targets(self) -> tuple[tuple[str, ...], tuple[ItemReference, ...]]:
        """(sites, cameras) that Del and Alt+arrows act on: the selected cameras, else the
        current row. Ctrl on a site row selects its cameras, so sites go one at a time."""
        cameras = self._selected_cameras()
        current = self._sites.currentItem()
        if cameras or current is None or _reference(current) is None:
            return (), cameras
        site_name, index = _reference(current)
        return ((site_name,), ()) if index is None else ((), ((site_name, index),))

    def _delete_selected(self) -> None:
        sites, cameras = self._targets()
        if sites or cameras:
            self._on_delete(sites, cameras)   # asked to confirm, and saved, by the window

    def _edit_ai_feeds(self) -> None:
        self._on_site_action("ai_feeds", "")   # "" = the site on screen

    def _paste(self) -> None:
        """Ctrl+V: into the site of the selected row (a camera row counts as its site)."""
        item = self._sites.currentItem()
        reference = _reference(item) if item is not None else None
        self._on_site_action("paste_cameras", reference[0] if reference else "")

    def _move_up(self) -> None:
        self._move_selected(-1)

    def _move_down(self) -> None:
        self._move_selected(1)

    def _move_selected(self, step: int) -> None:
        """Alt+Up/Down: a site, or a block of cameras of one site, one row up or down. Saved at
        once like a drag; the moved rows stay selected so the key can be pressed again."""
        sites, cameras = self._targets()
        order = [(site.name, tuple(range(len(site.cameras)))) for site in self._workspace.sites]
        if sites:
            self._move_site(sites[0], step)
            return
        if not cameras or len({site_name for site_name, _index in cameras}) != 1:
            return   # cameras only move inside their own site; that belongs in the editor
        site_name = cameras[0][0]
        position = self._workspace.site_names.index(site_name)
        indices = [index for _site_name, index in cameras]
        moved = list(order[position][1])
        if indices[0] + step < 0 or indices[-1] + step >= len(moved):
            return
        # The leading edge swaps first, so the block slides by one without reordering itself.
        for index in reversed(indices) if step > 0 else indices:
            moved[index], moved[index + step] = moved[index + step], moved[index]
        order[position] = (site_name, tuple(moved))
        self._on_reorder(tuple(order))
        self._select_rows({(site_name, index + step) for index in indices})

    def _move_site(self, site_name: str, step: int) -> None:
        """One row up or down among the rows beside it, as the list shows them: inside its
        group, or past a whole group at the top level."""
        row = next(row for row in self._site_rows() if _reference(row)[0] == site_name)
        parent = row.parent()
        siblings = (_children(parent) if parent is not None
                    else [self._sites.topLevelItem(index) for index in range(self._sites.topLevelItemCount())])
        target = siblings.index(row) + step
        if not 0 <= target < len(siblings):
            return
        passed = [_reference(site)[0] for site in [siblings[target], *_children(siblings[target])]
                  if _is_site(site)]
        names = [_reference(site)[0] for site in self._site_rows() if _reference(site)[0] != site_name]
        names.insert(names.index(passed[0]) if step < 0 else names.index(passed[-1]) + 1, site_name)
        self._on_reorder(tuple((name, tuple(range(len(self._workspace.site(name).cameras))))
                               for name in names))
        self._select_rows({(site_name, None)})

    def _select_rows(self, references: set[ItemReference]) -> None:
        """Select rows of the rebuilt tree quietly: selecting is not choosing what to watch."""
        blocked = self._sites.blockSignals(True)
        self._sites.clearSelection()
        for row in self._rows():
            reference = _reference(row)
            if reference is not None and tuple(reference) in references:
                if _is_site(row):
                    self._sites.setCurrentItem(row)
                row.setSelected(True)
        self._sites.blockSignals(blocked)

    def clear_picks(self) -> None:
        """The wall shows the whole site again, so its row is the one selected; the next
        Ctrl+click starts a new pick."""
        current = self._sites.currentItem()
        site_row = (current.parent() if current is not None and _is_camera(current)
                    else current if current is not None and _is_site(current) else None)
        blocked = self._sites.blockSignals(True)
        self._sites.clearSelection()
        if site_row is not None:
            self._sites.setCurrentItem(site_row)
        self._sites.blockSignals(blocked)

    def _camera(self, site_name: str, index: int) -> Camera | None:
        site = self._workspace.site(site_name)
        return site.cameras[index] if site and index < len(site.cameras) else None

    def _apply_reorder(self) -> None:
        """Read the dragged order off the tree: each row still carries its original index."""
        self._on_reorder(tuple((_reference(site)[0], tuple(_reference(camera)[1] for camera in _children(site)))
                               for site in self._site_rows()))

    def _show_context_menu(self, position) -> None:
        item = self._sites.itemAt(position)
        if item is None or _reference(item) is None:   # a group row: what the empty list offers
            self._show_list_menu(position)
            return
        selected = self._selected_cameras()
        together = len(selected) > 1 and item.isSelected()
        site_name, camera_index = _reference(item)
        # Parented to the top-level window: libvlc makes this panel a native child, and a
        # popup with a native child as its transient parent triggers a Qt warning.
        menu = QMenu(self.window())
        menu.setMinimumWidth(200)
        # A click already watches a site or enlarges a camera, so the menu only edits — or,
        # on a selection of several cameras, plays them together.
        if together:
            play = menu.addAction(self._translator.t("play_together", count=len(selected)))
            play.triggered.connect(lambda _checked=False: self._on_cameras_picked(selected))
        elif camera_index is None:
            self._add_action(menu, self._translator.t("add_camera_action"), "add_camera", site_name)
            self._add_action(menu, self._translator.t("duplicate_site"), "duplicate", site_name)
            self._add_action(menu, self._translator.t("rename"), "rename", site_name)
            self._add_action(menu, self._translator.t("ai_feeds_action"), "ai_feeds", site_name)
            self._add_action(menu, self._translator.t("paste_cameras"), "paste_cameras", site_name)
            self._add_action(menu, self._translator.t("import_cameras"), "import_cameras", site_name)
            self._add_action(menu, self._translator.t("export_cameras"), "export_cameras", site_name)
            menu.addSeparator()
            self._add_action(menu, self._translator.t("add_site_action"), "add_site", site_name)
            self._add_action(menu, self._translator.t("delete_site_action"), "delete", site_name)
        else:
            for text, action in ((self._translator.t("edit_camera"), "edit_camera"),
                                 (self._translator.t("delete_camera"), "delete_camera")):
                item = menu.addAction(text)
                item.triggered.connect(lambda _checked=False, chosen=action:
                                       self._on_camera_action(chosen, site_name, camera_index))
        menu.exec(self._sites.viewport().mapToGlobal(position))
        menu.deleteLater()

    def _show_list_menu(self, position) -> None:
        """Below the last row: add a site, import into the site on screen (or a new one), or
        export every site."""
        menu = QMenu(self.window())
        menu.setMinimumWidth(200)
        self._add_action(menu, self._translator.t("add_site_action"), "add_site", "")
        self._add_action(menu, self._translator.t("import_cameras"), "import_cameras", "")
        self._add_action(menu, self._translator.t("export_all_cameras"), "export_all_cameras", "")
        menu.exec(self._sites.viewport().mapToGlobal(position))
        menu.deleteLater()

    def _add_action(self, menu: QMenu, label: str, action: str, site_name: str) -> None:
        item = menu.addAction(label)
        item.triggered.connect(lambda _checked=False: self._on_site_action(action, site_name))
