#!/usr/bin/env python3
"""t123 脚本步骤：机械扫描本次改动里的典型「绕过式修复」写法，结果交给 Tier 3 审查官。

不依赖任何模型自觉：Tier 2 不论由哪个模型实现，这一步都会在审查前运行。
命中不等于错误（有的写法确有正当理由），但每一处都必须由审查官判断、由实现方说明理由。

扫描范围：相对基线（当前分支与默认分支的 merge-base）的全部改动，包括未提交和未跟踪的文件。
只看新增行；另外统计测试文件里被删除的断言。
输出：stdout 最后一行 JSON {"outcome", "summary", "outputs": {"scan_report"}}，始终退出 0
（扫描器自身出错时也照常退出 0，并在报告里写明「扫描未完成，需人工检查」，不阻塞流水线）。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

WORKDIR = Path(os.environ.get("PLAYBOOK_WORKSPACE") or os.getcwd())

SKIP_PATH = re.compile(
    r"(^|/)(\.paseo/|node_modules/|dist/|build/|target/|\.venv/)"
    r"|(\.lock|-lock\.json|\.lockb|\.min\.js|\.map|\.snap|\.svg|\.ipynb)$"
)
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|(\.|_)(test|spec)\.[a-z]+$|(^|/)test_[^/]+\.py$")

# (类别, 正则)。只匹配新增行的内容。
PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("吞掉异常", re.compile(r"except(\s+[\w.,() ]+)?(\s+as\s+\w+)?\s*:\s*(pass|\.\.\.)\s*(#.*)?$")),
    ("吞掉异常", re.compile(r"catch\s*(\([^)]*\))?\s*\{\s*\}")),
    ("吞掉异常", re.compile(r"\.catch\(\s*\(\s*\w*\s*\)\s*=>\s*(\{\s*\}|null|undefined)\s*\)")),
    ("关闭类型检查", re.compile(r"@ts-(ignore|nocheck|expect-error)|#\s*type:\s*ignore|#\s*pyright:\s*ignore")),
    ("关闭类型检查", re.compile(r"\bas\s+any\b|:\s*any\b(?!\w)|<any>")),
    ("关闭 lint", re.compile(r"eslint-disable|#\s*noqa|#\s*pylint:\s*disable|#\[allow\(|//\s*nolint")),
    ("跳过/聚焦测试", re.compile(r"\b(it|test|describe)\.(skip|only|todo)\b|\b(xit|xdescribe|xtest)\s*\(")),
    ("跳过/聚焦测试", re.compile(r"pytest\.mark\.(skip|xfail)|unittest\.skip|#\[ignore\]|t\.Skip\(")),
    ("用等待/重试掩盖时序", re.compile(r"\btime\.sleep\(|\basyncio\.sleep\(|\bsetTimeout\(|\bthread::sleep\(|\bretry\b|\bretries\s*[=:]", re.I)),
    ("强行断言非空", re.compile(r"\w!\.\w|\w!\)")),
    ("待办式占位", re.compile(r"\b(TODO|FIXME|HACK|XXX|WORKAROUND)\b|临时(方案|处理|绕过)|先这样")),
]
REMOVED_ASSERT = re.compile(r"\b(assert\w*|expect\(|should\.|assert_eq!|assert!)")


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=WORKDIR, check=True, capture_output=True, text=True
    ).stdout


def base_commit() -> tuple[str, str]:
    candidates = []
    try:
        candidates.append(git("rev-parse", "--abbrev-ref", "origin/HEAD").strip())
    except subprocess.CalledProcessError:
        pass
    candidates += ["origin/main", "origin/master", "main", "master"]
    head_branch = git("rev-parse", "--abbrev-ref", "HEAD").strip()
    for ref in candidates:
        if not ref or ref == head_branch:
            continue
        try:
            return git("merge-base", "HEAD", ref).strip(), ref
        except subprocess.CalledProcessError:
            continue
    return git("rev-parse", "HEAD").strip(), "HEAD"


def scan_diff(base: str, hits: list[str], removed: dict[str, int]) -> int:
    diff = git("diff", "-U0", "--no-color", "--no-ext-diff", base)
    path, line_no, files = None, 0, set()
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            p = raw[4:]
            path = None if p == "/dev/null" else p[2:] if p.startswith("b/") else p
            if path and SKIP_PATH.search(path):
                path = None
            if path:
                files.add(path)
            continue
        if raw.startswith("--- "):
            continue
        m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
        if m:
            line_no = int(m.group(1))
            continue
        if path is None:
            continue
        if raw.startswith("+"):
            check_line(path, line_no, raw[1:], hits)
            line_no += 1
        elif raw.startswith("-") and TEST_PATH.search(path) and REMOVED_ASSERT.search(raw[1:]):
            removed[path] = removed.get(path, 0) + 1
    return len(files)


def scan_untracked(hits: list[str]) -> int:
    count = 0
    for rel in git("ls-files", "--others", "--exclude-standard").splitlines():
        if SKIP_PATH.search(rel):
            continue
        p = WORKDIR / rel
        try:
            if p.stat().st_size > 1_000_000:
                continue
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        count += 1
        for i, line in enumerate(text.splitlines(), 1):
            check_line(rel, i, line, hits)
    return count


def check_line(path: str, line_no: int, text: str, hits: list[str]) -> None:
    for category, pattern in PATTERNS:
        if pattern.search(text):
            hits.append(f"- [{category}] {path}:{line_no}  `{text.strip()[:160]}`")
            return


def main() -> None:
    hits: list[str] = []
    removed: dict[str, int] = {}
    try:
        base, ref = base_commit()
        n_files = scan_diff(base, hits, removed) + scan_untracked(hits)
    except Exception as e:  # noqa: BLE001 — 扫描器自身故障不能阻塞流水线，但必须写进报告
        report = (
            f"⚠ 捷径扫描未完成（{type(e).__name__}: {e}）。"
            "本轮没有机械扫描结果，审查官需人工检查 diff 中是否有吞异常、跳过测试、关闭类型检查、sleep/retry 掩盖时序等写法。"
        )
        print(json.dumps({"outcome": "success", "summary": "捷径扫描未完成", "outputs": {"scan_report": report}}, ensure_ascii=False))
        sys.exit(0)

    lines = [f"扫描基线：{base[:10]}（{ref} 的 merge-base），覆盖 {n_files} 个改动文件（含未跟踪文件）。"]
    if removed:
        lines.append("测试文件中被删除的断言（需核实是否为了让测试通过而删）：")
        lines += [f"- {p}: 删除 {n} 行断言" for p, n in sorted(removed.items())]
    if hits:
        lines.append(f"新增代码中的疑似绕过式写法 {len(hits)} 处（命中不等于错误，但每处都必须判断：有正当理由，还是在掩盖根因）：")
        lines += hits[:200]
        if len(hits) > 200:
            lines.append(f"……另有 {len(hits) - 200} 处未列出")
    if not hits and not removed:
        lines.append("未发现典型绕过式写法。注意：扫描只能发现固定模式，写死特定输入、绕开真实调用路径等问题仍需人工判断。")
    summary = f"捷径扫描：{len(hits)} 处疑似写法，{sum(removed.values())} 行测试断言被删除"
    print(json.dumps({"outcome": "success", "summary": summary, "outputs": {"scan_report": "\n".join(lines)}}, ensure_ascii=False))
    sys.exit(0)


if __name__ == "__main__":
    main()
