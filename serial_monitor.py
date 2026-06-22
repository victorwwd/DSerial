"""
串口监视器 Serial Monitor
功能：
  - 双重断行机制（\n + 50ms 超时）
  - 发送历史回溯（Up/Down，最近20条）
  - 字符编码切换（UTF-8 / GBK）
  - 实时关键字过滤
  - 自动日志保存（毫秒时间戳）+ 手动快照
  - 单次/定时循环发送、HEX 模式
  - 后台线程 RLock + 串口热插拔感知
  - 配置文件持久化（高亮规则、串口配置、发送历史等）
依赖：pip install pyserial
"""

import json
import logging
import tkinter as tk
from tkinter import ttk, scrolledtext, filedialog, messagebox, simpledialog
import serial
import serial.tools.list_ports
import threading
import queue
import time
import os
import datetime
import re

# 诊断日志：仅在需要排查时开启，排查时改为 logging.DEBUG
logging.basicConfig(
    filename="serial_debug.log",
    level=logging.WARNING,
    format="%(asctime)s.%(msecs)03d %(threadName)s %(message)s",
    datefmt="%H:%M:%S",
    encoding="utf-8",
)
_dbg = logging.getLogger(__name__)

# ──────────────────────────────────────────────
# 常量
# ──────────────────────────────────────────────
HISTORY_MAX       = 20
TIMEOUT_MS        = 100         # 超时断行阈值（毫秒）
DISPLAY_MAX_LINES = 10000       # 最大显示行数限制
LOG_DIR           = "serial_logs"
CONFIG_FILE       = "serial_monitor_config.json"
BAUD_RATES        = [1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600]
DATA_BITS         = [5, 6, 7, 8]
STOP_BITS_MAP     = {"1": serial.STOPBITS_ONE, "1.5": serial.STOPBITS_ONE_POINT_FIVE, "2": serial.STOPBITS_TWO}
PARITY_MAP        = {"None": serial.PARITY_NONE, "Even": serial.PARITY_EVEN,
                     "Odd":  serial.PARITY_ODD,  "Mark": serial.PARITY_MARK, "Space": serial.PARITY_SPACE}
ENCODINGS         = ["UTF-8", "GBK"]

# 按钮最大宽度（字符单位）
BTN_MAX_WIDTH = 14

# ──────────────────────────────────────────────
# 字体常量
# ──────────────────────────────────────────────
# FONT_DEFAULT：Tk 内置命名字体 TkDefaultFont（与 Checkbutton 等未显式指定字体的控件一致）
# FONT_DEFAULT_BOLD：基于 TkDefaultFont 派生的加粗版本，由 _init_fonts() 在主窗口创建后初始化
# FONT_MONO：等宽字体，仅用于日志显示窗口
FONT_DEFAULT = "TkDefaultFont"
FONT_DEFAULT_BOLD: tuple = ("TkDefaultFont",)  # 占位，_init_fonts 后替换
FONT_MONO = ("Consolas", 11)


def _init_fonts():
    """主窗口创建后调用，从 TkDefaultFont 派生 bold 版本"""
    global FONT_DEFAULT_BOLD
    import tkinter.font as tkfont
    base = tkfont.nametofont("TkDefaultFont")
    FONT_DEFAULT_BOLD = (base.cget("family"), base.cget("size"), "bold")


# 按钮配色（normal / hover / active / fg）
BTN_STYLES = {
    "default": ("#E5E7EB", "#D1D5DB", "#9CA3AF", "#1F2328"),
    "primary": ("#2563EB", "#1D4ED8", "#1E40AF", "#FFFFFF"),
    "success": ("#10B981", "#059669", "#047857", "#FFFFFF"),
    "danger":  ("#FEE2E2", "#FCA5A5", "#F87171", "#991B1B"),
}


def make_button(parent, text: str, max_width: int = BTN_MAX_WIDTH,
                kind: str = "default", **kwargs):
    """扁平化按钮，中文计 2 宽度自适应，hover 颜色加深一档。
    kind: default / primary / success / danger
    """
    w = sum(2 if ord(c) > 127 else 1 for c in text)
    width = min(max(w + 2, 4), max_width)

    bg, hover_bg, active_bg, fg = BTN_STYLES.get(kind, BTN_STYLES["default"])
    # 允许调用方覆盖颜色
    bg = kwargs.pop("bg", bg)
    fg = kwargs.pop("fg", fg)

    kwargs.setdefault("font", FONT_DEFAULT)
    kwargs.setdefault("padx", 10)
    kwargs.setdefault("pady", 3)
    kwargs.setdefault("relief", tk.FLAT)
    kwargs.setdefault("borderwidth", 0)
    kwargs.setdefault("highlightthickness", 1)
    kwargs.setdefault("highlightbackground", hover_bg)
    kwargs.setdefault("highlightcolor", hover_bg)
    kwargs.setdefault("cursor", "hand2")
    kwargs.setdefault("activebackground", active_bg)
    kwargs.setdefault("activeforeground", fg)

    btn = tk.Button(parent, text=text, width=width, bg=bg, fg=fg, **kwargs)
    # 记录基础色，便于运行时切换 kind
    btn._base_bg = bg
    btn._hover_bg = hover_bg

    btn.bind("<Enter>", lambda e: e.widget["state"] == "normal"
             and e.widget.config(bg=e.widget._hover_bg))
    btn.bind("<Leave>", lambda e: e.widget["state"] == "normal"
             and e.widget.config(bg=e.widget._base_bg))
    return btn


def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    elif n < 1048576:
        return f"{n} B ({n/1024:.1f} KB)"
    return f"{n} B ({n/1048576:.1f} MB)"


def restyle_button(btn: tk.Button, kind: str):
    """切换按钮配色（用于连接<->断开等状态切换）"""
    bg, hover_bg, active_bg, fg = BTN_STYLES[kind]
    btn._base_bg = bg
    btn._hover_bg = hover_bg
    btn.config(bg=bg, fg=fg,
               activebackground=active_bg, activeforeground=fg,
               highlightbackground=hover_bg, highlightcolor=hover_bg)


def get_monitors() -> list[tuple[int, int, int, int]]:
    """枚举所有显示器矩形 [(left, top, right, bottom), ...]
    Windows 下用 EnumDisplayMonitors；其他平台退化为单屏（主屏 0,0,sw,sh）。
    """
    try:
        import ctypes
        from ctypes import wintypes

        monitors: list[tuple[int, int, int, int]] = []
        MonitorEnumProc = ctypes.WINFUNCTYPE(
            ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.POINTER(wintypes.RECT), ctypes.c_double)

        def _cb(hMonitor, hdcMonitor, lprcMonitor, dwData):
            r = lprcMonitor.contents
            monitors.append((r.left, r.top, r.right, r.bottom))
            return 1

        ctypes.windll.user32.EnumDisplayMonitors(0, 0, MonitorEnumProc(_cb), 0)
        if monitors:
            return monitors
    except Exception:
        pass
    root = tk._default_root
    if root is not None:
        return [(0, 0, root.winfo_screenwidth(), root.winfo_screenheight())]
    return [(0, 0, 1920, 1080)]


# 高亮颜色配置
HIGHLIGHT_COLORS = {
    "红色": "#f44747",
    "黄色": "#ffff88",
    "绿色": "#4ec994",
    "蓝色": "#569cd6",
    "青色": "#4fc1ff",
    "橙色": "#ffa500",
    "粉色": "#ff69b4",
    "紫色": "#c586c0",
}

# 内置高亮规则（不可删除，大小写不敏感）
# 格式: (keyword, color_name, enabled)
BUILTIN_HIGHLIGHT_RULES: list[tuple[str, str, bool]] = [
    # 错误类 → 红色（长词在前，避免 FAIL 吃掉 FAILED 的区间）
    ("ERROR",     "红色", True),
    ("FAILED",    "红色", True),
    ("FAIL",      "红色", True),
    ("Exception", "红色", True),
    ("Traceback", "红色", True),
    # 警告类 → 橙色（WARNING 在 WARN 之前）
    ("WARNING",   "橙色", True),
    ("WARN",      "橙色", True),
    ("CAUTION",   "橙色", True),
    # 成功类 → 绿色（PASSED 在 PASS 之前）
    ("OK",        "绿色", True),
    ("SUCCESS",   "绿色", True),
    ("PASSED",    "绿色", True),
    ("PASS",      "绿色", True),
    ("Done",      "绿色", True),
    # 调试/信息类 → 青色/蓝色
    ("DEBUG",     "青色", True),
    ("INFO",      "蓝色", True),
    ("[D]",       "青色", True),
    ("[I]",       "蓝色", True),
]


def _make_builtin_pattern(kw: str) -> re.Pattern:
    """为内置规则关键词生成正则：单词字符两端加 \b，非单词字符两端不加。"""
    prefix = r'\b' if re.match(r'\w', kw) else ''
    suffix = r'\b' if re.search(r'\w$', kw) else ''
    return re.compile(prefix + re.escape(kw) + suffix, re.IGNORECASE)


# 预编译内置规则正则，避免每次 _append_rx 重复编译
# 格式: (compiled_pattern, color_name, enabled)
_BUILTIN_PATTERNS: list[tuple[re.Pattern, str, bool]] = [
    (_make_builtin_pattern(kw), color, enabled)
    for kw, color, enabled in BUILTIN_HIGHLIGHT_RULES
]


# ──────────────────────────────────────────────
# 核心数据处理：断行 & 解码
# ──────────────────────────────────────────────
class PacketAssembler:
    """
    缓冲原始字节，按 \\n 或 TIMEOUT_MS 超时拆包，
    返回 (timestamp_str, text_line) 元组。

    超时时不立即输出，而是暂存为"待确认包"；下一批数据到来时
    先与待确认包的字节拼接，收到 \\n 才作为完整行输出。
    若待确认包等待超过 3×TIMEOUT_MS 仍无后续，则强制输出。
    字节级拼接可正确处理 GBK/UTF-8 多字节字符被驱动分包切断的情况。
    """
    def __init__(self, encoding: str = "UTF-8"):
        self._buf: bytes          = b""
        self._last_ts: float      = 0.0
        self._pending_bytes: bytes = b""   # 超时暂存字节
        self._pending_ts: float   = 0.0   # 暂存包的时间戳
        self.encoding             = encoding
        self._lock                = threading.Lock()

    def feed(self, data: bytes):
        """喂入新字节，返回已完成行列表 [(ts, line), ...]"""
        lines = []
        t0 = time.monotonic()
        with self._lock:
            now = time.time()
            # 若距上次超过 TIMEOUT_MS 且缓冲非空 → 暂存为待确认包
            if self._buf and (now - self._last_ts) * 1000 >= TIMEOUT_MS:
                self._pending_bytes += self._buf
                if not self._pending_ts:
                    self._pending_ts = now
                self._buf = b""
            self._last_ts = now

            for byte in data:
                b = bytes([byte])
                if b == b'\n':
                    # 将待确认包与当前缓冲字节级拼接后统一解码输出
                    raw = self._pending_bytes + self._buf
                    ts_out = self._pending_ts or now
                    self._pending_bytes = b""
                    self._pending_ts = 0.0
                    self._buf = b""
                    if raw:
                        text = raw.decode(self.encoding, errors="replace")
                        ts_str = datetime.datetime.fromtimestamp(ts_out).strftime("%H:%M:%S.%f")[:-3]
                        lines.append((ts_str, text))
                elif b == b'\r':
                    pass  # 忽略 CR
                else:
                    self._buf += b
        dt = (time.monotonic() - t0) * 1000
        if dt > 5:
            _dbg.debug(f"assembler.feed slow: {dt:.1f}ms for {len(data)} bytes, produced {len(lines)} lines")
        return lines

    def poll_timeout(self):
        """定期调用（主循环），检查超时未完成的缓冲包"""
        lines = []
        with self._lock:
            now = time.time()
            # 当前缓冲超时 → 追加到待确认包
            if self._buf and (now - self._last_ts) * 1000 >= TIMEOUT_MS:
                self._pending_bytes += self._buf
                if not self._pending_ts:
                    self._pending_ts = now
                self._buf = b""

            # 待确认包超时仍无后续 → 强制输出（等待窗口为 3×TIMEOUT_MS，给驱动更多拼包时间）
            if self._pending_bytes and (now - self._pending_ts) * 1000 >= TIMEOUT_MS * 3:
                raw = self._pending_bytes
                ts_out = self._pending_ts
                self._pending_bytes = b""
                self._pending_ts = 0.0
                text = raw.decode(self.encoding, errors="replace")
                ts_str = datetime.datetime.fromtimestamp(ts_out).strftime("%H:%M:%S.%f")[:-3]
                lines.append((ts_str, text))
        return lines

# ──────────────────────────────────────────────
# 查找弹窗
# ──────────────────────────────────────────────
class SearchDialog(tk.Toplevel):
    """查找对话框，支持跳转、计数、大小写选项"""
    def __init__(self, parent, text_widget: scrolledtext.ScrolledText):
        super().__init__(parent)
        self.title("查找")
        self.resizable(False, False)
        self.transient(parent)

        self._text = text_widget
        self._matches: list[str] = []  # 匹配项在 Text 中的起始索引 (如 '1.15')
        self._current_idx = -1         # 当前跳转位置

        self._build_ui()
        self._bind_events()
        self._center_window()

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _center_window(self):
        self.update_idletasks()
        w, h = self.winfo_width(), self.winfo_height()
        pw, ph = self.master.winfo_width(), self.master.winfo_height()
        px, py = self.master.winfo_rootx(), self.master.winfo_rooty()
        self.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

    def _build_ui(self):
        frm = tk.Frame(self, padx=10, pady=10)
        frm.pack(fill=tk.BOTH, expand=True)

        # 搜索输入行
        row1 = tk.Frame(frm)
        row1.pack(fill=tk.X, pady=(0, 6))

        self._search_var = tk.StringVar()
        self._search_var.trace_add("write", self._on_search_change)
        self._entry = tk.Entry(row1, textvariable=self._search_var, width=30)
        self._entry.pack(side=tk.LEFT, padx=(0, 8))

        make_button(row1, "↑ 上一个", command=self._prev_match).pack(side=tk.LEFT, padx=2)
        make_button(row1, "下一个 ↓", command=self._next_match).pack(side=tk.LEFT, padx=2)

        # 选项行
        row2 = tk.Frame(frm)
        row2.pack(fill=tk.X)

        self._case_var = tk.BooleanVar(value=False)
        tk.Checkbutton(row2, text="区分大小写", variable=self._case_var,
                       command=self._on_search_change).pack(side=tk.LEFT)

        self._count_label = tk.Label(row2, text="匹配: 0 处", fg="#888888")
        self._count_label.pack(side=tk.RIGHT)

    def _bind_events(self):
        self._entry.bind("<Return>", lambda _: self._next_match())
        self._entry.bind("<Shift-Return>", lambda _: self._prev_match())
        self.bind("<Escape>", lambda _: self._on_close())
        self.bind("<Up>", lambda _: self._prev_match())
        self.bind("<Down>", lambda _: self._next_match())

    def _on_search_change(self, *_):
        """搜索内容变化时，利用 Text 控件底层 search 重新查找所有匹配"""
        keyword = self._search_var.get()
        self._matches.clear()
        self._current_idx = -1
        self._text.tag_remove("search_hl", "1.0", tk.END)

        if keyword:
            nocase = not self._case_var.get()
            kw_len = len(keyword)
            start_pos = "1.0"
            
            while True:
                # Text.search 找不到时返回空字符串
                pos = self._text.search(keyword, start_pos, stopindex=tk.END, nocase=nocase)
                if not pos:
                    break
                
                self._matches.append(pos)
                end_pos = f"{pos}+{kw_len}c"
                self._text.tag_add("search_hl", pos, end_pos)
                start_pos = end_pos  # 从当前匹配的尾部继续查找

        self._count_label.config(text=f"匹配: {len(self._matches)} 处")
        if self._matches:
            self._next_match()

    def _prev_match(self):
        """跳转到上一个匹配"""
        if not self._matches:
            return
        self._current_idx = (self._current_idx - 1) % len(self._matches)
        self._goto_match()

    def _next_match(self):
        """跳转到下一个匹配"""
        if not self._matches:
            return
        self._current_idx = (self._current_idx + 1) % len(self._matches)
        self._goto_match()

    def _goto_match(self):
        """滚动并定位到当前匹配索引处"""
        if self._current_idx < 0 or self._current_idx >= len(self._matches):
            return
        pos = self._matches[self._current_idx]
        self._text.see(pos)
        self._count_label.config(text=f"匹配: {len(self._matches)} 处 ({self._current_idx + 1}/{len(self._matches)})")

    def _on_close(self):
        self._text.tag_remove("search_hl", "1.0", tk.END)
        self.destroy()

class HighlightDialog(tk.Toplevel):
    """关键字高亮设置弹窗"""
    def __init__(self, parent, highlight_rules: list):
        super().__init__(parent)
        self.title("关键字高亮设置")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self._rules = highlight_rules.copy()
        self._result = None
        self._rule_widgets: list[dict] = []  # 存储每行的控件

        self._build_ui()
        self._center_window()

        self.wait_window(self)

    def _center_window(self):
        self.update_idletasks()
        w, h = self.winfo_width(), self.winfo_height()
        pw, ph = self.master.winfo_width(), self.master.winfo_height()
        px, py = self.master.winfo_rootx(), self.master.winfo_rooty()
        self.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

    def _build_ui(self):
        frm = tk.Frame(self, padx=10, pady=10)
        frm.pack(fill=tk.BOTH, expand=True)

        # 全选复选框
        self._all_select_var = tk.BooleanVar(value=True)
        tk.Checkbutton(frm, text="全选/取消全选", variable=self._all_select_var,
                       command=self._toggle_all).pack(anchor=tk.W, pady=(0, 4))

        # 规则列表容器（固定高度可滚动）
        list_wrap = tk.Frame(frm)
        list_wrap.pack(fill=tk.X, pady=4)

        self._list_canvas = tk.Canvas(list_wrap, height=200, highlightthickness=0)
        scrollbar = ttk.Scrollbar(list_wrap, orient=tk.VERTICAL, command=self._list_canvas.yview)
        self._list_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._list_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._list_frame = tk.Frame(self._list_canvas)
        self._list_canvas.create_window((0, 0), window=self._list_frame, anchor=tk.NW)
        self._list_frame.bind(
            "<Configure>",
            lambda e: self._list_canvas.configure(scrollregion=self._list_canvas.bbox("all"))
        )
        self._list_canvas.bind("<MouseWheel>",
            lambda e: self._list_canvas.yview_scroll(int(-e.delta / 120), "units"))

        # 加载已有规则，若无则添加一条空规则作为模板
        if not self._rules:
            self._add_rule_row("", "黄色", True)
        else:
            for keyword, color, enabled in self._rules:
                self._add_rule_row(keyword, color, enabled)

        # 新增 + 清空按钮行
        action_frm = tk.Frame(frm)
        action_frm.pack(fill=tk.X, pady=4)
        make_button(action_frm, "新增规则", command=self._add_new_rule).pack(side=tk.LEFT)
        make_button(action_frm, "清空全部", kind="danger", command=self._clear_all).pack(side=tk.LEFT, padx=(6, 0))

        # 底部按钮
        btn_frm = tk.Frame(frm)
        btn_frm.pack(fill=tk.X, pady=(10, 0))

        make_button(btn_frm, "确定", kind="primary", command=self._on_ok    ).pack(side=tk.RIGHT, padx=4)
        make_button(btn_frm, "取消", command=self._on_cancel                ).pack(side=tk.RIGHT, padx=4)

        self._update_all_select_state()

    def _make_color_swatch(self, parent, color_var: tk.StringVar) -> tk.Canvas:
        """创建颜色预览色块，随 color_var 变化自动更新"""
        swatch = tk.Canvas(parent, width=14, height=14, highlightthickness=1,
                           highlightbackground="#aaaaaa")
        rect_id = swatch.create_rectangle(1, 1, 13, 13, fill=HIGHLIGHT_COLORS.get(color_var.get(), "#888888"), outline="")

        def _update(*_):
            swatch.itemconfig(rect_id, fill=HIGHLIGHT_COLORS.get(color_var.get(), "#888888"))

        color_var.trace_add("write", _update)
        return swatch

    def _add_rule_row(self, keyword: str = "", color: str = "黄色", enabled: bool = True):
        """添加一行规则"""
        row_frm = tk.Frame(self._list_frame)
        row_frm.pack(fill=tk.X, pady=2)

        # 启用复选框
        enable_var = tk.BooleanVar(value=enabled)
        tk.Checkbutton(row_frm, variable=enable_var,
                       command=self._update_all_select_state).pack(side=tk.LEFT, padx=2)

        # 关键字输入
        kw_entry = tk.Entry(row_frm, width=15, font=FONT_DEFAULT)
        kw_entry.insert(0, keyword)
        kw_entry.pack(side=tk.LEFT, padx=2)

        # 颜色选择 + 预览色块
        color_var = tk.StringVar(value=color)
        swatch = self._make_color_swatch(row_frm, color_var)
        swatch.pack(side=tk.LEFT, padx=(4, 1))
        ttk.Combobox(row_frm, textvariable=color_var,
                     values=list(HIGHLIGHT_COLORS.keys()), width=8, state="readonly").pack(side=tk.LEFT, padx=2)
        # 删除按钮
        make_button(row_frm, "删除", kind="danger", command=lambda: self._delete_row(row_frm)).pack(side=tk.LEFT, padx=2)

        self._rule_widgets.append({"frame": row_frm, "enable_var": enable_var,
                                   "kw_entry": kw_entry, "color_var": color_var})

    def _add_new_rule(self):
        """新增一条空规则"""
        self._add_rule_row("", "黄色", True)
        self._update_all_select_state()
        self.update_idletasks()
        self._list_canvas.yview_moveto(1.0)
        self.after(10, lambda: self._list_canvas.yview_moveto(1.0))

    def _delete_row(self, row_frm: tk.Frame):
        """删除指定行"""
        self._rule_widgets = [w for w in self._rule_widgets if w["frame"] != row_frm]
        row_frm.destroy()
        self._update_all_select_state()

    def _clear_all(self):
        """清空所有规则"""
        for w in self._rule_widgets:
            w["frame"].destroy()
        self._rule_widgets.clear()
        self._update_all_select_state()

    def _toggle_all(self):
        """全选/取消全选"""
        state = self._all_select_var.get()
        for w in self._rule_widgets:
            w["enable_var"].set(state)

    def _update_all_select_state(self):
        """更新全选复选框状态"""
        if not self._rule_widgets:
            self._all_select_var.set(False)
            return
        self._all_select_var.set(all(w["enable_var"].get() for w in self._rule_widgets))

    def _on_ok(self):
        self._result = [
            (w["kw_entry"].get().strip(), w["color_var"].get(), w["enable_var"].get())
            for w in self._rule_widgets if w["kw_entry"].get().strip()
        ]
        self.destroy()

    def _on_cancel(self):
        self._result = None
        self.destroy()

    def get_result(self):
        return self._result


class QuickCommandDialog(tk.Toplevel):
    """快捷指令编辑弹窗"""
    def __init__(self, parent, name: str = "", content: str = "", is_hex: bool = False):
        super().__init__(parent)
        self.title("快捷指令" if not name else f"编辑: {name}")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self._result = None

        self._build_ui(name, content, is_hex)
        self._center_window()

        self.wait_window(self)

    def _center_window(self):
        self.update_idletasks()
        w, h = self.winfo_width(), self.winfo_height()
        pw, ph = self.master.winfo_width(), self.master.winfo_height()
        px, py = self.master.winfo_rootx(), self.master.winfo_rooty()
        self.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

    def _build_ui(self, name: str, content: str, is_hex: bool):
        frm = tk.Frame(self, padx=15, pady=10)
        frm.pack(fill=tk.BOTH, expand=True)

        # 名称
        tk.Label(frm, text="名称:").grid(row=0, column=0, sticky=tk.W, pady=4)
        self._name_entry = tk.Entry(frm, width=30)
        self._name_entry.insert(0, name)
        self._name_entry.grid(row=0, column=1, padx=(8, 0), pady=4)

        # 内容
        tk.Label(frm, text="内容:").grid(row=1, column=0, sticky=tk.W, pady=4)
        self._content_entry = tk.Entry(frm, width=30)
        self._content_entry.insert(0, content)
        self._content_entry.grid(row=1, column=1, padx=(8, 0), pady=4)

        # HEX 模式
        self._hex_var = tk.BooleanVar(value=is_hex)
        tk.Checkbutton(frm, text="HEX 模式", variable=self._hex_var).grid(
            row=2, column=0, columnspan=2, pady=8)

        # 按钮
        btn_frm = tk.Frame(frm)
        btn_frm.grid(row=3, column=0, columnspan=2, pady=(8, 0))
        tk.Button(btn_frm, text="确定", width=10, command=self._on_ok).pack(side=tk.LEFT, padx=4)
        tk.Button(btn_frm, text="取消", width=10, command=self._on_cancel).pack(side=tk.LEFT, padx=4)

    def _on_ok(self):
        name = self._name_entry.get().strip()
        content = self._content_entry.get()
        if not name:
            messagebox.showwarning("提示", "名称不能为空")
            return
        self._result = (name, content, self._hex_var.get())
        self.destroy()

    def _on_cancel(self):
        self.destroy()

    def get_result(self):
        return self._result


# ──────────────────────────────────────────────
# 日志管理
# ──────────────────────────────────────────────
class Logger:
    def __init__(self, session_name: str = ""):
        os.makedirs(LOG_DIR, exist_ok=True)
        ts = datetime.datetime.now().strftime("serial_%Y%m%d_%H%M%S")
        suffix = f"_{session_name}" if session_name else ""
        fname = f"{ts}{suffix}.log"
        self._path = os.path.join(LOG_DIR, fname)
        self._fh = open(self._path, "w", encoding="utf-8", errors="replace", buffering=1)

    def write(self, ts: str, line: str):
        self._fh.write(f"[{ts}] {line}\n")
        self._fh.flush()

    def snapshot(self, dest_path: str):
        self._fh.flush()
        with open(self._path, "r", encoding="utf-8", errors="replace") as src, \
             open(dest_path,   "w", encoding="utf-8",  errors="replace") as dst:
            dst.write(src.read())

    def close(self):
        self._fh.close()

    @property
    def path(self):
        return self._path


# ──────────────────────────────────────────────
# 会话（每个标签页一个独立串口会话）
# ──────────────────────────────────────────────
class SerialSession:
    """单个串口会话，包含完整的 UI 和串口状态，作为 Notebook 的一个标签页"""

    def __init__(self, parent_app, notebook: ttk.Notebook, config: dict):
        self._parent_app = parent_app
        self._notebook = notebook
        self._name = config.get("name", "会话1")

        # 主 Frame，添加到 Notebook
        self.frame = tk.Frame(notebook)
        notebook.add(self.frame, text=self._name)

        # 串口状态
        self._serial:   serial.Serial | None = None
        self._rlock     = threading.RLock()
        self._rx_queue: queue.Queue          = queue.Queue()
        self._read_thread: threading.Thread | None = None
        self._stop_evt  = threading.Event()

        self._assembler: PacketAssembler | None = None
        self._logger:    Logger | None          = None

        # 发送历史
        self._history:  list[str] = config.get("send_history", [])
        self._hist_idx: int       = -1

        # 定时发送
        self._timer_id: str | None = None

        # 收发字节统计
        self._rx_bytes: int = 0
        self._tx_bytes: int = 0

        # 过滤关键字
        self._filter_var = tk.StringVar()
        self._filter_var.trace_add("write", self._on_filter_change)
        self._all_lines: list[tuple[str, str]] = []

        # 高亮规则列表 [(keyword, color_name, enabled), ...]
        self._highlight_rules: list[tuple[str, str, bool]] = [
            (r[0], r[1], r[2]) for r in config.get("highlight_rules", [])
        ]

        # 配置加载后填入，供 _refresh_ports 使用
        self._preferred_port: str = config.get("port", "")

        # 自动日志（需要在 _build_toolbar 之前声明）
        self._auto_log_var = tk.BooleanVar(value=config.get("auto_log", True))

        self._build_toolbar()
        self._build_display_panel()
        self._build_send_panel()
        self._build_statusbar()

        # 应用配置到控件
        self._baud_var.set(config.get("baud", "115200"))
        self._data_var.set(config.get("data_bits", "8"))
        self._stop_var.set(config.get("stop_bits", "1"))
        self._parity_var.set(config.get("parity", "None"))
        self._encoding_var.set(config.get("encoding", "UTF-8"))

        self._refresh_ports()
        self._refresh_quick_buttons()
        self._poll_queue()

    # ──────────────────────────────────────────
    # 属性
    # ──────────────────────────────────────────
    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, value: str):
        self._name = value
        idx = self._notebook.index(self.frame)
        self._notebook.tab(idx, text=value)

    def get_config(self) -> dict:
        """导出当前会话配置"""
        return {
            "name":            self._name,
            "port":            self._extract_device(self._port_var.get()),
            "baud":            self._baud_var.get(),
            "data_bits":       self._data_var.get(),
            "stop_bits":       self._stop_var.get(),
            "parity":          self._parity_var.get(),
            "encoding":        self._encoding_var.get(),
            "auto_log":        self._auto_log_var.get(),
            "send_history":    self._history,
            "highlight_rules": [list(r) for r in self._highlight_rules],
        }

    def is_connected(self) -> bool:
        return self._serial is not None and self._serial.is_open

    def close(self):
        """关闭会话，释放串口和日志资源"""
        self._disconnect()

    # ──────────────────────────────────────────
    # UI 构建
    # ──────────────────────────────────────────
    def _build_toolbar(self):
        bar = tk.Frame(self.frame, bd=1, relief=tk.RAISED)
        bar.pack(side=tk.TOP, fill=tk.X)

        # ── 左侧：刷新端口 + 串口配置 + 连接 ──
        make_button(bar, "刷新端口",
                    command=self._refresh_ports).pack(side=tk.LEFT, padx=(4, 2), pady=2)

        self._port_var     = tk.StringVar()
        self._baud_var     = tk.StringVar(value="115200")
        self._data_var     = tk.StringVar(value="8")
        self._stop_var     = tk.StringVar(value="1")
        self._parity_var   = tk.StringVar(value="None")
        self._encoding_var = tk.StringVar(value="UTF-8")

        # 工具栏直接显示的常用项：端口 / 波特率 / 编码
        primary_combos = [
            ("端口",   self._port_var,     [],                            23),
            ("波特率", self._baud_var,     [str(b) for b in BAUD_RATES],  10),
            ("编码",   self._encoding_var, ENCODINGS,                     10),
        ]
        # 弹窗里的高级项：数据位 / 停止位 / 校验位
        self._advanced_combos = [
            ("数据位", self._data_var,   [str(d) for d in DATA_BITS],   10),
            ("停止位", self._stop_var,   list(STOP_BITS_MAP.keys()),    10),
            ("校验位", self._parity_var, list(PARITY_MAP.keys()),       10),
        ]

        self._config_widgets: list[ttk.Combobox] = []

        for lbl, var, vals, w in primary_combos:
            tk.Label(bar, text=lbl, font=FONT_DEFAULT).pack(side=tk.LEFT, padx=(6, 1), pady=2)
            cb = ttk.Combobox(bar, textvariable=var, values=vals, width=w, state="readonly")
            cb.pack(side=tk.LEFT, padx=(0, 2), pady=2)
            self._config_widgets.append(cb)

        # "更多…" 打开高级设置弹窗（数据位/停止位/校验位）
        make_button(bar, "更多…",
                    command=self._open_advanced_dialog).pack(side=tk.LEFT, padx=(4, 2), pady=2)

        self._port_combo = self._config_widgets[0]
        self._encoding_var.trace_add("write", self._on_encoding_change)

        self._btn_connect = make_button(bar, "连接", kind="success",
                        font=FONT_DEFAULT_BOLD,
                        command=self._toggle_connect)
        self._btn_connect.pack(side=tk.LEFT, padx=(6, 4), pady=2)

        # ── 右侧：自动滚动 + 自动保存日志 + 操作按钮 ──
        self._autoscroll = tk.BooleanVar(value=True)
        tk.Checkbutton(bar, text="自动滚动", font=FONT_DEFAULT,
                       variable=self._autoscroll).pack(side=tk.RIGHT, padx=6)

        tk.Checkbutton(bar, text="自动保存日志", font=FONT_DEFAULT,
                       variable=self._auto_log_var).pack(side=tk.RIGHT, padx=6)

        # 操作按钮（side=tk.RIGHT 先 pack 者居右，视觉顺序：清空显示|保存窗口日志|关键字高亮|查找|过滤）
        self._btn_filter = make_button(bar, "过滤", command=self._open_filter_dialog)
        self._btn_filter.pack(side=tk.RIGHT, padx=2, pady=2)
        for txt, cmd in [
            ("查找",         self._open_search_dialog),
            ("关键字高亮",   self._open_highlight_dialog),
            ("保存窗口日志", self._manual_snapshot),
            ("清空显示",     self._clear_display),
        ]:
            make_button(bar, txt, command=cmd).pack(side=tk.RIGHT, padx=2, pady=2)

    def _build_display_panel(self):
        frm = tk.Frame(self.frame)
        frm.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=6, pady=4)

        self._txt = scrolledtext.ScrolledText(
            frm, state=tk.DISABLED, font=FONT_MONO,
            bg="#1e1e1e", fg="#d4d4d4", insertbackground="white", wrap=tk.WORD
        )
        self._txt.pack(fill=tk.BOTH, expand=True)
        self._txt.tag_config("ts",        foreground="#569cd6")
        self._txt.tag_config("match",     background="#3a3a00", foreground="#ffff88")
        self._txt.tag_config("tx",        foreground="#4ec994")
        self._txt.tag_config("warning",   foreground="#f44747")
        self._txt.tag_config("search_hl", background="#ffff88", foreground="#1e1e1e")
        self._txt.tag_config("hidden",    elide=True)

        # 高亮颜色 tag（用户规则：背景色）
        for color_name, color_hex in HIGHLIGHT_COLORS.items():
            self._txt.tag_config(f"hl_{color_name}", background=color_hex, foreground="#1e1e1e")

        # 内置规则 tag（字体颜色，与用户规则视觉区分）
        for color_name, color_hex in HIGHLIGHT_COLORS.items():
            self._txt.tag_config(f"hl_builtin_{color_name}", foreground=color_hex)

        # 绑定滚轮事件到 Text 控件，上滚时停止自动滚动
        self._txt.bind("<MouseWheel>", self._on_mouse_wheel, add="+")
        self._txt.vbar.bind("<MouseWheel>", self._on_mouse_wheel, add="+")

    def _build_send_panel(self):
        frm = tk.LabelFrame(self.frame, text="发送 Send", padx=6, pady=4)
        frm.pack(side=tk.BOTTOM, fill=tk.X, padx=6, pady=(0, 2))

        # 第一行：输入框 + 发送按钮
        row1 = tk.Frame(frm)
        row1.pack(fill=tk.X)

        self._send_entry = tk.Text(row1, font=FONT_MONO, height=3, wrap=tk.CHAR, bg="#ffffff")
        self._send_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._send_entry.bind("<Control-Return>", self._on_ctrl_enter)
        self._send_entry.bind("<Control-Up>", self._history_up)
        self._send_entry.bind("<Control-Down>", self._history_down)
        self._send_entry.bind("<KeyRelease>", self._on_send_input_change)

        self._btn_send = make_button(row1, "发送 Send", kind="primary",
                         font=FONT_DEFAULT_BOLD,
                         command=self._send_once, state=tk.DISABLED)
        self._btn_send.pack(side=tk.LEFT, padx=4)

        # 第二行：选项
        row2 = tk.Frame(frm)
        row2.pack(fill=tk.X, pady=(3, 0))

        self._hex_mode = tk.BooleanVar(value=False)
        self._hex_mode.trace_add("write", self._on_hex_mode_change)
        tk.Checkbutton(row2, text="HEX 模式", font=FONT_DEFAULT,
                       variable=self._hex_mode).pack(side=tk.LEFT)

        self._escape_mode = tk.BooleanVar(value=True)
        self._escape_checkbox = tk.Checkbutton(row2, text="转义 \\r\\n",
                                               font=FONT_DEFAULT,
                                               variable=self._escape_mode)
        self._escape_checkbox.pack(side=tk.LEFT)

        # 定时发送
        tk.Label(row2, text="  定时(ms):", font=FONT_DEFAULT).pack(side=tk.LEFT, padx=(12,2))
        self._timer_entry = tk.Entry(row2, width=6, font=FONT_DEFAULT)
        self._timer_entry.insert(0, "1000")
        self._timer_entry.pack(side=tk.LEFT)

        self._btn_timer = make_button(row2, "开始定时",
                                      command=self._toggle_timer, state=tk.DISABLED)
        self._btn_timer.pack(side=tk.LEFT, padx=4)

        # 快捷指令区域（横向滚动）+ 固定 "+" 按钮
        # 右侧固定 "+" 先 pack，确保窗口收缩时优先保留它
        add_btn = make_button(row2, "+", command=self._add_quick_command)
        add_btn.pack(side=tk.RIGHT, padx=(2, 0))

        quick_wrap = tk.Frame(row2, height=26)
        quick_wrap.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))
        quick_wrap.pack_propagate(False)

        self._quick_canvas = tk.Canvas(quick_wrap, height=26,
                                       highlightthickness=0, bd=0)
        self._quick_canvas.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        self._quick_frame = tk.Frame(self._quick_canvas)
        self._quick_window = self._quick_canvas.create_window(
            (0, 0), window=self._quick_frame, anchor=tk.NW)

        # 内容尺寸变化时刷新滚动范围
        self._quick_frame.bind(
            "<Configure>",
            lambda e: self._quick_canvas.configure(scrollregion=self._quick_canvas.bbox("all")))

        # 普通滚轮 → 横向滚动；区域内右键空白 → 新建指令
        for w in (self._quick_canvas, self._quick_frame):
            w.bind("<MouseWheel>", self._on_quick_wheel)
            w.bind("<Button-3>", self._on_quick_blank_right_click)

    def _build_statusbar(self):
        bar_frame = tk.Frame(self.frame, relief=tk.SUNKEN, bd=1)
        bar_frame.pack(side=tk.BOTTOM, fill=tk.X)

        self._status_var = tk.StringVar(value="● 未连接  Not connected")
        self._status_bar = tk.Label(bar_frame, textvariable=self._status_var,
                                    anchor=tk.W, font=FONT_DEFAULT, fg="#888888", padx=6)
        self._status_bar.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._tx_var = tk.StringVar(value="")
        self._rx_var = tk.StringVar(value="")
        tk.Label(bar_frame, textvariable=self._tx_var, font=FONT_DEFAULT, fg="#4ec994", padx=8).pack(side=tk.RIGHT)
        tk.Label(bar_frame, textvariable=self._rx_var, font=FONT_DEFAULT, fg="#569cd6", padx=8).pack(side=tk.RIGHT)

    # ──────────────────────────────────────────
    # 端口管理
    # ──────────────────────────────────────────
    def _refresh_ports(self):
        ports_info = serial.tools.list_ports.comports()
        display_list = []
        for p in ports_info:
            desc = (p.description or "").strip()
            tail = f"({p.device})"
            if desc.endswith(tail):
                desc = desc[:-len(tail)].strip()
            if desc and desc.lower() != "n/a":
                display_list.append(f"{p.device} - {desc}")
            else:
                display_list.append(p.device)

        self._port_combo["values"] = display_list

        preferred = self._preferred_port or self._extract_device(self._port_var.get())
        match = next((d for d in display_list if self._extract_device(d) == preferred), None)
        if match:
            self._port_var.set(match)
        elif display_list:
            self._port_var.set(display_list[0])
        else:
            self._port_var.set("")

    @staticmethod
    def _extract_device(display: str) -> str:
        """从 'COM3 - USB-SERIAL CH340' 中提取 'COM3'"""
        return display.split(" - ", 1)[0].strip() if display else ""

    def _toggle_connect(self):
        if self._serial and self._serial.is_open:
            self._disconnect()
        else:
            self._connect()

    def _connect(self):
        port   = self._extract_device(self._port_var.get())
        baud   = int(self._baud_var.get())
        data   = int(self._data_var.get())
        stop   = STOP_BITS_MAP[self._stop_var.get()]
        parity = PARITY_MAP[self._parity_var.get()]
        enc    = self._encoding_var.get()

        if not port:
            messagebox.showwarning("提示", "请先选择端口 Please select a port.")
            return

        try:
            with self._rlock:
                self._serial = serial.Serial(
                    port=port, baudrate=baud,
                    bytesize=data, stopbits=stop, parity=parity,
                    timeout=0.01
                )
            self._assembler = PacketAssembler(encoding=enc)
            self._logger = Logger(session_name=self._name) if self._auto_log_var.get() else None
            self._rx_bytes = 0
            self._tx_bytes = 0
            self._stop_evt.clear()
            self._read_thread = threading.Thread(target=self._read_loop, daemon=True)
            self._read_thread.start()

            self._set_status(f"● 已连接 {port} @ {baud}", "#4CAF50")
            restyle_button(self._btn_connect, "danger")
            self._btn_connect.config(text="断开")
            self._btn_send.config(state=tk.NORMAL)
            self._btn_timer.config(state=tk.NORMAL)
            for w in self._config_widgets:
                w.config(state=tk.DISABLED)

            self._append_sys(f"[SYS] 连接成功 {port} {baud},{data},{self._stop_var.get()},{self._parity_var.get()} {enc}\n")
            if self._logger:
                self._append_sys(f"[SYS] 日志路径: {self._logger.path}\n")
            else:
                self._append_sys("[SYS] 自动日志已关闭\n")

        except serial.SerialException as e:
            messagebox.showerror("连接失败", str(e))

    def _disconnect(self):
        self._stop_evt.set()
        self._stop_timer()
        if self._read_thread:
            self._read_thread.join(timeout=1.5)
        with self._rlock:
            if self._serial and self._serial.is_open:
                self._serial.close()
            self._serial = None

        # 把队列里积压的数据写入日志后清空，避免断开后继续渲染
        while not self._rx_queue.empty():
            try:
                kind, payload = self._rx_queue.get_nowait()
                if kind == "rx" and self._logger:
                    ts, text = payload
                    self._logger.write(ts, text)
            except queue.Empty:
                break

        if self._logger:
            self._logger.close()
            self._logger = None

        self._set_status("● 未连接  Not connected", "#888888")
        restyle_button(self._btn_connect, "success")
        self._btn_connect.config(text="连接")
        self._btn_send.config(state=tk.DISABLED)
        self._btn_timer.config(state=tk.DISABLED)
        for w in self._config_widgets:
            w.config(state="readonly")
        self._append_sys("[SYS] 已断开连接\n")

    # ──────────────────────────────────────────
    # 读取后台线程
    # ──────────────────────────────────────────
    def _read_loop(self):
        while not self._stop_evt.is_set():
            try:
                t0 = time.monotonic()
                with self._rlock:
                    if not self._serial or not self._serial.is_open:
                        break
                    waiting = self._serial.in_waiting
                    data = self._serial.read(waiting or 1)
                dt = (time.monotonic() - t0) * 1000
                if dt > 20:
                    _dbg.debug(f"read slow: {dt:.1f}ms, in_waiting={waiting}, got={len(data)} bytes")

                if data:
                    self._rx_bytes += len(data)
                    for item in self._assembler.feed(data):
                        self._rx_queue.put(("rx", item))

                # 超时检测
                for item in self._assembler.poll_timeout():
                    self._rx_queue.put(("rx", item))

            except serial.SerialException as e:
                self._rx_queue.put(("err", str(e)))
                break
            except Exception as e:
                self._rx_queue.put(("err", str(e)))
                break

    # ──────────────────────────────────────────
    # 主线程队列轮询
    # ──────────────────────────────────────────
    def _poll_queue(self):
        try:
            qsize = self._rx_queue.qsize()
            if qsize > 20:
                _dbg.debug(f"poll_queue backlog: {qsize} items pending")
            count = 0
            t0 = time.monotonic()
            deadline = t0 + 0.015  # 每帧最多处理 15ms，避免 UI 冻结
            while time.monotonic() < deadline:
                kind, payload = self._rx_queue.get_nowait()
                if kind == "rx":
                    self._store_and_display(*payload)
                elif kind == "err":
                    self._on_serial_error(payload)
                count += 1
            if count > 0:
                dt = (time.monotonic() - t0) * 1000
                if dt > 15:
                    _dbg.debug(f"poll_queue slow: consumed {count} items in {dt:.1f}ms")
        except queue.Empty:
            pass
        if hasattr(self, "_rx_var"):
            self._rx_var.set(f"RX: {_fmt_bytes(self._rx_bytes)}")
            self._tx_var.set(f"TX: {_fmt_bytes(self._tx_bytes)}")
        self.frame.after(20, self._poll_queue)

    # ──────────────────────────────────────────
    # 显示 & 过滤
    # ──────────────────────────────────────────
    def _store_and_display(self, ts: str, text: str):
        self._all_lines.append((ts, text))
        self._append_rx(ts, text)
        if self._logger:
            self._logger.write(ts, text)

        # 内存与界面熔断机制：超出时一次性裁剪十分之一
        if len(self._all_lines) > DISPLAY_MAX_LINES:
            cut_size = DISPLAY_MAX_LINES // 10
            del self._all_lines[:cut_size]

            self._txt.config(state=tk.NORMAL)
            self._txt.delete("1.0", f"{cut_size + 1}.0")
            self._txt.config(state=tk.DISABLED)

    def _append_rx(self, ts: str, text: str):
        self._txt.config(state=tk.NORMAL)
        start_pos = self._txt.index("end-1c")

        self._txt.insert(tk.END, f"[{ts}] ", "ts")

        # 构建高亮区间列表: [(start, end, tag), ...]
        highlights = []

        # 过滤关键字高亮（优先级最高）
        filter_expr = self._filter_var.get()
        filter_groups = self._parse_filter(filter_expr)
        if filter_groups:
            lo = text.lower()
            for and_terms in filter_groups:
                for kw in and_terms:
                    pos = 0
                    while (idx := lo.find(kw, pos)) != -1:
                        highlights.append((idx, idx + len(kw), "match"))
                        pos = idx + len(kw)

        # 用户高亮规则
        for rule_kw, color_name, enabled in self._highlight_rules:
            if not enabled:
                continue
            lo, rkl = text.lower(), rule_kw.lower()
            pos = 0
            while (idx := lo.find(rkl, pos)) != -1:
                if not any(not (idx + len(rule_kw) <= s or idx >= e) for s, e, _ in highlights):
                    highlights.append((idx, idx + len(rule_kw), f"hl_{color_name}"))
                pos = idx + len(rule_kw)

        # 内置高亮规则（大小写不敏感，单词边界匹配，优先级最低）
        for pat, color_name, enabled in _BUILTIN_PATTERNS:
            if not enabled:
                continue
            for m in pat.finditer(text):
                idx, end = m.start(), m.end()
                if not any(not (end <= s or idx >= e) for s, e, _ in highlights):
                    highlights.append((idx, end, f"hl_builtin_{color_name}"))

        # 按起始位置排序
        highlights.sort(key=lambda x: x[0])

        # 插入文本内容
        pos = 0
        for start, end, tag in highlights:
            if start > pos:
                self._txt.insert(tk.END, text[pos:start])
            self._txt.insert(tk.END, text[start:end], tag)
            pos = end
        if pos < len(text):
            self._txt.insert(tk.END, text[pos:])

        self._txt.insert(tk.END, "\n")
        end_pos = self._txt.index("end-1c")

        matched = self._line_matches_filter(text, filter_groups)
        if not matched:
            self._txt.tag_add("hidden", start_pos, end_pos)

        self._txt.config(state=tk.DISABLED)
        if self._autoscroll.get() and matched:
            self._txt.see(tk.END)

    def _append_sys(self, msg: str, tag="ts"):
        self._txt.config(state=tk.NORMAL)
        start_pos = self._txt.index("end-1c")
        self._txt.insert(tk.END, msg, tag)
        end_pos = self._txt.index("end-1c")

        filter_groups = self._parse_filter(self._filter_var.get())
        matched = self._line_matches_filter(msg, filter_groups)
        if not matched:
            self._txt.tag_add("hidden", start_pos, end_pos)

        self._txt.config(state=tk.DISABLED)
        if self._autoscroll.get() and matched:
            self._txt.see(tk.END)

    @staticmethod
    def _parse_filter(expr: str) -> list[list[str]]:
        """解析过滤表达式为 OR 组列表，每组为 AND 词列表。
        'a&b|c' -> [['a', 'b'], ['c']]
        空串或全空白 -> []
        """
        if not expr.strip():
            return []
        groups = []
        for or_part in expr.split("|"):
            and_terms = [t.strip().lower() for t in or_part.split("&") if t.strip()]
            if and_terms:
                groups.append(and_terms)
        return groups

    @staticmethod
    def _line_matches_filter(text: str, groups: list[list[str]]) -> bool:
        """text 是否匹配过滤表达式（OR 组，每组内 AND）。groups 为空时返回 True。"""
        if not groups:
            return True
        lo = text.lower()
        return any(all(kw in lo for kw in and_terms) for and_terms in groups)

    def _on_filter_change(self, *_):
        self._rebuild_display()

    def _open_highlight_dialog(self):
        dialog = HighlightDialog(self._parent_app, self._highlight_rules)
        result = dialog.get_result()
        if result is not None:
            self._highlight_rules = result
            self._rebuild_display()

    def _open_filter_dialog(self):
        dlg = tk.Toplevel(self._parent_app)
        dlg.title("过滤")
        dlg.resizable(False, False)
        dlg.transient(self._parent_app)
        dlg.grab_set()

        frm = tk.Frame(dlg, padx=14, pady=10)
        frm.pack(fill=tk.BOTH, expand=True)

        tk.Label(frm, text="多关键词：& 表示与，| 表示或，不区分大小写",
                 font=FONT_DEFAULT, fg="#888888").pack(anchor=tk.W, pady=(0, 6))

        entry = tk.Entry(frm, font=FONT_MONO, width=36)
        entry.insert(0, self._filter_var.get())
        entry.pack(fill=tk.X)
        entry.focus_set()
        entry.select_range(0, tk.END)

        result_holder = [None]

        def _confirm():
            result_holder[0] = entry.get()
            dlg.destroy()

        btn_row = tk.Frame(frm)
        btn_row.pack(pady=(10, 0))
        make_button(btn_row, "确定", kind="primary", command=_confirm).pack(side=tk.LEFT, padx=4)
        make_button(btn_row, "取消", command=dlg.destroy).pack(side=tk.LEFT, padx=4)

        entry.bind("<Return>", lambda e: _confirm())
        entry.bind("<Escape>", lambda e: dlg.destroy())

        dlg.update_idletasks()
        w, h = dlg.winfo_width(), dlg.winfo_height()
        pw, ph = self._parent_app.winfo_width(), self._parent_app.winfo_height()
        px, py = self._parent_app.winfo_rootx(), self._parent_app.winfo_rooty()
        dlg.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

        dlg.wait_window()

        if result_holder[0] is None:
            return
        self._filter_var.set(result_holder[0].strip())
        if result_holder[0].strip():
            self._btn_filter.config(bg="#ffff88", fg="#1F2328")
            self._btn_filter._base_bg = "#ffff88"
            self._btn_filter._hover_bg = "#e6e600"
        else:
            restyle_button(self._btn_filter, "default")


    def _rebuild_display(self):
        """仅在高亮颜色规则改变等罕见操作时全量重建"""
        self._txt.config(state=tk.NORMAL)
        self._txt.delete("1.0", tk.END)
        self._txt.config(state=tk.DISABLED)

        was_scrolling = self._autoscroll.get()
        self._autoscroll.set(False)
        for ts, text in self._all_lines:
            self._append_rx(ts, text)
        self._autoscroll.set(was_scrolling)

    def _open_search_dialog(self):
        SearchDialog(self._parent_app, self._txt)

    def _open_advanced_dialog(self):
        """打开高级串口设置弹窗：数据位 / 停止位 / 校验位"""
        connected = self.is_connected()
        dlg = tk.Toplevel(self._parent_app)
        dlg.title("高级串口设置")
        dlg.resizable(False, False)
        dlg.transient(self._parent_app)
        dlg.grab_set()

        frm = tk.Frame(dlg, padx=16, pady=12)
        frm.pack(fill=tk.BOTH, expand=True)

        state = tk.DISABLED if connected else "readonly"
        for row, (lbl, var, vals, w) in enumerate(self._advanced_combos):
            tk.Label(frm, text=lbl, font=FONT_DEFAULT).grid(
                row=row, column=0, sticky=tk.W, padx=(0, 8), pady=4)
            ttk.Combobox(frm, textvariable=var, values=vals, width=w,
                         state=state).grid(row=row, column=1, pady=4)

        if connected:
            tk.Label(frm, text="已连接，断开后才能修改",
                     font=FONT_DEFAULT, fg="#888888").grid(
                row=len(self._advanced_combos), column=0, columnspan=2, pady=(8, 0))

        make_button(frm, "关闭",
                    command=dlg.destroy).grid(
            row=len(self._advanced_combos) + 1, column=0, columnspan=2, pady=(12, 0))

        # 居中
        dlg.update_idletasks()
        w, h = dlg.winfo_width(), dlg.winfo_height()
        pw, ph = self._parent_app.winfo_width(), self._parent_app.winfo_height()
        px, py = self._parent_app.winfo_rootx(), self._parent_app.winfo_rooty()
        dlg.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

    def _on_mouse_wheel(self, event):
        if event.delta > 0:
            self._autoscroll.set(False)
        else:
            self.frame.after(50, self._check_scroll_bottom)

    def _check_scroll_bottom(self):
        if self._txt.yview()[1] >= 0.99:
            self._autoscroll.set(True)

    def _clear_display(self):
        self._all_lines.clear()
        self._txt.config(state=tk.NORMAL)
        self._txt.delete("1.0", tk.END)
        self._txt.config(state=tk.DISABLED)

    # ──────────────────────────────────────────
    # 发送
    # ──────────────────────────────────────────
    def _on_hex_mode_change(self, *_):
        """HEX 模式切换时联动禁用转义选项"""
        if self._hex_mode.get():
            self._escape_mode.set(False)
            self._escape_checkbox.config(state=tk.DISABLED)
        else:
            self._escape_checkbox.config(state=tk.NORMAL)
        self._on_send_input_change()  # 切换模式时重新校验

    def _validate_hex(self, text: str) -> bool:
        """校验 HEX 输入是否合法"""
        try:
            cleaned = text.replace(" ", "").replace(",", "").replace("0x", "").replace("0X", "")
            if cleaned:
                bytes.fromhex(cleaned)
            return True
        except ValueError:
            return False

    def _on_send_input_change(self, *_):
        """实时校验输入（HEX 模式下变色提示）"""
        if self._hex_mode.get():
            text = self._send_entry.get("1.0", tk.END).strip()
            if text and not self._validate_hex(text):
                self._send_entry.config(bg="#ffe0e0")  # 淡红色提示
            else:
                self._send_entry.config(bg="#ffffff")
        else:
            self._send_entry.config(bg="#ffffff")

    def _on_ctrl_enter(self, event):
        """Ctrl+Enter 发送并阻止换行"""
        self._send_once()
        return "break"  # 阻止默认换行行为

    def _send_once(self):
        # Text 控件末尾总会自动添加一个换行，去掉它，保留用户输入的其他空白
        raw = self._send_entry.get("1.0", tk.END)
        if raw.endswith("\n"):
            raw = raw[:-1]

        # 内容为空不发送
        if raw == "":
            return
        self._add_history(raw)

        enc = self._encoding_var.get()
        original_raw = raw  # 保存原始输入用于显示

        try:
            if self._hex_mode.get():
                data = bytes.fromhex(raw.replace(" ", ""))
            else:
                # 勾选转义时，将 \r\n 转义为实际换行符
                if self._escape_mode.get():
                    raw = raw.replace("\\r", "\r").replace("\\n", "\n")
                data = raw.encode(enc, errors="replace")

            with self._rlock:
                if self._serial and self._serial.is_open:
                    self._serial.write(data)
                    self._tx_bytes += len(data)

            ts = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            # 显示时将换行符转义，避免日志格式混乱
            display_raw = original_raw.replace("\r", "\\r").replace("\n", "\\n")
            self._append_sys(f"[{ts}] TX> {display_raw}  ({data.hex(' ').upper()})\n", "tx")
            if self._logger:
                self._logger.write(ts, f"TX> {display_raw}")
            # 发送成功视觉反馈：按钮短暂闪绿
            self._btn_send.config(bg=BTN_STYLES["success"][0])
            self.frame.after(150, lambda: self._btn_send.config(bg=self._btn_send._base_bg))

        except (ValueError, serial.SerialException) as e:
            self._append_sys(f"[ERR] 发送失败: {e}\n", "warning")

    def _toggle_timer(self):
        if self._timer_id:
            self._stop_timer()
        else:
            self._start_timer()

    def _start_timer(self):
        try:
            interval = int(self._timer_entry.get())
        except ValueError:
            messagebox.showwarning("提示", "定时间隔须为整数 ms")
            return
        self._btn_timer.config(text="停止定时")
        restyle_button(self._btn_timer, "danger")
        self._send_entry.config(state=tk.DISABLED)
        self._btn_send.config(state=tk.DISABLED)
        self._schedule_timer(interval)

    def _schedule_timer(self, interval: int):
        self._send_once()
        self._timer_id = self.frame.after(interval, lambda: self._schedule_timer(interval))

    def _stop_timer(self):
        if self._timer_id:
            self.frame.after_cancel(self._timer_id)
            self._timer_id = None
        self._btn_timer.config(text="开始定时")
        restyle_button(self._btn_timer, "default")
        self._send_entry.config(state=tk.NORMAL)
        self._btn_send.config(state=tk.NORMAL)

    # ──────────────────────────────────────────
    # 发送历史
    # ──────────────────────────────────────────
    def _add_history(self, cmd: str):
        if cmd in self._history:
            self._history.remove(cmd)
        self._history.insert(0, cmd)
        if len(self._history) > HISTORY_MAX:
            self._history.pop()
        self._hist_idx = -1

    def _history_up(self, _event):
        if not self._history:
            return
        self._hist_idx = min(self._hist_idx + 1, len(self._history) - 1)
        self._send_entry.delete("1.0", tk.END)
        self._send_entry.insert("1.0", self._history[self._hist_idx])

    def _history_down(self, _event):
        if self._hist_idx <= 0:
            self._hist_idx = -1
            self._send_entry.delete("1.0", tk.END)
            return
        self._hist_idx -= 1
        self._send_entry.delete("1.0", tk.END)
        self._send_entry.insert("1.0", self._history[self._hist_idx])

    # ──────────────────────────────────────────
    # 快捷指令
    # ──────────────────────────────────────────
    def _refresh_quick_buttons(self):
        """刷新快捷指令按钮（横向平铺）"""
        for w in self._quick_frame.winfo_children():
            w.destroy()

        for i, (name, content, is_hex) in enumerate(self._parent_app.quick_commands):
            btn = make_button(self._quick_frame, name, height=1,
                              command=lambda c=content, h=is_hex: self._quick_send(c, h))
            btn.pack(side=tk.LEFT, padx=2)
            btn.bind("<Button-3>", lambda e, idx=i: self._edit_quick_command(idx))
            btn.bind("<MouseWheel>", self._on_quick_wheel)

        # 触发 <Configure> 让 canvas 更新 scrollregion
        self._quick_frame.update_idletasks()
        self._quick_canvas.configure(scrollregion=self._quick_canvas.bbox("all"))

    def _on_quick_wheel(self, event):
        """快捷指令区域的鼠标滚轮 → 横向滚动"""
        # Windows: event.delta 为 ±120 的倍数；向上滚 = 正 = 向左滚
        self._quick_canvas.xview_scroll(int(-event.delta / 120), "units")
        return "break"

    def _on_quick_blank_right_click(self, event):
        """空白处右键 → 新建指令"""
        self._add_quick_command()
        return "break"

    def _quick_send(self, content: str, is_hex: bool):
        """快捷指令发送"""
        if not self._serial or not self._serial.is_open:
            return
        self._send_entry.delete("1.0", tk.END)
        self._send_entry.insert("1.0", content)
        self._hex_mode.set(is_hex)
        self._send_once()

    def _add_quick_command(self):
        """添加快捷指令"""
        dialog = QuickCommandDialog(self._parent_app)
        result = dialog.get_result()
        if result:
            self._parent_app.add_quick_command(result)

    def _edit_quick_command(self, idx: int):
        """编辑/删除快捷指令"""
        name, content, is_hex = self._parent_app.quick_commands[idx]
        menu = tk.Menu(self._parent_app, tearoff=0)
        menu.add_command(label=f"编辑: {name}", command=lambda: self._do_edit_quick(idx))
        menu.add_command(label="删除", command=lambda: self._do_delete_quick(idx))
        menu.tk_popup(self._parent_app.winfo_pointerx(), self._parent_app.winfo_pointery())

    def _do_edit_quick(self, idx: int):
        """执行编辑"""
        name, content, is_hex = self._parent_app.quick_commands[idx]
        dialog = QuickCommandDialog(self._parent_app, name, content, is_hex)
        result = dialog.get_result()
        if result:
            self._parent_app.edit_quick_command(idx, result)

    def _do_delete_quick(self, idx: int):
        """执行删除"""
        self._parent_app.delete_quick_command(idx)

    # ──────────────────────────────────────────
    # 编码切换
    # ──────────────────────────────────────────
    def _on_encoding_change(self, *_):
        if self._assembler:
            self._assembler.encoding = self._encoding_var.get()

    # ──────────────────────────────────────────
    # 热插拔 / 异常
    # ──────────────────────────────────────────
    def _on_serial_error(self, msg: str):
        self._append_sys(f"[ERR] 串口异常: {msg}\n", "warning")
        self._set_status(f"⚠ 串口异常  Serial Error: {msg}", "#f44747")
        self._btn_send.config(state=tk.DISABLED)
        self._btn_timer.config(state=tk.DISABLED)
        self._stop_timer()
        with self._rlock:
            if self._serial:
                try:
                    self._serial.close()
                except Exception:
                    pass
            self._serial = None
        self._btn_connect.config(text="连接")
        restyle_button(self._btn_connect, "success")
        for w in self._config_widgets:
            w.config(state="readonly")

    # ──────────────────────────────────────────
    # 日志快照
    # ──────────────────────────────────────────
    def _manual_snapshot(self):
        content = self._txt.get("1.0", tk.END)
        if not content.strip():
            messagebox.showinfo("提示", "暂无日志可保存。")
            return

        dest = filedialog.asksaveasfilename(
            parent=self._parent_app,
            defaultextension=".log",
            filetypes=[("Log files", "*.log"), ("All files", "*.*")],
            initialfile=f"snapshot_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        )
        if dest:
            try:
                with open(dest, "w", encoding="utf-8", errors="replace") as f:
                    f.write(content)
                messagebox.showinfo("快照完成", f"已保存至:\n{dest}")
            except Exception as e:
                messagebox.showerror("保存失败", f"无法保存文件:\n{e}")

    # ──────────────────────────────────────────
    # 状态栏
    # ──────────────────────────────────────────
    def _set_status(self, text: str, color: str = "#888888"):
        self._status_var.set(text)
        self._status_bar.config(fg=color)


# ──────────────────────────────────────────────
# 主窗口（Notebook 管理器）
# ──────────────────────────────────────────────
class SerialMonitorApp(tk.Tk):
    def __init__(self):
        super().__init__()
        _init_fonts()
        self.title("DSerial 串口监视器")
        self.minsize(780, 500)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # 居中显示
        window_width, window_height = 1150, 750
        screen_width  = self.winfo_screenwidth()
        screen_height = self.winfo_screenheight()
        self.geometry(f"{window_width}x{window_height}"
                      f"+{(screen_width - window_width) // 2}"
                      f"+{(screen_height - window_height) // 2}")

        # 快捷指令列表（全局共享）
        self._quick_commands: list[tuple[str, str, bool]] = []

        # Notebook
        self._notebook = ttk.Notebook(self)
        self._notebook.pack(fill=tk.BOTH, expand=True)

        # "+" 占位标签页（在创建第一个会话后再添加到末尾）
        self._plus_frame = tk.Frame(self._notebook)

        # 会话列表
        self._sessions: list[SerialSession] = []

        # 加载配置并创建会话
        self._load_config()

        # Notebook 事件绑定
        self._notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self._notebook.bind("<Button-3>", self._on_tab_right_click)
        self._notebook.bind("<Button-2>", self._on_tab_middle_click)
        self._notebook.bind("<Double-Button-1>", self._on_tab_double_click)

        # 全局快捷键
        self.bind("<Control-f>", self._on_ctrl_f)
        self.bind("<Control-F>", self._on_ctrl_f)

    # ──────────────────────────────────────────
    # 快捷指令管理（全局）
    # ──────────────────────────────────────────
    @property
    def quick_commands(self) -> list[tuple[str, str, bool]]:
        return self._quick_commands

    def add_quick_command(self, cmd: tuple[str, str, bool]):
        self._quick_commands.append(cmd)
        for s in self._sessions:
            s._refresh_quick_buttons()

    def edit_quick_command(self, idx: int, cmd: tuple[str, str, bool]):
        self._quick_commands[idx] = cmd
        for s in self._sessions:
            s._refresh_quick_buttons()

    def delete_quick_command(self, idx: int):
        del self._quick_commands[idx]
        for s in self._sessions:
            s._refresh_quick_buttons()

    # ──────────────────────────────────────────
    # 会话管理
    # ──────────────────────────────────────────
    def _current_session(self) -> "SerialSession | None":
        if not self._sessions:
            return None
        try:
            idx = self._notebook.index(self._notebook.select())
            if idx < len(self._sessions):
                return self._sessions[idx]
            return None
        except (tk.TclError, IndexError):
            return None

    def _new_session(self, config: dict | None = None):
        if config is None:
            config = {"name": self._generate_session_name()}

        # 先从 Notebook 移除 "+" 标签（若存在），新会话添加后再 add 到末尾
        # 用 forget 而非 hide，否则 ttk 会恢复到原位置而不会移到末尾
        try:
            self._notebook.forget(self._plus_frame)
        except tk.TclError:
            pass

        session = SerialSession(self, self._notebook, config)
        self._sessions.append(session)

        # 把 "+" 标签页加到末尾
        self._notebook.add(self._plus_frame, text=" + ")

        return session

    def _generate_session_name(self) -> str:
        """生成不重复的默认会话名"""
        existing = {s.name for s in self._sessions}
        i = 1
        while True:
            name = f"会话{i}"
            if name not in existing:
                return name
            i += 1

    def _close_session(self, session: "SerialSession"):
        if len(self._sessions) <= 1:
            return
        if session.is_connected():
            port = session._extract_device(session._port_var.get())
            if not messagebox.askyesno("确认关闭",
                                       f"会话 \"{session.name}\" 已连接 {port}，确定关闭？"):
                return
        session._disconnect()
        self._notebook.forget(session.frame)
        self._sessions.remove(session)
        session.frame.destroy()

    # ──────────────────────────────────────────
    # 全局快捷键
    # ──────────────────────────────────────────
    def _on_ctrl_f(self, _event):
        s = self._current_session()
        if s:
            s._open_search_dialog()

    # ──────────────────────────────────────────
    # 标签页事件
    # ──────────────────────────────────────────
    def _on_tab_changed(self, _event):
        """点击 '+' 标签时新建会话"""
        try:
            current = self._notebook.select()
            if self._notebook.nametowidget(current) is self._plus_frame:
                session = self._new_session()
                self._notebook.select(session.frame)
        except tk.TclError:
            pass

    def _on_tab_right_click(self, event):
        """右键菜单：重命名 / 关闭"""
        try:
            idx = self._notebook.index(f"@{event.x},{event.y}")
        except tk.TclError:
            return
        if idx >= len(self._sessions):
            return  # "+" 标签不响应
        session = self._sessions[idx]
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="重命名", command=lambda: self._rename_session(session))
        menu.add_command(label="关闭", command=lambda: self._close_session(session))
        menu.tk_popup(event.x_root, event.y_root)

    def _on_tab_middle_click(self, event):
        """中键关闭标签"""
        try:
            idx = self._notebook.index(f"@{event.x},{event.y}")
        except tk.TclError:
            return
        if idx >= len(self._sessions):
            return
        self._close_session(self._sessions[idx])

    def _on_tab_double_click(self, event):
        """双击重命名标签"""
        try:
            idx = self._notebook.index(f"@{event.x},{event.y}")
        except tk.TclError:
            return
        if idx >= len(self._sessions):
            return
        self._rename_session(self._sessions[idx])

    def _rename_session(self, session: "SerialSession"):
        """弹窗重命名会话"""
        new_name = simpledialog.askstring(
            "重命名", "输入新名称:",
            initialvalue=session.name, parent=self)
        if new_name and new_name.strip():
            session.name = new_name.strip()

    # ──────────────────────────────────────────
    # 配置文件
    # ──────────────────────────────────────────
    def _on_window_configure(self, event):
        """跟踪普通状态下的窗口几何；最大化时不更新，避免覆盖用户偏好"""
        if event.widget is not self:
            return
        if self.state() == "normal":
            self._last_normal_width = self.winfo_width()
            self._last_normal_height = self.winfo_height()
            self._last_normal_x = self.winfo_x()
            self._last_normal_y = self.winfo_y()

    def _load_config(self):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            cfg = {}

        # 快捷指令
        self._quick_commands = [
            (q[0], q[1], q[2]) for q in cfg.get("quick_commands", [])
        ]

        # 恢复窗口大小 + 位置（多屏感知）
        win_w = cfg.get("window_width")
        win_h = cfg.get("window_height")
        win_x = cfg.get("window_x")
        win_y = cfg.get("window_y")

        if win_w and win_h:
            monitors = get_monitors()

            # 判断保存的位置是否仍落在某个屏幕内（中心点判断）
            target_x, target_y = None, None
            if win_x is not None and win_y is not None:
                cx, cy = win_x + win_w // 2, win_y + win_h // 2
                for (l, t, r, b) in monitors:
                    if l <= cx < r and t <= cy < b:
                        # 屏幕分辨率变小时，把窗口收回到屏内
                        target_x = max(l, min(win_x, r - win_w))
                        target_y = max(t, min(win_y, b - win_h))
                        break

            if target_x is None:
                # 旧位置不可用 → 主屏居中
                sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
                target_x = (sw - win_w) // 2
                target_y = (sh - win_h) // 2

            self.geometry(f"{win_w}x{win_h}+{target_x}+{target_y}")
            self._last_normal_width = win_w
            self._last_normal_height = win_h
            self._last_normal_x = target_x
            self._last_normal_y = target_y
        else:
            self._last_normal_width = self.winfo_width()
            self._last_normal_height = self.winfo_height()
            self._last_normal_x = self.winfo_x()
            self._last_normal_y = self.winfo_y()

        # 跟踪普通状态下的尺寸（最大化时不更新，避免污染）
        self.bind("<Configure>", self._on_window_configure, add="+")

        # 恢复最大化状态
        if cfg.get("window_maximized"):
            self.after(50, lambda: self.state("zoomed"))

        # 向后兼容：旧格式无 sessions 字段，将顶层串口配置包装为单会话
        if "sessions" in cfg:
            sessions_cfg = cfg["sessions"]
        else:
            # 旧格式迁移
            session_cfg = {"name": "会话1"}
            for key in ("port", "baud", "data_bits", "stop_bits", "parity",
                        "encoding", "auto_log", "send_history", "highlight_rules"):
                if key in cfg:
                    session_cfg[key] = cfg[key]
            sessions_cfg = [session_cfg]

        # 创建会话
        for scfg in sessions_cfg:
            self._new_session(scfg)

        # 如果没有任何会话，创建一个默认会话
        if not self._sessions:
            self._new_session()

        # 恢复活动标签
        active_tab = cfg.get("active_tab", 0)
        if 0 <= active_tab < len(self._sessions):
            self._notebook.select(self._sessions[active_tab].frame)

    def _save_config(self):
        sessions_cfg = [s.get_config() for s in self._sessions]

        # 当前活动标签索引（排除 "+" 标签）
        active_tab = 0
        try:
            idx = self._notebook.index(self._notebook.select())
            if idx < len(self._sessions):
                active_tab = idx
        except tk.TclError:
            pass

        # 窗口几何：最大化时只记 maximized 标志，保留上次普通状态下的几何
        is_maximized = self.state() == "zoomed"
        if is_maximized:
            win_w = self._last_normal_width
            win_h = self._last_normal_height
            win_x = self._last_normal_x
            win_y = self._last_normal_y
        else:
            win_w = self.winfo_width()
            win_h = self.winfo_height()
            win_x = self.winfo_x()
            win_y = self.winfo_y()

        cfg = {
            "quick_commands":  [list(q) for q in self._quick_commands],
            "window_width":    win_w,
            "window_height":   win_h,
            "window_x":        win_x,
            "window_y":        win_y,
            "window_maximized": is_maximized,
            "active_tab":      active_tab,
            "sessions":        sessions_cfg,
        }
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except OSError:
            pass

    # ──────────────────────────────────────────
    # 退出
    # ──────────────────────────────────────────
    def _on_close(self):
        self._save_config()
        for s in self._sessions:
            s._disconnect()
        self.destroy()


# ──────────────────────────────────────────────
# 入口
# ──────────────────────────────────────────────
if __name__ == "__main__":
    app = SerialMonitorApp()
    app.mainloop()
