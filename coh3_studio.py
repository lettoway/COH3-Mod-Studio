import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
import webbrowser
import winreg
import zipfile
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox
import customtkinter as ctk

APP_VERSION = "v4.0.0"
COH3_APPID = "1677280"
BATCH_SIZE = 150

BASE_DIR = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent
TOOLS_DIR = BASE_DIR / "tools" / "AOEMods.Essence"
DOTNET6_DIR = BASE_DIR / "tools" / "dotnet6"
BACKUP_DIR = BASE_DIR / "backups"
GLOSSARY_FILE = BASE_DIR / "glossary.json"
CONFIG_FILE = BASE_DIR / "studio_config.json"
STATE_FILE = BASE_DIR / "mod_states.json"

DOCS_COH3 = Path.home() / "Documents" / "My Games" / "Company of Heroes 3"
WORKSPACE_DIR = DOCS_COH3 / "mods" / "_localizer_workspace"
LOCAL_MODS_DIR = DOCS_COH3 / "mods" / "extension" / "local"
WARNINGS_LOG = DOCS_COH3 / "warnings.log"

ESSENCE_CLI_URL = "https://github.com/AOEMods/AOEMods.Essence/releases/latest/download/AOEMods.Essence.CLI-win-x64.zip"
DOTNET_INSTALL_PS1_URL = "https://dot.net/v1/dotnet-install.ps1"

PLACEHOLDER_RE = re.compile(r"%(?:\d+\$)?[-+ #0]*(?:\d+)?(?:\.\d+)?[diuoxXfFeEgGaAcsp%]")

# 严禁替换的内部逻辑键值（防止破坏 SCAR 索引与导入路径）
PROTECTED_CODE_VALUES = {
    "Random", "Aggressive", "Defensive", "Indirect", "Stationary", "Passive", "ExtraMainlines", "TankRush", "Mobile",
    "NoOverride", "Current", "Classic", "Vanilla", "Default", "Custom",
    "on", "off", "show", "skip", "vote", "self", "global", "team", "player", "any",
    "int", "percent", "signed", "vps", "enum", "bool",
}

# 禁止替换的代码赋值左侧字段名
PROTECTED_LHS_KEYS = re.compile(
    r"(?:\b(?:key|scope|who|decide|type|lobby|section|format|modulename|import|Core_RegisterModule)\s*=\s*|\bimport\s*\(\s*)$"
)

SKIP_EXACT = {
    "true", "false", "auto", "none", "hidden", "visible", "collapsed", "visibility",
    "stretch", "left", "right", "center", "top", "bottom", "transparent",
    "bold", "normal", "italic", "wrap", "nowrap", "horizontal", "vertical",
}
SKIP_PATTERNS = [
    re.compile(r"^\{.*\}$"),
    re.compile(r"^[A-Za-z0-9_./\\:-]+$"),
    re.compile(r"^\s*ToolTipService\."),
    re.compile(r"^#[0-9A-Fa-f]{3,8}$"),
    re.compile(r"^[\d\s.,:%+\-*/()\[\]{}<>=!]+$"),
    re.compile(r"^(?:https?|steam)://", re.I),
]

SCAR_STRING_RE = re.compile(r'(["\'])((?:\\.|(?!\1)[^\\\r\n])*)\1')
LUA_TOKEN_RE = re.compile(r'--\[\[.*?\]\]|--[^\r\n]*|\[\[.*?\]\]|"(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'', re.DOTALL)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_steam_libraries() -> list[Path]:
    libs = []
    steam_path = None
    for root, subkey in [
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam"),
    ]:
        try:
            with winreg.OpenKey(root, subkey) as k:
                val, _ = winreg.QueryValueEx(k, "SteamPath")
                if val and Path(val).exists():
                    steam_path = Path(val)
                    break
        except OSError:
            continue

    if not steam_path:
        default_steam = Path(r"C:\Program Files (x86)\Steam")
        if default_steam.exists():
            steam_path = default_steam

    if steam_path:
        libs.append(steam_path)
        vdf = steam_path / "steamapps" / "libraryfolders.vdf"
        if vdf.exists():
            try:
                text = vdf.read_text(encoding="utf-8", errors="ignore")
                for m in re.finditer(r'"path"\s+"([^"]+)"', text):
                    p = Path(m.group(1).replace("\\\\", "\\"))
                    if p.exists() and p not in libs:
                        libs.append(p)
            except Exception:
                pass
    return libs


def detect_essence_editor() -> Path | None:
    for lib in find_steam_libraries():
        exe = lib / "steamapps" / "common" / "Company of Heroes 3" / "EssenceEditor.exe"
        if exe.exists():
            return exe
    return None


def scan_workshop_mods() -> list[dict]:
    results = []
    for lib in find_steam_libraries():
        ws_root = lib / "steamapps" / "workshop" / "content" / COH3_APPID
        if not ws_root.exists():
            continue
        for item_dir in ws_root.iterdir():
            if not item_dir.is_dir():
                continue
            for sga in item_dir.glob("*.sga"):
                name = sga.stem
                results.append({
                    "id": item_dir.name,
                    "name": name,
                    "sga": sga,
                    "label": f"{name}  ({sga.name} | ID: {item_dir.name})",
                })
    results.sort(key=lambda x: x["name"].lower())
    return results


def is_translatable_scar_string(s: str) -> bool:
    stripped = s.strip()
    if len(stripped) < 2:
        return False
    if stripped.lower() in SKIP_EXACT:
        return False
    if not re.search(r"[A-Za-z]", stripped):
        return False
    if stripped.startswith("<") and stripped.endswith(">"):
        return False
    for pat in SKIP_PATTERNS:
        if pat.match(stripped):
            return False
    if any(tok in stripped for tok in ("function(", "return ", "local ", "==", "~=", "->")):
        return False
    return True


def is_safe_replacement_context(full_text: str, start_idx: int, body: str) -> bool:
    # 检查前缀赋值是否为受保护的逻辑键名（如 key = "Random" 或 import("...")）
    prefix = full_text[max(0, start_idx - 48):start_idx]
    if PROTECTED_LHS_KEYS.search(prefix):
        return False
    # 如果是单引号包裹的内部枚举键名且属于受保护值（如 ['Random'] = ...），禁止替换
    if body in PROTECTED_CODE_VALUES and re.search(r"\[\s*$", prefix):
        return False
    return True


def extract_placeholders(text: str) -> list[str]:
    return [m.group(0) for m in PLACEHOLDER_RE.finditer(text) if m.group(0) != "%%"]


class COH3ModStudio(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title(f"COH3 Mod Studio {APP_VERSION}  《英雄连3》模组汉化与工程工作台")
        self.geometry("1280x880")
        self.minsize(1120, 760)

        self.config_data = self._load_json(CONFIG_FILE, {})
        self.glossary = self._normalize_glossary(self._load_json(GLOSSARY_FILE, {}))
        self.mod_states = self._load_json(STATE_FILE, {})

        self.mods: list[dict] = []
        self.current_mod: dict | None = None
        self.pending_lines: list[str] = []
        self.batch_index = 0
        self.extracted_mode = "scar"
        self.extracted_files: list[Path] = []
        self._watching_log = False

        self._build_ui()
        self._init_paths()
        self._refresh_mods()

    @staticmethod
    def _normalize_glossary(raw: dict) -> dict:
        clean = {}
        for k, v in raw.items():
            nk = k[6:] if k.startswith("SCAR::") else k
            if nk not in clean or clean[nk] == nk:
                clean[nk] = v
        return clean

    @staticmethod
    def _load_json(path: Path, default):
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8-sig"))
            except Exception:
                return default
        return default

    @staticmethod
    def _save_json(path: Path, data):
        # 严格使用无 BOM UTF-8 写入
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _save_config(self):
        self.config_data["cli_path"] = self.cli_var.get().strip()
        self.config_data["scar_filter"] = self.filter_var.get().strip()
        self.config_data["editor_exe"] = self.editor_exe_var.get().strip()
        self.config_data["editor_project"] = self.editor_proj_var.get().strip()
        self._save_json(CONFIG_FILE, self.config_data)

    def _get_dotnet_env(self) -> dict:
        env = os.environ.copy()
        if (DOTNET6_DIR / "dotnet.exe").exists():
            dotnet_str = str(DOTNET6_DIR)
            env["DOTNET_ROOT"] = dotnet_str
            env["DOTNET_MULTILEVEL_LOOKUP"] = "0"
            env["PATH"] = dotnet_str + os.pathsep + env.get("PATH", "")
        return env

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # ── 顶部标题栏 ──
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 6))
        header.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            header, text="COH3 MOD STUDIO", font=ctk.CTkFont(size=20, weight="bold")
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            header,
            text=f"{APP_VERSION} · 语境安全回填 / 无 BOM 强制校验 / Editor 保护同步 / 战局日志雷达",
            text_color="#94A3B8",
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=1, sticky="w", padx=(12, 0))

        badge_frame = ctk.CTkFrame(header, fg_color="transparent")
        badge_frame.grid(row=0, column=2, sticky="e")

        self.dotnet_badge = ctk.CTkLabel(
            badge_frame, text=".NET 6：未内置", fg_color="#334155", corner_radius=6, padx=10, pady=4,
            font=ctk.CTkFont(size=12, weight="bold")
        )
        self.dotnet_badge.pack(side="left", padx=(0, 8))

        self.update_badge = ctk.CTkLabel(
            badge_frame, text="版本状态：待检测", fg_color="#1E293B", corner_radius=6, padx=10, pady=4,
            font=ctk.CTkFont(size=12, weight="bold")
        )
        self.update_badge.pack(side="left", padx=(0, 8))

        self.dict_badge = ctk.CTkLabel(
            badge_frame, text=f"词典：{len(self.glossary)} 条", fg_color="#1E293B", corner_radius=6, padx=10, pady=4,
            font=ctk.CTkFont(size=12, weight="bold")
        )
        self.dict_badge.pack(side="left", padx=(0, 8))

        self.status_badge = ctk.CTkLabel(
            badge_frame, text="就绪", fg_color="#0F4C81", corner_radius=6, padx=10, pady=4,
            font=ctk.CTkFont(size=12, weight="bold")
        )
        self.status_badge.pack(side="left")

        # ── 配置与主控区 ──
        ctrl = ctk.CTkFrame(self, corner_radius=10)
        ctrl.grid(row=1, column=0, sticky="ew", padx=18, pady=6)
        ctrl.grid_columnconfigure(1, weight=1)

        # Row 0: 解包引擎
        ctk.CTkLabel(ctrl, text="解包引擎路径", width=110, anchor="w").grid(row=0, column=0, padx=(14, 6), pady=(12, 6))
        self.cli_var = ctk.StringVar(value=self.config_data.get("cli_path", ""))
        ctk.CTkEntry(ctrl, textvariable=self.cli_var).grid(row=0, column=1, sticky="ew", padx=6, pady=(12, 6))
        ctk.CTkButton(ctrl, text="自动下载引擎", width=125, command=self._download_cli).grid(row=0, column=2, padx=6, pady=(12, 6))
        ctk.CTkButton(ctrl, text="浏览文件", width=125, fg_color="#334155", hover_color="#475569", command=self._browse_cli).grid(row=0, column=3, padx=(6, 14), pady=(12, 6))

        # Row 1: 目标订阅模组
        ctk.CTkLabel(ctrl, text="目标订阅模组", width=110, anchor="w").grid(row=1, column=0, padx=(14, 6), pady=6)
        mod_box = ctk.CTkFrame(ctrl, fg_color="transparent")
        mod_box.grid(row=1, column=1, sticky="ew", padx=6, pady=6)
        mod_box.grid_columnconfigure(0, weight=1)

        self.mod_var = ctk.StringVar(value="")
        self.mod_menu = ctk.CTkOptionMenu(mod_box, variable=self.mod_var, values=["未检测到模组"], command=self._on_mod_changed)
        self.mod_menu.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ctk.CTkButton(mod_box, text="刷新", width=66, fg_color="#334155", hover_color="#475569", command=self._refresh_mods).grid(row=0, column=1)

        ctk.CTkButton(ctrl, text="① 解包提取英文", width=125, command=self._start_extract).grid(row=1, column=2, padx=6, pady=6)
        ctk.CTkButton(ctrl, text="② 源码体检去BOM", width=125, fg_color="#0284C7", hover_color="#0369A1", command=self._run_project_lint).grid(row=1, column=3, padx=(6, 14), pady=6)

        # Row 2: SCAR 过滤词
        ctk.CTkLabel(ctrl, text="SCAR 过滤词", width=110, anchor="w").grid(row=2, column=0, padx=(14, 6), pady=6)
        self.filter_var = ctk.StringVar(value=self.config_data.get("scar_filter", "setup,settings,ui,help"))
        ctk.CTkEntry(ctrl, textvariable=self.filter_var).grid(row=2, column=1, sticky="ew", padx=6, pady=6)
        ctk.CTkLabel(ctrl, text="已内置逻辑键保护白名单（防误译性格/路径）", text_color="#38BDF8", anchor="w").grid(
            row=2, column=2, columnspan=2, sticky="w", padx=(6, 14), pady=6
        )

        # Row 3: Essence Editor 路径与项目同步
        ctk.CTkLabel(ctrl, text="Editor 项目目录", width=110, anchor="w").grid(row=3, column=0, padx=(14, 6), pady=(6, 12))
        proj_box = ctk.CTkFrame(ctrl, fg_color="transparent")
        proj_box.grid(row=3, column=1, sticky="ew", padx=6, pady=(6, 12))
        proj_box.grid_columnconfigure(0, weight=1)

        self.editor_proj_var = ctk.StringVar(value=self.config_data.get("editor_project", ""))
        self.editor_exe_var = ctk.StringVar(value=self.config_data.get("editor_exe", ""))
        ctk.CTkEntry(
            proj_box,
            textvariable=self.editor_proj_var,
            placeholder_text="选择 Essence Editor 模组项目目录（如 D:/coh3_studio/advanced_ai_cn）",
        ).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ctk.CTkButton(proj_box, text="选择项目", width=78, fg_color="#334155", hover_color="#475569", command=self._browse_editor_proj).grid(row=0, column=1)

        ctk.CTkButton(
            ctrl, text="③ 安全同步Editor", width=125, fg_color="#7C3AED", hover_color="#6D28D9",
            command=self._sync_to_editor_project
        ).grid(row=3, column=2, padx=6, pady=(6, 12))
        ctk.CTkButton(
            ctrl, text="④ 部署已编译SGA", width=125, fg_color="#15803D", hover_color="#166534",
            command=self._deploy_built_sga
        ).grid(row=3, column=3, padx=(6, 14), pady=(6, 12))

        # ── 中部左右双栏 ──
        mid = ctk.CTkFrame(self, fg_color="transparent")
        mid.grid(row=2, column=0, sticky="nsew", padx=18, pady=6)
        mid.grid_columnconfigure(0, weight=1)
        mid.grid_columnconfigure(1, weight=1)
        mid.grid_rowconfigure(0, weight=1)

        # 左栏：待翻译
        left_card = ctk.CTkFrame(mid, corner_radius=10)
        left_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left_card.grid_columnconfigure(0, weight=1)
        left_card.grid_rowconfigure(1, weight=1)

        left_top = ctk.CTkFrame(left_card, fg_color="transparent")
        left_top.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 6))
        ctk.CTkLabel(left_top, text="待翻译英文词条（已剔除词典命中项）", font=ctk.CTkFont(size=13, weight="bold")).pack(side="left")
        ctk.CTkButton(left_top, text="复制全部", width=76, fg_color="#334155", hover_color="#475569", command=self._copy_all_pending).pack(side="right", padx=(6, 0))
        self.batch_btn = ctk.CTkButton(left_top, text=f"复制第 1 批 ({BATCH_SIZE}行)", width=155, command=self._copy_next_batch)
        self.batch_btn.pack(side="right")

        self.left_box = ctk.CTkTextbox(left_card, font=ctk.CTkFont(family="Consolas", size=12), wrap="none")
        self.left_box.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))

        # 右栏：译文编辑区
        right_card = ctk.CTkFrame(mid, corner_radius=10)
        right_card.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        right_card.grid_columnconfigure(0, weight=1)
        right_card.grid_rowconfigure(1, weight=1)

        right_top = ctk.CTkFrame(right_card, fg_color="transparent")
        right_top.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 6))
        ctk.CTkLabel(right_top, text="译文编辑区（含增量回填与 AI 译文）", font=ctk.CTkFont(size=13, weight="bold")).pack(side="left")
        ctk.CTkButton(
            right_top, text="智能合并粘贴 AI 译文", width=165, fg_color="#15803D", hover_color="#166534",
            command=self._smart_merge_clipboard
        ).pack(side="right")

        self.right_box = ctk.CTkTextbox(right_card, font=ctk.CTkFont(family="Consolas", size=12), wrap="none")
        self.right_box.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))

        # ── 底部日志与工具栏 ──
        bottom = ctk.CTkFrame(self, corner_radius=10)
        bottom.grid(row=3, column=0, sticky="ew", padx=18, pady=(6, 14))
        bottom.grid_columnconfigure(0, weight=1)

        self.log_box = ctk.CTkTextbox(bottom, height=150, font=ctk.CTkFont(family="Consolas", size=12))
        self.log_box.grid(row=0, column=0, sticky="ew", padx=12, pady=10)

        btn_col1 = ctk.CTkFrame(bottom, fg_color="transparent")
        btn_col1.grid(row=0, column=1, sticky="ns", padx=(0, 6), pady=10)
        ctk.CTkButton(btn_col1, text="启动 Essence Editor", width=140, fg_color="#0F766E", hover_color="#115E59", command=self._launch_essence_editor).pack(pady=(0, 6))
        self.watch_btn = ctk.CTkButton(btn_col1, text="监控游戏日志 (关)", width=140, fg_color="#334155", hover_color="#475569", command=self._toggle_log_watcher)
        self.watch_btn.pack(pady=(0, 6))
        ctk.CTkButton(btn_col1, text="一键快照备份工程", width=140, fg_color="#B45309", hover_color="#92400E", command=self._backup_project).pack(pady=(0, 6))
        ctk.CTkButton(btn_col1, text="下载便携 .NET 6", width=140, fg_color="#0369A1", hover_color="#075985", command=self._download_dotnet6).pack()

        btn_col2 = ctk.CTkFrame(bottom, fg_color="transparent")
        btn_col2.grid(row=0, column=2, sticky="ns", padx=(0, 12), pady=10)
        ctk.CTkButton(btn_col2, text="打开本地模组目录", width=135, fg_color="#334155", hover_color="#475569", command=self._open_local_dir).pack(pady=(0, 6))
        ctk.CTkButton(btn_col2, text="打开解包工作目录", width=135, fg_color="#334155", hover_color="#475569", command=self._open_workspace_dir).pack(pady=(0, 6))
        ctk.CTkButton(btn_col2, text="打开备份目录", width=135, fg_color="#334155", hover_color="#475569", command=self._open_backup_dir).pack(pady=(0, 6))
        ctk.CTkButton(btn_col2, text="重新检测 Editor", width=135, fg_color="#334155", hover_color="#475569", command=self._detect_editor_action).pack()

    def _log(self, msg: str):
        self.log_box.insert("end", f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")
        self.log_box.see("end")

    def _set_status(self, text: str, color: str = "#0F4C81"):
        self.status_badge.configure(text=text, fg_color=color)

    def _refresh_dotnet_badge(self):
        if (DOTNET6_DIR / "dotnet.exe").exists():
            self.dotnet_badge.configure(text=".NET 6：内置就绪", fg_color="#15803D")
        else:
            self.dotnet_badge.configure(text=".NET 6：未内置", fg_color="#334155")

    def _init_paths(self):
        if not self.cli_var.get().strip():
            default_cli = TOOLS_DIR / "AOEMods.Essence.CLI.exe"
            if default_cli.exists():
                self.cli_var.set(str(default_cli))
        self._refresh_dotnet_badge()
        editor = detect_essence_editor()
        if editor:
            self.editor_exe_var.set(str(editor))
            self._log(f"已定位 EssenceEditor.exe：{editor}")

    # ── 源码静态防呆体检（自动去 BOM + 键值校验） ──
    def _run_project_lint(self) -> bool:
        proj_str = self.editor_proj_var.get().strip()
        if not proj_str or not Path(proj_str).exists():
            messagebox.showwarning("未选择项目", "请先指定 Editor 项目目录。")
            return False

        scar_root = Path(proj_str) / "assets" / "scar"
        if not scar_root.exists():
            messagebox.showwarning("目录不完整", f"未找到 {scar_root}")
            return False

        bom_fixed = 0
        for sf in scar_root.rglob("*.scar"):
            raw = sf.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                sf.write_bytes(raw[3:])
                bom_fixed += 1
                self._log(f"[BOM 清理] 已剥离 UTF-8 BOM 头：{sf.name}")

        defs_file = scar_root / "aai" / "aai_setup_defs.scar"
        if defs_file.exists():
            txt = defs_file.read_text(encoding="utf-8", errors="ignore")
            required = ["Random", "Aggressive", "Defensive", "Indirect", "Stationary", "Passive", "ExtraMainlines", "TankRush", "Mobile"]
            missing = [k for k in required if k not in txt]
            if missing:
                msg = f"检测到内部性格逻辑键名缺失（可能被误译）：{', '.join(missing)}"
                self._log(f"[体检失败] {msg}")
                self._set_status("体检失败", "#B91C1C")
                messagebox.showerror("SCAR 逻辑键完整性异常", msg)
                return False

        self._log(f"[体检通过] 扫描完成，修复 BOM 文件 {bom_fixed} 个，核心性格键值完整。")
        self._set_status("体检通过", "#15803D")
        return True

    # ── 部署 Essence Editor 编译出的最新 .sga ──
    def _deploy_built_sga(self):
        self._save_config()
        if not self._run_project_lint():
            return
        proj_dir = Path(self.editor_proj_var.get().strip())
        archives_dir = proj_dir / "archives"
        sga_files = list(archives_dir.glob("*.sga")) if archives_dir.exists() else []
        if not sga_files:
            messagebox.showwarning("未找到编译产物", f"在 {archives_dir} 中未找到 .sga 文件。\n请先在 Essence Editor 中点击 Build -> Build Mod。")
            return

        src_sga = max(sga_files, key=lambda p: p.stat().st_mtime)
        dst_dir = LOCAL_MODS_DIR / proj_dir.name
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst_sga = dst_dir / src_sga.name
        shutil.copy2(src_sga, dst_sga)

        digest = sha256_file(dst_sga)
        mtime = datetime.fromtimestamp(dst_sga.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        self._log(f"[部署成功] {dst_sga.name} -> {dst_dir}")
        self._log(f"  编译时间: {mtime} | SHA-256: {digest[:24]}...")
        self._set_status("已部署至游戏", "#15803D")
        messagebox.showinfo("部署成功", f"已将最新编译的模组包同步至游戏目录：\n{dst_sga}\n\n编译时间：{mtime}\nSHA-256：{digest}")

    # ── 一键快照备份 ──
    def _backup_project(self):
        proj_str = self.editor_proj_var.get().strip()
        if not proj_str or not Path(proj_str).exists():
            messagebox.showwarning("未选择项目", "请先指定 Editor 项目目录。")
            return
        proj_dir = Path(proj_str)
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        zip_path = BACKUP_DIR / f"{proj_dir.name}_backup_{ts}.zip"

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in proj_dir.rglob("*"):
                if f.is_file():
                    zf.write(f, f.relative_to(proj_dir))

        size_mb = zip_path.stat().st_size / (1024 * 1024)
        self._log(f"[快照备份] 已保存完整工程备份：{zip_path.name} ({size_mb:.2f} MB)")
        self._set_status("备份完成", "#15803D")

    # ── 实时监控 warnings.log ──
    def _toggle_log_watcher(self):
        if self._watching_log:
            self._watching_log = False
            self.watch_btn.configure(text="监控游戏日志 (关)", fg_color="#334155")
            self._log("已停止监控 warnings.log。")
            return

        if not WARNINGS_LOG.exists():
            messagebox.showinfo("未找到日志", f"尚未生成日志文件：\n{WARNINGS_LOG}\n请先启动一次《英雄连3》。")
            return

        self._watching_log = True
        self.watch_btn.configure(text="监控游戏日志 (开)", fg_color="#15803D")
        self._log("已挂载 warnings.log 实时过滤雷达（仅输出 SCAR 报错与 AAI 初始化状态）...")

        def tail_worker():
            try:
                with open(WARNINGS_LOG, "r", encoding="utf-8", errors="ignore") as f:
                    f.seek(0, os.SEEK_END)
                    while self._watching_log:
                        line = f.readline()
                        if not line:
                            threading.Event().wait(0.4)
                            continue
                        s = line.strip()
                        if any(k in s for k in ("OnFatalScarError", "failed to import", "Error loading", "[setup]", "[AAI]", "LoadWinCondition")):
                            self.after(0, lambda msg=s: self._log(f"[LOG] {msg}"))
            except Exception as e:
                self.after(0, lambda: self._log(f"日志监控异常：{e}"))

        threading.Thread(target=tail_worker, daemon=True).start()

    def _download_dotnet6(self):
        if (DOTNET6_DIR / "dotnet.exe").exists():
            if not messagebox.askyesno("已存在内置运行时", f"检测到 {DOTNET6_DIR} 已有便携版 .NET 6.0。\n是否重新下载覆盖？"):
                return

        def worker():
            try:
                self.after(0, lambda: self._set_status("正在下载 .NET 6...", "#B45309"))
                DOTNET6_DIR.mkdir(parents=True, exist_ok=True)
                ps1_path = Path(tempfile.gettempdir()) / "dotnet-install.ps1"
                urllib.request.urlretrieve(DOTNET_INSTALL_PS1_URL, ps1_path)
                cmd = [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(ps1_path), "-Channel", "6.0", "-Runtime", "dotnet",
                    "-Architecture", "x64", "-InstallDir", str(DOTNET6_DIR),
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
                if res.returncode != 0:
                    raise RuntimeError(res.stderr or res.stdout)
                self.after(0, self._refresh_dotnet_badge)
                self.after(0, lambda: self._set_status(".NET 6 就绪", "#15803D"))
                self.after(0, lambda: self._log(f"便携版 .NET 6.0 安装完成：{DOTNET6_DIR}"))
            except Exception as e:
                self.after(0, lambda: self._log(f"便携 .NET 6.0 下载失败：{e}"))
                self.after(0, lambda: self._set_status("下载失败", "#B91C1C"))

        threading.Thread(target=worker, daemon=True).start()

    def _detect_editor_action(self):
        editor = detect_essence_editor()
        if editor:
            self.editor_exe_var.set(str(editor))
            self._save_config()
            self._log(f"检测成功：{editor}")
        else:
            if messagebox.askyesno("未找到 Essence Editor", "未找到 EssenceEditor.exe。\n是否通过 Steam 验证《英雄连3》文件完整性？"):
                webbrowser.open(f"steam://validate/{COH3_APPID}")

    def _browse_cli(self):
        p = filedialog.askopenfilename(title="选择 AOEMods.Essence.CLI.exe", filetypes=[("Executable", "*.exe")])
        if p:
            self.cli_var.set(p)
            self._save_config()

    def _browse_editor_proj(self):
        d = filedialog.askdirectory(title="选择 Essence Editor 模组项目目录")
        if d:
            self.editor_proj_var.set(d)
            self._save_config()
            self._log(f"已绑定 Editor 项目目录：{d}")

    def _download_cli(self):
        def worker():
            try:
                self.after(0, lambda: self._set_status("正在下载引擎...", "#B45309"))
                TOOLS_DIR.mkdir(parents=True, exist_ok=True)
                zip_path = TOOLS_DIR / "cli.zip"
                urllib.request.urlretrieve(ESSENCE_CLI_URL, zip_path)
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(TOOLS_DIR)
                zip_path.unlink(missing_ok=True)
                exe = next(TOOLS_DIR.rglob("AOEMods.Essence.CLI.exe"), None)
                if exe:
                    self.after(0, lambda: self.cli_var.set(str(exe)))
                    self.after(0, self._save_config)
                    self.after(0, lambda: self._log(f"引擎下载完成：{exe}"))
                    self.after(0, lambda: self._set_status("引擎就绪", "#15803D"))
            except Exception as e:
                self.after(0, lambda: self._log(f"下载失败：{e}"))
                self.after(0, lambda: self._set_status("下载失败", "#B91C1C"))

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_mods(self):
        self.mods = scan_workshop_mods()
        if not self.mods:
            self.mod_menu.configure(values=["未检测到创意工坊模组"])
            self.mod_var.set("未检测到创意工坊模组")
            self.current_mod = None
            return

        labels = [m["label"] for m in self.mods]
        self.mod_menu.configure(values=labels)
        prev = self.config_data.get("last_mod_id")
        chosen = next((m for m in self.mods if m["id"] == prev), self.mods[0])
        self.mod_var.set(chosen["label"])
        self._on_mod_changed(chosen["label"])

    def _on_mod_changed(self, label: str):
        self.current_mod = next((m for m in self.mods if m["label"] == label), None)
        if not self.current_mod:
            return
        self.config_data["last_mod_id"] = self.current_mod["id"]
        self._save_config()
        self._check_mod_update(self.current_mod)

    def _check_mod_update(self, mod: dict):
        sga: Path = mod["sga"]
        if not sga.exists():
            return
        cur_hash = sha256_file(sga)
        rec = self.mod_states.get(mod["id"])
        if not rec:
            self.update_badge.configure(text="版本状态：首次汉化", fg_color="#334155")
        elif rec.get("sha256") == cur_hash:
            self.update_badge.configure(text="版本状态：与原版同步", fg_color="#15803D")
        else:
            self.update_badge.configure(text="⚠ 原版已更新，建议增量同步", fg_color="#B45309")
            self._log(f"检测到原版 {mod['name']} 已更新，点击“① 解包提取英文”可用词典增量同步！")

    def _record_mod_state(self, mod: dict):
        cur_hash = sha256_file(mod["sga"])
        self.mod_states[mod["id"]] = {
            "name": mod["name"],
            "sha256": cur_hash,
            "mtime": mod["sga"].stat().st_mtime,
        }
        self._save_json(STATE_FILE, self.mod_states)
        self.update_badge.configure(text="版本状态：与原版同步", fg_color="#15803D")

    def _start_extract(self):
        self._save_config()
        cli = Path(self.cli_var.get().strip())
        if not cli.exists() or not self.current_mod:
            messagebox.showerror("条件不足", "请先配置解包引擎并选择目标订阅模组。")
            return

        def worker():
            try:
                self.after(0, lambda: self._set_status("正在解包提取...", "#B45309"))
                unpacked = WORKSPACE_DIR / "unpacked"
                if unpacked.exists():
                    shutil.rmtree(unpacked)
                unpacked.mkdir(parents=True, exist_ok=True)

                cmd = [str(cli), "sga-unpack", str(self.current_mod["sga"]), str(unpacked)]
                res = subprocess.run(cmd, env=self._get_dotnet_env(), capture_output=True, text=True, encoding="utf-8", errors="ignore")
                if res.returncode != 0:
                    raise RuntimeError(res.stderr or res.stdout)

                ucs_files = list(unpacked.rglob("*.ucs"))
                all_keys: list[str] = []
                seen = set()

                if ucs_files:
                    self.extracted_mode = "ucs"
                    self.extracted_files = ucs_files
                    for uf in ucs_files:
                        text = uf.read_text(encoding="utf-16-le", errors="ignore")
                        for line in text.splitlines():
                            if "\t" in line:
                                _, val = line.split("\t", 1)
                                if val and val not in seen:
                                    seen.add(val)
                                    all_keys.append(val)
                else:
                    self.extracted_mode = "scar"
                    keywords = [k.strip().lower() for k in self.filter_var.get().split(",") if k.strip()]
                    scar_files = list(unpacked.rglob("*.scar"))
                    if keywords:
                        scar_files = [f for f in scar_files if any(k in f.name.lower() for k in keywords)]
                    self.extracted_files = scar_files
                    for sf in scar_files:
                        content = sf.read_text(encoding="utf-8-sig", errors="ignore")
                        for m in LUA_TOKEN_RE.finditer(content):
                            tok = m.group(0)
                            if tok.startswith("--") or tok.startswith("[["):
                                continue
                            s = tok[1:-1]
                            if s in seen or not is_safe_replacement_context(content, m.start(), s):
                                continue
                            if s in self.glossary or is_translatable_scar_string(s):
                                seen.add(s)
                                all_keys.append(s)

                pending, filled, hit_count = [], [], 0
                for k in all_keys:
                    if k in self.glossary and self.glossary[k] != k:
                        filled.append(f"{k} ||| {self.glossary[k]}")
                        hit_count += 1
                    else:
                        pending.append(f"{k} ||| {k}")
                        filled.append(f"{k} ||| {k}")

                self.pending_lines = pending
                self.batch_index = 0

                def update_ui():
                    self.left_box.delete("1.0", "end")
                    self.left_box.insert("1.0", "\n".join(pending))
                    self.right_box.delete("1.0", "end")
                    self.right_box.insert("1.0", "\n".join(filled))
                    self._update_batch_btn()
                    self._log(f"提取完成：共 {len(all_keys)} 条，词典命中 {hit_count} 条，待翻译 {len(pending)} 条。")
                    self._set_status("提取完成", "#15803D")

                self.after(0, update_ui)
            except Exception as e:
                self.after(0, lambda: self._log(f"提取失败：{e}"))
                self.after(0, lambda: self._set_status("提取失败", "#B91C1C"))

        threading.Thread(target=worker, daemon=True).start()

    def _update_batch_btn(self):
        total = len(self.pending_lines)
        if total == 0:
            self.batch_btn.configure(text="无待翻词条")
            return
        total_batches = (total + BATCH_SIZE - 1) // BATCH_SIZE
        if self.batch_index >= total_batches:
            self.batch_btn.configure(text="已全部复制 (点此重置)")
        else:
            self.batch_btn.configure(text=f"复制第 {self.batch_index + 1}/{total_batches} 批 ({BATCH_SIZE}行)")

    def _copy_next_batch(self):
        total = len(self.pending_lines)
        if total == 0:
            return
        total_batches = (total + BATCH_SIZE - 1) // BATCH_SIZE
        if self.batch_index >= total_batches:
            self.batch_index = 0
            self._update_batch_btn()
            return
        start = self.batch_index * BATCH_SIZE
        end = min(start + BATCH_SIZE, total)
        self.clipboard_clear()
        self.clipboard_append("\n".join(self.pending_lines[start:end]))
        self._log(f"已复制第 {self.batch_index + 1}/{total_batches} 批（第 {start + 1}～{end} 行）。")
        self.batch_index += 1
        self._update_batch_btn()

    def _copy_all_pending(self):
        text = self.left_box.get("1.0", "end").strip()
        if text:
            self.clipboard_clear()
            self.clipboard_append(text)
            self._log(f"已复制全部 {len(self.pending_lines)} 条待翻译词条。")

    def _smart_merge_clipboard(self):
        try:
            clip = self.clipboard_get()
        except Exception:
            return
        incoming = {}
        for line in clip.splitlines():
            if " ||| " in line:
                k, v = line.split(" ||| ", 1)
                incoming[k] = v
        if not incoming:
            messagebox.showwarning("格式不匹配", "剪贴板中未检测到 `原文 ||| 译文` 格式的行。")
            return

        cur_lines = self.right_box.get("1.0", "end").splitlines()
        new_lines, merged = [], 0
        for line in cur_lines:
            if " ||| " in line:
                k, _ = line.split(" ||| ", 1)
                if k in incoming:
                    new_lines.append(f"{k} ||| {incoming[k]}")
                    merged += 1
                    continue
            new_lines.append(line)

        self.right_box.delete("1.0", "end")
        self.right_box.insert("1.0", "\n".join(new_lines))
        self._log(f"已合并 {merged} 条新译文至右侧编辑区。")

    def _parse_and_validate_right(self) -> dict[str, str] | None:
        lines = self.right_box.get("1.0", "end").splitlines()
        mapping: dict[str, str] = {}
        errors = []
        for idx, line in enumerate(lines, start=1):
            if " ||| " not in line:
                continue
            src, dst = line.split(" ||| ", 1)
            mapping[src] = dst
            if extract_placeholders(src) != extract_placeholders(dst):
                errors.append(f"第 {idx} 行占位符不匹配：{src[:28]}")
        if errors:
            if not messagebox.askyesno("占位符校验提醒", "检测到以下占位符异常：\n\n" + "\n".join(errors[:8]) + "\n\n是否继续？"):
                return None
        return mapping

    def _apply_translations_to_unpacked(self, mapping: dict[str, str]) -> int:
        new_terms = 0
        for k, v in mapping.items():
            if v != k and self.glossary.get(k) != v:
                self.glossary[k] = v
                new_terms += 1
        self._save_json(GLOSSARY_FILE, self.glossary)
        self.dict_badge.configure(text=f"词典：{len(self.glossary)} 条")

        if self.extracted_mode == "ucs":
            for uf in self.extracted_files:
                lines = uf.read_text(encoding="utf-16-le", errors="ignore").splitlines()
                out = [f"{tid}\t{mapping.get(val, val)}" if "\t" in line else line for line in lines for tid, val in ([line.split("\t", 1)] if "\t" in line else [(None, None)])]
                uf.write_text("\n".join(out), encoding="utf-16-le")
        else:
            for sf in self.extracted_files:
                content = sf.read_text(encoding="utf-8-sig", errors="ignore")

                def repl(m: re.Match):
                    quote, body = m.group(1), m.group(2)
                    if body in mapping and mapping[body] != body:
                        if is_safe_replacement_context(content, m.start(), body):
                            safe_val = mapping[body].replace(quote, "\\" + quote)
                            return f"{quote}{safe_val}{quote}"
                    return m.group(0)

                # 强制写入无 BOM UTF-8
                sf.write_bytes(SCAR_STRING_RE.sub(repl, content).encode("utf-8"))

        return new_terms

    # ── 同步至 Essence Editor 项目（自动保护自定义入口与覆盖层） ──
    def _sync_to_editor_project(self):
        self._save_config()
        proj_str = self.editor_proj_var.get().strip()
        if not proj_str or not Path(proj_str).exists():
            messagebox.showwarning("未选择项目", "请先指定有效的 Editor 项目目录。")
            return
        proj_dir = Path(proj_str)
        unpacked = WORKSPACE_DIR / "unpacked"
        if not unpacked.exists():
            messagebox.showwarning("尚未解包", "请先点击“① 解包提取英文”完成解包。")
            return

        mapping = self._parse_and_validate_right()
        if mapping is None:
            return

        try:
            new_terms = self._apply_translations_to_unpacked(mapping)
            target_root = proj_dir / "assets" if (proj_dir / "assets").exists() else proj_dir

            # 保护已存在的自定义入口与独立补丁文件，不被原版覆盖
            protected_rel_paths = {
                Path("scar/winconditions/advanced_ai_cn.scar"),
                Path("scar/aai/aai_cn_overrides.scar"),
            }

            copied = 0
            for src in unpacked.rglob("*"):
                if src.is_dir():
                    continue
                rel = src.relative_to(unpacked)
                if src.suffix.lower() in {".coh3mod", ".xml"} and len(rel.parts) == 1:
                    continue
                dst = target_root / rel
                if rel in protected_rel_paths and dst.exists():
                    self._log(f"[保护跳过] 保留自定义文件：{rel}")
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied += 1

            self._run_project_lint()
            if self.current_mod:
                self._record_mod_state(self.current_mod)

            self._log(f"已安全同步 {copied} 个文件至 Editor 项目，沉淀新词条 {new_terms} 条。")
            self._set_status("已同步至 Editor", "#7C3AED")

            if messagebox.askyesno("同步完成", f"已同步 {copied} 个汉化文件至项目目录（并保留了自定义入口与补丁）。\n是否立即启动 Essence Editor 进行 Build？"):
                self._launch_essence_editor()
        except Exception as e:
            self._log(f"同步失败：{e}")
            messagebox.showerror("同步失败", str(e))

    def _launch_essence_editor(self):
        exe_str = self.editor_exe_var.get().strip()
        exe = Path(exe_str) if exe_str else detect_essence_editor()
        if not exe or not exe.exists():
            self._detect_editor_action()
            return
        proj_str = self.editor_proj_var.get().strip()
        cmd = [str(exe)]
        if proj_str and Path(proj_str).exists():
            mod_file = next(Path(proj_str).glob("*.coh3mod"), None)
            if mod_file:
                cmd.append(str(mod_file))
        subprocess.Popen(cmd, cwd=str(exe.parent), env=self._get_dotnet_env())
        self._log("已启动 Essence Editor，请在编辑器中点击 Build -> Build Mod，随后点击“④ 部署已编译SGA”。")

    def _open_local_dir(self):
        LOCAL_MODS_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(LOCAL_MODS_DIR)

    def _open_workspace_dir(self):
        WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(WORKSPACE_DIR)

    def _open_backup_dir(self):
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(BACKUP_DIR)


if __name__ == "__main__":
    app = COH3ModStudio()
    app.mainloop()