#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""磁盘体检（disk-checkup）

子命令：
  scan     只读扫描，输出 JSON 报告和一页摘要
  diff     对比最近两次扫描，看哪些变大了
  delete   带安全检查的删除（必须带 --confirm，写入历史）
  history  查看体检和删除的历史记录

只用 Python 标准库。scan / diff / history 不会修改任何文件（除了自己的报告目录）。
"""
import argparse
import fnmatch
import hashlib
import heapq
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime

HOME = os.path.realpath(os.path.expanduser("~"))
STATE_DIR = os.environ.get("DISK_CHECKUP_HOME", os.path.join(HOME, ".disk-checkup"))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
GB = 1024 ** 3
MB = 1024 ** 2
TOP_FILE_MIN = 100 * MB      # 记入“最大文件”的门槛
BIG_FILE_MIN = 200 * MB      # 参与查重 / 安装包识别的门槛
NEWEST_MIN = 1 * MB          # 小于这个的文件不参与“最后写入时间”（排除 .DS_Store 之类）
NOW = time.time() + 86400    # 修改时间在未来的文件（时钟错乱）不参与“最后写入时间”

CATEGORY_NAMES = {
    "model": "AI 模型", "vm": "虚拟机", "media": "影音图片", "cache": "缓存",
    "runtime": "运行环境", "dev": "开发产物", "installer": "安装包", "archive": "压缩包",
    "appdata": "应用数据", "chat": "聊天数据", "cloud": "网盘", "photos": "照片图库",
    "app": "应用程序", "trash": "废纸篓", "private": "私人目录", "other": "其他",
}
MEDIA = ("video", "audio", "image")


def expand(p):
    if p == "~" or p.startswith("~/"):
        p = HOME + p[1:]
    return os.path.normpath(p)


def tilde(p):
    return "~" + p[len(HOME):] if p == HOME or p.startswith(HOME + os.sep) else p


def gb(n):
    return round(n / GB, 1)


def day(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else None


def load_rules(path=None):
    path = path or os.path.join(SCRIPT_DIR, "rules.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class Node(object):
    __slots__ = ("path", "size", "files", "newest", "comp", "children", "rule",
                 "bundle", "private", "devdir", "top", "own_top", "unreadable")

    def __init__(self, path):
        self.path = path
        self.size = 0
        self.files = 0
        self.newest = 0
        self.comp = {}
        self.children = []
        self.rule = None
        self.bundle = None
        self.private = False
        self.devdir = False
        self.top = []
        self.own_top = []      # 直接放在本目录、或在没单独列出的小子目录里的大文件
        self.unreadable = 0

    def absorb(self, c):
        self.size += c.size
        self.files += c.files
        self.unreadable += c.unreadable
        if c.newest > self.newest:
            self.newest = c.newest
        for k, v in c.comp.items():
            self.comp[k] = self.comp.get(k, 0) + v
        if c.top:
            self.top = heapq.nlargest(5, self.top + c.top)


class Scanner(object):
    def __init__(self, rules, threshold_gb=None, include_private=()):
        self.rules = rules
        self.T = int((threshold_gb or rules.get("threshold_gb", 1)) * GB)
        self.max_depth = rules.get("max_depth", 5)
        self.ext_cat = {}
        for cat, exts in rules["ext"].items():
            for e in exts:
                self.ext_cat[e.lower()] = cat
        self.bundles = {k.lower(): v for k, v in rules["bundles"].items()}
        self.bundle_suffixes = tuple(self.bundles)
        self.dev_dirs = set(rules["dev_dirs"])
        self.model_dir_suffixes = tuple(s.lower() for s in rules.get("model_dir_suffixes", []))
        include_private = set(expand(p) for p in include_private)
        self.private = set(expand(p) for p in rules.get("private_dirs", [])) - include_private
        # 路径规则按“段数”分组：只有段数相同才比较，深层目录直接跳过
        self.rules_by_depth = {}
        self.max_rule_depth = 0
        for r in rules["paths"]:
            parts = expand(r["glob"]).split(os.sep)
            self.rules_by_depth.setdefault(len(parts), []).append((parts, r))
            self.max_rule_depth = max(self.max_rule_depth, len(parts))
        self.seen_inodes = set()
        self.bigfiles = []
        self.unreadable = []
        self.dev = None

    # ---------- 规则匹配 ----------
    def match_rule(self, path):
        parts = path.split(os.sep)
        cands = self.rules_by_depth.get(len(parts))
        if not cands:
            return None
        for gparts, r in cands:
            ok = True
            for a, b in zip(parts, gparts):
                if a != b and not fnmatch.fnmatchcase(a, b):
                    ok = False
                    break
            if ok:
                return r
        return None

    # ---------- 单个文件 ----------
    def add_file(self, node, name, path, st, override, private):
        if st.st_nlink > 1:
            key = (st.st_dev, st.st_ino)
            if key in self.seen_inodes:
                return
            self.seen_inodes.add(key)
        size = st.st_blocks * 512
        node.size += size
        node.files += 1
        if size >= NEWEST_MIN and node.newest < st.st_mtime < NOW:
            node.newest = st.st_mtime
        if private:
            return
        ext = os.path.splitext(name)[1].lower()
        cat = override or self.ext_cat.get(ext, "other")
        node.comp[cat] = node.comp.get(cat, 0) + size
        if size >= TOP_FILE_MIN:
            node.top.append((size, path))
            if len(node.top) > 40:
                node.top = heapq.nlargest(5, node.top)
            if size >= BIG_FILE_MIN:
                self.bigfiles.append((size, path, st.st_mtime, ext))

    # ---------- 折叠求和：不保留子节点，只累加 ----------
    def sum_tree(self, node, override=None, private=False):
        stack = [(node.path, override)]
        while stack:
            d, ov = stack.pop()
            try:
                it = os.scandir(d)
            except OSError:
                node.unreadable += 1
                if len(self.unreadable) < 200:
                    self.unreadable.append(d)
                continue
            with it:
                for e in it:
                    try:
                        if e.is_symlink():
                            continue
                        st = e.stat(follow_symlinks=False)
                        if e.is_dir(follow_symlinks=False):
                            if st.st_dev != self.dev:
                                continue
                            sub = ov
                            if sub is None and not private:
                                if e.name in self.dev_dirs:
                                    sub = "dev"
                                elif e.name.lower().endswith(self.model_dir_suffixes) and self.model_dir_suffixes:
                                    sub = "model"
                            stack.append((e.path, sub))
                        else:
                            self.add_file(node, e.name, e.path, st, ov, private)
                    except OSError:
                        continue
        if node.top:
            node.top = heapq.nlargest(5, node.top)
        return node

    # ---------- 进入一个目录：决定展开还是折叠 ----------
    def visit(self, path, name, budget):
        node = Node(path)
        if path in self.private:
            node.private = True
            return self.sum_tree(node, private=True)
        low = name.lower()
        if low.endswith(self.bundle_suffixes):
            for suf in self.bundle_suffixes:
                if low.endswith(suf):
                    node.bundle = self.bundles[suf]
                    break
            return self.sum_tree(node)
        if name in self.dev_dirs:
            node.devdir = True
            return self.sum_tree(node, override="dev")
        if self.model_dir_suffixes and low.endswith(self.model_dir_suffixes):
            return self.sum_tree(node, override="model")
        rule = self.match_rule(path) if path.count(os.sep) + 1 <= self.max_rule_depth else None
        if rule:
            node.rule = rule
            if rule.get("leaf"):
                return self.sum_tree(node)
            budget = rule.get("max_depth", budget)
        if budget <= 0:
            return self.sum_tree(node)
        return self.walk(node, budget)

    def walk(self, node, budget):
        try:
            it = os.scandir(node.path)
        except OSError:
            node.unreadable += 1
            self.unreadable.append(node.path)
            return node
        with it:
            for e in it:
                try:
                    if e.is_symlink():
                        continue
                    st = e.stat(follow_symlinks=False)
                    if e.is_dir(follow_symlinks=False):
                        if st.st_dev != self.dev:
                            continue
                        child = self.visit(e.path, e.name, budget - 1)
                        node.absorb(child)
                        if child.size >= self.T or child.private:
                            node.children.append(child)
                        elif child.top:
                            node.own_top = heapq.nlargest(5, node.own_top + child.top)
                    else:
                        n0 = len(node.top)
                        self.add_file(node, e.name, e.path, st, None, False)
                        if len(node.top) > n0:
                            node.own_top = heapq.nlargest(5, node.own_top + [node.top[-1]])
                except OSError:
                    continue
        if node.top:
            node.top = heapq.nlargest(5, node.top)
        return node

    def scan_root(self, root):
        root = os.path.realpath(expand(root))
        self.dev = os.lstat(root).st_dev
        node = Node(root)
        rule = self.match_rule(root)
        if rule:
            node.rule = rule
        return self.walk(node, self.max_depth)

    # ---------- 生成条目 ----------
    def emit(self, node, items, privates, rests, ctx=None):
        """items：可按编号清理的条目；rests：某个目录下零散小项的合计，只展示不编号。
        合计行的 path 是父目录，删它会连同单独列出的子项一起删，所以不能进 items。"""
        if node.private:
            privates.append(node)
            return
        if node.rule:
            r = node.rule
            ctx = (r["category"], r["label"], r.get("clean_cmd"))
        big = [c for c in node.children if c.size >= self.T or c.private]
        if not big:
            items.append(self.make_item(node, ctx))
            return
        covered = 0
        first = len(items)
        comp_rest = dict(node.comp)
        for c in sorted(big, key=lambda n: -n.size):
            self.emit(c, items, privates, rests, ctx)
            covered += c.size
            for k, v in c.comp.items():
                comp_rest[k] = comp_rest.get(k, 0) - v
        rest = node.size - covered
        if rest >= self.T:
            r = self.make_item(node, ctx, rest=rest, comp=comp_rest)
            r["listed_separately"] = [i["path"] for i in items[first:]]
            rests.append(r)

    def make_item(self, node, ctx, rest=None, comp=None):
        size = rest if rest is not None else node.size
        comp = comp if comp is not None else node.comp
        merged = {}
        for k, v in comp.items():
            if v <= 0:
                continue
            k2 = "media" if k in MEDIA else k
            merged[k2] = merged.get(k2, 0) + v
        total = sum(merged.values()) or 1
        shares = sorted(((v / total, k) for k, v in merged.items()), reverse=True)
        dom_share, dom = shares[0] if shares else (0, "other")
        cat, label, clean_cmd, notes = None, None, None, []
        if node.bundle and rest is None:
            cat, label = node.bundle
        elif ctx:
            cat, label, clean_cmd = ctx
        if node.devdir:
            cat, label = "dev", "依赖与构建产物"
        strong = dom_share >= 0.6 and dom != "other"
        if cat in (None, "appdata", "other"):
            if strong:
                if cat == "appdata":
                    label = "应用数据，内容主要是" + CATEGORY_NAMES.get(dom, dom)
                cat = dom
            elif cat is None:
                cat = "other"
        elif strong and cat in ("model", "vm") and dom not in (cat, "archive"):
            notes.append("规则归为%s，但内容主要是%s，需要打开确认" % (
                CATEGORY_NAMES.get(cat, cat), CATEGORY_NAMES.get(dom, dom)))
        base = os.path.basename(node.path).lower()
        if cat == "media" and any(w in base for w in ("model", "模型")):
            notes.append("文件夹名像模型，但内容是影音文件")
        item = {
            "path": tilde(node.path),
            "bytes": size,
            "size_gb": gb(size),
            "category": cat,
            "label": label or CATEGORY_NAMES.get(cat, cat),
            "newest_write": day(node.newest),
            "files": node.files,
            "composition": {k: int(round(s * 100)) for s, k in shares if s >= 0.05},
        }
        if rest is not None:
            item["partial"] = True
            item["label"] = (label or "其他") + "（零散小项合计）"
            item.pop("newest_write")
            item.pop("files")
            if node.own_top:
                item["top_files"] = [
                    {"name": os.path.relpath(p, node.path), "size_gb": gb(s)}
                    for s, p in heapq.nlargest(5, node.own_top)]
        elif node.top:
            item["top_files"] = [
                {"name": os.path.relpath(p, node.path), "size_gb": gb(s)}
                for s, p in heapq.nlargest(5, node.top)]
        if clean_cmd and rest is None:
            item["clean_cmd"] = clean_cmd
        if node.unreadable:
            notes.append("有 %d 个子目录没有读取权限，实际更大" % node.unreadable)
        if notes:
            item["notes"] = notes
        return item


# ---------- 进程占用 ----------
def open_paths():
    """返回 [(路径, 进程名)]：当前用户进程打开的文件、工作目录，以及命令行里出现的路径。
    本脚本自己和调用它的那串父进程不算（它们的命令行里必然带着目标路径）。"""
    found, skip = [], set()
    procs = {}
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=30).stdout
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                procs[int(parts[0])] = (int(parts[1]), parts[2])
    except Exception:
        pass
    pid = os.getpid()
    while pid and pid not in skip:
        skip.add(pid)
        pid = procs.get(pid, (0, ""))[0]
    for pid, (ppid, args) in procs.items():
        if pid in skip or HOME not in args:
            continue
        name = os.path.basename(args.split(None, 1)[0])
        for tok in args.split():
            i = tok.find(HOME)
            if i >= 0:
                found.append((tok[i:], name))
    try:
        out = subprocess.run(["lsof", "-n", "-P", "-F", "pcn", "-u", str(os.getuid())],
                             capture_output=True, text=True, timeout=120).stdout
        cmd, cur = "?", 0
        for line in out.splitlines():
            if line.startswith("p"):
                cur = int(line[1:]) if line[1:].isdigit() else 0
            elif line.startswith("c"):
                cmd = line[1:]
            elif cur not in skip and line.startswith("n" + HOME):
                found.append((line[1:], cmd))
    except Exception:
        pass
    return found


def users_of(path, opened):
    pref = path.rstrip(os.sep) + os.sep
    names = []
    for p, cmd in opened:
        if p == path or p.startswith(pref):
            if cmd not in names:
                names.append(cmd)
                if len(names) >= 4:
                    break
    return names


# ---------- 查重 ----------
def quick_hash(path, size):
    h = hashlib.sha1()
    h.update(str(size).encode())
    try:
        with open(path, "rb") as f:
            h.update(f.read(MB))
            if size > 3 * MB:
                f.seek(size // 2)
                h.update(f.read(MB))
                f.seek(-MB, os.SEEK_END)
                h.update(f.read(MB))
    except OSError:
        return None
    return h.hexdigest()


def find_duplicates(bigfiles):
    by_size = {}
    for size, path, mtime, ext in bigfiles:
        by_size.setdefault(os.path.getsize(path) if os.path.exists(path) else -1, []).append((size, path))
    groups = []
    for logical, lst in by_size.items():
        if logical <= 0 or len(lst) < 2:
            continue
        by_hash = {}
        for size, path in lst:
            hv = quick_hash(path, logical)
            if hv:
                by_hash.setdefault(hv, []).append((size, path))
        for same in by_hash.values():
            if len(same) > 1:
                groups.append({"size_gb": gb(same[0][0]),
                               "wasted_gb": gb(same[0][0] * (len(same) - 1)),
                               "paths": [tilde(p) for _, p in same],
                               "note": "按大小和首尾内容判断相同，删除前请再确认"})
    groups.sort(key=lambda g: -g["wasted_gb"])
    return groups[:30]


def archives_with_extracted(bigfiles, ext_cat):
    out = []
    for size, path, mtime, ext in bigfiles:
        if ext_cat.get(ext) != "archive":
            continue
        stem = path[:-len(ext)]
        if stem.endswith(".tar"):
            stem = stem[:-4]
        if os.path.isdir(stem):
            out.append({"archive": tilde(path), "size_gb": gb(size), "extracted": tilde(stem)})
    out.sort(key=lambda a: -a["size_gb"])
    return out[:30]


# ---------- scan ----------
def cmd_scan(args):
    rules = load_rules(args.rules)
    t0 = time.time()
    sc = Scanner(rules, args.threshold, args.include_private or ())
    roots = [expand(r) for r in (args.root or [HOME])]
    items, privates, rests = [], [], []
    for r in roots:
        sc.emit(sc.scan_root(r), items, privates, rests)

    apps = None
    if not args.no_apps and os.path.isdir("/Applications"):
        sc.dev = os.lstat("/Applications").st_dev
        total, big, count = 0, [], 0
        try:
            for e in os.scandir("/Applications"):
                if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                    continue
                n = sc.sum_tree(Node(e.path), private=True)
                total += n.size
                count += 1
                if n.size >= 2 * GB:
                    big.append({"name": e.name, "size_gb": gb(n.size)})
        except OSError:
            pass
        big.sort(key=lambda a: -a["size_gb"])
        apps = {"path": "/Applications", "total_gb": gb(total), "count": count, "over_2gb": big[:20]}

    opened = [] if args.no_inuse else open_paths()
    for it in items:
        u = users_of(expand(it["path"]), opened)
        if u:
            it["in_use_by"] = u
    items.sort(key=lambda i: -i["bytes"])
    for n, it in enumerate(items, 1):
        it["id"] = n
    rests.sort(key=lambda i: -i["bytes"])

    ask = rules.get("private_ask_gb", 20)
    priv = [{"path": tilde(p.path), "size_gb": gb(p.size), "bytes": p.size,
             "ask_before_analyzing": p.size >= ask * GB,
             "note": "私人目录：只统计大小，没有读取文件名"}
            for p in sorted(privates, key=lambda n: -n.size)]

    totals = {}
    for it in items + rests:
        totals[it["category"]] = totals.get(it["category"], 0) + it["bytes"]
    if priv:
        totals["private"] = sum(p["bytes"] for p in priv)
    du = shutil.disk_usage(HOME)
    installers = sorted(
        [{"path": tilde(p), "size_gb": gb(s), "modified": day(m)}
         for s, p, m, ext in sc.bigfiles if sc.ext_cat.get(ext) == "installer"],
        key=lambda a: -a["size_gb"])[:40]
    report = {
        "meta": {
            "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "roots": [tilde(r) for r in roots],
            "threshold_gb": sc.T / GB,
            "duration_s": int(time.time() - t0),
            "disk": {"total_gb": gb(du.total), "used_gb": gb(du.used), "free_gb": gb(du.free)},
            "caveats": [
                "大小按实际占用的磁盘块计算；APFS 克隆出来的文件会被重复计数",
                "newest_write 是目录里大于 1MB 的文件最近一次被写入的日期，不等于最后一次使用",
                "category 来自规则和文件类型统计，只是预分类；归类前要打开看内容",
            ],
        },
        "totals_gb": {k: gb(v) for k, v in sorted(totals.items(), key=lambda kv: -kv[1])},
        "items": items,
        "rest": rests,
        "private": priv,
        "applications": apps,
        "duplicates": [] if args.no_dups else find_duplicates(sc.bigfiles),
        "archives_with_extracted": archives_with_extracted(sc.bigfiles, sc.ext_cat),
        "installers": installers,
        "unreadable": [tilde(p) for p in sc.unreadable[:50]],
    }
    os.makedirs(os.path.join(STATE_DIR, "scans"), exist_ok=True)
    name = "scan-%s.json" % datetime.now().strftime("%Y%m%d-%H%M%S")
    out = os.path.join(STATE_DIR, "scans", name)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    shutil.copyfile(out, os.path.join(STATE_DIR, "latest.json"))
    log({"action": "scan", "file": name, "free_gb": gb(du.free), "used_gb": gb(du.used),
         "totals_gb": report["totals_gb"]})
    if args.json:
        json.dump(report, sys.stdout, ensure_ascii=False, indent=1)
    else:
        print_summary(report, out, args.top)


def print_summary(rep, out, top):
    d = rep["meta"]["disk"]
    print("# 磁盘体检  %s" % rep["meta"]["scanned_at"])
    print("磁盘 %.0fGB，已用 %.0fGB，可用 %.0fGB（扫描用时 %ds）\n" % (
        d["total_gb"], d["used_gb"], d["free_gb"], rep["meta"]["duration_s"]))
    print("## 分类合计")
    for k, v in rep["totals_gb"].items():
        if v >= 0.5:
            print("- %s：%.1fGB" % (CATEGORY_NAMES.get(k, k), v))
    if rep.get("applications"):
        a = rep["applications"]
        print("- 应用程序（/Applications，%d 个）：%.1fGB" % (a["count"], a["total_gb"]))
    print("\n## 最大的 %d 项（共 %d 项，完整内容见 JSON）" % (min(top, len(rep["items"])), len(rep["items"])))
    for it in rep["items"][:top]:
        extra = []
        if it.get("newest_write"):
            extra.append("最后写入 " + it["newest_write"])
        if it.get("in_use_by"):
            extra.append("使用中：" + "、".join(it["in_use_by"][:2]))
        if it.get("clean_cmd"):
            extra.append("清理命令 " + it["clean_cmd"])
        for n in it.get("notes", []):
            extra.append("注意：" + n)
        if it.get("partial") or it["category"] == "other":
            mix = ["%s %d%%" % (CATEGORY_NAMES.get(k, k), v) for k, v in it["composition"].items() if k != "other"]
            if mix:
                extra.append("构成：" + "、".join(mix[:3]))
        print("%d. %.1fGB  [%s] %s  %s%s" % (
            it["id"], it["size_gb"], CATEGORY_NAMES.get(it["category"], it["category"]),
            it["path"], it["label"], ("  （" + "；".join(extra) + "）") if extra else ""))
    if rep.get("rest"):
        print("\n## 零散小项合计（只展示，没有编号，不能整个删除）")
        for it in rep["rest"]:
            print("- %.1fGB  %s 下没有单独列出的部分（%s）" % (
                it["size_gb"], it["path"], CATEGORY_NAMES.get(it["category"], it["category"])))
    if rep["private"]:
        print("\n## 私人目录（只统计了大小）")
        for p in rep["private"]:
            print("- %s：%.1fGB%s" % (p["path"], p["size_gb"],
                                    "  ← 比较大，分析前先问用户" if p["ask_before_analyzing"] else ""))
    if rep["duplicates"]:
        print("\n## 疑似重复的大文件")
        for g in rep["duplicates"][:8]:
            print("- %.1fGB × %d：%s" % (g["size_gb"], len(g["paths"]), "  |  ".join(g["paths"])))
    if rep["archives_with_extracted"]:
        print("\n## 压缩包和解压后的目录同时存在")
        for a in rep["archives_with_extracted"][:8]:
            print("- %.1fGB  %s" % (a["size_gb"], a["archive"]))
    if rep["installers"]:
        print("\n## 安装包（大于 200MB）：%d 个，合计 %.1fGB" % (
            len(rep["installers"]), sum(i["size_gb"] for i in rep["installers"])))
    if rep["unreadable"]:
        print("\n有 %d 个目录没有读取权限，未计入。" % len(rep["unreadable"]))
    print("\n报告：%s" % tilde(out))


# ---------- diff ----------
def cmd_diff(args):
    d = os.path.join(STATE_DIR, "scans")
    files = sorted(f for f in os.listdir(d) if f.startswith("scan-")) if os.path.isdir(d) else []
    if args.old and args.new:
        old_f, new_f = args.old, args.new
    elif len(files) >= 2:
        old_f, new_f = os.path.join(d, files[-2]), os.path.join(d, files[-1])
    else:
        sys.exit("至少需要两次扫描才能对比")
    old, new = json.load(open(old_f, encoding="utf-8")), json.load(open(new_f, encoding="utf-8"))

    def index(rep):
        m = {i["path"] + ("#rest" if i.get("partial") else ""): i["bytes"]
             for i in rep["items"] + rep.get("rest", [])}
        for p in rep.get("private", []):
            m[p["path"]] = p["bytes"]
        return m
    a, b = index(old), index(new)
    rows = []
    for k in set(a) | set(b):
        delta = b.get(k, 0) - a.get(k, 0)
        if abs(delta) >= args.min_gb * GB:
            rows.append((delta, k, a.get(k), b.get(k)))
    rows.sort(reverse=True)
    print("# 对比  %s → %s" % (old["meta"]["scanned_at"], new["meta"]["scanned_at"]))
    print("可用空间：%.1fGB → %.1fGB\n" % (old["meta"]["disk"]["free_gb"], new["meta"]["disk"]["free_gb"]))
    print("注意：小于扫描门槛的条目不在报告里，所以“新出现”可能是从门槛下涨上来的。\n")
    for delta, k, x, y in rows:
        tag = "新出现" if x is None else ("消失" if y is None else ("变大" if delta > 0 else "变小"))
        print("%+.1fGB  %s  %s" % (delta / GB, tag, k.replace("#rest", "（零散小项）")))
    if not rows:
        print("没有超过 %.1fGB 的变化。" % args.min_gb)


# ---------- delete ----------
PROTECTED_TOP = {"Desktop", "Documents", "Downloads", "Library", "Movies", "Music", "Pictures",
                 "Public", "Applications", ".ssh", ".gnupg", ".config", ".Trash"}


def refuse_reason(path, rules, allow_private):
    if not os.path.isabs(path):
        return "必须是绝对路径"
    if not os.path.lexists(path):
        return "路径不存在"
    real = os.path.realpath(path) if not os.path.islink(path) else os.path.abspath(path)
    if real == HOME or not real.startswith(HOME + os.sep):
        return "只允许删除个人目录里的内容"
    rel = real[len(HOME) + 1:].split(os.sep)
    if len(rel) == 1 and rel[0] in PROTECTED_TOP:
        return "这是个人目录下的顶层系统文件夹，不能整个删除"
    if rel[0] == "Library" and len(rel) == 2:
        return "不能整个删除 ~/Library 下的一级目录，请指定更具体的路径"
    if not allow_private:
        for p in rules.get("private_dirs", []):
            p = expand(p)
            if real == p or real.startswith(p + os.sep):
                return "在私人目录里，需要用户明确同意后加 --allow-private"
            if p.startswith(real + os.sep):
                return "里面有私人目录 %s，不能整个删除" % tilde(p)
    return None


SIZE_SLACK = 0.10          # 实际大小比扫描时多出这个比例（且超过 SIZE_SLACK_MIN）就拒绝
SIZE_SLACK_MIN = 200 * MB


def load_latest():
    p = os.path.join(STATE_DIR, "latest.json")
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _key(p):
    # macOS 默认文件系统不区分大小写，~/.Cache 和 ~/.cache 是同一个目录
    p = os.path.normpath(p)
    return p.lower() if sys.platform == "darwin" else p


def report_reason(path, rep):
    """对照最近一次扫描报告检查：合计行、上级目录。返回 (拒绝原因, 报告里的条目)。"""
    items = [i for i in rep.get("items", []) if not i.get("partial")]
    rests = rep.get("rest", []) + [i for i in rep.get("items", []) if i.get("partial")]
    k = _key(path)
    for r in rests:
        if _key(expand(r["path"])) == k:
            return ("这是「零散小项合计」，只统计了目录里没单独列出的部分，"
                    "路径却是整个目录；要清理请先列出具体子路径让用户逐项确认"), None
    pref = k.rstrip(os.sep) + os.sep
    inside = [i for i in items if _key(expand(i["path"])).startswith(pref)
              and os.path.lexists(expand(i["path"]))]
    if inside:
        return "会连带删除单独列出的条目 %s，请只删用户点名的那几项" % "、".join(
            "%d 号 %s" % (i["id"], i["path"]) for i in inside[:5]), None
    for i in items:
        if _key(expand(i["path"])) == k:
            return None, i
    return None, None


def cmd_delete(args):
    rules = load_rules(args.rules)
    if not args.confirm or not args.confirm.strip():
        sys.exit("拒绝：必须用 --confirm 写明用户的确认原话（比如“删 2 3 5”）")
    rep = load_latest()
    targets = list(args.paths)
    if args.id:
        if not rep:
            sys.exit("拒绝：找不到扫描报告，先跑 scan 再按编号删除")
        by_id = {i["id"]: i for i in rep.get("items", []) if "id" in i and not i.get("partial")}
        for n in args.id:
            if n not in by_id:
                sys.exit("拒绝：最近一次扫描里没有可删除的 %d 号条目" % n)
            targets.append(by_id[n]["path"])
    if not targets:
        sys.exit("拒绝：没有指定要删除的路径或编号")
    if rep is None:
        print("提醒：找不到扫描报告（%s），无法核对路径是否会连带删除别的条目。" % tilde(
            os.path.join(STATE_DIR, "latest.json")))
    opened = open_paths()
    plan, bad = [], False
    sc = Scanner(rules)
    for raw in targets:
        path = os.path.abspath(expand(raw))
        why = refuse_reason(path, rules, args.allow_private)
        item = None
        if not why and rep:
            why, item = report_reason(os.path.realpath(path), rep)
        users = [] if why else users_of(os.path.realpath(path), opened)
        if not why and users and not args.force_in_use:
            why = "正在被使用（%s），先关掉相关程序" % "、".join(users)
        if not why:
            if os.path.islink(path) or os.path.isfile(path):
                size = 0 if os.path.islink(path) else os.lstat(path).st_blocks * 512
            else:
                sc.dev = os.lstat(path).st_dev
                size = sc.sum_tree(Node(path), private=True).size
            if item and size > item["bytes"] * (1 + SIZE_SLACK) and size - item["bytes"] > SIZE_SLACK_MIN:
                why = "现在有 %.1fGB，扫描时是 %.1fGB，内容变了；重新扫描并让用户确认" % (
                    size / GB, item["bytes"] / GB)
        if why:
            print("拒绝  %s：%s" % (tilde(path), why))
            bad = True
            continue
        plan.append((path, size))
    if bad:
        sys.exit("有路径被拒绝，一个都没有删。修正后重试。")
    before = shutil.disk_usage(HOME).free
    for path, size in plan:
        if args.dry_run:
            print("预演  %.1fGB  %s" % (size / GB, tilde(path)))
            continue
        if os.path.islink(path) or os.path.isfile(path):
            os.remove(path)
        else:
            shutil.rmtree(path)
        log({"action": "delete", "path": tilde(path), "bytes": size, "size_gb": gb(size),
             "confirm": args.confirm})
        print("已删  %.1fGB  %s" % (size / GB, tilde(path)))
    if not args.dry_run:
        time.sleep(2)
        after = shutil.disk_usage(HOME).free
        print("\n按文件统计 %.1fGB；可用空间实际变化 %+.1fGB，现在可用 %.1fGB" % (
            sum(s for _, s in plan) / GB, (after - before) / GB, after / GB))
        print("这些文件没有进废纸篓，无法恢复。")


# ---------- history ----------
def log(rec):
    os.makedirs(STATE_DIR, exist_ok=True)
    rec = dict(ts=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **rec)
    with open(os.path.join(STATE_DIR, "history.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def cmd_history(args):
    p = os.path.join(STATE_DIR, "history.jsonl")
    if not os.path.exists(p):
        print("还没有历史记录。")
        return
    lines = open(p, encoding="utf-8").read().splitlines()[-args.n:]
    for ln in lines:
        r = json.loads(ln)
        if r["action"] == "scan":
            print("%s  体检  可用 %.1fGB" % (r["ts"], r["free_gb"]))
        else:
            print("%s  删除  %.1fGB  %s  （确认：%s）" % (r["ts"], r.get("size_gb", 0), r["path"], r.get("confirm", "")))


def main():
    ap = argparse.ArgumentParser(description="磁盘体检")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="只读扫描")
    s.add_argument("--root", action="append", help="扫描起点，默认个人目录，可重复")
    s.add_argument("--threshold", type=float, help="最小条目大小（GB），默认见 rules.json")
    s.add_argument("--include-private", action="append", metavar="DIR",
                   help="用户同意后，把某个私人目录当普通目录分析")
    s.add_argument("--rules", help="自定义 rules.json")
    s.add_argument("--top", type=int, default=30, help="摘要里列出多少项")
    s.add_argument("--json", action="store_true", help="把完整 JSON 打到标准输出")
    s.add_argument("--no-apps", action="store_true", help="不统计 /Applications")
    s.add_argument("--no-inuse", action="store_true", help="不检查进程占用")
    s.add_argument("--no-dups", action="store_true", help="不查重")
    s.set_defaults(fn=cmd_scan)
    d = sub.add_parser("diff", help="对比两次扫描")
    d.add_argument("old", nargs="?")
    d.add_argument("new", nargs="?")
    d.add_argument("--min-gb", type=float, default=1.0)
    d.set_defaults(fn=cmd_diff)
    x = sub.add_parser("delete", help="带安全检查的删除")
    x.add_argument("paths", nargs="*", help="要删除的路径；优先用 --id")
    x.add_argument("--id", type=int, nargs="+", action="extend", metavar="N",
                   help="按最近一次扫描的编号删除，如 --id 1 3 5")
    x.add_argument("--confirm", required=True, help="用户确认的原话")
    x.add_argument("--dry-run", action="store_true")
    x.add_argument("--allow-private", action="store_true")
    x.add_argument("--force-in-use", action="store_true")
    x.add_argument("--rules")
    x.set_defaults(fn=cmd_delete)
    h = sub.add_parser("history", help="查看历史")
    h.add_argument("-n", type=int, default=30)
    h.set_defaults(fn=cmd_history)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
