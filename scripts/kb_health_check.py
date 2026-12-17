#!/usr/bin/env python3
"""确定性结构健康检查：对 kb_markdown 输出目录做基础校验。

用法:
    python3 kb_health_check.py <kb_markdown目录> [--json] [--report 报告.md]

检查项:
- README.md、00_索引/manifest.csv、00_索引/文档质量清单.csv 是否存在
- 每个知识 Markdown 的 YAML frontmatter 必填字段、枚举值与 source_hash 格式
- 是否恰好一个 H1、标题层级是否合法、是否为空 stub
- 相对图片/链接目标是否存在
- manifest 是否覆盖磁盘上的知识 Markdown、是否指向不存在的文件
- 统计不确定标记数量（仅供参考）

退出码: 0=无 error；1=存在 error。
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote

REQUIRED_FIELDS = [
    "doc_id", "title", "source_type", "doc_type", "source_file", "source_hash",
    "source_locator", "category", "status", "confidentiality", "confidence",
    "converted_at", "needs_review",
]
ENUMS = {
    "source_type": {"pdf", "docx", "pptx", "xlsx", "md", "image", "audio", "video", "archive_member", "other"},
    "doc_type": {"policy", "procedure", "manual", "faq", "report", "meeting_note", "transcript", "invoice", "book", "training", "form", "other"},
    "status": {"authoritative", "effective", "draft", "superseded", "archived", "blocked", "unknown"},
    "confidentiality": {"public", "internal", "confidential", "restricted"},
    "confidence": {"high", "medium", "low"},
}
MANIFEST_COLUMNS = [
    "output_file", "doc_id", "title", "source_file", "source_type", "source_hash",
    "source_locator", "category", "status", "confidentiality", "confidence",
    "needs_review", "disposition", "notes",
]
QUALITY_COLUMNS = [
    "output_file", "doc_id", "source_file", "pages_or_units", "pages_with_text",
    "ocr_pages", "empty_pages", "text_chars", "chars_per_page", "tables",
    "formulas", "images", "extraction_methods", "low_conf_marks", "status",
]
MARKER_RE = re.compile(r"【(?:OCR不清|字迹不清|听写不清|待确认[^】]{0,40}|原文缺页|表头缺失|表格识别存疑|公式待确认|校验不符|疑似[^】]{0,30})】")
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\n]+)\)")
HEADING_RE = re.compile(r"^(#{1,6})\s+\S")
SKIP_DIRS = {"00_索引", "_archive", "_quarantine", ".git", "assets"}


class Checker:
    def __init__(self, root: Path, skip_paths: set[Path] | None = None):
        self.root = root
        self.items: list[dict] = []
        self.skip_paths = skip_paths or set()

    def add(self, level: str, code: str, message: str, file: str = ""):
        self.items.append({"level": level, "code": code, "file": file, "message": message})

    def error(self, code: str, message: str, file: str = ""):
        self.add("error", code, message, file)

    def warn(self, code: str, message: str, file: str = ""):
        self.add("warn", code, message, file)

    def info(self, code: str, message: str, file: str = ""):
        self.add("info", code, message, file)

    # ---------- frontmatter ----------
    @staticmethod
    def parse_frontmatter(text: str):
        text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        lines = text.splitlines()
        if not lines or lines[0].strip() != "---":
            return None, text, 0, "缺少起始 ---"
        end = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end = i
                break
        if end is None:
            return None, text, 0, "frontmatter 未闭合"
        fm: dict[str, str] = {}
        for i in range(1, end):
            line = lines[i]
            if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
                continue
            if line[:1].isspace():  # 忽略嵌套值
                continue
            k, v = line.split(":", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            fm[k.strip()] = v
        return fm, "\n".join(lines[end + 1:]), end + 1, None

    # ---------- single markdown ----------
    def check_markdown(self, path: Path, manifest_files: set[str] | None):
        rel = path.relative_to(self.root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            self.error("encoding", "不是 UTF-8 编码", rel)
            return
        except Exception as e:
            self.error("read", f"读取失败: {e}", rel)
            return

        fm, body, body_start, err = self.parse_frontmatter(text)
        if err:
            self.error("frontmatter", err, rel)
            return
        for field in REQUIRED_FIELDS:
            if not fm.get(field, "").strip():
                self.error("frontmatter", f"缺少必填字段或为空: {field}", rel)
        for field, allowed in ENUMS.items():
            val = fm.get(field, "").strip()
            if val and val not in allowed:
                self.error("frontmatter", f"{field} 值不在允许枚举: {val}", rel)
        sh = fm.get("source_hash", "").strip()
        if sh and not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", sh):
            self.warn("frontmatter", f"source_hash 不是标准 sha256:<64位>: {sh[:30]}", rel)

        body_stripped = body.strip()
        if len(body_stripped) < 20:
            self.error("stub", "正文为空或过短（小于 20 字符）", rel)

        h1 = 0
        prev = 0
        first_heading = True
        in_fence = False
        fence_re = re.compile(r"^\s*(```|~~~)")
        lines = body.splitlines()
        body_lines = text.splitlines()[body_start:]
        for offset, line in enumerate(lines):
            if fence_re.match(line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            m = HEADING_RE.match(line)
            if not m:
                continue
            lvl = len(m.group(1))
            if lvl == 1:
                h1 += 1
            if first_heading:
                first_heading = False
                if lvl != 1:
                    self.error("heading", f"第一个标题不是 H1，而是 H{lvl}", rel)
            elif lvl > prev + 1:
                self.error("heading", f"标题跳级: H{prev} → H{lvl}（约第 {body_start + offset + 1} 行）", rel)
            prev = lvl
        if h1 == 0:
            self.error("heading", "没有 H1 标题", rel)
        elif h1 > 1:
            self.error("heading", f"存在 {h1} 个 H1，应恰好 1 个", rel)

        # links / images
        for m in LINK_RE.finditer(body):
            raw = m.group(1).strip()
            target = raw.split()[0].strip("<>")
            if not target or target.startswith(("#", "http://", "https://", "mailto:", "tel:", "data:", "ftp://")):
                continue
            target = unquote(target.split("#", 1)[0])
            if not target:
                continue
            candidate = (path.parent / target).resolve() if not target.startswith("/") else (self.root / target.lstrip("/")).resolve()
            try:
                candidate.relative_to(self.root.resolve())
                inside = True
            except ValueError:
                inside = False
            if not inside:
                self.warn("link", f"链接指向输出目录之外: {target}", rel)
            elif not candidate.exists():
                self.warn("link", f"相对链接目标不存在: {target}", rel)

        markers = MARKER_RE.findall(body)
        if markers:
            self.info("markers", f"不确定标记 {len(markers)} 处", rel)

        if manifest_files is not None and rel not in manifest_files:
            self.warn("manifest", "文件未出现在 manifest.csv 的 output_file 中", rel)

    # ---------- manifest / index ----------
    def check_index(self):
        idx = self.root / "00_索引"
        if not (self.root / "README.md").exists():
            self.warn("index", "缺少 README.md")
        if not idx.exists():
            self.error("index", "缺少 00_索引/ 目录")
            return set()
        mf = idx / "manifest.csv"
        manifest_files: set[str] = set()
        if not mf.exists():
            self.error("index", "缺少 00_索引/manifest.csv")
        else:
            try:
                with mf.open("r", encoding="utf-8-sig", newline="") as f:
                    reader = csv.DictReader(f)
                    cols = reader.fieldnames or []
                    missing_cols = [c for c in MANIFEST_COLUMNS if c not in cols]
                    if missing_cols:
                        self.warn("manifest", "manifest.csv 缺少列: " + ", ".join(missing_cols))
                    for i, row in enumerate(reader, start=2):
                        of = (row.get("output_file") or "").strip().replace("\\", "/")
                        if not of:
                            continue
                        norm = of.lstrip("./")
                        if norm in manifest_files:
                            self.error("manifest", f"第 {i} 行 output_file 重复: {of}")
                        manifest_files.add(norm)
                        p = (self.root / norm).resolve()
                        try:
                            p.relative_to(self.root.resolve())
                            inside = True
                        except ValueError:
                            inside = False
                        if not inside:
                            self.error("manifest", f"第 {i} 行 output_file 指向输出目录之外: {of}")
                        elif not p.exists():
                            self.error("manifest", f"第 {i} 行 output_file 指向的文件不存在: {of}")
            except Exception as e:
                self.error("manifest", f"读取 manifest.csv 失败: {e}")
        qf = idx / "文档质量清单.csv"
        if not qf.exists():
            self.warn("index", "缺少 00_索引/文档质量清单.csv")
        else:
            try:
                with qf.open("r", encoding="utf-8-sig", newline="") as f:
                    cols = csv.DictReader(f).fieldnames or []
                missing_cols = [c for c in QUALITY_COLUMNS if c not in cols]
                if missing_cols:
                    self.warn("quality", "文档质量清单.csv 缺少列: " + ", ".join(missing_cols))
            except Exception as e:
                self.warn("quality", f"读取 文档质量清单.csv 失败: {e}")
        for name in ["目录.md", "处理日志.md", "清洗报告.md", "冲突与待确认.md", "重复与版本.csv", "术语表.md"]:
            if not (idx / name).exists():
                self.warn("index", f"缺少 00_索引/{name}")
        return manifest_files

    def run(self):
        if not self.root.exists() or not self.root.is_dir():
            self.error("root", f"目录不存在: {self.root}")
            return
        manifest_files = self.check_index()
        md_files = []
        for p in sorted(self.root.rglob("*.md")):
            rel_parts = p.relative_to(self.root).parts
            if any(part in SKIP_DIRS for part in rel_parts[:-1]):
                continue
            if p == self.root / "README.md" or p.resolve() in self.skip_paths:
                continue
            md_files.append(p)
        for p in md_files:
            self.check_markdown(p, manifest_files if (self.root / "00_索引" / "manifest.csv").exists() else None)
        self.info("summary", f"扫描知识 Markdown {len(md_files)} 个")


def render_report(ck: Checker) -> str:
    errors = [x for x in ck.items if x["level"] == "error"]
    warns = [x for x in ck.items if x["level"] == "warn"]
    infos = [x for x in ck.items if x["level"] == "info"]
    out = ["# 知识库结构健康检查报告", "", f"- 错误：{len(errors)}", f"- 警告：{len(warns)}", ""]
    if errors:
        out += ["## 错误", ""]
        for x in errors:
            out.append(f"- `{x['file'] or '-'}` [{x['code']}] {x['message']}")
        out.append("")
    if warns:
        out += ["## 警告", ""]
        for x in warns:
            out.append(f"- `{x['file'] or '-'}` [{x['code']}] {x['message']}")
        out.append("")
    if infos:
        out += ["## 信息", ""]
        for x in infos:
            out.append(f"- `{x['file'] or '-'}` [{x['code']}] {x['message']}")
        out.append("")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description="kb_markdown 结构健康检查")
    ap.add_argument("root", help="kb_markdown 输出目录")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出")
    ap.add_argument("--report", help="把 Markdown 报告写入指定路径")
    args = ap.parse_args()
    ck = Checker(Path(args.root).expanduser().resolve(), {Path(args.report).expanduser().resolve()} if args.report else None)
    ck.run()
    errors = [x for x in ck.items if x["level"] == "error"]
    warns = [x for x in ck.items if x["level"] == "warn"]
    if args.json:
        print(json.dumps({"errors": len(errors), "warnings": len(warns), "items": ck.items}, ensure_ascii=False, indent=2))
    else:
        print(f"结构健康检查: 错误 {len(errors)}，警告 {len(warns)}")
        for x in errors[:50]:
            print(f"[ERROR] {x['file'] or '-'} :: {x['message']}")
        for x in warns[:50]:
            print(f"[WARN]  {x['file'] or '-'} :: {x['message']}")
        if len(errors) + len(warns) > 100:
            print("...（仅显示前 100 条，使用 --json 或 --report 查看全部）")
    if args.report:
        Path(args.report).write_text(render_report(ck), encoding="utf-8")
        print(f"报告已写入: {args.report}")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()