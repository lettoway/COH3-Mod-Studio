# COH3 Mod Studio & Advanced AI 中文版工程

《英雄连3》（Company of Heroes 3）模组本地化桌面工作台（`COH3_Mod_Studio`）与 **Advanced AI 中文版（`advanced_ai_cn`）** 完整工程仓库。

## 核心特性

- **原版更新自动检测**：自动扫描 Steam 创意工坊订阅目录，对比 SHA-256 指纹并在原版模组更新时提示增量同步。
- **语境安全回填与白名单保护**：内置 SCAR 逻辑键白名单（保护 `Random`、`Aggressive` 等内部性格索引与 `import` 路径），仅替换 UI 文本并强制剥离 UTF-8 BOM 头，杜绝 `Fatal Scar Error`。
- **Essence Editor 工程保护同步**：一键将汉化与词典译文同步至 Editor 项目目录，自动保留自定义入口脚本（`advanced_ai_cn.scar`）与独立参数补丁层（`aai_cn_overrides.scar`）。
- **实时战局日志雷达与一键快照**：内置 `warnings.log` 实时过滤监控与带时间戳的完整工程 ZIP 快照备份。
- **Advanced AI 中文版增强**：完整汉化开局配置面板、集成原生 `mode_victorypoint.scar` 顶部胜利点计分条与胜负结算，并将个人人口上限加成（`hc_popcap`）扩展至最高 `+300`。

## 目录结构

~~~text
coh3_studio/
├── .github/workflows/
│   └── release.yml          # GitHub Actions 自动编译与 Release 发布工作流
├── advanced_ai_cn/          # Advanced AI 中文版 Essence Editor 模组工程源码
│   ├── assets/scar/
│   │   ├── aai/             # AAI 核心脚本、汉化配置表与 aai_cn_overrides.scar 补丁
│   │   └── winconditions/   # 模组入口脚本 (advanced_ai_cn.scar)
│   └── advanced_ai_cn.coh3mod
├── coh3_studio.py           # 桌面工作台主程序源码 (Python + CustomTkinter)
├── build_exe.ps1            # 本地独立 EXE 打包脚本 (PyInstaller)
├── requirements.txt         # Python 依赖清单
├── glossary.json            # 通用《英雄连3》模组汉化词典库
├── mod_states.json          # 订阅模组版本哈希状态记录
└── 使用说明.txt              # 快速操作备忘
~~~

## 日常汉化与模组更新工作流

开发或更新任何《英雄连3》模组（包括后续创意工坊 *Advanced AI* 原版发布更新时），打开 `COH3_Mod_Studio.exe` 按以下四步闭环操作：

1. **① 解包提取英文**：当顶部提示 `⚠ 原版已更新` 时，点击解包提取，工作台会自动加载 `glossary.json` 秒填所有已翻译词条，仅列出新增英文文本。
2. **智能合并 AI 译文**：将新增待翻词条分批复制给 AI 翻译后，点击右侧 **智能合并粘贴 AI 译文**。
3. **③ 安全同步 Editor**：点击同步至 `advanced_ai_cn` 工程目录（自动清除 UTF-8 BOM、校验占位符并保护自定义入口与覆盖层），随后在弹出的 **Essence Editor** 中点击 **Build → Build Mod**。
4. **④ 部署已编译 SGA**：回到工作台点击部署最新编译的 `.sga` 至本地游戏模组目录，并开启右下角 **监控游戏日志** 实时排查运行状态（顶部状态栏随即刷新为绿色的 `与原版同步`）。

## 从源码运行与打包

环境要求：Windows 10/11、Python 3.10+。

~~~powershell
# 1. 安装依赖并直接运行源码
python -m pip install -r requirements.txt
python coh3_studio.py

# 2. 打包为独立单文件 COH3_Mod_Studio.exe
.\build_exe.ps1
~~~

## 发布说明

- `COH3_Mod_Studio.exe` 与预编译的 `advanced_ai_cn.sga` 均通过本仓库的 **Releases** 页面分发。
- 推送 `v*` 格式的 Git 标签（如 `git tag v4.0.0 && git push origin v4.0.0`）将自动触发 GitHub Actions 编译 EXE 并生成发行版附件。