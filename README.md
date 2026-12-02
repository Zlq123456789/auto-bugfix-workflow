# Auto Bugfix Workflow (`ha-car-factory-web`)

面向 `/Users/zlq/code/wqgk/ha-car-factory-web`（JeecgBoot Vue 3 + TypeScript + Vite + pnpm）的自主修 Bug 工作流，默认采用 **免 Key Antigravity Skill 模式**（直接复用当前登录的 Antigravity 会话进行看图分析、规范检查与代码修复），同时保留可选的独立 LangGraph / Web 控制台模式。

---

## 推荐用法：免 Key Antigravity 插件 / Skill 模式

已为你安装全局插件：`~/.gemini/config/plugins/ha-auto-bugfix/`（内含 Skill：`~/.gemini/config/plugins/ha-auto-bugfix/skills/ha-auto-bugfix/SKILL.md`）。

### 0. 打开面板的两个入口

- **左侧栏**：`插件 → HA Auto Bugfix`（Antigravity 原生渲染）。
- **输入框底部**：模型名 / token 速度后面的 **Bugfix** 按钮，点一下直接在当前对话的**右侧面板（`aux_pane`）**打开插件面板，绑定当前对话与当前模型。

底部按钮由 `native/composer-entry/` 注入：`ui_injector.start_injector()` 在 MCP 服务启动时拉起 `main.mjs`，后者通过 CDP 把按钮挂到 `[data-agent-composer-root]` 工具栏（优先直接触发当前对话右侧面板打开 `HA Auto Bugfix`，降级走 `⋮ → Plugins`）。单实例锁 + 页面内 MutationObserver，重渲染后自动补回。
不想用可设 `HA_BUGFIX_NO_UI_ENTRY=1`；开机自启的守护文件是 `~/Library/LaunchAgents/com.ha-auto-bugfix.composer-entry.plist`（删除即彻底移除）。

### 1. 配置 Jira 与 GitLab 凭据（无需 `GEMINI_API_KEY`）

编辑 [`.env`](file:///Users/zlq/code/wqgk/auto-bugfix-workflow/.env)（如不存在可从 `.env.example` 复制）：
- `JIRA_TOKEN`（PAT）或 `JIRA_AUTH_TYPE=basic` + `JIRA_USERNAME` / `JIRA_PASSWORD`
- `GITLAB_PRIVATE_TOKEN`：自建 GitLab Personal Access Token（需 `api` 和 `write_repository` 权限）

### 2. 检查环境

```bash
uv run bugfix check-env
```

### 3. 直接在 Antigravity 对话中触发

无需启动额外服务，直接在 Antigravity 对话里说即可（会自动激活 `ha-auto-bugfix`）：
- **查看我的 Jira 问题**：`"帮我拉一下 Jira HAFACTORY 中仅我的待修复问题"`
- **按单号自动修复**：`"帮我修复 HAFACTORY-123，先在本地校验看下 diff"` 或 `"帮我修复 HAFACTORY-123 并提交 MR"`
- **文字 + 截图修复**：直接把页面报错截图粘贴到对话框并描述现象，要求修复

---

## 底层免 Key 工具命令 (`bugfix ops`)

Skill 内部通过 `~/.gemini/config/plugins/ha-auto-bugfix/skills/ha-auto-bugfix/scripts/bugfix_ops.sh` 调用以下命令，也可手动在终端测试：

```bash
uv run bugfix ops jira-list
uv run bugfix ops jira-fetch HAFACTORY-123
uv run bugfix ops worktree-create --issue-key HAFACTORY-123
uv run bugfix ops verify --worktree <worktree_path>
uv run bugfix ops deliver --worktree <worktree_path> --branch <branch> --scope 订单开票 --subject 修复按钮异常 --issue-key HAFACTORY-123 [--submit-mr]
uv run bugfix ops worktree-cleanup --worktree <worktree_path>
```

---

## 安全护栏

- **Worktree 隔离**：每次修复在 `.worktrees/` 下基于 `origin/dev` 创建独立分支并软链 `node_modules`，绝不污染业务工作目录。
- **规则强制路由**：修改前自动读取 `GEMINI.md` 与匹配的 `.cursor/rules/*.mdc`。
- **高风险路径保护**：未经确认不改动 `.env*`、`vite.config.*`、`package.json`、`src/utils/http/axios/`、`src/router/guard/`。
- **默认 Dry-Run**：未加 `--submit-mr` 时仅本地提交与校验，不推远程也不提 MR；绝不自动合并 MR。

---

## 备选模式：独立 CLI / Web 控制台（需填写 `GEMINI_API_KEY`）

如果后续希望在脱离 Antigravity 的 CI/后台服务器上运行，在 `.env` 中填入 `GEMINI_API_KEY` 后可执行 `uv run bugfix web` 或 `uv run bugfix jira run <ISSUE_KEY>`。
