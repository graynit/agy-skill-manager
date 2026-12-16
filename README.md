<p align="center">
  <img src="assets/logo.svg" width="84" height="84" alt="Skill Manager Logo" />
</p>

<h1 align="center">Skill Manager (<code>agy-skill-manager</code>)</h1>

<p align="center">
  面向 <b>Google Antigravity</b> 的本地 Skill 可视化管理 MCP App 插件<br/>
  支持 <b>全局 + 分项目</b> 轻量代理开关 · 依赖自动联动 · 原生只读保护 · Windows / macOS / Linux 跨平台零依赖
</p>

<p align="center">
  <a href="#-界面预览">界面预览</a> •
  <a href="#-架构与运行原理">架构原理</a> •
  <a href="#-核心特性">核心特性</a> •
  <a href="#-安装与卸载">安装卸载</a> •
  <a href="#-打包与测试">打包测试</a>
</p>

---

## 🖼 界面预览

<p align="center">
  <img src="docs/ui-preview.svg" alt="Skill Manager 界面预览" width="100%" />
</p>

---

## 🧭 架构与运行原理

### 1. 系统整体架构

```mermaid
flowchart LR
  subgraph IDE["Antigravity IDE"]
    Pane["aux_pane / global 面板入口"]
    UI["前端交互界面\nui/app.html\n(MCP App iframe)"]
    Slash["原生 / 命令与模型上下文"]
  end

  subgraph Server["零依赖 Python 3.9+ Stdio MCP Server"]
    RPC["server/server.py\nJSON-RPC 2.0 协议层"]
    Store["server/skill_store.py\n扫描缓存 · 依赖解析 · 原子写入"]
  end

  subgraph Storage["本地文件系统"]
    Roots["Skill 源仓库\n(default_root + extra_roots)"]
    GlobalTarget["全局生效目录 (#3)\n~/.gemini/config/skills/"]
    ProjTarget["项目生效目录 (#1)\n&lt;workspace&gt;/.agents/skills/"]
    PluginData["插件数据\n${PLUGIN_DATA}/settings.json"]
  end

  Pane --> UI
  UI <-->|"postMessage JSON-RPC\n(app-only tools)"| RPC
  UI -->|"ui/update-model-context\nui/message"| Slash
  RPC --> Store
  Store -->|"最多 3 层扫描\n跳过受管代理"| Roots
  Store -->|"轻量代理 SKILL.md\n(&lt; 1 KB)"| GlobalTarget
  Store -->|"轻量代理 SKILL.md\n(&lt; 1 KB)"| ProjTarget
  Store <--> PluginData
  GlobalTarget --> Slash
  ProjTarget --> Slash
```

### 2. 作用域优先级与开关写入流程

```mermaid
flowchart TD
  Start["用户在界面切换某个 Skill 开关"] --> Scope{"当前选择的作用域"}
  Scope -->|"全局 (__GLOBAL__)\n下拉框始终置顶"| GCheck{"目标路径下是否已有\n非托管原生 Skill?"}
  Scope -->|"具体项目\n&lt;workspace&gt;"| PCheck{"目标路径下是否已有\n用户自建 Skill?"}

  GCheck -->|"是 (原生全局)"| GProtect["只读保护: 界面标记「原生全局」\n禁止误删或覆盖;\n自动联动依赖时自动跳过"]
  GCheck -->|"否"| WriteG["写入 &lt; 1 KB 托管代理\n~/.gemini/config/skills/&lt;dir&gt;/SKILL.md\n(Antigravity 优先级 #3，可覆盖内置)"]

  PCheck -->|"是 (用户自建)"| PProtect["拒绝覆盖并报错保护\n绝不修改用户自建文件"]
  PCheck -->|"否"| WriteP["写入 &lt; 1 KB 托管代理\n&lt;workspace&gt;/.agents/skills/&lt;dir&gt;/SKILL.md\n(Antigravity 优先级 #1，覆盖全局)"]

  WriteG --> AutoLink["若开启「自动联动」:\n两阶段预校验 + 原子写入传递依赖"]
  WriteP --> AutoLink
  AutoLink --> Native["Antigravity 原生 / 实时发现\n并加载对应 Skill"]
```

---

## ✨ 核心特性

| 模块 | 能力说明 |
| :--- | :--- |
| **零污染插件列表** | 仅向模型暴露 1 个 `open_skill_manager` 入口工具；内部管理接口均标记 `_meta.ui.visibility = ["app"]`，不会占用或干扰模型对话工具列表。 |
| **全局 + 分项目双作用域** | 下拉框与项目选择弹窗顶部始终置顶 **「全局」**（`~/.gemini/config/skills`），下方自动发现 Antigravity 本地项目与最近工作区，互不干扰。 |
| **轻量代理 + 原生只读保护** | 开启开关仅写入 `< 1 KB` 带 `managed-by: agy-skill-manager` 标记的轻量代理 `SKILL.md`（不拷贝大目录），关闭/清空仅清理受管代理，**永不删除用户自建 Skill 或 `.agents/skills.json`**。直接平铺在全局目录中的原生 Skill 标记为 **「原生全局」** 并锁定只读。 |
| **依赖自动联动 & 原子批处理** | 自动解析 `../<skill>` 引用和 frontmatter 依赖（支持传递闭包与循环依赖防护）；批量切换采用两阶段预校验，失败不留半成品。 |
| **多目录扫描与增量缓存** | 默认扫描 `~/.gemini/config/skills`，支持切换默认目录和添加任意多个本地附加目录；递归扫描（最多 3 层）并自动过滤自身写入的代理，配合目录/文件签名缓存实现毫秒级刷新。 |
| **双入口会话附加** | 同时注册 `aux_pane`（侧边栏）与 `global`（全局）面板，支持点选单个或多个 Skill 一键附加到下条消息或立即执行。 |
| **跨平台零依赖** | 100% Python 3.9+ 标准库 + 单文件纯原生 HTML/CSS/JS，无任何第三方依赖；Windows / macOS / Linux 安装脚本自动探测可用 `python` / `python3`。 |

---

## 🚀 安装与卸载

> 安装脚本会自动探测当前系统真实可用的 Python 3.9+（在 Windows 上自动跳过 Microsoft Store 占位 `python3.exe` 桩；在 macOS 上自动写入可用 `python3` 绝对路径以适配桌面端精简 `PATH`），并写入已安装插件目录的 `mcp_config.json`。

### Windows（PowerShell）

```powershell
# 安装（或原地覆盖更新）到 %USERPROFILE%\.gemini\config\plugins\agy-skill-manager
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1

# 可选：手动指定 Python 命令或路径
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 -PythonCommand python

# 彻底无残留卸载（移除插件目录与插件数据目录）
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall.ps1
```

### macOS / Linux（Bash / Zsh）

```bash
# 安装（或原地覆盖更新）到 ~/.gemini/config/plugins/agy-skill-manager
bash ./scripts/install.sh

# 可选：手动指定 Python 路径
bash ./scripts/install.sh --python /opt/homebrew/bin/python3

# 彻底无残留卸载
bash ./scripts/uninstall.sh
```

卸载脚本会带路径安全校验，仅清理以下两个目录（不会触碰用户 Skill 源目录及各项目的 `.agents/`）：
- 插件目录：`~/.gemini/config/plugins/agy-skill-manager`
- 插件数据：`~/.gemini/antigravity/plugin_data/agy-skill-manager`

---

## 🛠 MCP 工具一览

| 工具名 | 可见性 | 说明 |
| :--- | :--- | :--- |
| `open_skill_manager` | Model + UI | 打开交互式 Skill Manager 面板（支持 `aux_pane` / `global` 双入口） |
| `sm_get_state` | App-only | 获取扫描目录、发现的 Skill、本地项目列表及全局/项目开启状态 |
| `sm_toggle_skill` | App-only | 切换单个 Skill 的项目级或全局（`__GLOBAL__`）代理开关 |
| `sm_batch_toggle` | App-only | 原子批量切换多个 Skill 开关（支持自动联动前置依赖） |
| `sm_update_roots` | App-only | 修改默认 Skill 目录或增删本地附加扫描目录 |
| `sm_clear_project` | App-only | 清空指定项目或全局目录下所有由本工具写入的受管代理开关 |
| `sm_build_context` | App-only | 为点选的 Skill 生成紧凑上下文文本，供会话一键附加 |

---

## 📁 目录结构

```text
agy-skill-manager/
├── plugin.json                # Antigravity 插件清单
├── mcp_config.json            # MCP Server 启动配置模板
├── README.md                  # 可视化说明文档
├── assets/
│   └── logo.svg               # 插件图标
├── docs/
│   └── ui-preview.svg         # README 界面预览矢量图
├── server/
│   ├── server.py              # 零依赖 Stdio MCP JSON-RPC 2.0 服务端
│   └── skill_store.py         # Skill 扫描、缓存、依赖解析与代理开关核心引擎
├── ui/
│   └── app.html               # 单文件 MCP App 交互面板
├── scripts/
│   ├── install.ps1            # Windows 安装脚本（自动探测 python/python3）
│   ├── uninstall.ps1          # Windows 安全卸载脚本
│   ├── install.sh             # macOS/Linux 安装脚本（纯 LF，自动写入 python3 绝对路径）
│   ├── uninstall.sh           # macOS/Linux 安全卸载脚本
│   └── package.py             # 跨平台发布打包脚本（输出 dist/*.zip）
└── tests/
    └── test_suite.py          # 安全 / 可用性 / 全局模式 / 稳定性 / 性能 / E2E 全套测试
```

---

## 📦 打包与测试

### 运行全套单元测试

```bash
# Windows
python -m unittest discover -s .\tests -v

# macOS / Linux
python3 -m unittest discover -s ./tests -v
```

### 生成可分发发布包（ZIP）

```bash
# 自动读取 plugin.json 版本号，在 dist/ 生成干净压缩包（保留 .sh 可执行权限位，排除缓存文件）
python scripts/package.py
```

输出产物位于 `dist/agy-skill-manager-v<version>.zip`，解压后按对应平台执行 `install.ps1` 或 `install.sh` 即可完成安装。
