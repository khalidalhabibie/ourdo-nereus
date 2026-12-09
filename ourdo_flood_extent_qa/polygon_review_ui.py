"""Minimal QGIS dock form for analyst review of candidate flood polygons.

It reuses QGIS map selection and NEREUS's flood_extent GeoPackage output.
No raster, detection, GEE, or original polygon data is modified.
"""
import json
from pathlib import Path

from .polygon_review_store import (
    PENDING, ACCEPTED, REJECTED, load_review_package, normalize_decision,
    export_review_package,
)


def make_polygon_review_dialog(iface):
    """Construct the interactive form on the QGIS GUI thread."""
    from qgis.PyQt.QtWidgets import (
        QDialog, QVBoxLayout, QFormLayout, QHBoxLayout, QLabel, QPushButton,
        QComboBox, QLineEdit, QPlainTextEdit, QMessageBox, QFileDialog,
    )
    from qgis.core import QgsProject, QgsVectorLayer, QgsMapLayerProxyModel
    from qgis.gui import QgsMapLayerComboBox
    from .ourdo_theme import add_ourdo_header, style_ourdo_dialog

    dialog = QDialog(iface.mainWindow())
    style_ourdo_dialog(dialog)
    dialog.setWindowTitle("Ourdo NEREUS — Review candidate polygons")
    dialog.resize(460, 550)
    layout = QVBoxLayout(dialog)
    add_ourdo_header(layout, dialog, "Review candidate polygons",
                     "Analyst decisions, not verified flood observations")

    help_text = QLabel(
        "1. Choose the NEREUS flood_extent layer.\n"
        "2. Select ONE candidate polygon using the QGIS map selection tool.\n"
        "3. Load selection, record a decision, then Save As a new GeoPackage."
    )
    help_text.setWordWrap(True)
    layout.addWidget(help_text)

    form = QFormLayout()
    layers = QgsMapLayerComboBox(dialog)
    layers.setFilters(QgsMapLayerProxyModel.PolygonLayer)
    layers.setAllowEmptyLayer(True, "— choose NEREUS flood_extent —")
    layers.setLayer(None)
    form.addRow("Candidate polygons", layers)
    source_label = QLabel("No layer selected")
    source_label.setWordWrap(True)
    form.addRow("Source", source_label)

    selection_row = QHBoxLayout()
    activate = QPushButton("Select on map")
    load_selection = QPushButton("Load selection")
    selection_row.addWidget(activate)
    selection_row.addWidget(load_selection)
    form.addRow("Map selection", selection_row)

    feature_label = QLabel("No polygon selected")
    feature_label.setWordWrap(True)
    form.addRow("Candidate", feature_label)
    status = QComboBox()
    status.addItem("Pending review", PENDING)
    status.addItem("Accepted by analyst", ACCEPTED)
    status.addItem("Rejected by analyst", REJECTED)
    form.addRow("Review decision", status)
    reason = QLineEdit()
    reason.setMaxLength(240)
    reason.setPlaceholderText("Required if accepted or rejected")
    form.addRow("Reason", reason)
    notes = QPlainTextEdit()
    notes.setPlaceholderText("Optional analyst notes (max 4,000 characters)")
    notes.setMaximumHeight(100)
    form.addRow("Notes", notes)
    layout.addLayout(form)

    disclaimer = QLabel(
        "A decision records an analyst's review only. It does not establish "
        "ground truth, flood depth, damage, safety, or scientific accuracy. "
        "NoData/255 is never treated as dry land."
    )
    disclaimer.setWordWrap(True)
    layout.addWidget(disclaimer)
    feedback = QLabel("Load a candidate polygon to begin.")
    feedback.setWordWrap(True)
    layout.addWidget(feedback)

    footer = QHBoxLayout()
    apply = QPushButton("Apply decision")
    save = QPushButton("Save review as GeoPackage…")
    close = QPushButton("Close")
    footer.addWidget(apply)
    footer.addWidget(save)
    footer.addWidget(close)
    layout.addLayout(footer)

    state = {"path": None, "layer": None, "fid": None, "saved": {},
             "changes": {}, "dirty": False, "loading": False}
    apply.setEnabled(False)
    save.setEnabled(False)

    def set_feedback(value):
        feedback.setText(value)

    def dirty_changed(*_args):
        if not state["loading"] and state["fid"] is not None:
            state["dirty"] = True

    status.currentIndexChanged.connect(dirty_changed)
    reason.textChanged.connect(dirty_changed)
    notes.textChanged.connect(dirty_changed)

    def confirm_switch():
        if state["dirty"]:
            set_feedback("Apply the current decision before changing polygons.")
            return False
        return True

    def reset_selection():
        state["fid"] = None
        state["dirty"] = False
        state["loading"] = True
        status.setCurrentIndex(0)
        reason.clear()
        notes.clear()
        state["loading"] = False
        feature_label.setText("No polygon selected")
        apply.setEnabled(False)

    def load_layer(layer):
        if not confirm_switch():
            # Never let the combo point at a different layer while unsaved edits
            # still belong to the previous source.
            layers.blockSignals(True)
            layers.setLayer(state["layer"])
            layers.blockSignals(False)
            apply.setEnabled(state["fid"] is not None)
            return
        reset_selection()
        state["layer"] = None
        state["path"] = None
        state["saved"] = {}
        state["changes"] = {}
        save.setEnabled(False)
        if layer is None:
            source_label.setText("No layer selected")
            return
        try:
            if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
                raise ValueError("Choose a valid vector polygon layer.")
            uri = layer.source()
            if "|layername=" in uri and "|layername=flood_extent" not in uri:
                raise ValueError("Select the flood_extent layer, not a QA or review layer.")
            if not {"area_ha", "qa_status"}.issubset(set(layer.fields().names())):
                raise ValueError("Select a NEREUS candidate polygon layer with area_ha and qa_status.")
            path = Path(uri.split("|", 1)[0]).resolve()
            summary = load_review_package(path)
            state.update(layer=layer, path=path, saved=summary["reviews"])
            meta = summary["metadata"]
            source = meta.get("source_filename", path.name)
            try:
                evidence = json.loads(meta.get("evidence_summary_json", "{}"))
            except ValueError:
                evidence = {}
            # For original NEREUS exports, evidence.json accompanies the GPKG
            # (rather than being embedded until a review has been saved).
            if not evidence:
                sidecar = path.parent / "evidence.json"
                if sidecar.is_file() and sidecar.stat().st_size <= 1024 * 1024:
                    try:
                        evidence = json.loads(sidecar.read_text(encoding="utf-8"))
                    except (OSError, ValueError, UnicodeError):
                        evidence = {}
            if not isinstance(evidence, dict):
                evidence = {}
            entered_date = evidence.get("event_date_entered_by_user")
            hint = ("Date entered by operator: " + str(entered_date)
                    if entered_date else "Observation date: unknown")
            origin = evidence.get("source_entered_by_user")
            coverage = evidence.get("coverage_status")
            if origin:
                hint += "\nSource/method entered by operator: " + str(origin)[:160]
            if coverage:
                hint += "\nRecorded coverage status: " + str(coverage)[:80]
            source_label.setText(
                str(source) + " · " + str(summary["candidate_count"]) +
                " candidate polygons\n" + hint
            )
            save.setEnabled(True)
            set_feedback("Use the QGIS selection tool to select one polygon, then Load selection.")
        except Exception as exc:
            source_label.setText("Cannot review selected layer")
            set_feedback(str(exc))

    def activate_map():
        layer = state["layer"]
        if layer is None:
            set_feedback("Choose a valid NEREUS flood_extent layer first.")
            return
        iface.setActiveLayer(layer)
        # Map canvas is available while the form is embedded in the right dock.
        action = iface.actionSelect()
        if action is not None:
            action.trigger()
        set_feedback("Select exactly one polygon on the map, then click Load selection.")

    def choose_feature():
        if not confirm_switch():
            return
        layer = state["layer"]
        if layer is None or not layer.isValid():
            set_feedback("Choose a valid flood_extent layer first.")
            return
        selected = layer.selectedFeatureIds()
        if len(selected) != 1:
            set_feedback("Select exactly one candidate polygon in the QGIS map.")
            return
        fid = int(selected[0])
        feature = layer.getFeature(fid)
        if not feature.isValid() or not feature.hasGeometry():
            set_feedback("Selected feature is not a valid polygon.")
            return
        previous = state["changes"].get(fid, state["saved"].get(fid, {}))
        state["fid"] = fid
        state["loading"] = True
        desired = previous.get("status", PENDING)
        index = status.findData(desired)
        status.setCurrentIndex(max(0, index))
        reason.setText(previous.get("reason", ""))
        notes.setPlainText(previous.get("notes", ""))
        state["loading"] = False
        state["dirty"] = False
        try:
            area = feature["area_ha"]
            area_label = f"{float(area):,.4f} ha (source attribute)"
        except (KeyError, TypeError, ValueError):
            area_label = "not supplied; inspect geometry/CRS"
        feature_label.setText(f"Polygon fid {fid} · Area: {area_label}")
        apply.setEnabled(True)
        set_feedback("Review the selected candidate and apply a decision.")

    def apply_review():
        fid = state["fid"]
        if fid is None:
            return
        try:
            decision, why, detail = normalize_decision(
                status.currentData(), reason.text(), notes.toPlainText()
            )
            state["changes"][fid] = {"status": decision, "reason": why, "notes": detail}
            state["dirty"] = False
            set_feedback(f"Decision recorded for polygon {fid}. Export to save it to disk.")
        except ValueError as exc:
            set_feedback(str(exc))

    def save_as():
        if state["dirty"]:
            set_feedback("Click Apply decision before exporting; unsaved edits remain.")
            return
        if state["path"] is None:
            set_feedback("Select an existing NEREUS flood_extent GeoPackage first.")
            return
        default = str(state["path"].with_name(state["path"].stem + "-reviewed.gpkg"))
        filename, _ = QFileDialog.getSaveFileName(
            dialog, "Save analyst review in a NEW GeoPackage", default,
            "GeoPackage (*.gpkg)"
        )
        if not filename:
            return
        try:
            result = export_review_package(state["path"], filename, state["changes"])
            # The original remains loaded and untouched; the exported copy contains
            # flood_extent and the separate nereus_polygon_reviews attribute table.
            exported = QgsVectorLayer(
                result["path"] + "|layername=flood_extent",
                "NEREUS reviewed candidates (analyst decisions)", "ogr"
            )
            if exported.isValid():
                QgsProject.instance().addMapLayer(exported)
                layers.setLayer(exported)
            else:
                # Save is still completed; report an honest display limitation.
                state["changes"] = {}
                set_feedback("Saved review, but QGIS could not load exported layer. "
                             + result["path"])
                return
            state["changes"] = {}
            set_feedback("Review saved and loaded: " + result["path"])
            QMessageBox.information(dialog, "NEREUS review saved",
                "Saved " + str(result["candidate_count"]) + " candidates.\n" +
                str(result["counts"]) + "\n\n" + result["path"])
        except (ValueError, OSError, Exception) as exc:
            set_feedback("Could not save review: " + str(exc))

    def close_review():
        if state["dirty"] or state["changes"]:
            confirm = QMessageBox.question(
                dialog, "Discard unsaved analyst decisions?",
                "Some review decisions have not been exported. Close without saving?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if confirm != QMessageBox.Yes:
                return
        dialog.reject()

    layers.layerChanged.connect(load_layer)
    activate.clicked.connect(activate_map)
    load_selection.clicked.connect(choose_feature)
    apply.clicked.connect(apply_review)
    save.clicked.connect(save_as)
    close.clicked.connect(close_review)
    for layer in QgsProject.instance().mapLayers().values():
        if (isinstance(layer, QgsVectorLayer) and layer.isValid()
                and "flood_extent.gpkg" in layer.source().lower()):
            layers.setLayer(layer)
            break
    return dialog
