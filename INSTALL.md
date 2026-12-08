# 客户端快速安装指南

本文档说明如何通过 Git 拉取 `auto-bugfix-workflow` 项目，并快速配置与安装到 **Antigravity 客户端**。

---

## 1. 环境要求

- **Git**
- **Python >= 3.11**
- **uv**（Python 包与虚拟环境管理工具，推荐：`curl -LsSf https://astral.sh/uv/install.sh | sh`）
- **Node.js**（可选，仅使用 MCP Bridge / 输入框底部快捷入口时需要）
- **Antigravity 客户端**

---

## 2. 拉取项目并安装依赖

```bash
git clone https://github.com/Zlq123456789/auto-bugfix-workflow.git
cd auto-bugfix-workflow

# 根据 pyproject.toml 与 uv.lock 创建 .venv 并安装全部依赖
uv sync
```

---

## 3. 配置环境变量（`.env`）

从模板复制配置文件：

```bash
cp .env.example .env
```

编辑 `.env`，重点修改以下本机路径与凭据：

1. **目标仓库与工作目录**（必须改为本机实际路径）：
   ```ini
   TARGET_REPO_PATH=/你的本机路径/ha-car-factory-web
   TARGET_COMMIT_BRANCH=zlq-dev-bug
   TARGET_BASE_BRANCH=dev
   WORKTREE_ROOT=/你的本机路径/auto-bugfix-workflow/.worktrees
   RUNS_DIR=/你的本机路径/auto-bugfix-workflow/.runs
   ```
2. **Jira 凭据**（免 Key 模式必需）：
   ```ini
   JIRA_BASE_URL=http://jira.imeshcloud.com
   JIRA_AUTH_TYPE=basic
   JIRA_USERNAME=你的账号
   JIRA_PASSWORD=你的密码
   # 若使用 PAT，则设 JIRA_AUTH_TYPE=pat 并填写 JIRA_TOKEN
   ```
3. **GitLab 凭据**（如需自动提交 MR）：
   ```ini
   GITLAB_BASE_URL=http://172.16.252.110:8090
   GITLAB_PROJECT_PATH=mes-car/ha-car-factory/ha-car-factory-web
   GITLAB_PRIVATE_TOKEN=你的GitLab_PAT
   ```

验证环境与连通性：

```bash
uv run bugfix check-env
```

---

## 4. 安装到 Antigravity 客户端

> **注意**：当前 Git 仓库包含后端 CLI、Web 控制台与 MCP Server（`bugfix_workflow.mcp_server`）；完整插件包（`plugin.json`、`skills/ha-auto-bugfix/`、`mcp-bridge/`、`native/composer-entry/`）位于本机 `~/.gemini/config/plugins/ha-auto-bugfix/`，尚未纳入本仓库跟踪。

### 方式一：仅接入 MCP Server（克隆仓库即可直接使用）

在 Antigravity 客户端的 MCP 配置中添加以下服务（将 `/你的本机路径/auto-bugfix-workflow` 替换为实际克隆目录）：

```json
{
  "mcpServers": {
    "workbench": {
      "command": "/你的本机路径/auto-bugfix-workflow/.venv/bin/python",
      "args": ["-m", "bugfix_workflow.mcp_server"]
    }
  }
}
```

### 方式二：安装完整 Antigravity 插件（含侧边栏面板、Skill 与底部入口）

如果已有团队成员导出的 `ha-auto-bugfix` 插件目录，将其放到 Antigravity 全局插件目录：

```bash
mkdir -p ~/.gemini/config/plugins
cp -r /path/to/ha-auto-bugfix ~/.gemini/config/plugins/ha-auto-bugfix
```

然后修改插件内两处硬编码路径，将其指向你本机的仓库目录（`/你的本机路径/auto-bugfix-workflow`）：

1. **`~/.gemini/config/plugins/ha-auto-bugfix/mcp_config.json`**：
   ```json
   {
     "mcpServers": {
       "workbench": {
         "command": "/你的本机路径/auto-bugfix-workflow/.venv/bin/python",
         "args": ["-m", "bugfix_workflow.mcp_server"]
       }
     }
   }
   ```
2. **`~/.gemini/config/plugins/ha-auto-bugfix/skills/ha-auto-bugfix/scripts/bugfix_ops.sh`**：
   ```bash
   #!/usr/bin/env bash
   set -euo pipefail
   export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
   cd /你的本机路径/auto-bugfix-workflow
   exec uv run bugfix ops "$@"
   ```

若插件目录下的 `mcp-bridge/` 未包含 `node_modules` 或构建产物，可执行：

```bash
cd ~/.gemini/config/plugins/ha-auto-bugfix/mcp-bridge
npm install
```

> 如不需要输入框底部的快捷入口按钮，可设置环境变量 `HA_BUGFIX_NO_UI_ENTRY=1`。

---

## 5. 启动与验证

1. 重启或刷新 **Antigravity 客户端**，确认插件 / MCP 服务 `workbench` 已加载。
2. 在插件列表打开 **AutoFlow** 面板，或在对话中直接发送：
   - `帮我拉一下 Jira HAFACTORY 中仅我的待修复问题`
   - `帮我修复 HAFACTORY-123，先在本地校验看 diff`
3. （可选）如需独立启动本地 Web 控制台：
   ```bash
   uv run bugfix web
   ```
