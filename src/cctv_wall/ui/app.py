"""The monitor workspace: application state coordinates dedicated Qt presentation views."""
from __future__ import annotations

import os
import re
from dataclasses import replace
from threading import Timer
from typing import Callable

from PySide6.QtCore import QEvent, QObject, QTimer, Qt
from PySide6.QtGui import QKeyEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QAbstractSpinBox, QApplication, QComboBox, QLineEdit,
                               QMainWindow, QMessageBox, QPlainTextEdit, QSplitter, QTextEdit, QVBoxLayout,
                               QWidget)

from cctv_wall import layout
from cctv_wall.ai_feed import ALIGN_FRAME
from cctv_wall.event_log import logger
from cctv_wall.i18n import Translator
from cctv_wall.models import Camera, Site, Workspace
from cctv_wall.player import PlaybackError, PlayerFactory
from cctv_wall.resources import ProcessUsage, ResourceMonitor
from cctv_wall.ui import site_commands, table_import
from cctv_wall.ui.ai_panel import AiEventPanel
from cctv_wall.ui.control_bar import ControlBar
from cctv_wall.ui.editor import open_editor
from cctv_wall.ui.frameless import FramelessGrips
from cctv_wall.ui.logs import show_log_dialog
from cctv_wall.ui.navigation import Order, SiteNavigation, apply_order
from cctv_wall.ui.theme import apply_theme
from cctv_wall.ui.view_mode import ViewMode
from cctv_wall.ui.wall import WallView
from cctv_wall.urls import direct_url_with_stream

FactoryBuilder = Callable[[bool], PlayerFactory]
WorkspaceSaver = Callable[[Workspace], None]
NATIVE_SHUTDOWN_DEADLINE_SECONDS = 3.0
RESOURCE_SAMPLE_MS = 2000


def wall_needs_reload(before: Workspace, after: Workspace, site_on_screen: str) -> bool:
    """Reconnecting costs every visible stream, so only a change to the site on screen earns it.

    Its cameras or AI connections changed, it was renamed or removed, or another site
    became the active one (a duplicate is selected straight away).
    """
    active = after.active_site
    if active is None or active.name != site_on_screen:
        return True
    return before.site(site_on_screen) != active


# Navigation action -> the command that carries it out. Adding one means adding a row.
SITE_COMMANDS = {
    "add_site": site_commands.add_site,
    "duplicate": site_commands.duplicate_site,
    "rename": site_commands.rename_site,
    "delete": site_commands.delete_site,
    "ai_feeds": site_commands.edit_site_ai_feeds,
    "add_camera": site_commands.add_camera,
    "import_cameras": table_import.import_cameras,
    "paste_cameras": table_import.paste_cameras,
    "export_cameras": table_import.export_cameras,
    "export_all_cameras": table_import.export_all_cameras,
}
CAMERA_COMMANDS = {
    "edit_camera": site_commands.edit_camera_at,
    "delete_camera": site_commands.delete_camera_at,
}


# Widgets that use the arrow keys and Tab themselves; while one has focus the wall leaves them alone.
KEYBOARD_INPUTS = (QAbstractItemView, QAbstractSpinBox, QComboBox, QLineEdit, QPlainTextEdit, QTextEdit)


class MainWindow(QMainWindow):
    """Coordinates navigation, persistence, and player lifecycle without drawing video itself."""

    def __init__(self, workspace: Workspace, build_factory: FactoryBuilder,
                 save: WorkspaceSaver) -> None:
        super().__init__()
        self._workspace = workspace
        self._save = save
        self._page = 0
        self._active_site_name = workspace.active_site.name if workspace.active_site else ""
        self._translator = Translator(workspace.language)
        self._resource_monitor = ResourceMonitor()
        self._usage: ProcessUsage | None = None
        self._factory_builder = build_factory
        # (strict sync, frame timestamps) the current factory was built for.
        self._backend = (False, False)
        self._timestamps_unavailable = False
        self._factory = self._create_factory(workspace.strict_sync)
        self._focused_camera: Camera | None = None
        # Ctrl+clicked (site name, camera) pairs, from any sites; empty = the site on screen.
        self._picked_cameras: tuple[tuple[str, Camera], ...] = ()
        self._page_before_focus = 0
        self._is_shutdown = False
        self._view = ViewMode()

        self.setWindowTitle(self._translator.t("app_title"))
        self.setMinimumSize(960, 600)
        self._restore_geometry(workspace.geometry)
        self._build_ui()
        self._grips = FramelessGrips(self)
        self._fitted_to_video = False
        self._apply_view_mode()
        self._reload_sites()
        self._resource_timer = QTimer(self)
        self._resource_timer.timeout.connect(self._sample_resources)
        self._resource_timer.start(RESOURCE_SAMPLE_MS)
        self._sample_resources()
        QShortcut(QKeySequence("F11"), self, activated=self._toggle_wall_fullscreen)
        QShortcut(QKeySequence("Escape"), self, activated=self._exit_immersive_mode)
        QShortcut(QKeySequence("Ctrl+B"), self, activated=self._toggle_sidebar)
        QShortcut(QKeySequence("PgUp"), self, activated=self._previous_page)
        QShortcut(QKeySequence("PgDown"), self, activated=self._next_page)
        QShortcut(QKeySequence("Ctrl+PgUp"), self, activated=lambda: self._step_site(-1))
        QShortcut(QKeySequence("Ctrl+PgDown"), self, activated=lambda: self._step_site(1))
        QShortcut(QKeySequence("F5"), self, activated=self._reconnect)
        QShortcut(QKeySequence("Ctrl+R"), self, activated=self._reconnect)
        # A filter rather than shortcuts: Tab is taken by focus traversal before any shortcut.
        QApplication.instance().installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (event.type() == QEvent.Type.KeyPress and self.isActiveWindow()
                and self._handle_wall_key(event)):
            return True
        return super().eventFilter(watched, event)

    def _handle_wall_key(self, event: QKeyEvent) -> bool:
        if isinstance(QApplication.focusWidget(), KEYBOARD_INPUTS):
            return False
        key = event.key()
        modifiers = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        if key == Qt.Key.Key_Backtab:
            self._tab_site(-1)
            return True
        if modifiers != Qt.KeyboardModifier.NoModifier:
            return False
        if key == Qt.Key.Key_Tab:
            self._tab_site(1)
            return True
        columns = self._wall.columns
        steps = {Qt.Key.Key_Left: -1, Qt.Key.Key_Right: 1, Qt.Key.Key_Up: -columns, Qt.Key.Key_Down: columns}
        if key in steps:
            self._step_on_wall(steps[key])
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._focused_camera is None:
            selected = self._wall.selected_camera
            if selected is not None:
                self._toggle_camera_focus(selected)
                return True
        return False

    def _step_on_wall(self, step: int) -> None:
        """Arrows: move the enlarged camera, or the grid selection, within this page."""
        cameras = self._wall.cameras
        if not cameras:
            return
        if self._focused_camera is not None and self._focused_camera in cameras:
            current = cameras.index(self._focused_camera)
            target = layout.grid_step(current, len(cameras), step)
            if target != current and self._wall.focus_camera(cameras[target]):
                self._focused_camera = cameras[target]
                self._watch_ai()
                self._refresh_status()
            return
        selected = self._wall.selected_camera
        if selected not in cameras:
            self._wall.select_camera(cameras[0])   # the first press shows where the keyboard is
            return
        self._wall.select_camera(cameras[layout.grid_step(cameras.index(selected), len(cameras), step)])

    def _tab_site(self, step: int) -> None:
        """Tab: the next site. Enlarged, it stays enlarged on that site's first camera and names
        the site over the wall; sites without cameras are skipped."""
        if self._focused_camera is None:
            self._step_site(step)
            return
        sites = self._workspace.sites
        names = [site.name for site in sites]
        start = names.index(self._active_site_name) if self._active_site_name in names else 0
        for offset in range(1, len(sites)):
            site = sites[(start + step * offset) % len(sites)]
            if site.cameras:
                break
        else:
            return
        self._on_site_selected(site.name)
        self._navigation.set_workspace(self._workspace)
        self._toggle_camera_focus(self._cameras[0])
        self._wall.show_caption(site.name)

    @property
    def _site(self) -> Site | None:
        return self._workspace.site(self._active_site_name) or self._workspace.active_site

    @property
    def _cameras(self) -> tuple[Camera, ...]:
        site = self._site
        return site.cameras if site else ()

    def _create_factory(self, strict_sync: bool) -> PlayerFactory:
        """Keep the normal wall available if the optional GStreamer runtime is absent."""
        try:
            factory = self._factory_builder(strict_sync)
            logger().info("playback backend=%s", "strict-timestamp-sync" if strict_sync else "vlc")
            self._backend = (strict_sync, False)
            return factory
        except PlaybackError as error:
            if strict_sync:
                logger().warning("strict sync unavailable; using VLC backend: %s", error)
                self._workspace = self._workspace.with_strict_sync(False)
            factory = self._factory_builder(False)
            logger().info("playback backend=vlc")
            return factory

    def _build_ui(self) -> None:
        splitter = QSplitter()
        splitter.setObjectName("mainSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(1)
        self._navigation = SiteNavigation(self._on_site_selected, self._open_settings,
                                          self._on_site_action, self._translator,
                                          self._on_camera_selected, self._on_sites_reordered,
                                          self._on_camera_action, self._on_cameras_picked,
                                          self._delete_from_list)
        splitter.addWidget(self._navigation)
        self._ai_panel = AiEventPanel(
            self._translator,
            # The wall and the bar are built after the panel, so these look them up when called.
            on_event_shown=lambda camera, text, colour, line: self._wall.show_ai_event(
                camera, text, colour, line),
            on_camera_chosen=self._on_camera_selected,
            on_connection_change=lambda connected, total: self._control_bar.show_ai_connection(
                connected, total),
            frame_lag=lambda camera: self._wall.frame_lag(camera))
        splitter.addWidget(self._monitor_panel())
        splitter.addWidget(self._ai_panel)
        splitter.setSizes([self._workspace.sidebar_width, 1180, self._workspace.ai_panel_width])
        # A wider or narrower window changes the wall only; the side panels keep their width.
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        self._splitter = splitter
        self.setCentralWidget(splitter)

    def _monitor_panel(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("monitorPanel")
        layout_box = QVBoxLayout(panel)
        layout_box.setContentsMargins(0, 0, 0, 0)
        layout_box.setSpacing(0)
        self._control_bar = ControlBar(
            self._translator, self._workspace, self,
            on_toggle_sidebar=self._toggle_sidebar, on_previous_page=self._previous_page,
            on_next_page=self._next_page, on_tiles_changed=self._on_tiles_changed,
            on_language=self._on_language_selected, on_theme=self._on_theme_selected,
            on_fill=self._toggle_window_maximized, on_strict_sync=self._toggle_strict_sync,
            on_ai_panel=self._on_ai_panel_toggled,
            on_stats=self._on_stats_toggled, on_stats_corner=self._on_stats_corner,
            on_reset_layout=self._reset_layout,
            on_logs=self._show_logs)
        layout_box.addWidget(self._control_bar)
        self._wall = WallView(self._factory, self._workspace.tiles_per_page, self._translator,
                              on_focus=self._toggle_camera_focus,
                              on_health_change=self._refresh_status,
                              on_stream_change=self._change_camera_stream,
                              on_layout_changed=self._on_tile_layout_changed,
                              on_focus_saving_change=self._on_focus_saving_changed)
        self._wall.set_layouts({shape: (rows, columns)
                                for shape, rows, columns in self._workspace.tile_layouts})
        self._wall.set_focus_saving(self._workspace.focus_saving_seconds)
        self._wall.set_stats_corner(self._workspace.stats_corner)
        self._wall.set_stats_visible(self._workspace.stats_visible)
        layout_box.addWidget(self._wall, 1)
        return panel

    def _on_ai_panel_toggled(self) -> None:
        self._workspace = self._workspace.with_ai_panel(self._ai_panel_width(),
                                                        self._control_bar.ai_panel_wanted)
        self._persist()
        self._refresh_ai_panel()

    def _ai_panel_width(self) -> int:
        """Like _sidebar_width: the splitter knows the dragged width only while it is shown."""
        width = self._splitter.sizes()[2]
        return width if self._ai_panel.isVisible() and width else self._workspace.ai_panel_width

    def _on_stats_toggled(self, visible: bool) -> None:
        self._workspace = self._workspace.with_stats(visible, self._workspace.stats_corner)
        self._persist()
        self._wall.set_stats_visible(visible)

    def _on_stats_corner(self, corner: str) -> None:
        self._workspace = self._workspace.with_stats(self._workspace.stats_visible, corner)
        self._persist()
        self._wall.set_stats_corner(corner)

    def _on_tile_layout_changed(self, shape: str, rows: tuple[float, ...],
                                columns: tuple[float, ...]) -> None:
        """Saved as soon as a drag is released: a crash later must not lose the layout."""
        self._workspace = self._workspace.with_tile_layout(shape, rows, columns)
        self._persist()

    def _on_focus_saving_changed(self, seconds: int) -> None:
        self._workspace = self._workspace.with_focus_saving(seconds)
        self._persist()

    def _reset_layout(self) -> None:
        """One click back to the default layout; the cameras keep playing throughout."""
        self._workspace = self._workspace.with_default_layout()
        self._persist()
        self._wall.set_layouts({})
        self._wall.set_stats_corner(self._workspace.stats_corner)
        self._wall.set_stats_visible(self._workspace.stats_visible)
        self._control_bar.show_layout(self._workspace)
        self._apply_view_mode()
        total = sum(self._splitter.sizes())
        side, ai = self._workspace.sidebar_width, self._workspace.ai_panel_width
        self._splitter.setSizes([side, max(total - side - ai, 1), ai])

    def _toggle_wall_fullscreen(self) -> None:
        """Fullscreen the Qt shell, never the embedded VLC surface itself."""
        if self._view.fullscreen:
            self._exit_wall_fullscreen()
            return
        self._view = self._view.enter_fullscreen(self.isMaximized())
        self._apply_view_mode()
        self.showFullScreen()

    def _exit_wall_fullscreen(self) -> None:
        if not self._view.fullscreen:
            return
        was_maximized = self._view.was_maximized
        self._view = self._view.exit_fullscreen()
        self._apply_view_mode()
        if was_maximized:
            self.showMaximized()
        else:
            self.showNormal()

    def _toggle_window_maximized(self) -> None:
        """Fill the existing client area with video without changing the window state."""
        self._view = self._view.toggle_filled()
        self._apply_view_mode()
        self._control_bar.set_filled(self._view.filled)

    def _exit_immersive_mode(self) -> None:
        if self._view.fullscreen:
            self._exit_wall_fullscreen()
        elif self._focused_camera is not None:
            self._toggle_camera_focus(self._focused_camera)
        elif self._picked_cameras:
            self._clear_picked_cameras()
        elif self._view.filled:
            self._toggle_window_maximized()

    def _apply_view_mode(self) -> None:
        """Bring every widget in line with the current mode. Safe to call repeatedly."""
        visible = self._view.chrome_visible
        if visible and not self._view.fullscreen:
            self._set_wall_frameless(False)
        self._navigation.setVisible(visible and self._workspace.sidebar_visible)
        self._control_bar.setVisible(visible)
        self._refresh_ai_panel()
        self._wall.set_immersive(not visible)
        if not visible and not self._view.fullscreen:
            self._set_wall_frameless(self._view.filled)
        self._grips.set_visible(self._view.grips_visible)

    def _set_wall_frameless(self, frameless: bool) -> None:
        """Remove only the title-bar pixels; size and position stay operator-controlled."""
        if bool(self.windowFlags() & Qt.WindowType.FramelessWindowHint) == frameless:
            return
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, frameless)
        self.show()   # changing window flags hides the window

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._fitted_to_video:
            self._fitted_to_video = True
            # The grid has its real size only after this first show has been laid out.
            QTimer.singleShot(0, self._fit_to_video)

    def _fit_to_video(self) -> None:
        """Only at opening: size the window so each tile is 16:9; later resizes are the operator's."""
        surface = self._wall.video_surface_size()
        if surface is None or self.isMaximized() or self.isFullScreen():
            return
        available = self.screen().availableGeometry()
        frame_w = self.frameGeometry().width() - self.width()
        frame_h = self.frameGeometry().height() - self.height()
        width, height = layout.fit_window_to_video(
            (self.width(), self.height()), surface, layout.grid_shape(self._wall.tile_count),
            (self.minimumWidth(), self.minimumHeight()),
            (available.width() - frame_w, available.height() - frame_h))
        self.resize(width, height)
        # A taller window may now run off the screen; pull it back without moving it otherwise.
        frame = self.frameGeometry()
        x = min(frame.left(), available.right() - frame.width() + 1)
        y = min(frame.top(), available.bottom() - frame.height() + 1)
        self.move(max(x, available.left()), max(y, available.top()))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._grips.relayout()

    def _reload_sites(self) -> None:
        self._exit_camera_focus_if_needed()
        self._picked_cameras = ()
        active = self._workspace.active_site
        self._active_site_name = active.name if active else ""
        self._navigation.set_workspace(self._workspace)
        self._page = 0
        self._show_current_page()

    def _reconnect(self) -> None:
        """F5 / Ctrl+R: every tile on the page, or only the enlarged one."""
        if self._focused_camera is not None:
            self._wall.reconnect_camera(self._focused_camera)
        else:
            self._show_current_page()

    def _show_current_page(self) -> None:
        self._use_backend(self._workspace.strict_sync, self._needs_frame_timestamps)
        cameras = self._displayed_cameras
        self._page = layout.clamp_page(self._page, len(cameras), self._wall.tiles_per_page)
        self._wall.show_page(cameras, self._page)
        self._watch_ai()
        self._refresh_status()

    def _watch_ai(self) -> None:
        self._ai_panel.watch(self._ai_sites, self._cameras_on_page)
        self._refresh_ai_panel()

    @property
    def _cameras_on_page(self) -> tuple[tuple[str, Camera], ...]:
        """(site, camera) of every tile on the page, enlarged one or not."""
        pairs = self._picked_cameras or tuple((self._active_site_name, camera) for camera in self._cameras)
        page = self._page_before_focus if self._focused_camera is not None else self._page
        return pairs[layout.page_slice(page, self._wall.tiles_per_page)]

    @property
    def _ai_sites(self) -> tuple[Site, ...]:
        """The watched sites, each keeping only the AI connections that report a camera on
        screen — just the enlarged one while a camera is enlarged. A connection without a
        camera table cannot tell which cameras it covers, so it always stays."""
        shown = [(site_name, camera) for site_name, camera in self._cameras_on_page
                 if self._focused_camera in (None, camera)]
        sites = []
        for site in self._watched_sites:
            labels = {camera.label for site_name, camera in shown if site_name == site.name}
            feeds = tuple(feed for feed in site.ai_feeds
                          if not feed.cameras or labels & {label for _id, label in feed.cameras})
            sites.append(replace(site, ai_feeds=feeds))
        return tuple(sites)

    def _refresh_ai_panel(self) -> None:
        """The panel and its toggle exist only for a site with an AI feed configured."""
        has_feed = self._ai_panel.has_feed
        self._control_bar.set_ai_available(has_feed)
        self._ai_panel.setVisible(has_feed and self._view.chrome_visible
                                  and self._control_bar.ai_panel_wanted)

    def _refresh_status(self) -> None:
        total = len(self._displayed_cameras)
        visible = min(self._wall.tiles_per_page,
                      max(total - self._page * self._wall.tiles_per_page, 0))
        self._control_bar.show_status(self._wall_site_names, self._wall.playing_count, visible,
                                      self._page, self._wall.page_count(total))
        self._control_bar.show_resources(self._usage, self._wall.allocated_player_count)

    def _sample_resources(self) -> None:
        """Only this timer samples: CPU is a delta between samples, and averaging it over
        intervals of different lengths makes the number jump. Nobody sees it while the bar is
        hidden or the window minimised, so the sample is skipped then."""
        if not self._control_bar.isVisible() or self.isMinimized():
            return
        self._usage = self._resource_monitor.sample()
        self._control_bar.show_resources(self._usage, self._wall.allocated_player_count)

    def _on_site_selected(self, site_name: str) -> None:
        """Choosing the site on screen again (e.g. arrowing back onto its row) restores the grid."""
        if not site_name:
            return
        self._exit_camera_focus_if_needed()
        if site_name == self._active_site_name:
            self._clear_picked_cameras()   # the site row again: back to all of its cameras
            return
        self._picked_cameras = ()
        self._remember_site(site_name)
        self._page = 0
        self._show_current_page()

    def _on_camera_selected(self, site_name: str, camera: Camera) -> None:
        """Jump to one camera: switch site, turn to its page, then enlarge it.

        Choosing the camera that is already enlarged puts the grid back.
        """
        if self._focused_camera == camera and site_name == self._active_site_name:
            self._toggle_camera_focus(camera)
            return
        self._exit_camera_focus_if_needed()
        self._clear_picked_cameras()
        self._on_site_selected(site_name)
        cameras = self._cameras
        if camera not in cameras:
            return
        page = cameras.index(camera) // self._wall.tiles_per_page
        if page != self._page:
            self._page = page
            self._show_current_page()
        self._toggle_camera_focus(camera)

    def _on_cameras_picked(self, picks: tuple[tuple[str, int], ...]) -> None:
        """Cameras selected in the list and played together from its menu, from any sites: two or more fill the wall on their own, one is
        enlarged, none puts the site on screen back. Nothing is saved; a site row, a plain
        click or Esc ends it."""
        self._exit_camera_focus_if_needed()
        chosen = []
        for site_name, index in picks:
            site = self._workspace.site(site_name)
            if site is not None and 0 <= index < len(site.cameras):
                chosen.append((site_name, site.cameras[index]))
        if len(chosen) < 2:
            self._clear_picked_cameras()
            if chosen:   # turns to its page first when the site has more than one
                self._on_camera_selected(*chosen[0])
            return
        sites = {site_name for site_name, _camera in chosen}
        if len(sites) == 1 and self._active_site_name not in sites:
            self._remember_site(sites.pop())   # all from one other site: it becomes the one on screen
        self._picked_cameras = tuple(chosen)
        self._page = 0
        self._show_current_page()

    def _remember_site(self, site_name: str) -> None:
        self._active_site_name = site_name
        self._workspace = self._workspace.with_last_site(site_name)
        self._persist()

    @property
    def _watched_sites(self) -> tuple[Site, ...]:
        """AI connections follow the wall: every site a picked camera comes from."""
        if self._picked_cameras:
            names = dict.fromkeys(site_name for site_name, _camera in self._picked_cameras)
            return tuple(site for site in map(self._workspace.site, names) if site is not None)
        return (self._site,) if self._site is not None else ()

    @property
    def _wall_site_names(self) -> tuple[str, ...]:
        names = tuple(site.name for site in self._watched_sites) or (self._active_site_name,)
        return tuple(name for name in names if name)

    def _clear_picked_cameras(self) -> None:
        if self._picked_cameras:
            self._picked_cameras = ()
            self._navigation.clear_picks()
            self._page = 0
            self._show_current_page()

    def _on_sites_reordered(self, order: Order) -> None:
        """Persist a drag or an Alt+arrow move immediately; the wall reloads only when the site
        on screen changed."""
        updated = apply_order(self._workspace, order)
        if updated is not None and updated != self._workspace:
            self._apply_site_command(updated)

    def _delete_from_list(self, site_names: tuple[str, ...],
                          cameras: tuple[tuple[str, int], ...]) -> None:
        self._apply_site_command(site_commands.delete_items(self, self._workspace, self._translator,
                                                            site_names, cameras))

    def _on_site_action(self, action: str, site_name: str) -> None:
        """Route a navigation shortcut, keeping this window the only workspace owner.

        An empty site name means "the site on screen" (the sidebar's AI button).
        """
        site_name = site_name or self._active_site_name
        command = SITE_COMMANDS.get(action)
        if command is not None:
            self._apply_site_command(command(self, self._workspace, self._translator, site_name))

    def _on_camera_action(self, action: str, site_name: str, index: int) -> None:
        """Edit or delete one camera from the sidebar; an edited camera on screen reconnects alone."""
        command = CAMERA_COMMANDS.get(action)
        site = self._workspace.site(site_name)
        if command is None or site is None or not 0 <= index < len(site.cameras):
            return
        old = site.cameras[index]
        updated = command(self, self._workspace, self._translator, site_name, index)
        if updated is None:
            return
        before, self._workspace = self._workspace, updated
        self._persist()
        if action == "edit_camera" and (site_name == self._active_site_name
                                        or (site_name, old) in self._picked_cameras):
            self._show_replaced_camera(old, updated.site(site_name).cameras[index])
        else:
            self._apply_workspace_change(before)

    def _apply_site_command(self, updated: Workspace | None) -> None:
        """None means the operator cancelled, or the command refused the change."""
        if updated is None:
            return
        before, self._workspace = self._workspace, updated
        self._persist()
        self._apply_workspace_change(before)

    def _apply_workspace_change(self, before: Workspace) -> None:
        if wall_needs_reload(before, self._workspace, self._active_site_name):
            self._reload_sites()
        else:
            # The tree is rebuilt without the picks, and a picked camera may have just changed.
            self._navigation.set_workspace(self._workspace)
            self._clear_picked_cameras()

    def _on_tiles_changed(self, tiles: int) -> None:
        """Only the page layout changes; the playback backend and its decoders stay."""
        if tiles == self._workspace.tiles_per_page:
            return
        self._exit_camera_focus_if_needed()
        self._wall.stop()
        self._workspace = self._workspace.with_tiles_per_page(tiles)
        self._wall.configure(self._factory, self._workspace.tiles_per_page)
        self._persist()
        logger().info("tiles per page=%d", self._workspace.tiles_per_page)
        self._page = 0
        self._show_current_page()

    def _on_language_selected(self, language: str) -> None:
        if language == self._translator.language:
            return
        self._workspace = self._workspace.with_language(language)
        self._translator = Translator(self._workspace.language)
        self._workspace = self._workspace.with_sidebar(self._sidebar_width(),
                                                       self._workspace.sidebar_visible)
        self._persist()
        self._wall.stop()
        self._ai_panel.stop()
        previous = self.takeCentralWidget()
        if previous is not None:
            previous.deleteLater()
        self.setWindowTitle(self._translator.t("app_title"))
        self._build_ui()
        self._grips.relayout()
        self._apply_view_mode()
        self._reload_sites()

    def _on_theme_selected(self, theme: str) -> None:
        if theme == self._workspace.theme:
            return
        self._workspace = self._workspace.with_theme(theme)
        self._persist()
        apply_theme(self._workspace.theme)

    def _previous_page(self) -> None:
        self._page = max(0, self._page - 1)
        self._show_current_page()

    def _next_page(self) -> None:
        last_page = self._wall.page_count(len(self._displayed_cameras)) - 1
        self._page = min(last_page, self._page + 1)
        self._show_current_page()

    def _step_site(self, step: int) -> None:
        names = self._workspace.site_names
        if not names:
            return
        current = names.index(self._active_site_name) if self._active_site_name in names else 0
        self._on_site_selected(names[(current + step) % len(names)])
        self._navigation.set_workspace(self._workspace)

    def _sidebar_width(self) -> int:
        """The splitter knows the dragged width only while the sidebar is on screen."""
        if self._navigation.isVisible():
            return self._splitter.sizes()[0]
        return self._workspace.sidebar_width

    def _toggle_sidebar(self) -> None:
        self._workspace = self._workspace.with_sidebar(self._sidebar_width(),
                                                       not self._workspace.sidebar_visible)
        self._apply_view_mode()
        if self._workspace.sidebar_visible:
            sizes = self._splitter.sizes()
            spare = sizes[0] + sizes[1] - self._workspace.sidebar_width
            self._splitter.setSizes([self._workspace.sidebar_width, spare, *sizes[2:]])
        self._persist()

    def _show_logs(self) -> None:
        show_log_dialog(self, self._translator, self._cameras)

    @property
    def _needs_frame_timestamps(self) -> bool:
        """A feed matched to the frame timestamps needs GStreamer: VLC cannot tell when a
        frame was captured."""
        return not self._timestamps_unavailable and any(
            feed.align == ALIGN_FRAME for site in self._watched_sites for feed in site.ai_feeds)

    def _toggle_strict_sync(self, enabled: bool) -> None:
        if not self._set_strict_sync(enabled):
            self._control_bar.set_sync(self._workspace.strict_sync)

    def _set_strict_sync(self, enabled: bool) -> bool:
        if enabled == self._workspace.strict_sync:
            return True
        if not self._use_backend(enabled, self._needs_frame_timestamps):
            return False
        self._workspace = self._workspace.with_strict_sync(enabled)
        self._control_bar.set_sync(enabled)
        self._persist()
        logger().info("strict timestamp sync %s", "enabled" if enabled else "disabled")
        self._show_current_page()
        return True

    def _use_backend(self, strict_sync: bool, timestamps: bool) -> bool:
        """Swap the wall's backend; a missing GStreamer runtime leaves the current one in place.
        Strict sync already reports frame timestamps."""
        backend = (strict_sync, timestamps and not strict_sync)
        if backend == self._backend:
            return True
        try:
            new_factory = self._factory_builder(*backend)
        except PlaybackError as error:
            # A dialog the operator dismisses leaves no trace; the log has to keep one.
            logger().warning("playback backend refused: %s", error)
            if backend[1]:
                # Every page of such a site would ask again; one warning is enough.
                self._timestamps_unavailable = True
            QMessageBox.warning(self, self._translator.t("sync_diagnostics"), str(error))
            return False
        self._wall.stop()
        old_factory, self._factory = self._factory, new_factory
        self._wall.configure(new_factory, self._workspace.tiles_per_page)
        old_factory.shutdown()
        self._backend = backend
        logger().info("playback backend=%s", "strict-timestamp-sync" if strict_sync
                      else "gstreamer-timestamps" if backend[1] else "vlc")
        return True

    def _change_camera_stream(self, camera: Camera, stream: int) -> None:
        """Persist a right-click stream choice and reconnect only that camera."""
        url = direct_url_with_stream(camera.url, stream)
        if url is None:
            return  # no recognisable stream marker: guessing the URL format is unsafe
        replacement = replace(camera, url=url)
        updated = self._workspace.with_camera_replaced(camera, replacement)
        if updated is self._workspace:
            return
        self._workspace = updated
        self._persist()
        self._show_replaced_camera(camera, replacement)

    def _show_replaced_camera(self, old: Camera, new: Camera) -> None:
        """One edited camera reconnects alone, unless strict sync forces the whole page."""
        if self._focused_camera == old:
            self._focused_camera = new
        self._picked_cameras = tuple((site_name, new if camera == old else camera)
                                     for site_name, camera in self._picked_cameras)
        self._navigation.set_workspace(self._workspace)
        if not self._wall.replace_camera(old, new):
            self._show_current_page()

    def _open_settings(self, site_name: str | None = None) -> None:
        before = self._workspace
        open_editor(self, self._workspace, self._on_workspace_edited, self._translator,
                    initial_site_name=site_name)
        self._apply_workspace_change(before)

    def _on_workspace_edited(self, workspace: Workspace) -> None:
        """套用 and 確認 in the settings window land here and are persisted at once; the wall
        waits until the dialog closes."""
        self._workspace = workspace
        self._persist()
        self._navigation.set_workspace(workspace)

    @property
    def _displayed_cameras(self) -> tuple[Camera, ...]:
        if self._focused_camera is not None:
            return (self._focused_camera,)
        return tuple(camera for _site, camera in self._picked_cameras) or self._cameras

    def _toggle_camera_focus(self, camera: Camera) -> None:
        """Reflow an existing tile; focus must never tear down a healthy RTSP session.

        Only the wall changes: navigation, toolbar and AI panel stay usable, so the
        enlarged camera can be compared with its results and left the same way it was entered.
        """
        if self._focused_camera == camera:
            self._wall.restore_grid()
            self._focused_camera = None
            self._page = self._page_before_focus
        else:
            if not self._wall.focus_camera(camera):
                return
            self._page_before_focus = self._page
            self._focused_camera = camera
            self._page = 0
        self._watch_ai()
        self._refresh_status()

    def _exit_camera_focus_if_needed(self) -> None:
        if self._focused_camera is not None:
            self._toggle_camera_focus(self._focused_camera)

    def _persist(self) -> None:
        try:
            self._save(self._workspace)
        except RuntimeError as error:
            QMessageBox.critical(self, self._translator.t("save_error"), str(error))

    def _restore_geometry(self, geometry: str) -> None:
        match = re.fullmatch(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)", geometry)
        if match:
            width, height, x, y = map(int, match.groups())
            self.setGeometry(x, y, width, height)
        else:
            self.resize(1280, 800)

    def shutdown(self, persist: bool = True) -> None:
        """Release native resources once; dry-run callers can opt out of persistence."""
        if self._is_shutdown:
            return
        self._is_shutdown = True
        self._resource_timer.stop()
        if persist:
            self._workspace = self._workspace.with_geometry(
                f"{self.width()}x{self.height()}+{self.x()}+{self.y()}").with_sidebar(
                self._sidebar_width(), self._workspace.sidebar_visible).with_ai_panel(
                self._ai_panel_width(), self._workspace.ai_panel_visible)
            self._persist()
        self._ai_panel.stop()
        self._wall.stop()
        self._factory.shutdown()

    def closeEvent(self, event) -> None:
        """Never let a stuck native VLC decoder leave the operator to kill the process.

        libVLC normally tears down in a fraction of a second.  A broken RTSP source can
        instead block inside its native release call, where Python cannot cancel it.
        The watchdog is only a last resort: settings are persisted before native teardown
        begins, then Windows terminates the process if that teardown never returns.
        """
        watchdog = Timer(NATIVE_SHUTDOWN_DEADLINE_SECONDS, os._exit, args=(0,))
        watchdog.daemon = True
        watchdog.start()
        try:
            self.shutdown()
        finally:
            watchdog.cancel()
        event.accept()
