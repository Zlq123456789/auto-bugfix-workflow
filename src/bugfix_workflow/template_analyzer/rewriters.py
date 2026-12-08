"""Regex matchers and text-rewriting helpers for cleaning residual template stage references."""

from __future__ import annotations

import re

from bugfix_workflow.models import StageProgress
from bugfix_workflow.template_analyzer.models import RemovedStageRef

_SANDBOX_STAGE_RE = re.compile(
    r"worktree-create|创建隔离环境|隔离分支|独立\s*worktree|detached\s+git\s+worktree",
    re.IGNORECASE,
)
_SANDBOX_REF_RE = re.compile(
    r"--worktree|worktree-create|worktree-cleanup|\bworktree\b|隔离环境|隔离分支|独立工作区|软链\s*node_modules",
    re.IGNORECASE,
)
_INTAKE_STAGE_RE = re.compile(r"拉取单据|需求接收|任务输入|Jira\s*单据", re.IGNORECASE)
_INTAKE_REF_RE = re.compile(r"--post-jira-comment|回写\s*Jira|拉取\s*Jira|Jira\s*单据", re.IGNORECASE)
_PATCH_STAGE_RE = re.compile(r"编写修复|功能实现|执行修改", re.IGNORECASE)
_VERIFY_STAGE_RE = re.compile(r"代码校验|校验测试|结果校验|定向\s*ESLint|verify", re.IGNORECASE)
_DELIVER_STAGE_RE = re.compile(r"提交交付|自检交付|本地交付|deliver", re.IGNORECASE)
_HARDCODED_RUN_ID_RE = re.compile(r"--run-id\s+(?:[0-9a-f]{8,16})\b", re.IGNORECASE)

_GENERIC_STAGE_KEYS = {
    "step_1",
    "step_2",
    "step_3",
    "step_4",
    "step_5",
    "step_6",
    "step_7",
    "step_8",
    "node_1",
    "node_2",
}
_COMMON_CLI_TOKENS = {
    "--run-id",
    "--branch",
    "--new-branch",
    "--submit-mr",
    "--typecheck",
    "--unit-test",
    "--max-warnings",
    "--post-jira-comment",
    "bugfix_ops.sh",
    "step-update",
    "plan-set",
    "git-push",
    "ai_task",
    "git_push",
    "git_merge",
    "shell_cmd",
    "node_modules",
}


def _stage_text(st: StageProgress | RemovedStageRef) -> str:
    return "\n".join(filter(None, [st.label, st.description, st.instruction]))


def _has_capability(
    enabled_stages: list[StageProgress],
    canonical_key: str,
    pattern: re.Pattern[str],
) -> bool:
    for st in enabled_stages:
        if st.key == canonical_key:
            return True
        if pattern.search(_stage_text(st)):
            return True
    return False


def _tidy_text(text: str) -> str:
    """Normalize punctuation and whitespace left behind after phrase removal."""
    if not text:
        return ""
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line
        line = re.sub(r"[ \t]{2,}", " ", line)
        line = re.sub(r"\s+([，,。；;：:）)])", r"\1", line)
        line = re.sub(r"([（(])\s+", r"\1", line)
        line = re.sub(r"[，,、]\s*(?=[，,、。；;）)]|$)", "", line)
        line = re.sub(r"(?:^|\s)[及和与]\s*$", "", line)
        line = re.sub(r"^[，,、；;\s]+", "", line)
        line = line.rstrip()
        lines.append(line)
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def _strip_sandbox_refs(text: str) -> tuple[str, list[str]]:
    """Remove worktree/sandbox assumptions and rewrite them to direct workspace phrasing."""
    if not text:
        return text, []
    matched: list[str] = []
    out = text

    patterns: list[tuple[str, re.Pattern[str], str]] = [
        (
            "worktree-cleanup",
            re.compile(r"(?:以及|及|并|和|、|,|，)?\s*`?worktree-cleanup`?(?:\s*(?:清理|删除)(?:临时)?\s*worktree)?", re.IGNORECASE),
            "",
        ),
        (
            "worktree-create",
            re.compile(r"(?:以及|及|并|和|、|,|，)?\s*`?worktree-create[^`\n，。,；;]*`?", re.IGNORECASE),
            "",
        ),
        (
            "--worktree",
            re.compile(r"\s*--worktree(?:=[^\s`\n]+|\s+(?:<[^>]+>|\"[^\"]+\"|'[^']+'|\$\{?[A-Za-z0-9_]+\}?|[^\s`\n，。,；;]+))?", re.IGNORECASE),
            "",
        ),
        (
            "软链 node_modules",
            re.compile(r"(?:并|且|,|，)?\s*软链\s*node_modules", re.IGNORECASE),
            "",
        ),
        (
            "在 worktree 内",
            re.compile(r"在\s*(?:隔离\s*)?worktree\s*(?:目录|环境)?\s*[内中里]", re.IGNORECASE),
            "在当前工作区内",
        ),
        (
            "在隔离环境内",
            re.compile(r"在\s*(?:隔离环境|隔离分支|独立工作区)\s*[内中里]", re.IGNORECASE),
            "在当前工作区内",
        ),
        (
            "隔离环境",
            re.compile(r"创建隔离环境|隔离环境|隔离分支|独立\s*worktree|独立工作区", re.IGNORECASE),
            "当前工作区",
        ),
        (
            "worktree",
            re.compile(r"\bworktree\b", re.IGNORECASE),
            "当前工作区",
        ),
    ]

    for label, pat, repl in patterns:
        if pat.search(out):
            if label not in matched:
                matched.append(label)
            out = pat.sub(repl, out)

    out = _tidy_text(out)
    return out, matched


def _strip_intake_refs(text: str) -> tuple[str, list[str]]:
    if not text:
        return text, []
    matched: list[str] = []
    out = text
    rules = [
        (
            "--post-jira-comment",
            re.compile(r"(?:以及|及|并|和|、|,|，)?\s*(?:传入\s*)?`?--post-jira-comment`?", re.IGNORECASE),
            "",
        ),
        (
            "回写 Jira",
            re.compile(r"(?:以及|及|并|和|、|,|，)?\s*回写\s*Jira(?:\s*评论)?", re.IGNORECASE),
            "",
        ),
        (
            "拉取单据",
            re.compile(r"(?:以及|及|并|和|、|,|，)?\s*(?:拉取|读取)\s*Jira\s*单据(?:与截图)?", re.IGNORECASE),
            "",
        ),
    ]
    for label, pat, repl in rules:
        if pat.search(out):
            matched.append(label)
            out = pat.sub(repl, out)
    return _tidy_text(out), matched


def _strip_patch_refs(text: str) -> tuple[str, list[str]]:
    if not text:
        return text, []
    matched: list[str] = []
    out = text
    rules = [
        (
            "回到修改节点",
            re.compile(r"[；;,，]?\s*(?:不通过|失败)?\s*则?(?:回到|返回)(?:修改|编写修复|功能实现)节点(?:[（(][^）)]*[）)])?", re.IGNORECASE),
            "",
        ),
    ]
    for label, pat, repl in rules:
        if pat.search(out):
            matched.append(label)
            out = pat.sub(repl, out)
    return _tidy_text(out), matched


def _strip_verify_refs(text: str) -> tuple[str, list[str]]:
    if not text:
        return text, []
    matched: list[str] = []
    out = text
    if re.search(r"校验通过后", out):
        matched.append("校验通过后")
        out = re.sub(r"校验通过后", "确认修改无误后", out)
    if re.search(r"运行定向\s*ESLint|代码校验|结果校验", out):
        matched.append("校验步骤引用")
        out = re.sub(r"(?:以及|及|并|和|、|,|，)?\s*(?:等待)?(?:代码校验|校验测试|结果校验)(?:通过后)?", "", out)
    return _tidy_text(out), matched


def _extract_custom_terms(
    removed: RemovedStageRef,
    enabled_stages: list[StageProgress],
) -> list[str]:
    """Extract distinctive label, key, and unique command tokens for an arbitrary deleted node."""
    enabled_blobs = "\n".join(_stage_text(s) for s in enabled_stages).lower()
    enabled_own_ids = {s.key.lower() for s in enabled_stages} | {s.label.strip().lower() for s in enabled_stages if s.label.strip()}
    terms: list[str] = []

    clean_label = (removed.label or "").strip()
    if len(clean_label) >= 2 and clean_label.lower() not in enabled_own_ids:
        terms.append(clean_label)

    clean_key = (removed.key or "").strip()
    if (
        clean_key
        and clean_key.lower() not in _GENERIC_STAGE_KEYS
        and clean_key.lower() not in enabled_own_ids
        and len(clean_key) >= 3
    ):
        terms.append(clean_key)

    source_blob = f"{removed.description}\n{removed.instruction}"
    candidates = re.findall(r"`([A-Za-z0-9_.-]{3,})`|\b([a-zA-Z][a-zA-Z0-9_-]{2,}(?:-[a-zA-Z0-9_-]+|\.(?:sh|py|ts|js)))\b", source_blob)
    for g1, g2 in candidates:
        tok = (g1 or g2).strip()
        low = tok.lower()
        if not tok or len(tok) < 4:
            continue
        if low in _COMMON_CLI_TOKENS or low in enabled_own_ids:
            continue
        if low in enabled_blobs and tok in terms:
            continue
        if tok not in terms:
            terms.append(tok)
    return terms


def _strip_custom_term(text: str, term: str, is_key: bool = False) -> tuple[str, bool]:
    if not text or not term:
        return text, False
    escaped = re.escape(term)
    if is_key and re.fullmatch(r"[A-Za-z0-9_-]+", term):
        core = rf"\b{escaped}\b"
    else:
        core = escaped

    if not re.search(core, text, flags=re.IGNORECASE):
        return text, False

    out = text
    phrase_patterns = [
        re.compile(rf"(?:以及|及|并|和|、|,|，)?\s*(?:参考|依赖|前置(?:步骤|节点)?|复用|调用|执行|等待)?\s*[「《\"'`]?\s*{core}\s*[」》\"'`]?(?:节点|步骤)?(?:\s*的?(?:结果|输出|产物|后))?", re.IGNORECASE),
    ]
    for pat in phrase_patterns:
        out = pat.sub("", out)
    return _tidy_text(out), True


def _normalize_hardcoded_run_id(text: str) -> tuple[str, bool]:
    if not text or not _HARDCODED_RUN_ID_RE.search(text):
        return text, False
    return _HARDCODED_RUN_ID_RE.sub("--run-id <run_id>", text), True
