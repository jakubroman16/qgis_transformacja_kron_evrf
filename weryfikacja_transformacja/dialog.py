import math
import os
from qgis.PyQt.QtCore import Qt, QThread, pyqtSignal
from qgis.PyQt.QtGui import QColor, QFontDatabase
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from qgis.core import QgsProject, QgsRasterLayer

from .core import (
    CancelledError,
    build_evrf_output_filename,
    format_crs,
    load_diff_raster,
    natural_stem_key,
    pair_file_lists,
    transform_kron_file,
    verify_pair,
)


def _get_local_qgis_raster_layers() -> list[tuple[str, str]]:
    layers: list[tuple[str, str]] = []
    for layer in QgsProject.instance().mapLayers().values():
        if not isinstance(layer, QgsRasterLayer) or not layer.isValid():
            continue
        provider = layer.dataProvider()
        if provider is None or provider.name() != "gdal":
            continue
        src_path = layer.source().split("|")[0]
        if os.path.isfile(src_path):
            layers.append((layer.name(), src_path))
    layers.sort(key=lambda item: natural_stem_key(item[1]))
    return layers


class LayerPickerDialog(QDialog):
    def __init__(self, title: str, multi_select: bool = True, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(520, 340)

        layout = QVBoxLayout(self)
        layers = _get_local_qgis_raster_layers()

        hint = (
            "Wybierz jedną lub więcej warstw rastrowych z bieżącego projektu QGIS:"
            if multi_select
            else "Wybierz warstwę rastrową z bieżącego projektu QGIS:"
        )
        layout.addWidget(QLabel(hint))

        self.list_widget = QListWidget()
        self.list_widget.setSelectionMode(
            QAbstractItemView.ExtendedSelection if multi_select else QAbstractItemView.SingleSelection
        )
        for name, path in layers:
            item = QListWidgetItem(f"{name}  ({os.path.basename(path)})")
            item.setData(Qt.UserRole, path)
            item.setToolTip(path)
            self.list_widget.addItem(item)
        layout.addWidget(self.list_widget)

        if not layers:
            empty_label = QLabel("Brak lokalnych warstw rastrowych GDAL w bieżącym projekcie QGIS.")
            empty_label.setStyleSheet("color: #666;")
            layout.addWidget(empty_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.Ok).setEnabled(bool(layers))
        layout.addWidget(buttons)

        if not multi_select:
            self.list_widget.itemDoubleClicked.connect(lambda *_: self.accept())

    def selected_paths(self) -> list[str]:
        return [item.data(Qt.UserRole) for item in self.list_widget.selectedItems()]


class VerifyWorker(QThread):
    progress_changed = pyqtSignal(int, int, str)
    row_ready = pyqtSignal(tuple)
    finished_report = pyqtSignal(object, str, bool)

    def __init__(
        self,
        kron_files: list[str],
        evrf_files: list[str],
        expected: float,
        tol: float,
        allow_no_georef: bool,
    ):
        super().__init__()
        self.kron_files = kron_files
        self.evrf_files = evrf_files
        self.expected = expected
        self.tol = tol
        self.allow_no_georef = allow_no_georef
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def is_cancelled(self) -> bool:
        return self._cancelled

    def run(self):
        low, high = self.expected - self.tol, self.expected + self.tol
        pairs, pairing_mode = pair_file_lists(self.kron_files, self.evrf_files)
        total_pairs = len(pairs)

        report_lines = [
            f"PARAMETRY TESTU: oczekiwana różnica = {self.expected:.4f} m ({self.expected * 100:.2f} cm), "
            f"tolerancja = ±{self.tol:.4f} m (zakres: {low:.4f} .. {high:.4f} m)",
            f"METODA PAROWANIA ({total_pairs} par): {pairing_mode}",
            "=" * 88,
        ]

        g_count = 0
        g_mean = 0.0
        g_m2 = 0.0
        g_in_tol_count = 0
        valid_pairs = 0
        failed_pairs = 0
        non_ok_pairs = 0
        was_cancelled = False

        for idx, (kron_path, evrf_path) in enumerate(pairs, start=1):
            if self._cancelled:
                was_cancelled = True
                break

            kron_name = os.path.basename(kron_path)
            evrf_name = os.path.basename(evrf_path)
            pair_label = f"{kron_name} → {evrf_name}"
            self.progress_changed.emit(idx - 1, total_pairs, f"Sprawdzanie ({idx}/{total_pairs}): {kron_name}")

            try:
                res = verify_pair(
                    kron_path,
                    evrf_path,
                    low,
                    high,
                    allow_no_georef=self.allow_no_georef,
                    cancel_check=self.is_cancelled,
                )
                status = res["status"]
                if status == "grid_error":
                    failed_pairs += 1
                    row = (pair_label, "-", "BŁĄD SIATKI")
                    report_lines.append(f"[BŁĄD SIATKI] {pair_label}\n  {res['grid_msg']}\n")
                    self.row_ready.emit(row)
                    continue

                if status == "no_data":
                    failed_pairs += 1
                    row = (pair_label, "-", "BRAK DANYCH")
                    report_lines.append(f"[BRAK DANYCH] {pair_label} — wszystkie piksele są NoData.\n")
                    self.row_ready.emit(row)
                    continue

                mean_v = res["mean"]
                std_v = res["std"]
                in_tol_pct = res["in_tol_pct"]
                valid_count = res["valid_count"]
                total_count = res["total_count"]
                nodata_mismatch = res["nodata_mismatch"]

                valid_pairs += 1
                if g_count == 0:
                    g_mean = mean_v
                    g_m2 = res["m2"]
                    g_count = valid_count
                else:
                    delta = mean_v - g_mean
                    new_count = g_count + valid_count
                    g_mean = g_mean + delta * (valid_count / new_count)
                    g_m2 = g_m2 + res["m2"] + (delta ** 2) * (g_count * valid_count / new_count)
                    g_count = new_count
                g_in_tol_count += res["in_tol_count"]

                mean_ok = low <= mean_v <= high
                pct_ok = in_tol_pct >= 95.0

                if mean_ok and pct_ok:
                    verdict = "OK"
                elif self.expected != 0.0 and (low <= -mean_v <= high):
                    verdict = "ODWROTNY ZNAK"
                elif mean_ok or pct_ok:
                    verdict = "UWAGA (<95% w tol.)" if not pct_ok else "UWAGA (średnia poza tol.)"
                else:
                    verdict = "NIEZGODNY"

                if verdict != "OK":
                    non_ok_pairs += 1

                row = (
                    pair_label,
                    f"{mean_v:+.4f}",
                    verdict,
                )
                self.row_ready.emit(row)

                notes = []
                if verdict == "ODWROTNY ZNAK":
                    notes.append(
                        f"  ! Wykryto różnicę o przeciwnym znaku "
                        f"(średnia {mean_v * 100:+.2f} cm) "
                        f"— prawdopodobnie zamieniono kolejność KRON i EVRF.\n"
                    )
                elif verdict == "UWAGA (średnia poza tol.)":
                    notes.append(
                        "  ! >=95% pikseli mieści się w tolerancji, ale średnia wykracza poza zakres "
                        "(sprawdź maskę NoData / pojedyncze artefakty).\n"
                    )
                if nodata_mismatch > 0:
                    notes.append(f"  ! Różnica w masce NoData między rastrami: {nodata_mismatch:,} pikseli.\n")
                if res["grid_msg"].startswith("UWAGA:"):
                    notes.append(f"  ! {res['grid_msg']}\n")

                report_lines.append(
                    f"[{verdict}] {pair_label}\n"
                    f"  Średnia: {mean_v:+.4f} m ({mean_v * 100:+.2f} cm) | "
                    f"Odch. std: {std_v:.4f} m ({std_v * 100:.2f} cm)\n"
                    f"  W tolerancji [{low:.3f}..{high:.3f} m]: {in_tol_pct:.2f}% "
                    f"(ważne piksele: {valid_count:,} / {total_count:,})\n"
                    f"  CRS GeoTIFF: KRON={res['crs_k']} | EVRF={res['crs_e']}\n"
                    f"{''.join(notes)}"
                )
            except CancelledError:
                was_cancelled = True
                report_lines.append(f"[PRZERWANO] Przerwano podczas sprawdzania pliku {kron_name}.")
                break
            except Exception as exc:
                failed_pairs += 1
                row = (pair_label, "-", "BŁĄD ODCZYTU")
                report_lines.append(f"[BŁĄD ODCZYTU] {pair_label}: {exc}\n")
                self.row_ready.emit(row)

            self.progress_changed.emit(idx, total_pairs, f"Sprawdzono ({idx}/{total_pairs})")

        summary_row = None
        if not was_cancelled and total_pairs > 1 and valid_pairs > 0:
            g_std = math.sqrt(g_m2 / g_count)
            g_in_tol = (g_in_tol_count / g_count) * 100.0
            all_ok = (
                low <= g_mean <= high
                and g_in_tol >= 95.0
                and failed_pairs == 0
                and non_ok_pairs == 0
            )
            g_verdict = "OK" if all_ok else "SPRAWDŹ SZCZEGÓŁY"

            summary_row = (
                f"PODSUMOWANIE ({valid_pairs}/{total_pairs} par)",
                f"{g_mean:+.4f}",
                g_verdict,
            )

            issues_note = ""
            if failed_pairs > 0 or non_ok_pairs > 0:
                issues_note = (
                    f"\n  Uwagi zbiorcze: pary z ostrzeżeniem/niezgodne = {non_ok_pairs}, "
                    f"pary błędne/bez danych = {failed_pairs}"
                )

            report_lines.append("=" * 88)
            report_lines.append(
                f"PODSUMOWANIE ZBIORCZE ({valid_pairs} z {total_pairs} par, {g_count:,} pikseli):\n"
                f"  Średnia: {g_mean:+.4f} m ({g_mean * 100:+.2f} cm) | Odch. std: {g_std:.4f} m\n"
                f"  W tolerancji: {g_in_tol:.2f}%{issues_note}"
            )
        elif was_cancelled:
            report_lines.append("=" * 88)
            report_lines.append("Weryfikacja została przerwana przez użytkownika.")

        self.finished_report.emit(summary_row, "\n".join(report_lines), was_cancelled)


class TransformWorker(QThread):
    progress_changed = pyqtSignal(int, int, str)
    row_ready = pyqtSignal(tuple)
    file_succeeded = pyqtSignal(str)
    finished_report = pyqtSignal(str, tuple, object, bool)

    def __init__(
        self,
        out_targets: list[tuple[str, str]],
        diff_path: str,
        operation: str,
        method: str,
    ):
        super().__init__()
        self.out_targets = out_targets
        self.diff_path = diff_path
        self.operation = operation
        self.method = method
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def is_cancelled(self) -> bool:
        return self._cancelled

    def run(self):
        total = len(self.out_targets)
        op_desc = "EVRF = KRON + różnica" if self.operation == "+" else "EVRF = KRON − różnica"
        method_desc = "biliniowe" if self.method == "bilinear" else "najbliższy sąsiad"
        log_lines = [
            f"OPERACJA: {op_desc} | PRÓBKOWANIE: {method_desc}",
            f"PLIK RÓŻNIC: {self.diff_path}",
            f"LICZBA PLIKÓW KRON: {total}",
            "=" * 88,
        ]

        self.progress_changed.emit(0, total, "Wczytywanie pliku różnic...")
        try:
            diff_ctx = load_diff_raster(self.diff_path)
            log_lines.append(
                f"Raster różnicowy: {diff_ctx['shape'][1]}x{diff_ctx['shape'][0]} px, "
                f"CRS={format_crs(diff_ctx['srs'])}"
            )
            log_lines.append("=" * 88)
        except Exception as exc:
            err_msg = str(exc)
            log_lines.append(f"[BŁĄD PLIKU RÓŻNIC] {err_msg}")
            self.finished_report.emit("\n".join(log_lines), (0, total), err_msg, False)
            return

        succeeded = 0
        for idx, (kron_path, out_path) in enumerate(self.out_targets, start=1):
            if self._cancelled:
                log_lines.append("=" * 88)
                log_lines.append(f"Transformacja przerwana przez użytkownika ({succeeded}/{total} ukończonych).")
                self.finished_report.emit("\n".join(log_lines), (succeeded, total), None, True)
                return

            kron_name = os.path.basename(kron_path)
            out_name = os.path.basename(out_path)
            self.progress_changed.emit(idx - 1, total, f"Transformacja ({idx}/{total}): {kron_name}")

            try:
                stats = transform_kron_file(
                    kron_path,
                    out_path,
                    diff_ctx,
                    self.operation,
                    self.method,
                    cancel_check=self.is_cancelled,
                )
                succeeded += 1
                row = (
                    kron_name,
                    out_name,
                    f"{stats['diff_mean']:+.4f}",
                    "OK",
                )
                self.row_ready.emit(row)
                self.file_succeeded.emit(out_path)
                crs_warn = f"\n  ! {stats['crs_warning']}" if stats.get("crs_warning") else ""
                log_lines.append(
                    f"[OK] {kron_name} → {out_name}\n"
                    f"  Zapisano: {out_path}\n"
                    f"  Ważne piksele: {stats['valid_count']:,} / {stats['total_count']:,} | "
                    f"Typ: {stats['out_dtype']} | CRS: {stats['crs_k']}\n"
                    f"  Korekta: śr. {stats['diff_mean']:+.4f} m, zakres {stats['diff_min']:+.4f} .. {stats['diff_max']:+.4f} m"
                    f"{crs_warn}"
                )
            except CancelledError:
                row = (kron_name, out_name, "-", "PRZERWANO")
                self.row_ready.emit(row)
                log_lines.append(f"[PRZERWANO] {kron_name}")
                log_lines.append("=" * 88)
                log_lines.append(f"Transformacja przerwana przez użytkownika ({succeeded}/{total} ukończonych).")
                self.finished_report.emit("\n".join(log_lines), (succeeded, total), None, True)
                return
            except Exception as exc:
                err_msg = str(exc)
                row = (kron_name, out_name, "-", "BŁĄD")
                self.row_ready.emit(row)
                log_lines.append(f"[BŁĄD] {kron_name}\n  {err_msg}\nPrzetwarzanie przerwane.")
                self.finished_report.emit(
                    "\n".join(log_lines),
                    (succeeded, total),
                    f"{kron_name}: {err_msg}",
                    False,
                )
                return

            self.progress_changed.emit(idx, total, f"Przetworzono ({idx}/{total})")

        log_lines.append("=" * 88)
        log_lines.append(f"PODSUMOWANIE: pomyślnie przetransformowano {succeeded} z {total} plików.")
        self.finished_report.emit("\n".join(log_lines), (succeeded, total), None, False)


class NmtKronEvrfDialog(QDialog):
    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.setWindowTitle("NMT: Weryfikacja i transformacja PL-KRON86-NH → PL-EVRF2007-NH")
        self.resize(1040, 740)
        self.setMinimumSize(880, 600)

        self.kron_files: list[str] = []
        self.evrf_files: list[str] = []
        self._verify_worker: VerifyWorker | None = None

        self.tr_kron_files: list[str] = []
        self.tr_diff_file: str | None = None
        self.tr_out_dir: str | None = None
        self.tr_generated_files: list[str] = []
        self._transform_worker: TransformWorker | None = None

        self._last_dir = self._initial_dir()
        self._build_ui()

    def _initial_dir(self) -> str:
        project_file = QgsProject.instance().fileName()
        if project_file:
            return os.path.dirname(project_file)
        return os.path.expanduser("~")

    def _build_ui(self):
        root_layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        root_layout.addWidget(self.tabs)

        verify_tab = QWidget()
        transform_tab = QWidget()
        self.tabs.addTab(verify_tab, "Weryfikacja transformacji")
        self.tabs.addTab(transform_tab, "Transformacja Kron → EVRF")

        self._build_verify_tab(verify_tab)
        self._build_transform_tab(transform_tab)


    def _build_verify_tab(self, parent_widget: QWidget):
        layout = QVBoxLayout(parent_widget)

        files_group = QGroupBox("1. Wybór plików NMT (.tif / .tiff)")
        files_grid = QGridLayout(files_group)
        files_grid.setColumnStretch(2, 1)

        self.kron_btn = QPushButton("Wybierz pliki KRON (przed)...")
        self.kron_btn.setMinimumWidth(210)
        self.kron_btn.clicked.connect(self.select_kron_files)
        files_grid.addWidget(self.kron_btn, 0, 0)

        self.kron_qgis_btn = QPushButton("Z QGIS...")
        self.kron_qgis_btn.clicked.connect(self.select_kron_from_qgis)
        files_grid.addWidget(self.kron_qgis_btn, 0, 1)

        self.kron_label = QLabel("Nie wybrano plików")
        files_grid.addWidget(self.kron_label, 0, 2)

        self.evrf_btn = QPushButton("Wybierz pliki EVRF (po)...")
        self.evrf_btn.setMinimumWidth(210)
        self.evrf_btn.clicked.connect(self.select_evrf_files)
        files_grid.addWidget(self.evrf_btn, 1, 0)

        self.evrf_qgis_btn = QPushButton("Z QGIS...")
        self.evrf_qgis_btn.clicked.connect(self.select_evrf_from_qgis)
        files_grid.addWidget(self.evrf_qgis_btn, 1, 1)

        self.evrf_label = QLabel("Nie wybrano plików")
        files_grid.addWidget(self.evrf_label, 1, 2)

        self.clear_btn = QPushButton("Wyczyść wybór")
        self.clear_btn.clicked.connect(self.clear_files)
        files_grid.addWidget(self.clear_btn, 0, 3, 2, 1)

        layout.addWidget(files_group)

        params_group = QGroupBox("2. Parametry testu zgodności")
        params_grid = QGridLayout(params_group)
        params_grid.setColumnStretch(4, 1)

        params_grid.addWidget(QLabel("Oczekiwana różnica (EVRF − KRON) [m]:"), 0, 0)
        self.expected_edit = QLineEdit("0.16")
        self.expected_edit.setMaximumWidth(90)
        self.expected_edit.textChanged.connect(self._update_range_preview)
        params_grid.addWidget(self.expected_edit, 0, 1)

        params_grid.addWidget(QLabel("Tolerancja [± m]:"), 0, 2)
        self.tol_edit = QLineEdit("0.02")
        self.tol_edit.setMaximumWidth(90)
        self.tol_edit.textChanged.connect(self._update_range_preview)
        params_grid.addWidget(self.tol_edit, 0, 3)

        self.range_preview_label = QLabel()
        params_grid.addWidget(self.range_preview_label, 0, 4)
        self._update_range_preview()

        self.run_btn = QPushButton("Sprawdź pliki")
        self.run_btn.setMinimumWidth(160)
        self.run_btn.clicked.connect(self._on_verify_clicked)
        params_grid.addWidget(self.run_btn, 0, 5)

        self.allow_no_georef_chk = QCheckBox(
            "Dopuszczaj brak georeferencji (sprawdzaj tylko wymiary rastra)"
        )
        params_grid.addWidget(self.allow_no_georef_chk, 1, 0, 1, 5)

        layout.addWidget(params_group)

        table_group = QGroupBox("3. Statystyki różnic (EVRF − KRON)")
        table_layout = QVBoxLayout(table_group)

        self.verify_table = QTableWidget(0, 3)
        self.verify_table.setHorizontalHeaderLabels(
            ["Para plików (KRON → EVRF)", "Średnia [m]", "Status"]
        )
        self.verify_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.verify_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.verify_table.verticalHeader().setVisible(False)
        v_header = self.verify_table.horizontalHeader()
        v_header.setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2):
            v_header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        table_layout.addWidget(self.verify_table)
        layout.addWidget(table_group, stretch=2)

        log_group = QGroupBox("4. Szczegóły i diagnostyka")
        log_layout = QVBoxLayout(log_group)
        self.log_text = QPlainTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        log_layout.addWidget(self.log_text)
        layout.addWidget(log_group, stretch=2)

        footer = QHBoxLayout()
        self.verify_progress = QProgressBar()
        self.verify_progress.setMaximumWidth(220)
        self.verify_progress.setVisible(False)
        footer.addWidget(self.verify_progress)

        self.status_label = QLabel("Gotowy.")
        footer.addWidget(self.status_label, stretch=1)

        copy_btn = QPushButton("Kopiuj raport do schowka")
        copy_btn.clicked.connect(self.copy_report)
        footer.addWidget(copy_btn)
        layout.addLayout(footer)


    def _build_transform_tab(self, parent_widget: QWidget):
        layout = QVBoxLayout(parent_widget)

        files_group = QGroupBox("1. Pliki wejściowe i folder wynikowy")
        files_grid = QGridLayout(files_group)
        files_grid.setColumnStretch(2, 1)

        self.tr_kron_btn = QPushButton("Wybierz pliki KRON...")
        self.tr_kron_btn.setMinimumWidth(210)
        self.tr_kron_btn.clicked.connect(self.select_tr_kron_files)
        files_grid.addWidget(self.tr_kron_btn, 0, 0)

        self.tr_kron_qgis_btn = QPushButton("Z QGIS...")
        self.tr_kron_qgis_btn.clicked.connect(self.select_tr_kron_from_qgis)
        files_grid.addWidget(self.tr_kron_qgis_btn, 0, 1)

        self.tr_kron_label = QLabel("Nie wybrano plików")
        files_grid.addWidget(self.tr_kron_label, 0, 2)

        self.tr_diff_btn = QPushButton("Wybierz plik różnic (.tif)...")
        self.tr_diff_btn.setMinimumWidth(210)
        self.tr_diff_btn.clicked.connect(self.select_tr_diff_file)
        files_grid.addWidget(self.tr_diff_btn, 1, 0)

        self.tr_diff_qgis_btn = QPushButton("Z QGIS...")
        self.tr_diff_qgis_btn.clicked.connect(self.select_tr_diff_from_qgis)
        files_grid.addWidget(self.tr_diff_qgis_btn, 1, 1)

        self.tr_diff_label = QLabel("Nie wybrano pliku")
        files_grid.addWidget(self.tr_diff_label, 1, 2)

        self.tr_out_btn = QPushButton("Wybierz folder wynikowy...")
        self.tr_out_btn.setMinimumWidth(210)
        self.tr_out_btn.clicked.connect(self.select_tr_out_dir)
        files_grid.addWidget(self.tr_out_btn, 2, 0)

        self.tr_out_label = QLabel("Nie wybrano folderu")
        files_grid.addWidget(self.tr_out_label, 2, 1, 1, 2)

        self.tr_clear_btn = QPushButton("Wyczyść wybór")
        self.tr_clear_btn.clicked.connect(self.clear_tr_files)
        files_grid.addWidget(self.tr_clear_btn, 0, 3, 3, 1)

        layout.addWidget(files_group)

        params_group = QGroupBox("2. Parametry transformacji")
        params_grid = QGridLayout(params_group)
        params_grid.setColumnStretch(3, 1)

        params_grid.addWidget(QLabel("Operacja:"), 0, 0)
        self.tr_op_plus_rb = QRadioButton("+  (EVRF = KRON + różnica)")
        self.tr_op_minus_rb = QRadioButton("−  (EVRF = KRON − różnica)")
        self.tr_op_plus_rb.setChecked(True)
        self.tr_op_group = QButtonGroup(self)
        self.tr_op_group.addButton(self.tr_op_plus_rb)
        self.tr_op_group.addButton(self.tr_op_minus_rb)
        params_grid.addWidget(self.tr_op_plus_rb, 0, 1)
        params_grid.addWidget(self.tr_op_minus_rb, 0, 2)

        params_grid.addWidget(QLabel("Próbkowanie:"), 1, 0)
        self.tr_bilinear_rb = QRadioButton("Biliniowe")
        self.tr_nearest_rb = QRadioButton("Najbliższy sąsiad")
        self.tr_bilinear_rb.setChecked(True)
        self.tr_resample_group = QButtonGroup(self)
        self.tr_resample_group.addButton(self.tr_bilinear_rb)
        self.tr_resample_group.addButton(self.tr_nearest_rb)
        params_grid.addWidget(self.tr_bilinear_rb, 1, 1)
        params_grid.addWidget(self.tr_nearest_rb, 1, 2)

        self.tr_add_to_qgis_chk = QCheckBox("Dodaj wynikowe warstwy do projektu QGIS")
        self.tr_add_to_qgis_chk.setChecked(True)
        params_grid.addWidget(self.tr_add_to_qgis_chk, 2, 0, 1, 3)

        self.tr_run_btn = QPushButton("Wykonaj transformację")
        self.tr_run_btn.setMinimumWidth(180)
        self.tr_run_btn.clicked.connect(self._on_transform_clicked)
        params_grid.addWidget(self.tr_run_btn, 0, 4, 3, 1)

        layout.addWidget(params_group)

        table_group = QGroupBox("3. Wygenerowane pliki EVRF (evrf_nmt_*.tif)")
        table_layout = QVBoxLayout(table_group)

        self.tr_table = QTableWidget(0, 4)
        self.tr_table.setHorizontalHeaderLabels(
            [
                "Plik źródłowy KRON",
                "Plik wynikowy EVRF",
                "Śr. wartość [m]",
                "Status",
            ]
        )
        self.tr_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tr_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tr_table.verticalHeader().setVisible(False)
        t_header = self.tr_table.horizontalHeader()
        t_header.setSectionResizeMode(0, QHeaderView.Stretch)
        t_header.setSectionResizeMode(1, QHeaderView.Stretch)
        for col in (2, 3):
            t_header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        table_layout.addWidget(self.tr_table)
        layout.addWidget(table_group, stretch=2)

        log_group = QGroupBox("4. Szczegóły transformacji")
        log_layout = QVBoxLayout(log_group)
        self.tr_log_text = QPlainTextEdit()
        self.tr_log_text.setReadOnly(True)
        self.tr_log_text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        log_layout.addWidget(self.tr_log_text)
        layout.addWidget(log_group, stretch=2)

        footer = QHBoxLayout()
        self.tr_progress = QProgressBar()
        self.tr_progress.setMaximumWidth(220)
        self.tr_progress.setVisible(False)
        footer.addWidget(self.tr_progress)

        self.tr_status_label = QLabel("Gotowy.")
        footer.addWidget(self.tr_status_label, stretch=1)

        copy_log_btn = QPushButton("Kopiuj log do schowka")
        copy_log_btn.clicked.connect(self.copy_tr_log)
        footer.addWidget(copy_log_btn)
        layout.addLayout(footer)


    @staticmethod
    def _format_file_list(paths: list[str]) -> str:
        if not paths:
            return "Nie wybrano plików"
        names = [os.path.basename(p) for p in paths]
        if len(names) <= 3:
            return f"Wybrano ({len(names)}): " + ", ".join(names)
        return f"Wybrano ({len(names)}): {', '.join(names[:2])} ... (+{len(names) - 2})"

    def _parse_params(self) -> tuple[float, float]:
        exp = float(self.expected_edit.text().replace(",", "."))
        tol = float(self.tol_edit.text().replace(",", "."))
        if not (math.isfinite(exp) and math.isfinite(tol)) or tol < 0:
            raise ValueError
        return exp, tol

    def _update_range_preview(self):
        try:
            exp, tol = self._parse_params()
            low, high = exp - tol, exp + tol
            self.range_preview_label.setText(
                f"Akceptowany zakres: {low:.3f} – {high:.3f} m ({low * 100:.1f} – {high * 100:.1f} cm)"
            )
        except ValueError:
            self.range_preview_label.setText("Nieprawidłowa wartość liczbowa")

    @staticmethod
    def _insert_table_row(
        table: QTableWidget,
        values: tuple,
        right_align_cols: set[int],
        status_col: int,
        bold: bool = False,
    ):
        row_idx = table.rowCount()
        table.insertRow(row_idx)
        for col_idx, val in enumerate(values):
            item = QTableWidgetItem(str(val))
            if col_idx in right_align_cols:
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            elif col_idx == status_col:
                item.setTextAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                text = str(val)
                if text == "OK":
                    item.setForeground(QColor("#1b7f37"))
                elif text.startswith("UWAGA") or text == "PRZERWANO":
                    item.setForeground(QColor("#b26a00"))
                elif text != "-":
                    item.setForeground(QColor("#c62828"))
            else:
                item.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)

            if bold or col_idx == status_col:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            table.setItem(row_idx, col_idx, item)


    def select_kron_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Wybierz pliki NMT przed transformacją (PL-KRON86-NH)",
            self._last_dir,
            "Pliki GeoTIFF (*.tif *.tiff);;Wszystkie pliki (*.*)",
        )
        if paths:
            self._last_dir = os.path.dirname(paths[0])
            self.kron_files = sorted(paths, key=natural_stem_key)
            self.kron_label.setText(self._format_file_list(self.kron_files))

    def select_kron_from_qgis(self):
        dlg = LayerPickerDialog("Wybierz warstwy KRON z projektu QGIS", multi_select=True, parent=self)
        if dlg.exec_() == QDialog.Accepted:
            paths = dlg.selected_paths()
            if paths:
                self.kron_files = sorted(paths, key=natural_stem_key)
                self.kron_label.setText(self._format_file_list(self.kron_files))

    def select_evrf_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Wybierz pliki NMT po transformacji (PL-EVRF2007-NH)",
            self._last_dir,
            "Pliki GeoTIFF (*.tif *.tiff);;Wszystkie pliki (*.*)",
        )
        if paths:
            self._last_dir = os.path.dirname(paths[0])
            self.evrf_files = sorted(paths, key=natural_stem_key)
            self.evrf_label.setText(self._format_file_list(self.evrf_files))

    def select_evrf_from_qgis(self):
        dlg = LayerPickerDialog("Wybierz warstwy EVRF z projektu QGIS", multi_select=True, parent=self)
        if dlg.exec_() == QDialog.Accepted:
            paths = dlg.selected_paths()
            if paths:
                self.evrf_files = sorted(paths, key=natural_stem_key)
                self.evrf_label.setText(self._format_file_list(self.evrf_files))

    def clear_files(self):
        if self._verify_worker is not None:
            return
        self.kron_files = []
        self.evrf_files = []
        self.kron_label.setText("Nie wybrano plików")
        self.evrf_label.setText("Nie wybrano plików")
        self.verify_table.setRowCount(0)
        self.log_text.clear()
        self.verify_progress.setVisible(False)
        self.status_label.setText("Gotowy.")

    def copy_report(self):
        content = self.log_text.toPlainText().strip()
        if not content:
            QMessageBox.information(self, "Brak danych", "Najpierw uruchom weryfikację plików.")
            return
        QApplication.clipboard().setText(content)
        QMessageBox.information(self, "Skopiowano", "Raport został skopiowany do schowka.")

    def _set_verify_controls_state(self, running: bool):
        for widget in (
            self.kron_btn,
            self.kron_qgis_btn,
            self.evrf_btn,
            self.evrf_qgis_btn,
            self.clear_btn,
            self.expected_edit,
            self.tol_edit,
            self.allow_no_georef_chk,
        ):
            widget.setEnabled(not running)
        self.run_btn.setText("Anuluj" if running else "Sprawdź pliki")
        self.verify_progress.setVisible(running)

    def _on_verify_clicked(self):
        if self._verify_worker is not None:
            self._verify_worker.cancel()
            self.run_btn.setEnabled(False)
            self.status_label.setText("Przerywanie weryfikacji...")
            return
        self.run_verification()

    def run_verification(self):
        if not self.kron_files or not self.evrf_files:
            QMessageBox.warning(self, "Brak plików", "Wybierz zarówno pliki KRON, jak i EVRF.")
            return

        if len(self.kron_files) != len(self.evrf_files):
            QMessageBox.critical(
                self,
                "Niezgodna liczba plików",
                f"Wybrano {len(self.kron_files)} plików KRON oraz {len(self.evrf_files)} plików EVRF.\n"
                "Liczba plików w obu grupach musi być identyczna.",
            )
            return

        try:
            expected, tol = self._parse_params()
        except ValueError:
            QMessageBox.critical(self, "Błąd parametrów", "Podaj poprawne wartości liczbowe dla różnicy i tolerancji.")
            return

        self.verify_table.setRowCount(0)
        self.log_text.clear()
        self.verify_progress.setRange(0, len(self.kron_files))
        self.verify_progress.setValue(0)
        self._set_verify_controls_state(True)
        self.status_label.setText("Parowanie plików...")

        self._verify_worker = VerifyWorker(
            list(self.kron_files),
            list(self.evrf_files),
            expected,
            tol,
            self.allow_no_georef_chk.isChecked(),
        )
        self._verify_worker.progress_changed.connect(self._on_verify_progress)
        self._verify_worker.row_ready.connect(self._on_verify_row)
        self._verify_worker.finished_report.connect(self._on_verify_finished)
        self._verify_worker.start()

    def _on_verify_progress(self, current: int, total: int, message: str):
        self.verify_progress.setMaximum(max(total, 1))
        self.verify_progress.setValue(current)
        self.status_label.setText(message)

    def _on_verify_row(self, row: tuple):
        self._insert_table_row(self.verify_table, row, {1}, status_col=2)

    def _on_verify_finished(self, summary_row: object, report_text: str, cancelled: bool):
        if summary_row is not None:
            self._insert_table_row(self.verify_table, summary_row, {1}, status_col=2, bold=True)
        self.log_text.setPlainText(report_text)
        self.run_btn.setEnabled(True)
        self._set_verify_controls_state(False)
        self.status_label.setText("Weryfikacja przerwana." if cancelled else "Zakończono weryfikację.")
        if self._verify_worker is not None:
            self._verify_worker.wait()
            self._verify_worker.deleteLater()
            self._verify_worker = None


    def select_tr_kron_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Wybierz pliki NMT w układzie Kronsztadt (PL-KRON86-NH)",
            self._last_dir,
            "Pliki GeoTIFF (*.tif *.tiff);;Wszystkie pliki (*.*)",
        )
        if paths:
            self._last_dir = os.path.dirname(paths[0])
            self.tr_kron_files = sorted(paths, key=natural_stem_key)
            self.tr_kron_label.setText(self._format_file_list(self.tr_kron_files))

    def select_tr_kron_from_qgis(self):
        dlg = LayerPickerDialog("Wybierz warstwy KRON z projektu QGIS", multi_select=True, parent=self)
        if dlg.exec_() == QDialog.Accepted:
            paths = dlg.selected_paths()
            if paths:
                self.tr_kron_files = sorted(paths, key=natural_stem_key)
                self.tr_kron_label.setText(self._format_file_list(self.tr_kron_files))

    def select_tr_diff_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Wybierz plik .tif z wartościami różnic",
            self._last_dir,
            "Pliki GeoTIFF (*.tif *.tiff);;Wszystkie pliki (*.*)",
        )
        if path:
            self._last_dir = os.path.dirname(path)
            self.tr_diff_file = path
            self.tr_diff_label.setText(os.path.basename(path))

    def select_tr_diff_from_qgis(self):
        dlg = LayerPickerDialog("Wybierz raster różnic z projektu QGIS", multi_select=False, parent=self)
        if dlg.exec_() == QDialog.Accepted:
            paths = dlg.selected_paths()
            if paths:
                self.tr_diff_file = paths[0]
                self.tr_diff_label.setText(os.path.basename(paths[0]))

    def select_tr_out_dir(self):
        folder = QFileDialog.getExistingDirectory(
            self,
            "Wybierz folder zapisu plików EVRF",
            self._last_dir,
        )
        if folder:
            self._last_dir = folder
            self.tr_out_dir = folder
            self.tr_out_label.setText(folder)

    def clear_tr_files(self):
        if self._transform_worker is not None:
            return
        self.tr_kron_files = []
        self.tr_diff_file = None
        self.tr_out_dir = None
        self.tr_kron_label.setText("Nie wybrano plików")
        self.tr_diff_label.setText("Nie wybrano pliku")
        self.tr_out_label.setText("Nie wybrano folderu")
        self.tr_table.setRowCount(0)
        self.tr_log_text.clear()
        self.tr_progress.setVisible(False)
        self.tr_status_label.setText("Gotowy.")

    def copy_tr_log(self):
        content = self.tr_log_text.toPlainText().strip()
        if not content:
            QMessageBox.information(self, "Brak danych", "Najpierw uruchom transformację plików.")
            return
        QApplication.clipboard().setText(content)
        QMessageBox.information(self, "Skopiowano", "Log transformacji został skopiowany do schowka.")

    def _set_tr_controls_state(self, running: bool):
        for widget in (
            self.tr_kron_btn,
            self.tr_kron_qgis_btn,
            self.tr_diff_btn,
            self.tr_diff_qgis_btn,
            self.tr_out_btn,
            self.tr_clear_btn,
            self.tr_op_plus_rb,
            self.tr_op_minus_rb,
            self.tr_bilinear_rb,
            self.tr_nearest_rb,
            self.tr_add_to_qgis_chk,
        ):
            widget.setEnabled(not running)
        self.tr_run_btn.setText("Anuluj" if running else "Wykonaj transformację")
        self.tr_progress.setVisible(running)

    def _on_transform_clicked(self):
        if self._transform_worker is not None:
            self._transform_worker.cancel()
            self.tr_run_btn.setEnabled(False)
            self.tr_status_label.setText("Przerywanie transformacji...")
            return
        self.run_transformation()

    def run_transformation(self):
        if not self.tr_kron_files:
            QMessageBox.warning(self, "Brak plików", "Wybierz co najmniej jeden plik KRON.")
            return
        if not self.tr_diff_file:
            QMessageBox.warning(self, "Brak pliku różnic", "Wybierz plik .tif z wartościami różnic.")
            return
        if not self.tr_out_dir:
            QMessageBox.warning(self, "Brak folderu wynikowego", "Wybierz folder zapisu plików EVRF.")
            return

        out_targets: list[tuple[str, str]] = []
        seen_outputs: set[str] = set()
        existing_outputs: list[str] = []
        for kron_path in self.tr_kron_files:
            out_name = build_evrf_output_filename(kron_path)
            out_path = os.path.join(self.tr_out_dir, out_name)
            norm_in = os.path.normcase(os.path.abspath(kron_path))
            norm_out = os.path.normcase(os.path.abspath(out_path))
            if norm_out == norm_in:
                QMessageBox.critical(
                    self,
                    "Kolizja pliku wejściowego i wynikowego",
                    f"Plik wynikowy '{out_name}' nadpisałby plik wejściowy.\n"
                    "Wybierz inny folder wynikowy.",
                )
                return
            if norm_out in seen_outputs:
                QMessageBox.critical(
                    self,
                    "Kolizja nazw wynikowych",
                    f"Więcej niż jeden plik wejściowy zapisałby się pod nazwą '{out_name}'.",
                )
                return
            seen_outputs.add(norm_out)
            if os.path.exists(out_path):
                existing_outputs.append(out_name)
            out_targets.append((kron_path, out_path))

        if existing_outputs:
            preview = ", ".join(existing_outputs[:4])
            if len(existing_outputs) > 4:
                preview += f" (+{len(existing_outputs) - 4})"
            reply = QMessageBox.question(
                self,
                "Pliki już istnieją",
                f"W folderze docelowym istnieją już pliki wynikowe ({preview}).\nCzy nadpisać istniejące pliki?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        self.tr_table.setRowCount(0)
        self.tr_log_text.clear()
        self.tr_generated_files = []
        self.tr_progress.setRange(0, len(out_targets))
        self.tr_progress.setValue(0)
        self._set_tr_controls_state(True)
        self.tr_status_label.setText("Wczytywanie pliku różnic...")

        operation = "+" if self.tr_op_plus_rb.isChecked() else "-"
        method = "bilinear" if self.tr_bilinear_rb.isChecked() else "nearest"

        self._transform_worker = TransformWorker(out_targets, self.tr_diff_file, operation, method)
        self._transform_worker.progress_changed.connect(self._on_transform_progress)
        self._transform_worker.row_ready.connect(self._on_transform_row)
        self._transform_worker.file_succeeded.connect(self.tr_generated_files.append)
        self._transform_worker.finished_report.connect(self._on_transform_finished)
        self._transform_worker.start()

    def _on_transform_progress(self, current: int, total: int, message: str):
        self.tr_progress.setMaximum(max(total, 1))
        self.tr_progress.setValue(current)
        self.tr_status_label.setText(message)

    def _on_transform_row(self, row: tuple):
        self._insert_table_row(self.tr_table, row, {2}, status_col=3)

    def _add_layers_to_qgis(self, paths: list[str]):
        project = QgsProject.instance()
        existing_by_path: dict[str, QgsRasterLayer] = {}
        for layer in project.mapLayers().values():
            if isinstance(layer, QgsRasterLayer):
                src = os.path.normcase(os.path.abspath(layer.source().split("|")[0]))
                existing_by_path[src] = layer

        for path in paths:
            norm_path = os.path.normcase(os.path.abspath(path))
            existing = existing_by_path.get(norm_path)
            if existing is not None:
                existing.dataProvider().reloadData()
                existing.triggerRepaint()
                continue
            layer_name = os.path.splitext(os.path.basename(path))[0]
            layer = QgsRasterLayer(path, layer_name, "gdal")
            if layer.isValid():
                project.addMapLayer(layer)

    def _on_transform_finished(self, log_text: str, counts: tuple, err_msg: object, cancelled: bool):
        succeeded, total = counts
        self.tr_log_text.setPlainText(log_text)
        self.tr_run_btn.setEnabled(True)
        self._set_tr_controls_state(False)

        if self.tr_add_to_qgis_chk.isChecked() and self.tr_generated_files:
            self._add_layers_to_qgis(self.tr_generated_files)

        if self._transform_worker is not None:
            self._transform_worker.wait()
            self._transform_worker.deleteLater()
            self._transform_worker = None

        if cancelled:
            self.tr_status_label.setText(f"Przerwano ({succeeded}/{total} plików ukończonych).")
        elif err_msg is not None:
            self.tr_status_label.setText(f"Przerwano z błędem ({succeeded}/{total} plików ukończonych).")
            QMessageBox.critical(self, "Błąd transformacji", str(err_msg))
        else:
            self.tr_status_label.setText(f"Zakończono transformację ({succeeded}/{total} plików).")

    def closeEvent(self, event):
        if self._verify_worker is not None or self._transform_worker is not None:
            reply = QMessageBox.question(
                self,
                "Przetwarzanie w toku",
                "Zadanie w tle jest w trakcie wykonywania. Czy przerwać i zamknąć okno?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                event.ignore()
                return
            if self._verify_worker is not None:
                self._verify_worker.cancel()
                self._verify_worker.wait()
            if self._transform_worker is not None:
                self._transform_worker.cancel()
                self._transform_worker.wait()
        super().closeEvent(event)
