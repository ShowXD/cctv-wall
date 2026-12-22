"""Video wall widgets.  The wall owns only visible players; presentation stays local."""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from threading import Thread
from typing import Callable, Sequence

from PySide6.QtCore import QPropertyAnimation, QRect, QRectF, QTimer, Qt
from PySide6.QtGui import (QAction, QColor, QContextMenuEvent, QFont, QFontDatabase, QFontMetrics,
                           QImage, QMouseEvent, QPainter)
from PySide6.QtWidgets import (QFrame, QInputDialog, QLabel, QMenu, QSizePolicy, QSplitter,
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
# The site name dropped over the wall on a site change: huge, pure white, cut in at once,
# held still while the video keeps moving, then gone quickly.
CAPTION_HOLD_MS = 2500
CAPTION_FADE_MS = 200
CAPTION_WIDTH_SHARE = 0.88    # of the wall's width
CAPTION_HEIGHT_SHARE = 0.45   # a short name must not grow taller than this
# The camera name shown at the top when the enlarged camera changes within a site.
CAMERA_CAPTION_WIDTH_SHARE = 0.6
CAMERA_CAPTION_HEIGHT_SHARE = 0.08
CAMERA_CAPTION_TOP_SHARE = 0.05
# A soft shadow, just enough to part white letters from a bright picture.
CAPTION_SHADOW_ALPHA = 150
CAPTION_SHADOW_BLUR_SHARE = 0.05   # of the pixel size
CAPTION_FONT_FILE = Path(__file__).resolve().parents[1] / "fonts" / "NotoSansTC-VF.ttf"
CAPTION_FALLBACK_FAMILY = "Microsoft JhengHei"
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


def caption_pixel_size(advance: int, height: int, reference: int, area_width: int,
                       area_height: int, width_share: float = CAPTION_WIDTH_SHARE,
                       height_share: float = CAPTION_HEIGHT_SHARE) -> int:
    """Pixel size that makes a name measured at `reference` px fill the wall's width share,
    unless that would make it taller than the height share."""
    if advance <= 0 or height <= 0:
        return reference
    return max(1, int(reference * min(area_width * width_share / advance,
                                      area_height * height_share / height)))


_caption_family: str | None = None


def _caption_font_family() -> str:
    """The bundled heavy face, so every PC shows the same; loaded once, on first use."""
    global _caption_family
    if _caption_family is None:
        font_id = QFontDatabase.addApplicationFont(str(CAPTION_FONT_FILE))
        families = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
        if not families:
            logger().warning("caption font %s could not be loaded", CAPTION_FONT_FILE)
        _caption_family = families[0] if families else CAPTION_FALLBACK_FAMILY
    return _caption_family


class _Caption(QWidget):
    """A site name dropped over the wall. Its own see-through window: a Qt child would sit
    under the native video windows and never be seen. Only the letters are drawn — no plate,
    outline or glow, and only a faint soft shadow. With `top_share` it is set at that height
    instead of the middle."""

    def __init__(self, owner: QWidget, width_share: float = CAPTION_WIDTH_SHARE,
                 height_share: float = CAPTION_HEIGHT_SHARE, top_share: float | None = None) -> None:
        # Tool, owned by the main window: above the wall without being above other programs.
        super().__init__(owner, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.NoDropShadowWindowHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._text = ""
        self._width_share, self._height_share, self._top_share = width_share, height_share, top_share
        self._shadow = QImage()
        self._blur = 1.0
        self._font = QFont(_caption_font_family())
        self._font.setWeight(QFont.Weight.Black)
        self._font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 96)   # set tight
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(CAPTION_FADE_MS)
        self._fade.setStartValue(1.0)
        self._fade.setEndValue(0.0)
        self._fade.finished.connect(self.hide)
        self._hold = QTimer(self)
        self._hold.setSingleShot(True)
        self._hold.timeout.connect(self._fade.start)

    def flash(self, text: str, area: QRect) -> None:
        """Cut in over `area` (global coordinates) at full size and opacity: no build-up."""
        self._fade.stop()
        self._text = text
        reference = 100
        self._font.setPixelSize(reference)
        metrics = QFontMetrics(self._font)
        pixel_size = caption_pixel_size(metrics.horizontalAdvance(text), metrics.height(), reference,
                                        area.width(), area.height(), self._width_share, self._height_share)
        self._font.setPixelSize(pixel_size)
        self.setGeometry(area)
        self._blur = max(2.0, pixel_size * CAPTION_SHADOW_BLUR_SHARE)
        self._shadow = self._shadow_image(1 / self._blur)
        self.setWindowOpacity(1.0)
        self.show()
        self.raise_()
        self.update()
        self._hold.start(CAPTION_HOLD_MS)

    def _text_rect(self, width: float, height: float) -> tuple[float, float, float, float]:
        if self._top_share is None:
            return 0, 0, width, height
        return 0, height * self._top_share, width, height * (1 - self._top_share)

    def _alignment(self) -> Qt.AlignmentFlag:
        if self._top_share is None:
            return Qt.AlignmentFlag.AlignCenter
        return Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop

    def _shadow_image(self, scale: float) -> QImage:
        """The letters in black at `scale`; drawn back at full size, smooth scaling blurs them."""
        image = QImage(max(1, round(self.width() * scale)), max(1, round(self.height() * scale)),
                       QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        font = QFont(self._font)
        font.setPixelSize(max(1, round(self._font.pixelSize() * scale)))
        painter = QPainter(image)
        painter.setFont(font)
        painter.setPen(QColor(0, 0, 0, CAPTION_SHADOW_ALPHA))
        x, y, width, height = self._text_rect(image.width(), image.height())
        painter.drawText(QRectF(x, y, width, height), self._alignment(), self._text)
        painter.end()
        return image

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        offset = self._blur / 2
        painter.drawImage(QRectF(offset, offset, self.width(), self.height()), self._shadow)
        painter.setFont(self._font)
        painter.setPen(QColor("#ffffff"))
        x, y, width, height = self._text_rect(self.width(), self.height())
        painter.drawText(QRectF(x, y, width, height), self._alignment(), self._text)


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
        self.surface = VideoSurface(lambda: self._on_focus(self.camera), self._show_stream_menu)
        self.surface.setObjectName("videoSurface")
        card = QVBoxLayout(self)
        card.setContentsMargins(2, 2, 2, 2)   # room for the 2 px selection border
        card.addWidget(self.surface, 1)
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

    def set_selected(self, selected: bool) -> None:
        """The keyboard's place on the grid, drawn as the card's border."""
        if bool(self.property("selected")) != selected:
            self.setProperty("selected", selected)
            self._refresh_style(self)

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
        try:
            tile.player.release()
        except Exception as error:
            logger().warning("camera=%s release failed: %s", tile.log_label, error)
        tile.player = None
        try:
            tile.view.deleteLater()
        except RuntimeError:
            pass   # the app quit first and Qt already destroyed the parentless surface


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
        self._selected_camera: Camera | None = None
        self._caption: _Caption | None = None
        self._camera_caption: _Caption | None = None
        self._pending_starts: list[_Tile] = []
        self._start_timer = QTimer(self)
        self._start_timer.setSingleShot(True)
        self._start_timer.timeout.connect(self._start_next)
        self._box = QVBoxLayout(self)
        # Clicking a picture takes the keyboard off the site list, so the arrows move on the wall.
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._box.setContentsMargins(6, 0, 6, 6)
        # One horizontal splitter per row inside a vertical one: the gaps between tiles drag.
        self._rows: _GridSplitter | None = None
        self._lines: list[_GridSplitter] = []
        self._audit_timer = QTimer(self)
        self._audit_timer.timeout.connect(self.audit_now)
        self._playback_timer = QTimer(self)
        self._playback_timer.timeout.connect(self._confirm_playback)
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

    @property
    def tile_count(self) -> int:
        return len(self._tiles)

    @property
    def cameras(self) -> tuple[Camera, ...]:
        """The cameras on this page, in grid order."""
        return tuple(tile.view.camera for tile in self._tiles)

    @property
    def columns(self) -> int:
        return layout.grid_shape(len(self._tiles))[1]

    @property
    def selected_camera(self) -> Camera | None:
        return self._selected_camera

    def select_camera(self, camera: Camera | None) -> None:
        self._selected_camera = camera
        for tile in self._tiles:
            tile.view.set_selected(tile.view.camera == camera)

    def show_caption(self, text: str) -> None:
        """The site name, huge in the middle."""
        if self._camera_caption is not None:
            self._camera_caption.hide()   # an older camera name would read as part of the new site
        if self._caption is None:
            self._caption = _Caption(self.window())
        self._caption.flash(text, QRect(self.mapToGlobal(self.rect().topLeft()), self.size()))

    def show_camera_caption(self, text: str) -> None:
        """The camera name, small at the top."""
        if self._camera_caption is None:
            self._camera_caption = _Caption(self.window(), CAMERA_CAPTION_WIDTH_SHARE,
                                            CAMERA_CAPTION_HEIGHT_SHARE, CAMERA_CAPTION_TOP_SHARE)
        self._camera_caption.flash(text, QRect(self.mapToGlobal(self.rect().topLeft()), self.size()))

    @property
    def allocated_player_count(self) -> int:
        """Players already created for the visible page; queued tiles are not connected yet."""
        return sum(tile.player is not None for tile in self._tiles)

    def show_page(self, cameras: Sequence[Camera], page: int = 0) -> None:
        self.stop()
        self._clear_widgets()
        self._selected_camera = None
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
                                       self._on_stream_change, self.reconnect_camera,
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
        if target is self._focused_tile:
            return True
        if self._focused_tile is not None and self._paused_tiles:
            self._swap_paused(self._focused_tile, target)
        else:
            self._resume_paused()
            self._arm_focus_saving()
        self._focused_tile = target
        for line in self._lines:
            line.setVisible(target.view.parent() is line)
            for index in range(line.count()):
                line.widget(index).setVisible(line.widget(index) is target.view)
        return True

    def restore_grid(self) -> None:
        """Return existing cards to their positions; paused players resume on the same session."""
        if self._focused_tile is None:
            return
        self._saving_timer.stop()
        self._resume_paused()
        self.select_camera(self._focused_tile.view.camera)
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
            tile.player.set_paused(True)
        if self._paused_tiles:
            logger().info("pausing %d hidden camera(s) while one is enlarged", len(self._paused_tiles))

    def _resume_paused(self) -> None:
        """A tile the audit reconnected meanwhile already plays; resuming it changes nothing."""
        for tile in self._paused_tiles:
            if tile.player is not None and tile in self._tiles:
                tile.player.set_paused(False)
        self._paused_tiles = []

    def _swap_paused(self, leaving: _Tile, target: _Tile) -> None:
        """Stepping between enlarged cameras while the others are paused: only the new one plays."""
        if target in self._paused_tiles:
            self._paused_tiles.remove(target)
            if target.player is not None:
                target.player.set_paused(False)
        if leaving.player is not None:
            leaving.player.set_paused(True)
            self._paused_tiles.append(leaving)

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
        if tile in self._pending_starts:
            return True   # not connected yet; it will start with the new settings
        tile.reset_backoff()
        logger().info("camera=%s reconnecting with new settings", tile.log_label)
        self._release(tile)
        self._start(tile)
        return True

    def reconnect_camera(self, camera: Camera) -> None:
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
            if tile.in_quiet_grace():
                continue
            explanation = STATE_EXPLANATION_KEYS.get(state, "not_playing")
            if state not in DEAD_STATES:
                self._show_opening(tile)
                continue
            if tile.take_quiet_reconnect():
                logger().info("camera=%s stream ended after playing; reconnecting quietly", tile.log_label)
                self._advance_reconnect(tile)
                continue
            retried = self._advance_reconnect(tile)
            tile.view.show_notice(self._outage_message(tile, explanation, retried), "error")
        self._on_health_change()
        if self._tiles:
            self._audit_timer.start(AUDIT_INTERVAL_MS)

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
