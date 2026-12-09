"""Single right-side QGIS workspace. Each route shares one host, not separate windows.

The existing processing callbacks are preserved: embedded dialogs are ordinary
Qt widgets inside this dock and their accepted/rejected signals remain intact.
"""
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtWidgets import (QDockWidget, QScrollArea, QStackedWidget,
    QWidget, QVBoxLayout, QLabel, QPushButton, QFrame, QHBoxLayout)
from .gee_connection_ui import GeeConnectionDialog
from .gee_cloud_ui import GeeCloudDialog
from .ourdo_theme import add_ourdo_header, theme_tokens, BRAND_ORANGE


class OurdoFloodDock(QDockWidget):
    # Intent-first navigation. Backend routes remain unchanged.
    METHODS = (
        ('Import Copernicus GFM · one observation/tile', 'gfm'),
        ('Local SAR · calibrated GeoTIFF', 'pair'),
        ('Raw Sentinel-1 GRD · SNAP', 'grd'),
    )

    def __init__(self, iface, *, on_import, on_back, on_route=None):
        super().__init__('Ourdo Nereus · Flood Extent Analysis', iface.mainWindow())
        self.setObjectName('OurdoFloodWorkspaceDock')
        self.setAllowedAreas(Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)
        self.setFeatures(QDockWidget.DockWidgetClosable | QDockWidget.DockWidgetMovable |
                         QDockWidget.DockWidgetFloatable)
        self.iface = iface
        self.on_import = on_import
        self.on_back = on_back
        self.on_route = on_route
        self.setMinimumWidth(330)
        self.resize(380, 680)
        self.pages = QStackedWidget(self)
        self.setWidget(self.pages)
        self._unloading = False
        self._shutdown_poll = QTimer(self)
        self._shutdown_poll.setInterval(250)
        self._shutdown_poll.timeout.connect(self._finish_shutdown_when_idle)
        self.home = QWidget(self.pages)
        self.home.setObjectName('ourdoDockHome')
        t = theme_tokens()
        self.home.setStyleSheet('''
            QWidget#ourdoDockHome { background: %(background)s; color: %(text)s; }
            QLabel { background: transparent; color: %(text)s; }
            QLabel#ourdoCaption { color: %(muted)s; font-size: 11px; }
            QPushButton#ourdoRoute { text-align: left; padding: 11px 12px;
                background: %(surface)s; border: 1px solid %(border)s;
                border-radius: 8px; color: %(text)s; font-weight: 600; }
            QPushButton#ourdoRoute:hover { border-color: #F36A36;
                background: %(surface_hover)s; }
            QPushButton#ourdoMethod { padding: 7px 13px; text-align: left;
                border: 0; border-left: 3px solid #F36A36;
                background: %(surface)s; color: %(text)s; }
            QPushButton#ourdoMethod:hover { background: %(surface_hover)s; }
        ''' % t)
        main = QVBoxLayout(self.home)
        main.setContentsMargins(12, 12, 12, 12)
        main.setSpacing(9)
        add_ourdo_header(main, self.home, 'NEREUS', 'Flood Extent Analysis for QGIS')
        intro = QLabel('What do you want to do?')
        intro.setStyleSheet('font-size: 13px; font-weight: 600;')
        main.addWidget(intro)
        self.method_group = QWidget(self.home)
        self.method_group.setVisible(False)
        method_layout = QVBoxLayout(self.method_group)
        method_layout.setContentsMargins(12, 3, 2, 3)
        method_layout.setSpacing(4)
        for label, route in self.METHODS:
            button = QPushButton(label)
            button.setObjectName('ourdoMethod')
            button.setMinimumHeight(34)
            button.clicked.connect(lambda _checked=False, key=route: self.open_route(key))
            method_layout.addWidget(button)
        def add_route(label, note, route):
            button = QPushButton(label)
            button.setObjectName('ourdoRoute')
            button.setMinimumHeight(46)
            button.clicked.connect(lambda _checked=False, key=route: self.open_route(key))
            main.addWidget(button)
            subtitle = QLabel(note)
            subtitle.setObjectName('ourdoCaption')
            subtitle.setWordWrap(True)
            main.addWidget(subtitle)
        add_route('Create flood map',
                  'Generate Sentinel-1 candidate flood mapping with Google Earth Engine.', 'gee')
        add_route('Review existing map',
                  'Open a classified flood GeoTIFF, inspect classes, then export GIS outputs.', 'mask')
        add_route('Review candidate polygons',
                  'Assess polygon evidence from an exported flood_extent GeoPackage.',
                  'polygon_review')
        sar = QPushButton('Advanced tools ▾')
        sar.setObjectName('ourdoRoute')
        sar.setMinimumHeight(40)
        sar.setCheckable(True)
        sar.toggled.connect(lambda expanded: (
            self.method_group.setVisible(expanded),
            sar.setText('Advanced tools ▴' if expanded else 'Advanced tools ▾')))
        main.addWidget(sar)
        main.addWidget(self.method_group)
        note = QLabel('Copernicus GFM currently imports one observation/tile, not a full flood event.')
        note.setObjectName('ourdoCaption')
        note.setWordWrap(True)
        main.addWidget(note)
        # Separate support/brand links from the primary flood workflows.
        main.addSpacing(18)
        # External product link is informational and never sends the user's
        # study geometry, raster, or account details to Ourdo.
        link_color = '#6ED1DF' if t['dark'] else '#0E6170'
        website = QLabel(
            '<a href="https://ourdo.id/nereus" style="color:{};">'
            'Ourdo Nereus · Product website ↗</a>'.format(link_color), self.home)
        website.setOpenExternalLinks(True)
        website.setAccessibleName('Ourdo Nereus product website')
        website.setTextInteractionFlags(Qt.TextBrowserInteraction)
        main.addWidget(website)
        byline = QLabel('by Ourdo Indonesia')
        byline.setObjectName('ourdoCaption')
        main.addWidget(byline)
        main.addStretch(1)
        self.pages.addWidget(self.home)
        self.setup = GeeConnectionDialog(iface, self.pages, on_import=on_import,
                                         on_back=self.show_home, dock_host=self)
        self.setup.setWindowFlags(Qt.Widget)
        self.setup.setMinimumSize(0, 0)
        setup_scroll = QScrollArea(self.pages)
        setup_scroll.setWidgetResizable(True)
        setup_scroll.setFrameShape(QFrame.NoFrame)
        setup_scroll.setWidget(self.setup)
        self.pages.addWidget(setup_scroll)
        self.setup_page = setup_scroll
        self.cloud = None
        self.form_dialog = None
        self.form_page = None
        self.form_route = None
        self.pages.setCurrentWidget(self.home)

    def begin_shutdown(self):
        """Detach immediately, destroy only when every QGIS worker releases UI.

        QGIS owns worker task lifetimes; a running request cannot be killed by
        deleting its QWidget. The dock stays owned by the main window (hidden)
        until every workflow finalizer has returned to the GUI thread.
        """
        if self._unloading:
            return
        self._unloading = True
        self.hide()
        self.setEnabled(False)
        self._finish_shutdown_when_idle()

    def _finish_shutdown_when_idle(self):
        busy = (bool(getattr(self.setup, '_busy', False)) or
                (self.cloud is not None and bool(getattr(self.cloud, '_busy', False))) or
                (self.form_dialog is not None and bool(getattr(self.form_dialog, 'processing', False))))
        if busy:
            self._shutdown_poll.start()
            return
        self._shutdown_poll.stop()
        if self.cloud is not None and getattr(self.cloud, '_map_tool', None) is not None:
            # closeEvent restores the previously selected QGIS canvas tool.
            self.cloud.close()
        self.deleteLater()

    def closeEvent(self, event):
        if self.form_dialog is not None and getattr(self.form_dialog, 'processing', False):
            event.ignore()
            self.pages.setCurrentWidget(self.form_page)
            return
        if self.cloud is not None and self.cloud._busy:
            event.ignore()
            self.pages.setCurrentWidget(self.cloud)
            return
        super().closeEvent(event)

    def open_route(self, route):
        if self._unloading:
            return
        if self.form_dialog is not None and getattr(self.form_dialog, 'processing', False):
            self.pages.setCurrentWidget(self.form_page)
            return
        if self.cloud is not None and self.cloud._busy:
            self.pages.setCurrentWidget(self.cloud)
            return
        if self.on_route is not None:
            self.on_route(route)

    def show_home(self):
        if self._unloading:
            return
        if self.form_dialog is not None and getattr(self.form_dialog, 'processing', False):
            self.pages.setCurrentWidget(self.form_page)
        elif self.cloud is not None and self.cloud._busy:
            self.pages.setCurrentWidget(self.cloud)
        else:
            self.pages.setCurrentWidget(self.home)
        self.show()
        self.raise_()

    def show_setup(self):
        if self._unloading:
            return
        self.pages.setCurrentWidget(self.setup_page)
        self.show()
        self.raise_()

    def host_dialog(self, dialog, route):
        if self._unloading:
            raise RuntimeError('QGIS plugin is unloading; no new form may be opened.')
        """Adopt an existing form without a modal event loop or extra window."""
        if self.form_dialog is not None:
            if getattr(self.form_dialog, 'processing', False):
                raise RuntimeError('Finish or cancel the active workflow first.')
            self.release_form()
        dialog.setParent(self.pages)
        dialog.setWindowFlags(Qt.Widget)
        dialog.setMinimumSize(0, 0)
        page = QScrollArea(self.pages)
        page.setWidgetResizable(True)
        page.setFrameShape(QFrame.NoFrame)
        page.setWidget(dialog)
        self.pages.addWidget(page)
        self.form_dialog = dialog
        self.form_page = page
        self.form_route = route
        self.pages.setCurrentWidget(page)
        self.show()
        self.raise_()
        dialog.show()
        return dialog

    def release_form(self):
        if self.form_page is None:
            return
        self.pages.setCurrentWidget(self.home)
        page = self.form_page
        form = self.form_dialog
        self.form_page = None
        self.form_dialog = None
        self.form_route = None
        self.pages.removeWidget(page)
        if form is not None:
            form.setParent(None)
            form.deleteLater()
        page.deleteLater()

    def show_cloud(self, project):
        if self._unloading:
            return
        if self.cloud is None or self.cloud.project != project:
            if self.cloud is not None:
                if self.cloud._busy or self.cloud._map_tool is not None:
                    self.cloud.message.setText('Finish the current operation before changing projects.')
                    self.pages.setCurrentWidget(self.cloud)
                    self.show()
                    return
                self.pages.removeWidget(self.cloud)
                self.cloud.deleteLater()
            self.cloud = GeeCloudDialog(self.iface, project, self.pages,
                                        on_import=self.on_import, dock_host=self)
            self.cloud.setWindowFlags(Qt.Widget)
            self.cloud.setMinimumSize(0, 0)
            self.pages.addWidget(self.cloud)
        self.pages.setCurrentWidget(self.cloud)
        self.show()
        self.raise_()
