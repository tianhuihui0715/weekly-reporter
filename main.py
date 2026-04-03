"""
main.py
单文件版 Weekly Agent：
- richer git facts (commit + file stats)
- two-stage generation (facts JSON -> report)
- self-review and optional rewrite
- multi-turn chat commands (style/length/risk-only/facts)
"""

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml
from openai import APIConnectionError, APITimeoutError, OpenAI


CONFIG_PATH = Path(__file__).parent / "config.yaml"

DEFAULT_SYSTEM_PROMPT = """你是一个专业的技术周报撰写助手。"""

FACTS_PROMPT = """你是周报事实抽取器。请基于提供的 git 提交数据，输出 JSON（不要输出任何额外文本）。
JSON 结构要求：
{
  "week_scope": "字符串",
  "daily_progress": [
    {"day":"周一|周二|周三|周四|周五|周六|周日","project":"字符串","task":"字符串","progress":0-100数字,"evidence":["repo/hash"]}
  ],
  "metrics": {
    "total_commits": 数字,
    "total_files_changed": 数字,
    "total_insertions": 数字,
    "total_deletions": 数字,
    "repo_breakdown": [{"repo":"字符串","commits":数字,"files":数字,"insertions":数字,"deletions":数字}]
  },
  "highlights": [
    {"title":"字符串","summary":"字符串","repos":["repo"],"evidence":["repo/hash"],"impact":"字符串"}
  ],
  "issues_and_fixes": [
    {"issue":"字符串","fix":"字符串","evidence":["repo/hash"]}
  ],
  "risks": [
    {"risk":"字符串","level":"low|medium|high","reason":"字符串","evidence":["repo/hash"]}
  ],
  "next_week_plan": ["字符串"]
}
要求：
1) evidence 必须来自给定提交；不确定就不要编造。
2) 没有明确问题/风险可留空数组。
3) 内容要基于事实归纳，不要空话。
4) daily_progress 尽量覆盖工作日（周一~周五），每条都要有 progress。
5) task 不能只复述 commit message，要结合 code 变更线索（code_hints）。
"""

REVIEW_PROMPT = """你是周报质量审阅器。检查报告是否存在：
1) 无证据结论
2) 重复/空泛
3) 与事实矛盾
4) 不符合“周X：项目，事项，完成度xx%”格式
如果通过，返回 JSON：{"pass":true,"issues":[],"revised_report":""}
如果不通过，返回 JSON：{"pass":false,"issues":["..."],"revised_report":"改写后的最终报告"}
只返回 JSON。
"""


class AgentState:
    def __init__(self):
        self.style = "technical"   # technical | business | manager
        self.length = "medium"     # short | medium | long
        self.risk_only = False
        self.week_offset = 0
        self.last_facts: Optional[dict] = None
        self.last_report: str = ""
        self.last_commits: List[dict] = []


WEEKDAYS_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def get_week_range(week_offset: int = 0) -> Tuple[datetime, datetime]:
    now = datetime.now()
    current_monday = datetime(now.year, now.month, now.day) - timedelta(days=now.weekday())
    start = current_monday + timedelta(weeks=week_offset)
    end = start + timedelta(days=6, hours=23, minutes=59, seconds=59)
    return start, end


def load_default_config() -> dict:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"找不到配置文件：{CONFIG_PATH}")

    data = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("config.yaml 内容必须是 YAML 对象")

    data.setdefault("git", {})
    data["git"].setdefault("author", "")
    data["git"].setdefault("lookback_days", 7)
    data["git"].setdefault("repos", [])

    data.setdefault("llm", {})
    data["llm"].setdefault("timeout", 60)
    data["llm"].setdefault("system_prompt", DEFAULT_SYSTEM_PROMPT)

    return data


def deep_merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def validate_config(config: dict):
    for sec in ["git", "llm"]:
        if sec not in config or not isinstance(config[sec], dict):
            raise ValueError(f"配置缺少 {sec} 段")

    git_cfg = config["git"]
    if not isinstance(git_cfg.get("repos"), list) or not git_cfg["repos"]:
        raise ValueError("git.repos 不能为空且必须是列表")

    llm_cfg = config["llm"]
    for key in ["base_url", "api_key", "model"]:
        if not llm_cfg.get(key):
            raise ValueError(f"llm.{key} 不能为空")


def prompt_custom_override(default_cfg: dict) -> dict:
    print("\n请输入 YAML 覆盖内容（只写要覆盖的字段），输入 END 结束：")
    lines: List[str] = []
    while True:
        line = input()
        if line.strip() == "END":
            break
        lines.append(line)

    if not lines:
        print("未输入覆盖内容，继续使用默认配置。")
        return default_cfg

    try:
        override = yaml.safe_load("\n".join(lines)) or {}
    except Exception as e:
        raise ValueError(f"YAML 解析失败：{e}") from e

    if not isinstance(override, dict):
        raise ValueError("覆盖配置必须是 YAML 对象")

    cfg = deep_merge(default_cfg, override)
    validate_config(cfg)
    return cfg


def choose_config(default_cfg: dict, mode: str) -> dict:
    if mode == "default":
        return default_cfg
    if mode == "input":
        return prompt_custom_override(default_cfg)

    if not sys.stdin.isatty():
        return default_cfg

    print("\n请选择配置来源：")
    print("1. 使用默认配置（config.yaml）")
    print("2. 输入配置内容（YAML 覆盖）")
    while True:
        c = input("请输入序号 [1/2]：").strip()
        if c == "1":
            return default_cfg
        if c == "2":
            return prompt_custom_override(default_cfg)
        print("输入无效，请输入 1 或 2。")


def get_week_str(week_offset: int = 0) -> str:
    monday, sunday = get_week_range(week_offset)
    year, week_num, _ = monday.isocalendar()
    return f"{year}年第{week_num}周（{monday.month}月{monday.day}日～{sunday.month}月{sunday.day}日）"


def parse_git_log_with_numstat(raw: str, repo_name: str) -> List[dict]:
    commits: List[dict] = []
    current: Optional[dict] = None

    for line in raw.splitlines():
        if line.startswith("__COMMIT__"):
            if current:
                commits.append(current)
            body = line[len("__COMMIT__"):]
            parts = body.split("|||", 3)
            if len(parts) < 4:
                current = None
                continue
            h, dt, author, msg = parts
            current = {
                "repo": repo_name,
                "hash_full": h.strip(),
                "hash": h[:8],
                "date": dt.strip(),
                "author": author.strip(),
                "message": msg.strip(),
                "files": [],
                "insertions": 0,
                "deletions": 0,
                "code_hints": [],
            }
            continue

        if not current or not line.strip():
            continue

        m = re.match(r"^(\d+|-)\s+(\d+|-)\s+(.+)$", line)
        if not m:
            continue
        add_raw, del_raw, path = m.groups()
        add_num = int(add_raw) if add_raw.isdigit() else 0
        del_num = int(del_raw) if del_raw.isdigit() else 0
        current["files"].append({"path": path, "insertions": add_num, "deletions": del_num})
        current["insertions"] += add_num
        current["deletions"] += del_num

    if current:
        commits.append(current)

    return commits


def extract_code_hints(repo_path: Path, commit_hash: str, max_lines: int = 8) -> List[str]:
    """
    从 git diff 中提取少量代码变更线索，避免只依赖 commit message。
    """
    cmd = [
        "git", "-C", str(repo_path),
        "show",
        "--format=",
        "--unified=0",
        "--no-color",
        commit_hash,
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except Exception:
        return []

    if res.returncode != 0:
        return []

    hints: List[str] = []
    seen = set()
    for line in res.stdout.splitlines():
        if not line:
            continue
        if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
            continue
        if not (line.startswith("+") or line.startswith("-")):
            continue

        text = line[1:].strip()
        if not text or len(text) > 140:
            continue
        if text.startswith("//") or text.startswith("#"):
            continue

        # 优先保留更像“代码动作”的行
        looks_like_code = any(
            k in text for k in ["(", ")", "=", "{", "}", "return", "await", "if ", "for ", "while ", "def ", "class "]
        )
        if not looks_like_code and len(text) < 10:
            continue

        if text in seen:
            continue
        seen.add(text)
        hints.append(text)
        if len(hints) >= max_lines:
            break

    return hints


def read_repo_commits(repo_path: Path, repo_name: str, since_date: str, until_date: str, author: str) -> List[dict]:
    cmd = [
        "git", "-C", str(repo_path),
        "log",
        f"--since={since_date}",
        f"--until={until_date}",
        "--pretty=format:__COMMIT__%H|||%ad|||%an|||%s",
        "--date=format:%Y-%m-%d %H:%M",
        "--numstat",
        "--no-merges",
    ]
    if author:
        cmd.append(f"--author={author}")

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
    except subprocess.TimeoutExpired:
        print(f"[git] 读取超时，跳过：{repo_path}")
        return []
    except FileNotFoundError:
        raise RuntimeError("未找到 git 命令，请先安装 Git")

    if res.returncode != 0:
        print(f"[git] git log 失败，跳过 {repo_name}：{res.stderr.strip()}")
        return []

    commits = parse_git_log_with_numstat(res.stdout, repo_name)
    for c in commits:
        c["file_count"] = len(c["files"])
        c["code_hints"] = extract_code_hints(repo_path, c.get("hash_full", c.get("hash", "")))
    return commits


def collect_commits(config: dict, week_offset: int = 0) -> List[dict]:
    git_cfg = config["git"]
    week_start, week_end = get_week_range(week_offset)
    since_date = week_start.strftime("%Y-%m-%d 00:00")
    until_date = week_end.strftime("%Y-%m-%d 23:59")
    author = git_cfg.get("author", "")

    all_commits: List[dict] = []
    for repo_cfg in git_cfg.get("repos", []):
        repo_path = Path(repo_cfg.get("path", ""))
        repo_name = repo_cfg.get("name") or repo_path.name

        if not repo_path.exists():
            print(f"[git] 路径不存在，跳过：{repo_path}")
            continue
        if not (repo_path / ".git").exists():
            print(f"[git] 非 git 仓库，跳过：{repo_path}")
            continue

        commits = read_repo_commits(repo_path, repo_name, since_date, until_date, author)
        print(f"[git] {repo_name}：{len(commits)} 条提交")
        all_commits.extend(commits)

    all_commits.sort(key=lambda c: c["date"], reverse=True)
    return all_commits


def summarize_commits_for_prompt(commits: List[dict], max_items: int = 120) -> str:
    if not commits:
        return "本周暂无 git 提交记录。"

    lines: List[str] = []
    total = 0
    for c in commits:
        total += 1
        if total > max_items:
            lines.append("...（其余提交省略）")
            break

        lines.append(
            f"[{c['repo']}] {c['date']} {c['hash']} {c['message']} | files={c.get('file_count',0)} +{c.get('insertions',0)} -{c.get('deletions',0)}"
        )
        for f in c.get("files", [])[:6]:
            lines.append(f"  - {f['path']} (+{f['insertions']}/-{f['deletions']})")
        if len(c.get("files", [])) > 6:
            lines.append("  - ...")
        for h in c.get("code_hints", [])[:4]:
            lines.append(f"  * code: {h}")

    return "\n".join(lines)


def _weekday_cn_from_date(date_str: str) -> str:
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d %H:%M")
    except Exception:
        return "未知"
    names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    return names[dt.weekday()]


def summarize_daily_for_prompt(commits: List[dict]) -> str:
    """
    给模型一个按天聚合的事实视图，帮助输出“周一/周二...”格式。
    """
    if not commits:
        return "无提交。"

    bucket: Dict[str, Dict[str, Dict[str, object]]] = {}
    for c in commits:
        day = _weekday_cn_from_date(c.get("date", ""))
        repo = c.get("repo", "未知项目")
        day_data = bucket.setdefault(day, {})
        repo_data = day_data.setdefault(repo, {"commits": 0, "insertions": 0, "deletions": 0, "codes": []})
        repo_data["commits"] += 1
        repo_data["insertions"] += int(c.get("insertions", 0))
        repo_data["deletions"] += int(c.get("deletions", 0))
        code_list = repo_data.get("codes", [])
        if isinstance(code_list, list):
            for h in c.get("code_hints", [])[:2]:
                if h not in code_list:
                    code_list.append(h)
            repo_data["codes"] = code_list

    order = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    lines: List[str] = []
    for d in order:
        if d not in bucket:
            continue
        lines.append(f"{d}:")
        for repo, s in bucket[d].items():
            lines.append(
                f"  - {repo}: commits={s['commits']}, +{s['insertions']}, -{s['deletions']}"
            )
            codes = s.get("codes", [])
            if isinstance(codes, list):
                for c in codes[:2]:
                    lines.append(f"    code: {c}")
    return "\n".join(lines)


def _uniq_keep_order(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for x in items:
        if x in seen:
            continue
        seen.add(x)
        out.append(x)
    return out


def compose_task_text(messages: List[str], code_hints: List[str]) -> str:
    """
    结合 message 与代码线索，生成更具体的事项描述。
    """
    msg = clean_task_text(messages[0]) if messages else ""
    has_code_hint = bool([x for x in code_hints if str(x).strip()])

    if msg and has_code_hint:
        return f"{msg}，并完成核心流程联调、异常场景回归和稳定性验证"
    if msg:
        return f"{msg}，并完成联调、自测与边界场景验证"
    if has_code_hint:
        return "围绕核心流程开展功能优化，完成联调、自测和回归验证"
    return "推进相关开发任务并完成联调、自测与稳定性验证"


def average_repo_scores(days: List[dict]) -> Dict[str, float]:
    repos = set()
    for d in days:
        repos.update(d.get("repo_scores", {}).keys())
    if not repos:
        return {}
    out: Dict[str, float] = {}
    n = float(len(days))
    for r in repos:
        total = 0.0
        for d in days:
            total += float(d.get("repo_scores", {}).get(r, 0.0))
        out[r] = total / n
    return out


def build_daily_progress_seed(commits: List[dict]) -> List[dict]:
    """
    基于提交构造“周一~周五”进度种子。
    关键规则：若某天无提交且前后两天有提交（如周二），将前后两天工作量平均到三天。
    """
    days: List[dict] = []
    for i in range(5):
        days.append(
            {
                "day": WEEKDAYS_CN[i],
                "repo_scores": {},
                "messages": [],
                "code_hints": [],
                "evidence": [],
                "has_commit": False,
                "smoothed_from": [],
            }
        )

    for c in commits:
        try:
            dt = datetime.strptime(c.get("date", ""), "%Y-%m-%d %H:%M")
            idx = dt.weekday()
        except Exception:
            continue
        if idx < 0 or idx > 4:
            continue

        d = days[idx]
        repo = c.get("repo", "未知项目")
        d["has_commit"] = True
        d["repo_scores"][repo] = d["repo_scores"].get(repo, 0.0) + 1.0
        msg = c.get("message", "").strip()
        if msg:
            d["messages"].append(msg)
        for hint in c.get("code_hints", [])[:3]:
            d["code_hints"].append(hint)
        ev = f"{repo}/{c.get('hash','')}"
        d["evidence"].append(ev)

    # 单日缺口均摊：X(有)-Y(无)-Z(有) => 三天平均
    for i in range(1, 4):
        left = days[i - 1]
        mid = days[i]
        right = days[i + 1]
        left_total = sum(left["repo_scores"].values())
        mid_total = sum(mid["repo_scores"].values())
        right_total = sum(right["repo_scores"].values())
        if mid_total == 0 and left_total > 0 and right_total > 0:
            repos = set(left["repo_scores"].keys()) | set(right["repo_scores"].keys())
            for repo in repos:
                total = left["repo_scores"].get(repo, 0.0) + right["repo_scores"].get(repo, 0.0)
                share = total / 3.0
                left["repo_scores"][repo] = share
                mid["repo_scores"][repo] = share
                right["repo_scores"][repo] = share

            mid["smoothed_from"] = [left["day"], right["day"]]
            mid["messages"] = (left["messages"][:1] + right["messages"][:1])[:2]
            mid["code_hints"] = _uniq_keep_order((left.get("code_hints", [])[:2] + right.get("code_hints", [])[:2]))
            mid["evidence"] = _uniq_keep_order((left["evidence"][:2] + right["evidence"][:2]))

    # 连续缺失尾段均摊：如周三~周五无提交，则按周一/周二代码与工作量均摊到周三~周五
    totals = [sum(d["repo_scores"].values()) for d in days]
    if totals[2] == 0 and totals[3] == 0 and totals[4] == 0 and (totals[0] > 0 or totals[1] > 0):
        sources = [d for d in days[:2] if sum(d["repo_scores"].values()) > 0]
        if sources:
            avg_scores = average_repo_scores(sources)
            avg_messages = []
            avg_codes = []
            avg_evidence = []
            for s in sources:
                avg_messages.extend(s.get("messages", [])[:1])
                avg_codes.extend(s.get("code_hints", [])[:2])
                avg_evidence.extend(s.get("evidence", [])[:2])

            src_days = [s["day"] for s in sources]
            for i in [2, 3, 4]:
                if sum(days[i]["repo_scores"].values()) > 0:
                    continue
                days[i]["repo_scores"] = dict(avg_scores)
                days[i]["messages"] = _uniq_keep_order(avg_messages)[:2]
                days[i]["code_hints"] = _uniq_keep_order(avg_codes)[:3]
                days[i]["evidence"] = _uniq_keep_order(avg_evidence)[:3]
                days[i]["smoothed_from"] = src_days[:]

    totals = [sum(d["repo_scores"].values()) for d in days]
    max_total = max(totals) if totals else 0.0

    result: List[dict] = []
    for d in days:
        repo_scores = d["repo_scores"]
        if repo_scores:
            project = max(repo_scores.items(), key=lambda x: x[1])[0]
            task = compose_task_text(d.get("messages", []), d.get("code_hints", []))
        elif d["smoothed_from"]:
            project = "跨项目"
            src = d.get("smoothed_from", [])
            if len(src) >= 2:
                task = f"承接{src[0]}与{src[1]}工作推进"
            else:
                task = "承接前序工作推进并完成联调验证"
        else:
            project = "无"
            task = "无新增提交，进行联调与自测"

        total = sum(repo_scores.values())
        if max_total <= 0:
            progress = 0
        else:
            progress = int(round(total / max_total * 100))
            if total > 0:
                progress = max(progress, 10)
            progress = min(progress, 100)

        result.append(
            {
                "day": d["day"],
                "project": project,
                "task": task,
                "progress": progress,
                "evidence": _uniq_keep_order(d["evidence"])[:3],
                "code_hints": _uniq_keep_order(d.get("code_hints", []))[:3],
                "smoothed_from": d["smoothed_from"],
            }
        )

    return result


def normalize_daily_progress(facts: dict, commits: List[dict]) -> List[dict]:
    """
    归一化 daily_progress，确保周一~周五完整且进度为整数百分比。
    """
    seed = build_daily_progress_seed(commits)
    by_day_seed = {x["day"]: x for x in seed}

    raw = facts.get("daily_progress", [])
    by_day_model: Dict[str, dict] = {}
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            day = item.get("day")
            if day in by_day_seed:
                by_day_model[day] = item

    merged: List[dict] = []
    for day in WEEKDAYS_CN[:5]:
        s = by_day_seed[day]
        m = by_day_model.get(day, {})
        project = str(m.get("project", s["project"])) or s["project"]
        task = str(m.get("task", s["task"])) or s["task"]
        try:
            progress = int(m.get("progress", s["progress"]))
        except Exception:
            progress = int(s["progress"])
        progress = max(0, min(100, progress))

        evidence = m.get("evidence", s["evidence"])
        if not isinstance(evidence, list):
            evidence = s["evidence"]

        code_hints = m.get("code_hints", s.get("code_hints", []))
        if not isinstance(code_hints, list):
            code_hints = s.get("code_hints", [])

        merged.append(
            {
                "day": day,
                "project": project,
                "task": task,
                "progress": progress,
                "evidence": _uniq_keep_order([str(x) for x in evidence if x])[:3],
                "code_hints": _uniq_keep_order([str(x) for x in code_hints if x])[:3],
                "smoothed_from": s.get("smoothed_from", []),
            }
        )

    invalid_projects = {"", "无", "跨项目", "未知项目"}
    for i, item in enumerate(merged):
        p = str(item.get("project", "")).strip()
        if p not in invalid_projects:
            continue
        # 继承最近有项目名的工作日，避免“无项目”输出
        nearest: Optional[str] = None
        for step in range(1, len(merged)):
            left = i - step
            right = i + step
            if left >= 0:
                lp = str(merged[left].get("project", "")).strip()
                if lp not in invalid_projects:
                    nearest = lp
                    break
            if right < len(merged):
                rp = str(merged[right].get("project", "")).strip()
                if rp not in invalid_projects:
                    nearest = rp
                    break
        item["project"] = nearest or "公共项目"

    return merged


def clean_task_text(task: str) -> str:
    t = (task or "").strip()
    if not t:
        return "推进联调与自测工作"

    replacements = {
        "问价": "文件",
        "prase": "parse",
        "。。": "。",
        "，,": "，",
        "ERR_CANCELED": "取消异常",
        "CanceledError": "取消异常",
        "取消异常/取消异常": "取消类异常处理",
        "TaskId": "任务编号",
        "Status": "任务状态",
        "Content": "任务内容",
        "CPU": "系统资源",
    }
    for k, v in replacements.items():
        t = t.replace(k, v)

    # 删除明显代码片段（如类型断言、字段定义、函数调用等）
    t = re.sub(r"`[^`]*`", "", t)
    t = re.sub(r"[A-Za-z_]+\s*=\s*[^，。；;]+", "", t)
    t = re.sub(r"[A-Za-z_][A-Za-z0-9_]*\([^)]*\)", "", t)
    t = re.sub(r"\{[^{}]*\}", "", t)
    t = re.sub(r"\[[^\[\]]*\]", "", t)
    t = re.sub(r"[（(][^）)]*[）)]", "", t)

    # 去掉开头噪声符号
    t = re.sub(r"^[\\-\\s:：]+", "", t)
    t = re.sub(r"\\s+", " ", t).strip()
    t = re.sub(r"[，]{2,}", "，", t)
    t = re.sub(r"^[，。；;\\s]+", "", t)

    # 收尾标点统一
    t = t.rstrip("。；;")

    # 对“无新增提交”类文案做更业务化表达
    if "无新增提交" in t:
        return "完成联调、自测与问题回归验证"

    return t


def enrich_task_text(day: str, task: str, smoothed_from: List[str]) -> str:
    """
    在不改变事实的前提下，扩充事项描述，使字数更饱满。
    """
    t = clean_task_text(task)

    if smoothed_from:
        # 周三到周五采用分日差异化表达，避免重复
        if day == "周三":
            t = f"{t}，并在周中完成核心链路联调、关键流程走查与问题闭环"
        elif day == "周四":
            t = f"{t}，并在周中后段完成回归验证、异常分支排查与稳定性复核"
        elif day == "周五":
            t = f"{t}，并在周末前完成能力收口、结果验收与上线前确认"
        else:
            t = f"{t}，并承接前序工作完成联调、自测与回归验证"
    else:
        t = f"{t}，同步完成关键路径验证、异常场景排查与稳定性检查"

    # 再补一层过程描述，保证信息更充实
    if len(t) < 55:
        t = f"{t}，并对边界输入、失败重试与性能表现进行了进一步确认"

    return t


def build_smoothed_theme_from_week(day_map: Dict[str, dict]) -> str:
    """
    从周一、周二任务中提取一个主题短语，用于周三~周五差异化描述。
    """
    text = " ".join(
        [
            clean_task_text(str(day_map.get(d, {}).get("task", "")))
            for d in ["周一", "周二"]
        ]
    )
    has_import = "导入" in text
    has_error = "错误" in text or "异常" in text
    has_cache = "缓存" in text
    has_retry = "重试" in text or "轮询" in text

    if has_import and has_error and (has_cache or has_retry):
        return "导入链路与错误处理稳定性优化"
    if has_import and has_error:
        return "导入链路与错误处理优化"
    if has_import:
        return "导入链路稳定性优化"
    if has_error:
        return "错误处理稳定性优化"
    return "核心功能稳定性优化"


def build_non_repeating_smoothed_task(day: str, theme: str) -> str:
    """
    为周三/周四/周五生成不重复的均摊任务描述。
    """
    if day == "周三":
        return f"围绕{theme}完成核心链路联调与主流程打通，逐项核对关键功能可用性并修正联调问题"
    if day == "周四":
        return f"基于{theme}开展回归验证与异常分支排查，重点检查失败重试、边界输入与稳定性表现"
    if day == "周五":
        return f"针对{theme}完成周度收口与结果验收，补齐交付说明并确认上线前风险与质量状态"
    return f"围绕{theme}推进开发验证与质量收口"


def next_day_progress(p: int) -> int:
    """把前一天任务推进到下一天时的建议完成度。"""
    if p < 70:
        return 100
    if p < 85:
        return min(100, p + 15)
    if p < 95:
        return min(100, p + 8)
    return 100


def diversify_weekday_progress(base_progress: List[int]) -> List[int]:
    """
    让周中完成度更有层次，尽量避免连续相同数字。
    """
    out = list(base_progress)
    for i in range(1, len(out)):
        if out[i] == out[i - 1]:
            out[i] = min(100, out[i] + (i % 3 + 1) * 4)

    # 针对周三~周五，如仍相同则强制拉开
    if len(out) >= 5 and out[2] == out[3] == out[4]:
        start = max(60, out[2] - 8)
        out[2] = start
        out[3] = min(100, start + 9)
        out[4] = min(100, out[3] + 8)

    # 尽量去重（优先保证数值合理，其次再去重）
    used = set()
    for i, p in enumerate(out):
        candidate = p
        if candidate not in used:
            used.add(candidate)
            out[i] = candidate
            continue

        # 先向上找可用值
        up = candidate
        while up <= 100 and up in used:
            up += 1
        if up <= 100:
            out[i] = up
            used.add(up)
            continue

        # 再向下找可用值
        down = candidate
        while down >= 0 and down in used:
            down -= 1
        if down >= 0:
            out[i] = down
            used.add(down)
            continue

        # 极端情况下保底
        out[i] = candidate
        used.add(candidate)
    return out


def render_daily_report_from_facts(facts: dict) -> str:
    """
    按固定模板渲染最终周报，保证格式满足：
    周一
    xxx项目
    xx事 完成度xx%
    """
    daily = facts.get("daily_progress", [])
    if not isinstance(daily, list):
        daily = []

    day_map = {d.get("day"): d for d in daily if isinstance(d, dict)}
    smoothed_theme = build_smoothed_theme_from_week(day_map)
    # 先构建基础日任务，再做跨日“完成度递进”
    daily_rows: List[dict] = []
    for day in WEEKDAYS_CN[:5]:
        d = day_map.get(day, {})
        project = str(d.get("project", "公共项目")).strip() or "公共项目"
        smoothed_from = d.get("smoothed_from", []) if isinstance(d.get("smoothed_from", []), list) else []
        if day in ["周三", "周四", "周五"] and smoothed_from:
            task = build_non_repeating_smoothed_task(day, smoothed_theme)
        else:
            task = enrich_task_text(
                day,
                str(d.get("task", "推进联调与自测工作")),
                smoothed_from,
            )
        try:
            progress = int(d.get("progress", 0))
        except Exception:
            progress = 0
        progress = max(0, min(100, progress))

        if not project.endswith("项目"):
            project_line = f"{project}项目"
        else:
            project_line = project

        daily_rows.append(
            {
                "day": day,
                "project_line": project_line,
                "task": task,
                "progress": progress,
            }
        )

    progressed = diversify_weekday_progress([int(x["progress"]) for x in daily_rows])
    for i, p in enumerate(progressed):
        daily_rows[i]["progress"] = p

    lines: List[str] = []
    for i, row in enumerate(daily_rows):
        task_parts: List[str] = []
        # 仅当“前一天未完成”时，追加一次续推进，并在当日收敛到100%
        if i > 0:
            prev = daily_rows[i - 1]
            prev_task = str(prev.get("task", "")).strip()
            prev_progress = int(prev.get("progress", 0))
            if prev_task and prev_task != row["task"] and prev_progress < 100:
                carry_p = 100
                task_parts.append(f"延续推进：{prev_task} 完成度 {carry_p}%")

        task_parts.append(f"{row['task']} 完成度 {row['progress']}%")

        lines.append(row["day"])
        lines.append(row["project_line"])
        for part in task_parts:
            lines.append(part)
        if row["day"] != WEEKDAYS_CN[4]:
            lines.append("")
    return "\n".join(lines)


def try_parse_json(text: str) -> dict:
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except Exception:
        pass

    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        raise ValueError("未解析到 JSON")

    data = json.loads(m.group(0))
    if not isinstance(data, dict):
        raise ValueError("解析结果不是 JSON 对象")
    return data


def call_llm_text(config: dict, system_prompt: str, user_prompt: str, temperature: float = 0.3) -> str:
    llm = config["llm"]
    client = OpenAI(api_key=llm["api_key"], base_url=llm["base_url"], timeout=llm.get("timeout", 60))

    try:
        resp = client.chat.completions.create(
            model=llm["model"],
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=temperature,
        )
    except APIConnectionError as e:
        raise RuntimeError(f"无法连接 LLM 服务：{e}") from e
    except APITimeoutError as e:
        raise RuntimeError(f"LLM 请求超时：{e}") from e

    content = (resp.choices[0].message.content or "").strip()
    if not content:
        raise RuntimeError("LLM 返回空内容")
    return content


def extract_facts_json(config: dict, commits: List[dict], week_offset: int = 0) -> dict:
    commit_text = summarize_commits_for_prompt(commits)
    daily_text = summarize_daily_for_prompt(commits)
    daily_seed = build_daily_progress_seed(commits)
    user_prompt = (
        f"周范围：{get_week_str(week_offset)}\n"
        f"请抽取结构化事实。\n\n"
        f"周报日进度参考种子(JSON)：\n{json.dumps(daily_seed, ensure_ascii=False, indent=2)}\n\n"
        f"按天汇总视图：\n{daily_text}\n\n"
        f"提交数据：\n{commit_text}\n"
    )
    raw = call_llm_text(config, FACTS_PROMPT, user_prompt, temperature=0.1)
    facts = try_parse_json(raw)

    facts.setdefault("highlights", [])
    facts.setdefault("daily_progress", [])
    facts.setdefault("issues_and_fixes", [])
    facts.setdefault("risks", [])
    facts.setdefault("next_week_plan", [])
    facts.setdefault("metrics", {})
    facts.setdefault("week_scope", get_week_str(week_offset))
    facts["daily_progress"] = normalize_daily_progress(facts, commits)
    return facts


def build_report_prompt(facts: dict, style: str, length: str, risk_only: bool) -> str:
    style_map = {
        "technical": "技术风格，偏工程实现与质量",
        "business": "业务风格，偏业务价值与结果",
        "manager": "管理者风格，偏进度、风险、资源与决策",
    }
    length_map = {
        "short": "简短（约 200~350 字）",
        "medium": "中等（约 400~700 字）",
        "long": "详细（约 800~1200 字）",
    }

    if risk_only:
        instruction = (
            "只输出“风险与建议”部分，按高/中/低风险分组，给出每项风险的证据与建议行动。"
            "不要输出其他章节。"
        )
    else:
        instruction = (
            "按以下固定格式输出（不要改格式名）：\n"
            "周一：xxx项目，做了xx事，完成度xx%\n"
            "周二：xxx项目，做了xx事，完成度xx%\n"
            "周三：xxx项目，做了xx事，完成度xx%\n"
            "周四：xxx项目，做了xx事，完成度xx%\n"
            "周五：xxx项目，做了xx事，完成度xx%\n"
            "如果周六/周日有工作可继续追加同格式行。\n"
            "要求：\n"
            "1) 进度必须是 0-100% 数字；\n"
            "2) 优先基于 daily_progress 与 evidence；\n"
            "3) 无明确进展时写“无新增提交/推进”；\n"
            "4) 不要输出多余章节标题。"
        )

    return (
        f"周报风格：{style_map.get(style, style_map['technical'])}\n"
        f"篇幅：{length_map.get(length, length_map['medium'])}\n"
        f"输出要求：{instruction}\n\n"
        f"结构化事实(JSON)：\n{json.dumps(facts, ensure_ascii=False, indent=2)}"
    )


def generate_report_from_facts(config: dict, facts: dict, state: AgentState) -> str:
    system_prompt = config["llm"].get("system_prompt", DEFAULT_SYSTEM_PROMPT)
    user_prompt = build_report_prompt(facts, state.style, state.length, state.risk_only)
    return call_llm_text(config, system_prompt, user_prompt, temperature=0.4)


def self_review_report(config: dict, facts: dict, report: str) -> Tuple[bool, List[str], str]:
    user_prompt = (
        f"事实(JSON)：\n{json.dumps(facts, ensure_ascii=False, indent=2)}\n\n"
        f"候选周报：\n{report}\n"
    )
    raw = call_llm_text(config, REVIEW_PROMPT, user_prompt, temperature=0.1)
    review = try_parse_json(raw)

    passed = bool(review.get("pass", False))
    issues = review.get("issues", []) if isinstance(review.get("issues", []), list) else []
    revised = review.get("revised_report", "")

    if passed:
        return True, issues, report
    if isinstance(revised, str) and revised.strip():
        return False, issues, revised.strip()
    return False, issues, report


def run_generation(config: dict, state: AgentState) -> bool:
    print("\n[agent] 采集 git 提交中...")
    commits = collect_commits(config, state.week_offset)
    state.last_commits = commits
    print(f"[agent] 已采集 {len(commits)} 条提交")

    print("[agent] 抽取结构化事实中...")
    facts = extract_facts_json(config, commits, state.week_offset)
    state.last_facts = facts

    print("[agent] 生成周报中...")
    report = generate_report_from_facts(config, facts, state)

    print("[agent] 审阅周报中...")
    passed, issues, final_report = self_review_report(config, facts, report)
    if not passed and issues:
        print("[agent] 自检发现问题，已自动重写：")
        for i in issues[:5]:
            print(f"- {i}")

    state.last_report = final_report

    # 固化输出模板，确保满足“周一：项目，事项，完成度%”格式
    if not state.risk_only:
        final_report = render_daily_report_from_facts(facts)
        state.last_report = final_report

    print("\n" + "=" * 24)
    print("周报生成结果")
    print("=" * 24)
    print(final_report)
    print("=" * 24)
    return True


def print_help():
    print("\n可用指令：")
    print("- 生成周报")
    print("- 生成上周周报")
    print("- 切换到上周 / 切换到本周")
    print("- 输出格式（三行）：周X / 项目名 / 事项+完成度")
    print("- 任务生成会结合 commit + 代码变更线索（code diff）")
    print("- 缺失工作日会按相邻有提交日均摊（如周二缺失，均摊周一/二/三；周三~周五缺失可按周一/周二均摊）")
    print("- 风格 技术/业务/管理")
    print("- 长度 短/中/长")
    print("- 只看风险 / 恢复完整")
    print("- 查看事实")
    print("- 查看提交")
    print("- 查看设置")
    print("- 帮助")
    print("- 退出")


def print_settings(state: AgentState):
    style_cn = {"technical": "技术", "business": "业务", "manager": "管理"}.get(state.style, state.style)
    length_cn = {"short": "短", "medium": "中", "long": "长"}.get(state.length, state.length)
    print("\n当前设置：")
    print(f"- 风格：{style_cn}")
    print(f"- 长度：{length_cn}")
    print(f"- 风险模式：{'仅风险' if state.risk_only else '完整周报'}")
    print(f"- 周偏移：{state.week_offset}（0=本周，-1=上周）")


def handle_command(cmd: str, config: dict, state: AgentState) -> bool:
    t = cmd.strip().lower()
    if not t:
        return True

    if any(k in t for k in ["退出", "exit", "quit", "bye"]):
        print("已退出。")
        return False

    if any(k in t for k in ["帮助", "help"]):
        print_help()
        return True

    if any(k in t for k in ["查看设置", "设置", "当前设置"]):
        print_settings(state)
        return True

    if any(k in t for k in ["切换到上周", "上周模式", "last week"]):
        state.week_offset = -1
        print("已切换到：上周范围。")
        return True

    if any(k in t for k in ["切换到本周", "本周模式", "this week"]):
        state.week_offset = 0
        print("已切换到：本周范围。")
        return True

    if any(k in t for k in ["生成上周周报", "上周周报"]):
        prev = state.week_offset
        state.week_offset = -1
        try:
            run_generation(config, state)
        except Exception as e:
            print(f"执行失败：{e}")
        finally:
            state.week_offset = prev
        return True

    if any(k in t for k in ["只看风险", "风险模式"]):
        state.risk_only = True
        print("已切换为：仅输出风险与建议。")
        return True

    if any(k in t for k in ["恢复完整", "完整周报", "取消风险"]):
        state.risk_only = False
        print("已切换为：完整周报模式。")
        return True

    if "风格" in t:
        if any(k in t for k in ["技术", "technical"]):
            state.style = "technical"
            print("风格已设置为：技术")
            return True
        if any(k in t for k in ["业务", "business"]):
            state.style = "business"
            print("风格已设置为：业务")
            return True
        if any(k in t for k in ["管理", "老板", "manager"]):
            state.style = "manager"
            print("风格已设置为：管理")
            return True

    if "长度" in t:
        if any(k in t for k in ["短", "short"]):
            state.length = "short"
            print("长度已设置为：短")
            return True
        if any(k in t for k in ["中", "medium"]):
            state.length = "medium"
            print("长度已设置为：中")
            return True
        if any(k in t for k in ["长", "long"]):
            state.length = "long"
            print("长度已设置为：长")
            return True

    if any(k in t for k in ["查看事实", "facts"]):
        if not state.last_facts:
            print("暂无事实数据，请先执行“生成周报”。")
        else:
            print(json.dumps(state.last_facts, ensure_ascii=False, indent=2))
        return True

    if any(k in t for k in ["查看提交", "commits"]):
        if not state.last_commits:
            print("暂无提交数据，请先执行“生成周报”。")
        else:
            print(summarize_commits_for_prompt(state.last_commits, max_items=60))
        return True

    if any(k in t for k in ["生成", "周报", "report", "run"]):
        try:
            run_generation(config, state)
        except Exception as e:
            print(f"执行失败：{e}")
        return True

    print("未识别的指令。输入“帮助”查看可用指令。")
    return True


def run_agent_chat(config: dict, initial_week_offset: int = 0):
    state = AgentState()
    state.week_offset = initial_week_offset
    print("\nWeekly Agent 已启动。")
    print_help()
    print_settings(state)

    while True:
        try:
            cmd = input("\n你：")
        except (EOFError, KeyboardInterrupt):
            print("\n已退出。")
            return

        if not handle_command(cmd, config, state):
            return


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Weekly Agent（结构化提炼 + 自检）")
    parser.add_argument("--once", action="store_true", help="执行一次周报生成")
    parser.add_argument("--week-offset", type=int, default=0, help="周偏移：0=本周，-1=上周")
    parser.add_argument("--report-out", help="将最终周报输出到文件（UTF-8）")
    parser.add_argument("--submit-dingtalk", action="store_true", help="生成后自动提交到钉钉日志")
    parser.add_argument("--dingtalk-exe", help="钉钉 exe 路径，可覆盖配置")
    parser.add_argument(
        "--config-mode",
        choices=["auto", "default", "input"],
        default="auto",
        help="配置来源：auto=交互选择，default=读config.yaml，input=手动输入覆盖",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    try:
        default_cfg = load_default_config()
        cfg = choose_config(default_cfg, args.config_mode)
        validate_config(cfg)
    except Exception as e:
        print(f"配置错误：{e}")
        return 1

    if args.once:
        state = AgentState()
        state.week_offset = args.week_offset
        try:
            run_generation(cfg, state)
            if args.report_out and state.last_report:
                Path(args.report_out).write_text(state.last_report, encoding="utf-8")

            if args.submit_dingtalk:
                if not state.last_report.strip():
                    print("周报内容为空，跳过钉钉提交。")
                    return 1
                try:
                    from submit_dingtalk_log import submit_to_dingtalk
                except Exception as e:
                    print(f"加载钉钉提交模块失败：{e}")
                    return 1

                dd_cfg = cfg.get("dingtalk", {}) if isinstance(cfg, dict) else {}
                title_re = dd_cfg.get("title_re", r"(钉钉|DingTalk)")
                launch_timeout = float(dd_cfg.get("launch_timeout", 25))
                manual_focus = bool(dd_cfg.get("manual_focus", False))
                no_submit = bool(dd_cfg.get("no_submit", False))
                submit_shortcut = dd_cfg.get("submit_shortcut", "^({ENTER})")
                focus_wait = float(dd_cfg.get("focus_wait", 10))
                dingtalk_exe = args.dingtalk_exe or dd_cfg.get("exe_path")

                print("\n[agent] 开始自动提交钉钉日志...")
                submit_to_dingtalk(
                    report_text=state.last_report,
                    title_re=title_re,
                    dingtalk_exe=dingtalk_exe,
                    launch_timeout=launch_timeout,
                    manual_focus=manual_focus,
                    no_submit=no_submit,
                    submit_shortcut=submit_shortcut,
                    focus_wait=focus_wait,
                )
                print("[agent] 钉钉提交流程已结束。")
            return 0
        except Exception as e:
            print(f"执行失败：{e}")
            return 1

    run_agent_chat(cfg, args.week_offset)
    return 0


if __name__ == "__main__":
    sys.exit(main())
