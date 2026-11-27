import sys
import os
import json
import time
import ctypes
from ctypes import wintypes
import psutil
import comtypes
from pycaw.pycaw import AudioUtilities, ISimpleAudioVolume

import win32gui
import win32process

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QBoxLayout,
    QPushButton, QLabel, QTableWidget, QTableWidgetItem, QHeaderView,
    QListWidget, QListWidgetItem, QLineEdit, QFrame, QSystemTrayIcon,
    QMenu, QMessageBox, QAbstractItemView
)
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QSize
from PyQt6.QtGui import QColor, QIcon, QPixmap, QPainter, QAction, QFont

# .exe(PyInstaller) 및 .pyw 모두에서 실제 실행 파일 위치에 config.json 저장
if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_FILE = os.path.join(BASE_DIR, "config.json")


def get_resource_path(relative_path: str) -> str:
    """PyInstaller --onefile 내장 리소스 또는 로컬 폴더 리소스 경로 반환"""
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(BASE_DIR, relative_path)


# Windows API 상수 및 구조체 정의
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_SET_INFORMATION = 0x0200

ProcessPowerThrottling = 4
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1


class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    ]


psapi = ctypes.WinDLL('psapi.dll')
kernel32 = ctypes.WinDLL('kernel32.dll')

EmptyWorkingSet = psapi.EmptyWorkingSet
EmptyWorkingSet.argtypes = [wintypes.HANDLE]
EmptyWorkingSet.restype = wintypes.BOOL

SetProcessInformation = kernel32.SetProcessInformation
SetProcessInformation.argtypes = [wintypes.HANDLE, wintypes.INT, ctypes.c_void_p, wintypes.DWORD]
SetProcessInformation.restype = wintypes.BOOL

TOTAL_CORES = list(range(os.cpu_count() or 4))
RESTRICTED_CORES = TOTAL_CORES[-2:] if len(TOTAL_CORES) >= 4 else TOTAL_CORES[-1:]


def get_foreground_process_name() -> str:
    try:
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return ""
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid <= 0:
            return ""
        return psutil.Process(pid).name().lower()
    except Exception:
        return ""


def trim_process_memory(pid: int) -> bool:
    h_process = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_SET_QUOTA, False, pid)
    if not h_process:
        return False
    try:
        return bool(EmptyWorkingSet(h_process))
    finally:
        kernel32.CloseHandle(h_process)


def set_process_eco_qos(pid: int, enable: bool) -> bool:
    h_process = kernel32.OpenProcess(PROCESS_SET_INFORMATION, False, pid)
    if not h_process:
        return False
    try:
        state = PROCESS_POWER_THROTTLING_STATE()
        state.Version = PROCESS_POWER_THROTTLING_CURRENT_VERSION
        state.ControlMask = PROCESS_POWER_THROTTLING_EXECUTION_SPEED
        state.StateMask = PROCESS_POWER_THROTTLING_EXECUTION_SPEED if enable else 0
        return bool(SetProcessInformation(
            h_process,
            ProcessPowerThrottling,
            ctypes.byref(state),
            ctypes.sizeof(state)
        ))
    finally:
        kernel32.CloseHandle(h_process)


class ResourceMonitorWorker(QThread):
    """백그라운드 리소스·오디오·RAM 모니터링 워커 스레드"""
    status_updated = pyqtSignal(dict)

    def __init__(self, initial_whitelist: list[str]):
        super().__init__()
        self.whitelist = set(name.lower() for name in initial_whitelist)
        self.running = True
        self.paused = False

        self.last_raw_fg = ""
        self.raw_fg_since = time.monotonic()
        self.confirmed_fg = ""
        self.game_states = {}

    def update_whitelist(self, new_list: list[str]):
        new_set = set(name.lower() for name in new_list)
        removed = self.whitelist - new_set
        self.whitelist = new_set
        if removed:
            self._restore_specific_processes(removed)

    def set_paused(self, paused: bool):
        self.paused = paused
        if self.paused:
            self._restore_specific_processes(self.whitelist)
            for exe in self.game_states:
                self.game_states[exe]["inactive_since"] = None
                self.game_states[exe]["ram_trimmed"] = False
                self.game_states[exe]["eco_active"] = False

    def stop(self):
        self.running = False
        self.wait(2000)

    def _set_process_audio_mute(self, target_exes: set[str], mute: bool):
        if not target_exes:
            return
        try:
            sessions = AudioUtilities.GetAllSessions()
            for session in sessions:
                if session.Process:
                    pname = session.Process.name().lower()
                    if pname in target_exes:
                        volume = session._ctl.QueryInterface(ISimpleAudioVolume)
                        if volume.GetMute() != int(mute):
                            volume.SetMute(int(mute), None)
        except Exception:
            pass

    def _restore_specific_processes(self, target_exes: set[str]):
        if not target_exes:
            return
        try:
            comtypes.CoInitialize()
            self._set_process_audio_mute(target_exes, mute=False)
            for proc in psutil.process_iter(['pid', 'name']):
                try:
                    pname = (proc.info['name'] or "").lower()
                    if pname in target_exes:
                        if proc.nice() != psutil.NORMAL_PRIORITY_CLASS:
                            proc.nice(psutil.NORMAL_PRIORITY_CLASS)
                        if proc.cpu_affinity() != TOTAL_CORES:
                            proc.cpu_affinity(TOTAL_CORES)
                        set_process_eco_qos(proc.pid, enable=False)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        finally:
            comtypes.CoUninitialize()

    def run(self):
        comtypes.CoInitialize()
        try:
            while self.running:
                now = time.monotonic()
                raw_fg = get_foreground_process_name()

                if raw_fg != self.last_raw_fg:
                    self.last_raw_fg = raw_fg
                    self.raw_fg_since = now
                elif (now - self.raw_fg_since) >= 1.0:
                    self.confirmed_fg = raw_fg

                running_targets = {}
                for proc in psutil.process_iter(['pid', 'name', 'memory_info']):
                    try:
                        pname = (proc.info['name'] or "").lower()
                        if pname in self.whitelist:
                            running_targets.setdefault(pname, []).append(proc)
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue

                audio_mute_map = {}
                try:
                    sessions = AudioUtilities.GetAllSessions()
                    for session in sessions:
                        if session.Process:
                            pname = session.Process.name().lower()
                            if pname in self.whitelist:
                                vol = session._ctl.QueryInterface(ISimpleAudioVolume)
                                audio_mute_map[pname] = bool(vol.GetMute())
                except Exception:
                    pass

                ui_report = {}

                for exe in sorted(self.whitelist):
                    procs = running_targets.get(exe, [])
                    if not procs:
                        self.game_states[exe] = {"inactive_since": None, "ram_trimmed": False, "eco_active": False}
                        ui_report[exe] = {
                            "state_type": "offline",
                            "status": "미실행",
                            "audio": "-",
                            "cpu": "-",
                            "ram_mb": 0
                        }
                        continue

                    total_rss = 0
                    for p in procs:
                        try:
                            total_rss += p.memory_info().rss
                        except Exception:
                            pass
                    ram_mb = round(total_rss / (1024 * 1024))

                    state = self.game_states.setdefault(exe, {
                        "inactive_since": None,
                        "ram_trimmed": False,
                        "eco_active": False
                    })

                    if self.paused:
                        is_muted = audio_mute_map.get(exe, False)
                        ui_report[exe] = {
                            "state_type": "paused",
                            "status": "일시정지됨",
                            "audio": "음소거" if is_muted else "정상 출력",
                            "cpu": "정상 · 전체코어",
                            "ram_mb": ram_mb
                        }
                        continue

                    is_active = (exe == self.confirmed_fg)

                    if is_active:
                        state["inactive_since"] = None
                        state["ram_trimmed"] = False

                        if audio_mute_map.get(exe, False):
                            self._set_process_audio_mute({exe}, mute=False)

                        for p in procs:
                            try:
                                if p.nice() != psutil.NORMAL_PRIORITY_CLASS:
                                    p.nice(psutil.NORMAL_PRIORITY_CLASS)
                                if p.cpu_affinity() != TOTAL_CORES:
                                    p.cpu_affinity(TOTAL_CORES)
                                if state.get("eco_active", True):
                                    set_process_eco_qos(p.pid, enable=False)
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                pass
                        state["eco_active"] = False

                        ui_report[exe] = {
                            "state_type": "active",
                            "status": "활성 실행 중",
                            "audio": "🔊 정상 출력",
                            "cpu": f"보통 · {len(TOTAL_CORES)}코어",
                            "ram_mb": ram_mb
                        }

                    else:
                        if state["inactive_since"] is None:
                            state["inactive_since"] = now

                        if not audio_mute_map.get(exe, True):
                            self._set_process_audio_mute({exe}, mute=True)

                        eco_ok = False
                        affinity_applied = False
                        for p in procs:
                            try:
                                if p.nice() != psutil.BELOW_NORMAL_PRIORITY_CLASS:
                                    p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
                                if p.cpu_affinity() != RESTRICTED_CORES:
                                    p.cpu_affinity(RESTRICTED_CORES)
                                affinity_applied = True
                                if set_process_eco_qos(p.pid, enable=True):
                                    eco_ok = True
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                pass
                        state["eco_active"] = eco_ok

                        inactive_duration = now - state["inactive_since"]
                        if inactive_duration >= 30.0 and not state["ram_trimmed"]:
                            trimmed_any = False
                            for p in procs:
                                if trim_process_memory(p.pid):
                                    trimmed_any = True
                            if trimmed_any:
                                state["ram_trimmed"] = True

                        if state["ram_trimmed"]:
                            state_type = "trimmed"
                            status_str = "절전 · RAM 정리됨"
                        else:
                            state_type = "background"
                            remain = max(0, int(30 - inactive_duration))
                            status_str = f"백그라운드 ({remain}초 후 RAM)"

                        core_info = f"{len(RESTRICTED_CORES)}코어" if affinity_applied else "제한됨"
                        eco_info = "+EcoQoS" if eco_ok else ""
                        ui_report[exe] = {
                            "state_type": state_type,
                            "status": status_str,
                            "audio": "🔇 음소거됨",
                            "cpu": f"낮음 · {core_info}{eco_info}",
                            "ram_mb": ram_mb
                        }

                self.status_updated.emit(ui_report)
                time.sleep(0.25)

        finally:
            self._restore_specific_processes(self.whitelist)
            comtypes.CoUninitialize()


class StatusBadgeWidget(QWidget):
    """특수문자 클리핑 없이 완벽한 정원 도트와 여백을 보장하는 필(Pill) 뱃지"""
    def __init__(self, text: str, state_type: str):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        outer_layout = QHBoxLayout(self)
        outer_layout.setContentsMargins(6, 4, 6, 4)
        outer_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        styles = {
            "active": ("#064E3B", "#34D399", "#059669"),
            "background": ("#451A03", "#FBBF24", "#D97706"),
            "trimmed": ("#1E3A8A", "#60A5FA", "#2563EB"),
            "paused": ("#2E1065", "#C084FC", "#7C3AED"),
            "offline": ("#1F2937", "#9CA3AF", "#374151"),
        }
        bg, fg, border = styles.get(state_type, styles["offline"])

        pill = QFrame()
        pill.setStyleSheet(f"""
            QFrame {{
                background-color: {bg};
                border: 1px solid {border};
                border-radius: 12px;
            }}
        """)
        pill_layout = QHBoxLayout(pill)
        pill_layout.setContentsMargins(11, 3, 12, 3)
        pill_layout.setSpacing(7)

        dot = QFrame()
        dot.setFixedSize(8, 8)
        dot.setStyleSheet(f"""
            QFrame {{
                background-color: {fg};
                border: none;
                border-radius: 4px;
            }}
        """)

        lbl = QLabel(text)
        lbl.setFont(QFont("Malgun Gothic", 9, QFont.Weight.Bold))
        lbl.setStyleSheet(f"background: transparent; border: none; color: {fg};")

        pill_layout.addWidget(dot)
        pill_layout.addWidget(lbl)
        outer_layout.addWidget(pill)


class ProcessRowWidget(QWidget):
    """우측/하단 실행 중인 프로세스 리스트의 커스텀 행 위젯"""
    def __init__(self, exe_name: str, is_registered: bool, on_toggle_callback):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.exe_name = exe_name
        self.is_registered = is_registered
        self.on_toggle_callback = on_toggle_callback

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 5, 8, 5)
        layout.setSpacing(8)

        lbl_name = QLabel(exe_name)
        lbl_name.setToolTip(exe_name)
        lbl_name.setStyleSheet(
            f"background: transparent; color: {'#60A5FA' if is_registered else '#E5E7EB'}; "
            f"font-weight: {'bold' if is_registered else 'normal'}; font-size: 13px;"
        )

        btn = QPushButton("✓ 등록됨" if is_registered else "+ 추가")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedSize(74, 26)
        if is_registered:
            btn.setStyleSheet("""
                QPushButton {
                    background-color: #1E3A8A;
                    color: #93C5FD;
                    border: 1px solid #2563EB;
                    border-radius: 5px;
                    font-size: 11px;
                    font-weight: bold;
                }
                QPushButton:hover {
                    background-color: #7F1D1D;
                    color: #FCA5A5;
                    border: 1px solid #DC2626;
                }
            """)
        else:
            btn.setStyleSheet("""
                QPushButton {
                    background-color: #27272A;
                    color: #E4E4E7;
                    border: 1px solid #3F3F46;
                    border-radius: 5px;
                    font-size: 11px;
                    font-weight: bold;
                }
                QPushButton:hover {
                    background-color: #3B82F6;
                    color: #FFFFFF;
                    border: 1px solid #3B82F6;
                }
            """)

        btn.clicked.connect(lambda: self.on_toggle_callback(self.exe_name))

        layout.addWidget(lbl_name, stretch=1)
        layout.addWidget(btn)


class StatCard(QFrame):
    """상단 실시간 상태 요약 미니 카드"""
    def __init__(self, title: str, accent_color: str):
        super().__init__()
        self.setObjectName("StatCard")
        self.accent_color = accent_color

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(2)

        self.lbl_title = QLabel(title)
        self.lbl_title.setStyleSheet("background: transparent; color: #9CA3AF; font-size: 11px; font-weight: bold;")

        self.lbl_value = QLabel("0")
        self.lbl_value.setStyleSheet(f"background: transparent; color: {accent_color}; font-size: 18px; font-weight: bold;")

        layout.addWidget(self.lbl_title)
        layout.addWidget(self.lbl_value)

    def set_value(self, val: int | str):
        self.lbl_value.setText(str(val))


class GameResourceManagerApp(QMainWindow):
    """비율 프리셋 및 커스텀 아이콘을 지원하는 다크모드 게임 백그라운드 제어기"""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Multi-Game Background Optimizer")
        self.resize(720, 900)
        self.setMinimumSize(640, 420)

        self.app_icon = self.load_app_icon()
        self.setWindowIcon(self.app_icon)

        self.whitelist = self.load_config()
        self.is_paused = False
        self.force_quit = False
        self.all_running_exes = []
        self._is_compact_mode = False

        self.init_ui()
        self.init_tray()
        self.apply_dark_theme()

        self.worker = ResourceMonitorWorker(self.whitelist)
        self.worker.status_updated.connect(self.update_status_table)
        self.worker.start()

        self.refresh_running_processes()
        self.apply_aspect_preset("portrait")

    def load_app_icon(self) -> QIcon:
        """app_icon.ico가 존재하면 로드하고, 없으면 기본 파란색 'G' 아이콘 생성"""
        ico_path = get_resource_path("app_icon.ico")
        if os.path.exists(ico_path):
            return QIcon(ico_path)

        pixmap = QPixmap(64, 64)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor("#3B82F6"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(4, 4, 56, 56, 16, 16)
        painter.setPen(QColor("#FFFFFF"))
        painter.setFont(QFont("Segoe UI", 28, QFont.Weight.Bold))
        painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "G")
        painter.end()
        return QIcon(pixmap)

    def load_config(self) -> list[str]:
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return sorted(list(set(name.lower() for name in data.get("whitelist", []))))
            except Exception:
                return []
        return []

    def save_config(self):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump({"whitelist": sorted(self.whitelist)}, f, indent=2, ensure_ascii=False)
        except Exception as e:
            QMessageBox.warning(self, "저장 오류", f"설정 저장에 실패했습니다:\n{e}")

    def init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(16, 16, 16, 16)
        root_layout.setSpacing(12)

        # 1. 상단 헤더 카드
        header_card = QFrame()
        header_card.setObjectName("CardFrame")
        header_main = QVBoxLayout(header_card)
        header_main.setContentsMargins(16, 12, 16, 12)
        header_main.setSpacing(10)

        top_row = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_lbl = QLabel("게임 백그라운드 리소스 & 오디오 자동 제어기")
        title_lbl.setObjectName("HeaderTitle")
        self.sub_lbl = QLabel("1초 디바운스 · 자동 음소거 · 코어 격리 & Win11 EcoQoS · 30초 RAM 정리")
        self.sub_lbl.setObjectName("SubTitle")
        title_box.addWidget(title_lbl)
        title_box.addWidget(self.sub_lbl)

        self.btn_pause = QPushButton("⏸  전체 일시정지 (작동 중)")
        self.btn_pause.setObjectName("PauseBtnActive")
        self.btn_pause.setCheckable(True)
        self.btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pause.setFixedHeight(38)
        self.btn_pause.setMinimumWidth(195)
        self.btn_pause.clicked.connect(self.toggle_pause)

        top_row.addLayout(title_box, stretch=1)
        top_row.addWidget(self.btn_pause)
        header_main.addLayout(top_row)

        # 화면 비율 프리셋 바
        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        lbl_preset = QLabel("화면 비율 프리셋:")
        lbl_preset.setStyleSheet("color: #9CA3AF; font-size: 11px; font-weight: bold;")
        preset_row.addWidget(lbl_preset)

        self.preset_btns = {}
        presets = [
            ("portrait", "📱 3:4 세로형 (추천)"),
            ("wide", "🖥️ 16:10 와이드"),
            ("mini", "📌 미니 모니터링"),
        ]
        for key, label in presets:
            btn = QPushButton(label)
            btn.setObjectName("PresetBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(25)
            btn.clicked.connect(lambda _, k=key: self.apply_aspect_preset(k))
            preset_row.addWidget(btn)
            self.preset_btns[key] = btn

        preset_row.addStretch()
        header_main.addLayout(preset_row)
        root_layout.addWidget(header_card)

        # 2. 실시간 요약 대시보드 카드 4종
        stats_layout = QHBoxLayout()
        stats_layout.setSpacing(10)

        self.card_total = StatCard("등록된 게임", "#F3F4F6")
        self.card_active = StatCard("현재 활성", "#34D399")
        self.card_bg = StatCard("백그라운드 제어", "#FBBF24")
        self.card_trimmed = StatCard("RAM 정리됨", "#60A5FA")

        stats_layout.addWidget(self.card_total)
        stats_layout.addWidget(self.card_active)
        stats_layout.addWidget(self.card_bg)
        stats_layout.addWidget(self.card_trimmed)
        root_layout.addLayout(stats_layout)

        # 3. 반응형 메인 컨텐츠 영역
        self.body_layout = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self.body_layout.setSpacing(12)

        # [패널 1] 등록된 게임 실시간 모니터링
        self.left_card = QFrame()
        self.left_card.setObjectName("CardFrame")
        left_layout = QVBoxLayout(self.left_card)
        left_layout.setContentsMargins(14, 14, 14, 14)
        left_layout.setSpacing(10)

        left_header = QHBoxLayout()
        lbl_table = QLabel("등록된 게임 실시간 상태")
        lbl_table.setObjectName("SectionTitle")

        self.btn_remove = QPushButton("선택 항목 제거")
        self.btn_remove.setObjectName("DangerBtn")
        self.btn_remove.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_remove.setFixedHeight(28)
        self.btn_remove.clicked.connect(self.remove_selected_whitelist)

        left_header.addWidget(lbl_table)
        left_header.addStretch()
        left_header.addWidget(self.btn_remove)
        left_layout.addLayout(left_header)

        self.status_table = QTableWidget(0, 5)
        self.status_table.setHorizontalHeaderLabels(["프로세스명", "현재 상태", "오디오", "CPU / 코어 제어", "RAM 점유"])
        self.status_table.verticalHeader().setVisible(False)
        self.status_table.verticalHeader().setDefaultSectionSize(44)
        self.status_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.status_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.status_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.status_table.setShowGrid(False)
        self.status_table.setAlternatingRowColors(True)
        self.status_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        header = self.status_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.status_table.setColumnWidth(1, 215)

        left_layout.addWidget(self.status_table)
        self.body_layout.addWidget(self.left_card, stretch=1)

        # [패널 2] 실행 중인 프로세스 빠른 추가
        self.right_card = QFrame()
        self.right_card.setObjectName("CardFrame")
        right_layout = QVBoxLayout(self.right_card)
        right_layout.setContentsMargins(14, 14, 14, 14)
        right_layout.setSpacing(10)

        right_header = QHBoxLayout()
        lbl_proc = QLabel("실행 중인 프로세스")
        lbl_proc.setObjectName("SectionTitle")

        self.btn_refresh = QPushButton("↻ 새로고침")
        self.btn_refresh.setObjectName("SecondaryBtn")
        self.btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh.setFixedHeight(28)
        self.btn_refresh.clicked.connect(self.refresh_running_processes)

        right_header.addWidget(lbl_proc)
        right_header.addStretch()
        right_header.addWidget(self.btn_refresh)
        right_layout.addLayout(right_header)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("🔍  프로세스 검색 (예: lostark, wuthering, df...)")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.filter_process_list)
        right_layout.addWidget(self.search_input)

        self.proc_list = QListWidget()
        self.proc_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.proc_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        right_layout.addWidget(self.proc_list)

        self.body_layout.addWidget(self.right_card, stretch=1)
        root_layout.addLayout(self.body_layout)

    def apply_aspect_preset(self, mode: str):
        for key, btn in self.preset_btns.items():
            btn.setChecked(key == mode)

        if mode == "portrait":
            self.right_card.show()
            self.resize(720, 900)
        elif mode == "wide":
            self.right_card.show()
            self.resize(1160, 680)
        elif mode == "mini":
            self.right_card.hide()
            self.resize(680, 480)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = event.size().width()

        if width < 960 and not self._is_compact_mode:
            self._is_compact_mode = True
            self.body_layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self.body_layout.setStretchFactor(self.left_card, 1)
            self.body_layout.setStretchFactor(self.right_card, 1)
            self.sub_lbl.hide()
        elif width >= 960 and self._is_compact_mode:
            self._is_compact_mode = False
            self.body_layout.setDirection(QBoxLayout.Direction.LeftToRight)
            self.body_layout.setStretchFactor(self.left_card, 13)
            self.body_layout.setStretchFactor(self.right_card, 8)
            self.sub_lbl.show()

    def init_tray(self):
        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(self.app_icon)
        self.tray_icon.setToolTip("Multi-Game Background Optimizer")

        tray_menu = QMenu()
        tray_menu.setStyleSheet("""
            QMenu { background-color: #1E1E1E; color: #E5E7EB; border: 1px solid #333333; padding: 6px; }
            QMenu::item { padding: 7px 22px; border-radius: 5px; }
            QMenu::item:selected { background-color: #3B82F6; color: #FFFFFF; }
        """)

        action_show = QAction("창 열기", self)
        action_show.triggered.connect(self.show_normal_window)

        self.tray_pause_action = QAction("전체 일시정지", self)
        self.tray_pause_action.triggered.connect(self.toggle_pause_from_tray)

        action_quit = QAction("안전 복구 후 완전 종료", self)
        action_quit.triggered.connect(self.safe_quit)

        tray_menu.addAction(action_show)
        tray_menu.addAction(self.tray_pause_action)
        tray_menu.addSeparator()
        tray_menu.addAction(action_quit)

        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self.on_tray_activated)
        self.tray_icon.show()

    def on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.show_normal_window()

    def show_normal_window(self):
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized | Qt.WindowState.WindowActive)
        self.activateWindow()

    def toggle_pause_from_tray(self):
        self.btn_pause.setChecked(not self.is_paused)
        self.toggle_pause()

    def toggle_pause(self):
        self.is_paused = self.btn_pause.isChecked()
        self.worker.set_paused(self.is_paused)

        if self.is_paused:
            self.btn_pause.setText("▶  제어 재개 (일시정지됨)")
            self.btn_pause.setObjectName("PauseBtnPaused")
            self.tray_pause_action.setText("제어 재개")
        else:
            self.btn_pause.setText("⏸  전체 일시정지 (작동 중)")
            self.btn_pause.setObjectName("PauseBtnActive")
            self.tray_pause_action.setText("전체 일시정지")

        self.btn_pause.style().unpolish(self.btn_pause)
        self.btn_pause.style().polish(self.btn_pause)

    def refresh_running_processes(self):
        system_ignore = {
            "svchost.exe", "csrss.exe", "wininit.exe", "services.exe", "lsass.exe",
            "smss.exe", "winlogon.exe", "dwm.exe", "explorer.exe", "taskhostw.exe",
            "runtimebroker.exe", "searchhost.exe", "ctfmon.exe", "conhost.exe",
            "system", "registry", "fontdrvhost.exe", "sihost.exe", "audiodg.exe",
            "shellexperiencehost.exe", "startmenuexperiencehost.exe", "textinputhost.exe",
            "widgetservice.exe", "widgets.exe", "securityhealthsystray.exe"
        }
        seen = set()
        for proc in psutil.process_iter(['name']):
            try:
                pname = proc.info['name']
                if pname and pname.lower().endswith(".exe"):
                    low = pname.lower()
                    if low not in system_ignore:
                        seen.add(low)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        self.all_running_exes = sorted(seen)
        self.filter_process_list(self.search_input.text())

    def filter_process_list(self, keyword: str):
        keyword = keyword.strip().lower()
        self.proc_list.clear()

        matched = [exe for exe in self.all_running_exes if keyword in exe]
        matched.sort(key=lambda x: (x not in self.whitelist, x))

        for exe in matched:
            item = QListWidgetItem(self.proc_list)
            item.setSizeHint(QSize(0, 38))
            row_widget = ProcessRowWidget(
                exe_name=exe,
                is_registered=(exe in self.whitelist),
                on_toggle_callback=self.toggle_whitelist_item
            )
            self.proc_list.addItem(item)
            self.proc_list.setItemWidget(item, row_widget)

    def toggle_whitelist_item(self, exe_name: str):
        exe_name = exe_name.strip().lower()
        if exe_name in self.whitelist:
            self.whitelist.remove(exe_name)
        else:
            self.whitelist.append(exe_name)
            self.whitelist.sort()

        self.save_config()
        self.worker.update_whitelist(self.whitelist)
        self.filter_process_list(self.search_input.text())

    def remove_selected_whitelist(self):
        row = self.status_table.currentRow()
        if row < 0:
            return
        exe_item = self.status_table.item(row, 0)
        if not exe_item:
            return
        exe_name = exe_item.text().strip().lower()
        if exe_name in self.whitelist:
            self.whitelist.remove(exe_name)
            self.save_config()
            self.worker.update_whitelist(self.whitelist)
            self.filter_process_list(self.search_input.text())

    def update_status_table(self, report: dict):
        selected_exe = None
        curr_row = self.status_table.currentRow()
        if curr_row >= 0 and self.status_table.item(curr_row, 0):
            selected_exe = self.status_table.item(curr_row, 0).text()

        total_cnt = len(report)
        active_cnt = sum(1 for v in report.values() if v["state_type"] == "active")
        bg_cnt = sum(1 for v in report.values() if v["state_type"] in ("background", "trimmed"))
        trimmed_cnt = sum(1 for v in report.values() if v["state_type"] == "trimmed")

        self.card_total.set_value(f"{total_cnt} 개")
        self.card_active.set_value(f"{active_cnt} 개")
        self.card_bg.set_value(f"{bg_cnt} 개")
        self.card_trimmed.set_value(f"{trimmed_cnt} 개")

        exes = sorted(
            report.keys(),
            key=lambda k: (report[k]["state_type"] == "offline", k)
        )
        self.status_table.setRowCount(len(exes))

        for row_idx, exe in enumerate(exes):
            info = report[exe]
            state_type = info["state_type"]
            status_text = info["status"]
            audio_text = info["audio"]
            cpu_text = info["cpu"]
            ram_mb = info["ram_mb"]

            item_exe = QTableWidgetItem(exe)
            item_exe.setToolTip(exe)
            item_exe.setFont(QFont("Malgun Gothic", 9, QFont.Weight.Bold))
            item_exe.setForeground(QColor("#F3F4F6" if state_type != "offline" else "#6B7280"))

            item_audio = QTableWidgetItem(audio_text)
            item_audio.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if state_type == "active":
                item_audio.setForeground(QColor("#34D399"))
            elif state_type in ("background", "trimmed"):
                item_audio.setForeground(QColor("#9CA3AF"))
            else:
                item_audio.setForeground(QColor("#6B7280"))

            item_cpu = QTableWidgetItem(cpu_text)
            item_cpu.setForeground(QColor("#D1D5DB" if state_type != "offline" else "#6B7280"))

            ram_str = f"{ram_mb:,} MB" if ram_mb > 0 else "-"
            item_ram = QTableWidgetItem(ram_str)
            item_ram.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            item_ram.setForeground(QColor("#60A5FA" if state_type == "trimmed" else "#9CA3AF"))

            self.status_table.setItem(row_idx, 0, item_exe)
            self.status_table.setCellWidget(row_idx, 1, StatusBadgeWidget(status_text, state_type))
            self.status_table.setItem(row_idx, 2, item_audio)
            self.status_table.setItem(row_idx, 3, item_cpu)
            self.status_table.setItem(row_idx, 4, item_ram)

            if selected_exe == exe:
                self.status_table.selectRow(row_idx)

    def closeEvent(self, event):
        self.safe_quit()
        event.accept()

    def safe_quit(self):
        if self.force_quit:
            return
        self.force_quit = True
        self.worker.stop()
        self.tray_icon.hide()
        QApplication.quit()

    def apply_dark_theme(self):
        self.setStyleSheet("""
            QMainWindow {
                background-color: #121212;
            }
            QWidget {
                color: #F3F4F6;
                font-family: 'Malgun Gothic', 'Segoe UI', sans-serif;
                font-size: 13px;
            }
            QLabel {
                background-color: transparent;
            }
            QFrame#CardFrame {
                background-color: #1E1E1E;
                border: 1px solid #2A2A2D;
                border-radius: 12px;
            }
            QFrame#StatCard {
                background-color: #1A1A1D;
                border: 1px solid #2A2A2D;
                border-radius: 10px;
            }
            QLabel#HeaderTitle {
                font-size: 16px;
                font-weight: bold;
                color: #FFFFFF;
            }
            QLabel#SubTitle {
                font-size: 12px;
                color: #9CA3AF;
            }
            QLabel#SectionTitle {
                font-size: 14px;
                font-weight: bold;
                color: #F3F4F6;
            }
            QPushButton {
                border-radius: 7px;
                padding: 5px 12px;
                font-weight: bold;
            }
            QPushButton#PresetBtn {
                background-color: #18181B;
                color: #9CA3AF;
                border: 1px solid #2E2E32;
                font-size: 11px;
                padding: 3px 10px;
                border-radius: 6px;
            }
            QPushButton#PresetBtn:hover {
                background-color: #27272A;
                color: #F3F4F6;
            }
            QPushButton#PresetBtn:checked {
                background-color: #1E3A8A;
                color: #93C5FD;
                border: 1px solid #3B82F6;
            }
            QPushButton#SecondaryBtn {
                background-color: #27272A;
                color: #E4E4E7;
                border: 1px solid #3F3F46;
            }
            QPushButton#SecondaryBtn:hover {
                background-color: #323236;
                border-color: #52525B;
            }
            QPushButton#DangerBtn {
                background-color: #2A1919;
                color: #F87171;
                border: 1px solid #7F1D1D;
            }
            QPushButton#DangerBtn:hover {
                background-color: #991B1B;
                color: #FFFFFF;
            }
            QPushButton#PauseBtnActive {
                background-color: #3B82F6;
                color: #FFFFFF;
                border: none;
                font-size: 13px;
            }
            QPushButton#PauseBtnActive:hover {
                background-color: #2563EB;
            }
            QPushButton#PauseBtnPaused {
                background-color: #D97706;
                color: #FFFFFF;
                border: none;
                font-size: 13px;
            }
            QPushButton#PauseBtnPaused:hover {
                background-color: #B45309;
            }
            QLineEdit {
                background-color: #141416;
                border: 1px solid #2E2E32;
                border-radius: 8px;
                padding: 7px 12px;
                color: #F3F4F6;
                font-size: 13px;
            }
            QLineEdit:focus {
                border: 1px solid #3B82F6;
                background-color: #18181B;
            }
            QListWidget {
                background-color: #141416;
                border: 1px solid #2A2A2D;
                border-radius: 8px;
                padding: 4px;
                outline: none;
            }
            QListWidget::item {
                border-bottom: 1px solid #1F1F23;
                border-radius: 6px;
            }
            QListWidget::item:hover {
                background-color: #1F1F24;
            }
            QTableWidget {
                background-color: #141416;
                alternate-background-color: #18181B;
                border: 1px solid #2A2A2D;
                border-radius: 8px;
                outline: none;
            }
            QTableWidget::item {
                padding: 4px 10px;
                border-bottom: 1px solid #1E1E22;
            }
            QTableWidget::item:selected {
                background-color: #1E293B;
                color: #FFFFFF;
            }
            QHeaderView::section {
                background-color: #202024;
                color: #9CA3AF;
                font-weight: bold;
                font-size: 12px;
                padding: 8px 10px;
                border: none;
                border-bottom: 1px solid #2E2E32;
            }
            QScrollBar:vertical {
                background: #141416;
                width: 8px;
                margin: 2px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical {
                background: #333338;
                min-height: 24px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical:hover {
                background: #4B5563;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollBar:horizontal {
                background: #141416;
                height: 8px;
                margin: 2px;
                border-radius: 4px;
            }
            QScrollBar::handle:horizontal {
                background: #333338;
                min-width: 24px;
                border-radius: 4px;
            }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
                width: 0px;
            }
        """)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = GameResourceManagerApp()
    window.show()
    sys.exit(app.exec())