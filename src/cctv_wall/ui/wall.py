"""Video wall widgets.  The wall owns only visible players; presentation stays local."""
from __future__ import annotations

import time
from dataclasses import dataclass
from threading import Thread
from typing import Callable, Sequence

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QAction, QContextMenuEvent, QMouseEvent
from PySide6.QtWidgets import (QFrame, QGridLayout, QInputDialog, QLabel, QMenu, QSizePolicy, QSplitter,
                               QVBoxLayout, QWidget)

from cctv_wall import layout
from cctv_wall.event_log import logger
from cctv_wall.i18n import Translator
from cctv_wall.models import (DEFAULT_FOCUS_SAVING_SECONDS, MAX_FOCUS_SAVING_SECONDS, MAX_STREAM,
                              MIN_STREAM, Camera)
from cctv_wall.player import PlaybackError, PlaybackState, PlaybackStats, Player, PlayerFactory
from cctv_wall.urls import build_url, redact, stream_count, stream_from_direct_url

FIRST_AUDIT_MS = 9000
AUDIT_INTERVAL_MS = 5000
PLAYBACK_CONFIRMATION_INTERVAL_MS = 250
# The quick check only covers the first connections; past this the 5 s audit takes over, so a
# camera stuck connecting does not keep a 250 ms timer running for the whole session.
PLAYBACK_CONFIRMATION_TICKS = 120
AI_FLASH_MS = 1000
STATS_INTERVAL_MS = 1000
STATE_EXPLANATION_KEYS = {
    PlaybackState.OPENING: "connection_waiting",
    PlaybackState.ENDED: "no_video",
    PlaybackState.ERROR: "vlc_error",
    PlaybackState.IDLE: "not_playing",
}
# States in which a tile has no picture and is worth reconnecting. OPENING is not one: a weak
# PC negotiates slowly, and treating that as an outage would keep interrupting a connection
# that is about to succeed.
DEAD_STATES = frozenset({PlaybackState.ERROR, PlaybackState.ENDED, PlaybackState.IDLE})
# Backoff counts audits, so it needs no timer of its own: 1, 2, 4, 6 audits of 5 s is a
# 5, 10, 20, 30 s wait, capped so a broken source is not hammered.
MAX_RECONNECT_BACKOFF_TICKS = 6
# Audits a quiet reconnect may take to bring the picture back before the outage shows (15 s);
# periodic sources were seen to need about 5 s, right on the first audit's edge.
QUIET_GRACE_TICKS = 3
# Seamless handover for sources that end every session after the same time (an HTTP MJPEG
# server closing each request at 30 s): once two sessions in a row lasted about as long, the
# next connection opens under the picture ahead of time and takes over at its first frame.
LIFETIME_TOLERANCE_SECONDS = 6.0
MAX_LEARNED_LIFETIME_SECONDS = 600.0
# A lifetime runs to the last audit that still saw the picture, so it errs short (by up to 5 s)
# and the handover comes early rather than late. The lead covers the new connection's first frame
# (about 3 s for the 30 s HTTP MJPEG sources).
HANDOFF_LEAD_SECONDS = 8.0
STANDBY_TIMEOUT_SECONDS = 15.0
HANDOFF_INTERVAL_MS = 500


def stats_text(translator: Translator, now: PlaybackStats, before: PlaybackStats | None,
               seconds: float, reconnects: int) -> str:
    """One line for the status overlay. The frame rate needs two samples, so the first shows
    a dash rather than a number that is not true yet."""
    size = f"{now.width}×{now.height}" if now.width and now.height else "—"
    fps = "—"
    if before is not None and seconds > 0:
        fps = f"{max(now.displayed_frames - before.displayed_frames, 0) / seconds:.1f}"
    return translator.t("tile_stats", size=size, fps=fps, lost=now.lost_frames,
                        kbps=now.input_kbps, reconnects=reconnects)


def _connection_start_interval(factory: PlayerFactory, tiles_per_page: int) -> int:
    """Gap between starting two tiles' connections.

    Starting every RTSP session in the same event-loop turn can overwhelm a weak PC or a
    camera/NVR with a small connection budget. The shared-clock backend starts them together.
    """
    if factory.synchronized:
        return 0
    if tiles_per_page <= 4:
        return 650
    if tiles_per_page <= 9:
        return 350
    return 175


class _AiLine(QLabel):
    """One result line under a tile. Each result lights it in its camera's colour for a moment,
    since consecutive results often differ only by a second. A plain switch, not a fade: remote
    desktop drops the in-between frames of a fade, and a one-second hold survives a slow refresh."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("tileAi")
        # A long result must not widen the tile: that re-lays out the grid and resizes the
        # native video windows beside it. The tooltip keeps the full text.
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._colour = ""
        self._flash = QTimer(self)
        self._flash.setSingleShot(True)
        self._flash.setInterval(AI_FLASH_MS)
        self._flash.timeout.connect(self._settle)

    def show_result(self, text: str, colour: str) -> None:
        # Restyling re-parses the application style sheet; a line that is already lit in this
        # colour only needs its timer restarted.
        if not (self._flash.isActive() and colour == self._colour):
            self._colour = colour
            self.setStyleSheet(f"border-left: 4px solid {colour}; background: {colour}; color: #0b0f14;")
        self._flash.start()
        self.setText(text)
        self.setToolTip(text)

    def _settle(self) -> None:
        self.setStyleSheet(f"border-left: 4px solid {self._colour};")


class VideoSurface(QWidget):
    """The native VLC target that forwards operator gestures to the Qt card."""

    def __init__(self, on_focus: Callable[[], None], on_menu: Callable[[QContextMenuEvent], None]) -> None:
        super().__init__()
        self._on_focus = on_focus
        self._on_menu = on_menu
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_focus()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        self._on_menu(event)


class VideoTile(QFrame):
    """A video-first camera card; metadata stays in a tooltip unless an error needs attention."""

    def __init__(self, camera: Camera, translator: Translator,
                 on_focus: Callable[[Camera], None],
                 on_stream_change: Callable[[Camera, int], None],
                 on_retry: Callable[[Camera], None],
                 on_focus_saving_menu: Callable[[], None]) -> None:
        super().__init__()
        self.camera = camera
        self._translator = translator
        self._on_focus = on_focus
        self._on_stream_change = on_stream_change
        self._on_retry = on_retry
        self._on_focus_saving_menu = on_focus_saving_menu
        self.setObjectName("videoTile")
        self.setMinimumSize(180, 120)
        card = QVBoxLayout(self)
        card.setContentsMargins(1, 1, 1, 1)
        # One cell, so a standby surface can wait under the picture during a handover.
        self._video = QGridLayout()
        self._video.setContentsMargins(0, 0, 0, 0)
        card.addLayout(self._video, 1)
        self.surface = self._new_surface()
        # A native video surface paints over Qt siblings, so text lives in its own strip.
        # One line per kind of result the connection keeps (or a single line), in its order.
        self._ai_box = QVBoxLayout()
        self._ai_box.setSpacing(0)
        card.addLayout(self._ai_box)
        self._ai_lines: dict[int, _AiLine] = {}
        self._notice = QLabel()
        self._notice.setObjectName("tileNotice")
        self._notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._notice.setWordWrap(True)
        self._notice.setCursor(Qt.CursorShape.PointingHandCursor)
        self._notice.hide()
        card.addWidget(self._notice)
        self.setToolTip(camera.label)   # the picture is the UI; hover only names the source


    def show_notice(self, message: str, level: str) -> None:
        # Buffering is normal for CCTV, so it gets no strip: only errors and the strict-sync
        # wait take pixels from the video.
        if level not in ("error", "sync"):
            self._notice.hide()
            return
        # The audit repeats the same notice every 5 s; restyling it each time is wasted work.
        if (self._notice.isVisible() and self._notice.text() == message
                and self._notice.property("level") == level):
            return
        self._notice.setText(message)
        self._notice.setProperty("level", level)
        self._refresh_style(self._notice)
        self._notice.show()

    def set_playing(self) -> None:
        self._notice.hide()

    def _new_surface(self) -> VideoSurface:
        surface = VideoSurface(lambda: self._on_focus(self.camera), self._show_stream_menu)
        surface.setObjectName("videoSurface")
        self._video.addWidget(surface, 0, 0)
        return surface

    def add_standby_surface(self) -> VideoSurface:
        """A second native window under the current picture, for the next connection."""
        standby = self._new_surface()
        standby.winId()
        self.surface.raise_()
        return standby

    def promote(self, standby: VideoSurface) -> VideoSurface:
        """Put the standby surface on top; returns the old one, still to be deleted."""
        standby.raise_()
        old, self.surface = self.surface, standby
        old.hide()
        return old

    def set_camera(self, camera: Camera) -> None:
        """Show an edited camera in this card; a renamed camera's old AI result no longer applies."""
        if camera.label != self.camera.label:
            for line in self._ai_lines.values():
                line.deleteLater()
            self._ai_lines.clear()
        self.camera = camera
        self.setToolTip(camera.label)

    def show_ai_event(self, text: str, colour: str, line: int = 0) -> None:
        """Latest AI result of one kind for this camera; the full history lives in the side
        panel, where this camera's rows carry the same colour as the lines' left edge."""
        ai_line = self._ai_lines.get(line)
        if ai_line is None:
            ai_line = self._ai_lines[line] = _AiLine()
            self._ai_box.insertWidget(sorted(self._ai_lines).index(line), ai_line)
        ai_line.show_result(text, colour)

    @staticmethod
    def _refresh_style(widget: QWidget) -> None:
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        position = event.position().toPoint()
        if self._notice.isVisible() and self._notice.geometry().contains(position):
            self._on_retry(self.camera)
            event.accept()
            return
        super().mousePressEvent(event)

    def _show_stream_menu(self, event: QContextMenuEvent) -> None:
        menu = QMenu(self.window())   # see SiteNavigation._show_context_menu
        menu.setTitle(self.camera.label)
        # Only a URL that names its stream (".../stream2", "subtype=1", "streamType=sub",
        # "Channels/102") can be switched; guessing a vendor's format would break the camera.
        current_stream = stream_from_direct_url(self.camera.url)
        can_switch = current_stream is not None
        for stream in range(MIN_STREAM, (stream_count(self.camera.url) or MAX_STREAM) + 1):
            action = QAction(self._translator.t("stream_choice", stream=stream), menu)
            action.setCheckable(True)
            action.setChecked(stream == current_stream)
            action.setEnabled(can_switch)
            action.triggered.connect(lambda _checked=False, value=stream: self._choose_stream(value))
            menu.addAction(action)
        menu.addSeparator()
        menu.addAction(self._translator.t("focus_saving_action")).triggered.connect(
            self._on_focus_saving_menu)
        menu.exec(event.globalPos())
        menu.deleteLater()

    def _choose_stream(self, stream: int) -> None:
        if stream != stream_from_direct_url(self.camera.url):
            self._on_stream_change(self.camera, stream)


@dataclass(slots=True)
class _Tile:
    view: VideoTile
    log_label: str                # Camera.label, which never carries credentials
    player: Player | None = None
    last_logged_state: PlaybackState | None = None
    backoff_ticks: int = 1        # audits to wait before the next reconnect
    ticks_until_retry: int = 0    # audits left in the current wait
    reconnects: int = 0
    # Some sources end the stream on a fixed period. A tile that had a picture reconnects at once
    # without a notice; only when that quiet attempt fails too does the outage show.
    had_picture: bool = False
    quiet_reconnect: bool = False
    quiet_ticks_left: int = 0
    started_at: float = 0.0                 # monotonic time of this connection's play()
    last_playing_at: float = 0.0            # when this connection was last seen playing
    previous_lifetime: float | None = None  # how long the last session lasted
    lifetime: float | None = None           # learned: every session ends after about this long
    standby: Player | None = None
    standby_surface: QWidget | None = None
    standby_started_at: float = 0.0
    # The status overlay's previous sample, and the player it came from: a reconnect starts
    # the counters over, so a sample from the old player must not be compared with the new.
    last_stats: PlaybackStats | None = None
    last_stats_at: float = 0.0
    stats_player: Player | None = None

    def reset_backoff(self) -> None:
        """Once the picture is back, the next outage reconnects at once."""
        self.backoff_ticks = 1
        self.ticks_until_retry = 0
        self.quiet_reconnect = False

    def mark_playing(self) -> None:
        self.last_playing_at = time.monotonic()
        self.had_picture = True
        self.quiet_reconnect = False

    def take_quiet_reconnect(self) -> bool:
        """On an outage: whether to reconnect at once without telling the operator."""
        quiet = self.had_picture
        self.had_picture = False
        if quiet:
            self.reset_backoff()
        self.quiet_reconnect = quiet
        self.quiet_ticks_left = QUIET_GRACE_TICKS
        return quiet

    def learn_lifetime(self, lived: float) -> None:
        """Two sessions in a row ending after about the same time make it the source's lifetime."""
        if lived > MAX_LEARNED_LIFETIME_SECONDS:
            self.previous_lifetime = None
            return
        previous = self.previous_lifetime
        if previous is not None and abs(lived - previous) <= LIFETIME_TOLERANCE_SECONDS:
            self.lifetime = min(lived, previous)
        self.previous_lifetime = lived

    def handoff_due(self, now: float) -> bool:
        return (self.lifetime is not None and self.standby is None
                and now - self.started_at >= self.lifetime - HANDOFF_LEAD_SECONDS)

    def in_quiet_grace(self) -> bool:
        """Whether a quiet reconnect still has time to bring the picture back unannounced."""
        if not self.quiet_reconnect:
            return False
        if self.quiet_ticks_left > 0:
            self.quiet_ticks_left -= 1
            return True
        self.quiet_reconnect = False
        return False


def _release_detached(tiles: Sequence[_Tile]) -> None:
    """Release players off the Qt thread, then let their surfaces go."""
    for tile in tiles:
        if tile.standby is not None:
            _release_quietly(tile.standby, tile.log_label)
            tile.standby = None
        try:
            tile.player.release()
        except Exception as error:
            logger().warning("camera=%s release failed: %s", tile.log_label, error)
        tile.player = None
        try:
            tile.view.deleteLater()
        except RuntimeError:
            pass   # the app quit first and Qt already destroyed the parentless surface


def _release_quietly(player: Player, log_label: str, surface: QWidget | None = None) -> None:
    """Release one player, then its surface; run off the Qt thread for a replaced connection."""
    try:
        player.release()
    except Exception as error:
        logger().warning("camera=%s release failed: %s", log_label, error)
    if surface is not None:
        try:
            surface.deleteLater()
        except RuntimeError:
            pass   # its card was deleted first and took the surface with it


def _due_for_retry(tile: _Tile) -> bool:
    """Whether this audit reconnects the tile. Free of Qt so the backoff can be tested alone."""
    if tile.ticks_until_retry > 0:
        tile.ticks_until_retry -= 1
        return False
    tile.ticks_until_retry = tile.backoff_ticks
    tile.backoff_ticks = min(tile.backoff_ticks * 2, MAX_RECONNECT_BACKOFF_TICKS)
    return True


class _GridSplitter(QSplitter):
    """One row or the column of rows. It keeps its proportions when it is resized: Qt would share
    a size change out by stretch factor instead, so a layout restored before the window reached
    its size, or a window resized later, would drift away from what the operator set."""

    def __init__(self, orientation: Qt.Orientation) -> None:
        super().__init__(orientation)
        self.setObjectName("wallGrid")
        self.setChildrenCollapsible(False)
        # Resized once on release, not on every mouse move: each step would resize every native
        # video window on the page, which a slow PC or a remote desktop session cannot keep up with.
        self.setOpaqueResize(False)
        self.proportions: tuple[float, ...] = ()

    def apply(self, proportions: tuple[float, ...]) -> None:
        self.proportions = proportions
        # QSplitter shares its real size out in these proportions, whatever their total.
        self.setSizes([max(1, round(size * 10_000)) for size in proportions])

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.proportions:
            self.apply(self.proportions)


class WallView(QWidget):
    """Renders one page, preserving the low-memory one-player-per-visible-tile rule."""

    def __init__(self, factory: PlayerFactory, tiles_per_page: int, translator: Translator,
                 on_focus: Callable[[Camera], None], on_health_change: Callable[[], None],
                 on_stream_change: Callable[[Camera, int], None],
                 on_layout_changed: Callable[[str, tuple[float, ...], tuple[float, ...]], None]
                 = lambda _shape, _rows, _columns: None,
                 on_focus_saving_change: Callable[[int], None] = lambda _seconds: None) -> None:
        super().__init__()
        self._on_layout_changed = on_layout_changed
        self._on_focus_saving_change = on_focus_saving_change
        # Enlarged on one camera this long: the hidden ones pause (see Player.set_paused).
        self._focus_saving_seconds = DEFAULT_FOCUS_SAVING_SECONDS
        self._paused_tiles: list[_Tile] = []
        self._saving_timer = QTimer(self)
        self._saving_timer.setSingleShot(True)
        self._saving_timer.timeout.connect(self._pause_hidden)
        # Saved row and column proportions per grid shape ("3x3"); a shape without one is even.
        self._layouts: dict[str, tuple[tuple[float, ...], tuple[float, ...]]] = {}
        self._shape = ""
        self._stats_corner = "bottom_right"
        self._factory = factory
        self._tiles_per_page = tiles_per_page
        self._start_interval_ms = _connection_start_interval(factory, tiles_per_page)
        self._on_focus = on_focus
        self._on_health_change = on_health_change
        self._translator = translator
        self._on_stream_change = on_stream_change
        self._tiles: list[_Tile] = []
        self._focused_tile: _Tile | None = None
        self._pending_starts: list[_Tile] = []
        self._start_timer = QTimer(self)
        self._start_timer.setSingleShot(True)
        self._start_timer.timeout.connect(self._start_next)
        self._box = QVBoxLayout(self)
        self._box.setContentsMargins(6, 0, 6, 6)
        # One horizontal splitter per row inside a vertical one: the gaps between tiles drag.
        self._rows: _GridSplitter | None = None
        self._lines: list[_GridSplitter] = []
        self._audit_timer = QTimer(self)
        self._audit_timer.timeout.connect(self.audit_now)
        self._playback_timer = QTimer(self)
        self._playback_timer.timeout.connect(self._confirm_playback)
        # Runs only while some tile has a learned session lifetime.
        self._handoff_timer = QTimer(self)
        self._handoff_timer.setInterval(HANDOFF_INTERVAL_MS)
        self._handoff_timer.timeout.connect(self._advance_handoffs)
        self._playback_ticks_left = 0
        self._reported_playing = -1
        # Off unless asked for: it wakes every second and draws on every tile.
        self._stats_visible = False
        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(STATS_INTERVAL_MS)
        self._stats_timer.timeout.connect(self._show_stats)

    def set_immersive(self, enabled: bool) -> None:
        """Trade decorative card gaps for image area while the wall fills its window."""
        if enabled:
            self._box.setContentsMargins(0, 0, 0, 0)
        else:
            self._box.setContentsMargins(6, 0, 6, 6)

    @property
    def tiles_per_page(self) -> int:
        return self._tiles_per_page

    def configure(self, factory: PlayerFactory, tiles_per_page: int) -> None:
        """Swap backend and page size together, only while stopped."""
        if self._tiles:
            raise RuntimeError("cannot replace playback backend while tiles are active")
        self._factory = factory
        self._tiles_per_page = tiles_per_page
        self._start_interval_ms = _connection_start_interval(factory, tiles_per_page)

    def page_count(self, camera_count: int) -> int:
        return layout.page_count(camera_count, self.tiles_per_page)

    @property
    def playing_count(self) -> int:
        displayed = (self._focused_tile,) if self._focused_tile is not None else self._tiles
        return sum(tile.player is not None and tile.player.state() == PlaybackState.PLAYING
                   for tile in displayed)

    def video_surface_size(self) -> tuple[int, int] | None:
        """Size of one video area on an even grid. None when no tile is shown, or when the operator
        sized the tiles themselves: tiles of different sizes have no one size to fit the window to,
        and the window the operator left them in is the one to keep."""
        if not self._tiles or self._focused_tile is not None or self._shape in self._layouts:
            return None
        surface = self._tiles[0].view.surface
        return surface.width(), surface.height()

    @property
    def tile_count(self) -> int:
        return len(self._tiles)

    @property
    def allocated_player_count(self) -> int:
        """Players already created for the visible page; queued tiles are not connected yet."""
        return sum(tile.player is not None for tile in self._tiles)

    def show_page(self, cameras: Sequence[Camera], page: int = 0) -> None:
        self.stop()
        self._clear_widgets()
        visible = cameras[layout.page_slice(page, self.tiles_per_page)]
        if not visible:
            self._show_hint(self._translator.t("no_cameras"), self._translator.t("add_camera_hint"))
            return
        rows, columns = layout.grid_shape(len(visible))
        self._shape = f"{rows}x{columns}"
        # Parented before any winId(): reparenting a native video window would replace it.
        self._rows = _GridSplitter(Qt.Orientation.Vertical)
        self._rows.splitterMoved.connect(lambda _position, _index: self._report_layout())
        self._box.addWidget(self._rows)
        for row in range(rows):
            line = _GridSplitter(Qt.Orientation.Horizontal)
            self._rows.addWidget(line)
            self._lines.append(line)
            for camera in visible[row * columns:(row + 1) * columns]:
                tile = _Tile(VideoTile(camera, self._translator, self._on_focus,
                                       self._on_stream_change, self._retry_camera,
                                       self._ask_focus_saving),
                             camera.label)
                self._tiles.append(tile)
                line.addWidget(tile.view)
                tile.view.surface.winId()   # Qt creates the native window lazily; play() needs it now
            while line.count() < columns:
                line.addWidget(QWidget())   # a short last row keeps its columns under the others
            line.splitterMoved.connect(lambda _position, _index, moved=line: self._align_columns(moved))
        self._apply_layout()
        self._pending_starts = list(self._tiles)
        self._start_next()
        self._playback_ticks_left = PLAYBACK_CONFIRMATION_TICKS
        self._reported_playing = -1
        self._playback_timer.start(PLAYBACK_CONFIRMATION_INTERVAL_MS)
        # Hold the first health warning until every staggered connection has had time to
        # negotiate, so a slow PC does not report cameras offline that are still connecting.
        self._audit_timer.start(FIRST_AUDIT_MS + self._start_interval_ms * len(visible))

    def focus_camera(self, camera: Camera) -> bool:
        """Expand an already-playing tile without touching its RTSP connection."""
        target = next((tile for tile in self._tiles if tile.view.camera == camera), None)
        if target is None:
            return False
        self._resume_paused()
        self._focused_tile = target
        for line in self._lines:
            line.setVisible(target.view.parent() is line)
            for index in range(line.count()):
                line.widget(index).setVisible(line.widget(index) is target.view)
        self._arm_focus_saving()
        return True

    def restore_grid(self) -> None:
        """Return existing cards to their positions; paused players resume on the same session."""
        if self._focused_tile is None:
            return
        self._saving_timer.stop()
        self._resume_paused()
        self._focused_tile = None
        for line in self._lines:
            line.show()
            for index in range(line.count()):
                line.widget(index).show()

    def set_focus_saving(self, seconds: int) -> None:
        """Seconds on one enlarged camera before the hidden ones pause; 0 never pauses them."""
        self._focus_saving_seconds = seconds
        if self._focused_tile is not None:
            self._resume_paused()
            self._arm_focus_saving()

    def _arm_focus_saving(self) -> None:
        self._saving_timer.stop()
        if self._focus_saving_seconds > 0:
            self._saving_timer.start(self._focus_saving_seconds * 1000)

    def _pause_hidden(self) -> None:
        if self._focused_tile is None:
            return
        self._paused_tiles = [tile for tile in self._tiles
                              if tile is not self._focused_tile and tile.player is not None]
        for tile in self._paused_tiles:
            self._drop_standby(tile)
            tile.player.set_paused(True)
        if self._paused_tiles:
            logger().info("pausing %d hidden camera(s) while one is enlarged", len(self._paused_tiles))

    def _resume_paused(self) -> None:
        """A tile the audit reconnected meanwhile already plays; resuming it changes nothing."""
        for tile in self._paused_tiles:
            if tile.player is not None and tile in self._tiles:
                tile.player.set_paused(False)
        self._paused_tiles = []

    def _ask_focus_saving(self) -> None:
        t = self._translator.t
        seconds, accepted = QInputDialog.getInt(self.window(), t("focus_saving_title"),
                                                t("focus_saving_prompt"), self._focus_saving_seconds,
                                                0, MAX_FOCUS_SAVING_SECONDS, 10)
        if accepted and seconds != self._focus_saving_seconds:
            self.set_focus_saving(seconds)
            self._on_focus_saving_change(seconds)

    def _align_columns(self, moved: _GridSplitter) -> None:
        """A column is one column all the way down: dragging its edge in one row moves it in all."""
        sizes = moved.sizes()
        for line in self._lines:
            if line is not moved:
                line.setSizes(sizes)
        self._report_layout()

    def set_layouts(self, layouts: dict[str, tuple[tuple[float, ...], tuple[float, ...]]]) -> None:
        """Saved proportions per grid shape; the page on screen takes its own at once."""
        self._layouts = dict(layouts)
        self._apply_layout()

    def _apply_layout(self) -> None:
        if self._rows is None:
            return
        rows, columns = self._layouts.get(
            self._shape, ((1.0,) * self._rows.count(), (1.0,) * self._lines[0].count()))
        self._rows.apply(rows)
        for line in self._lines:
            line.apply(columns)

    def _report_layout(self) -> None:
        if self._rows is None:
            return
        rows, columns = self._rows.sizes(), self._lines[0].sizes()
        proportions = (tuple(round(size / sum(rows), 4) for size in rows),
                       tuple(round(size / sum(columns), 4) for size in columns))
        self._layouts[self._shape] = proportions
        self._rows.proportions = proportions[0]
        for line in self._lines:
            line.proportions = proportions[1]
        self._on_layout_changed(self._shape, *proportions)

    def set_stats_corner(self, corner: str) -> None:
        """Taken up at the next refresh, within a second."""
        self._stats_corner = corner

    def set_stats_visible(self, visible: bool) -> None:
        """Resolution, frame rate, dropped frames, bitrate and reconnects drawn on each picture."""
        self._stats_visible = visible
        if visible:
            self._stats_timer.start()
            self._show_stats()
            return
        self._stats_timer.stop()
        for tile in self._tiles:
            if tile.player is not None:
                tile.player.show_overlay(None)
            tile.last_stats = None

    def _show_stats(self) -> None:
        now = time.monotonic()
        for tile in self._tiles:
            player = tile.player
            stats = player.stats() if player is not None else None
            if stats is None:
                continue   # not connected yet, or a backend without statistics
            if tile.stats_player is not player:
                tile.stats_player, tile.last_stats = player, None
            player.show_overlay(stats_text(self._translator, stats, tile.last_stats,
                                           now - tile.last_stats_at, tile.reconnects),
                                self._stats_corner)
            tile.last_stats, tile.last_stats_at = stats, now

    def show_ai_event(self, camera: Camera, text: str, colour: str, line: int = 0) -> None:
        """Route an AI result to the visible tile of that camera; other pages ignore it."""
        for tile in self._tiles:
            if tile.view.camera == camera:
                tile.view.show_ai_event(text, colour, line)

    def frame_lag(self, camera: Camera) -> float | None:
        """See Player.frame_lag; None when the camera is not playing on this page."""
        tile = next((tile for tile in self._tiles
                     if tile.view.camera == camera and tile.player is not None), None)
        return tile.player.frame_lag() if tile is not None else None

    def stop(self) -> None:
        """Cancel queued starts, then release the visible players."""
        self._start_timer.stop()
        self._pending_starts.clear()
        self._audit_timer.stop()
        self._playback_timer.stop()
        self._handoff_timer.stop()
        self._saving_timer.stop()
        self._paused_tiles = []   # their players are released below
        self._focused_tile = None
        # Native teardown can block on an unhealthy RTSP source; the surface has to
        # outlive it, so both are handed to a worker instead of stalling navigation.
        detached = [tile for tile in self._tiles if tile.player is not None]
        if detached:
            logger().info("stopping %d visible camera connection(s)", len(detached))
        for tile in detached:
            tile.view.hide()
            tile.view.setParent(None)
        self._tiles.clear()
        if detached:
            Thread(target=_release_detached, args=(detached,), daemon=True).start()

    def _release(self, tile: _Tile) -> None:
        """Release one tile's player; a native teardown failure must not affect the other tiles."""
        self._drop_standby(tile)
        if tile.player is None:
            return
        try:
            tile.player.release()
        except Exception as error:
            logger().warning("camera=%s release failed: %s", tile.log_label, error)
        tile.player = None
        tile.last_logged_state = None

    def _advance_reconnect(self, tile: _Tile) -> bool:
        """Reconnect a dead tile on the backoff schedule, so long unattended watches recover alone."""
        if not _due_for_retry(tile):
            return False
        logger().info("camera=%s reconnecting", tile.log_label)
        tile.reconnects += 1
        self._release(tile)
        self._start(tile)
        return True

    def replace_camera(self, old: Camera, new: Camera) -> bool:
        """Reconnect only the tile showing `old`; the rest of the page keeps playing.

        False means the caller has to rebuild the page instead, because the strict-sync
        backend runs every tile on one shared clock. A camera not on this page needs nothing.
        """
        tile = next((t for t in self._tiles if t.view.camera == old), None)
        if tile is None:
            return True
        if self._factory.synchronized:
            return False
        tile.view.set_camera(new)
        tile.log_label = new.label
        tile.lifetime = tile.previous_lifetime = None   # another source, another lifetime
        if tile in self._pending_starts:
            return True   # not connected yet; it will start with the new settings
        tile.reset_backoff()
        logger().info("camera=%s reconnecting with new settings", tile.log_label)
        self._release(tile)
        self._start(tile)
        return True

    def _retry_camera(self, camera: Camera) -> None:
        """Operator asked for this one tile now; the backoff schedule starts over."""
        tile = next((t for t in self._tiles if t.view.camera == camera), None)
        if tile is None or tile in self._pending_starts:
            return
        tile.reset_backoff()
        logger().info("camera=%s manual reconnect", tile.log_label)
        tile.reconnects += 1
        self._release(tile)
        self._start(tile)

    def _outage_message(self, tile: _Tile, explanation_key: str, retried: bool) -> str:
        lines = [tile.log_label, self._translator.t(explanation_key)]
        if retried:
            lines.append(self._translator.t("reconnecting"))
        else:
            seconds = tile.ticks_until_retry * AUDIT_INTERVAL_MS // 1000
            lines.append(f"{self._translator.t('retry_in', seconds=seconds)}"
                         f"  ·  {self._translator.t('retry_now')}")
        return "\n".join(lines)

    def _start_next(self) -> None:
        """Start at most one connection per interval; stop() cancels the remaining queue."""
        if not self._pending_starts:
            return
        tile = self._pending_starts.pop(0)
        # A page switch may have removed the tile between timer scheduling and delivery.
        if tile in self._tiles:
            self._start(tile)
        if self._pending_starts:
            self._start_timer.start(self._start_interval_ms)

    def audit_now(self) -> None:
        for tile in tuple(self._tiles):
            if tile in self._pending_starts:
                continue  # not started yet, so not an outage
            if tile.player is None:
                # It never connected: keep the original error on screen, only schedule a retry.
                self._advance_reconnect(tile)
                continue
            state = tile.player.state()
            self._log_state_change(tile, state)
            if state == PlaybackState.PLAYING:
                tile.reset_backoff()
                tile.mark_playing()
                tile.view.set_playing()
                continue
            if tile.standby is not None:
                continue   # the next connection is already on its way; _advance_handoffs decides
            if tile.in_quiet_grace():
                continue
            explanation = STATE_EXPLANATION_KEYS.get(state, "not_playing")
            if state not in DEAD_STATES:
                self._show_opening(tile)
                continue
            if tile.take_quiet_reconnect():
                logger().info("camera=%s stream ended after playing; reconnecting quietly", tile.log_label)
                self._learn_lifetime(tile)
                self._advance_reconnect(tile)
                continue
            retried = self._advance_reconnect(tile)
            tile.view.show_notice(self._outage_message(tile, explanation, retried), "error")
        self._on_health_change()
        if self._tiles:
            self._audit_timer.start(AUDIT_INTERVAL_MS)

    def _learn_lifetime(self, tile: _Tile) -> None:
        if self._factory.synchronized:
            return   # one shared clock: a tile cannot be reconnected on its own
        tile.learn_lifetime(tile.last_playing_at - tile.started_at)
        if tile.lifetime is not None and not self._handoff_timer.isActive():
            logger().info("camera=%s ends every %.0f s; handing over ahead of time from now on",
                          tile.log_label, tile.lifetime)
            self._handoff_timer.start()

    def _advance_handoffs(self) -> None:
        """Open the next connection before a learned lifetime runs out; switch at its first frame."""
        now = time.monotonic()
        learned = False
        for tile in tuple(self._tiles):
            if tile.lifetime is None or tile.player is None or tile in self._paused_tiles:
                continue
            learned = True
            if tile.standby is None:
                if tile.handoff_due(now):
                    self._start_standby(tile, now)
            elif self._has_picture(tile.standby):
                self._hand_over(tile)
            elif now - tile.standby_started_at > STANDBY_TIMEOUT_SECONDS:
                logger().info("camera=%s next connection showed nothing; back to reconnecting", tile.log_label)
                self._drop_standby(tile)
                tile.lifetime = tile.previous_lifetime = None
        if not learned:
            self._handoff_timer.stop()

    @staticmethod
    def _has_picture(player: Player) -> bool:
        stats = player.stats()
        if stats is None:
            return player.state() == PlaybackState.PLAYING
        return stats.displayed_frames > 0

    def _start_standby(self, tile: _Tile, now: float) -> None:
        surface = tile.view.add_standby_surface()
        player: Player | None = None
        try:
            player = self._factory.create()
            player.play(build_url(tile.view.camera), int(surface.winId()))
        except (PlaybackError, ValueError, OSError) as error:
            logger().warning("camera=%s next connection failed: %s", tile.log_label, redact(str(error)))
            if player is not None:
                _release_quietly(player, tile.log_label)
            surface.deleteLater()
            tile.lifetime = tile.previous_lifetime = None
            return
        tile.standby, tile.standby_surface, tile.standby_started_at = player, surface, now
        logger().info("camera=%s opening the next connection ahead of its %.0f s limit",
                      tile.log_label, tile.lifetime)

    def _hand_over(self, tile: _Tile) -> None:
        old_player = tile.player
        old_surface = tile.view.promote(tile.standby_surface)
        tile.player, tile.started_at = tile.standby, tile.standby_started_at
        tile.standby = tile.standby_surface = None
        tile.last_logged_state = None
        tile.reconnects += 1
        tile.reset_backoff()
        tile.mark_playing()
        tile.view.set_playing()
        logger().info("camera=%s handed over to the next connection", tile.log_label)
        Thread(target=_release_quietly, args=(old_player, tile.log_label, old_surface), daemon=True).start()

    def _drop_standby(self, tile: _Tile) -> None:
        if tile.standby is None:
            return
        player, surface = tile.standby, tile.standby_surface
        tile.standby = tile.standby_surface = None
        Thread(target=_release_quietly, args=(player, tile.log_label, surface), daemon=True).start()

    def _confirm_playback(self) -> None:
        """Clear notices as soon as tiles play, without waiting for the first audit."""
        playing = 0
        still_opening = bool(self._pending_starts)
        for tile in self._tiles:
            if tile.player is None:
                continue
            state = tile.player.state()
            self._log_state_change(tile, state)
            if state == PlaybackState.PLAYING:
                tile.mark_playing()
                tile.view.set_playing()
                playing += 1
            elif state == PlaybackState.OPENING:
                still_opening = True
        if playing != self._reported_playing:
            self._reported_playing = playing
            self._on_health_change()
        self._playback_ticks_left -= 1
        if not still_opening or self._playback_ticks_left <= 0:
            self._playback_timer.stop()

    def _show_opening(self, tile: _Tile) -> None:
        """Strict sync holds every picture for its shared delay, so say why the tile is still empty."""
        if tile.quiet_reconnect:
            return
        if self._factory.synchronized:
            tile.view.show_notice(self._translator.t("syncing"), "sync")
        else:
            tile.view.show_notice(self._translator.t("connection_waiting"), "warning")

    def _start(self, tile: _Tile) -> None:
        player: Player | None = None
        try:
            camera = tile.view.camera
            logger().info("connecting camera=%s", tile.log_label)
            tile.started_at = time.monotonic()
            url = build_url(camera)
            player = self._factory.create()
            player.play(url, int(tile.view.surface.winId()))
            tile.player = player
            state = player.state()
            self._log_state_change(tile, state)
            if state == PlaybackState.PLAYING:
                tile.mark_playing()
                tile.view.set_playing()
            else:
                self._show_opening(tile)
        except (PlaybackError, ValueError, OSError) as error:
            if player is not None:
                try:
                    player.release()
                except Exception as release_error:  # Preserve the useful connection error.
                    logger().warning("camera=%s failed-player release: %s", tile.log_label, release_error)
            reason = redact(str(error))
            tile.quiet_reconnect = False
            logger().warning("camera=%s: %s", tile.log_label, reason)
            tile.view.show_notice(f"{tile.log_label}\n{reason}", "error")

    @staticmethod
    def _log_state_change(tile: _Tile, state: PlaybackState) -> None:
        """Emit one useful event per real player-state transition, never a five-second flood."""
        if tile.last_logged_state == state:
            return
        tile.last_logged_state = state
        logger().info("camera=%s playback=%s", tile.log_label, state.value)

    def _clear_widgets(self) -> None:
        self._rows = None
        self._lines.clear()
        while self._box.count():
            item = self._box.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()

    def _show_hint(self, title: str, detail: str) -> None:
        empty = QWidget()
        empty.setObjectName("emptyWall")
        layout_box = QVBoxLayout(empty)
        layout_box.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label = QLabel(title)
        label.setObjectName("emptyWallTitle")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        description = QLabel(detail)
        description.setObjectName("emptyWallDetail")
        description.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout_box.addWidget(label)
        layout_box.addWidget(description)
        self._box.addWidget(empty)
