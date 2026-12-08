# disk-checkup · 磁盘体检

弄清 Mac 硬盘被什么占了，并在你逐项确认后清理。给 Claude、Codex、OpenClaw 这类 agent 用的技能。

## 为什么不直接用清理工具

清理工具要对所有人都安全，所以只删缓存。一次真实的清理里，按规则能安全清掉的是 15GB，需要判断才能清掉的是 188GB。后者是放了两年的本地模型、重复的虚拟机这类东西，要不要留只有你自己知道。

这个技能把两件事分开：

- **脚本**量大小、看文件类型、查进程占用、找重复，输出一份 JSON
- **agent** 打开目录确认内容，跨位置归类，结合你的情况给建议，列成编号清单；你回编号，它只删你点名的

## 安装

把 `disk-checkup` 目录放进 agent 的技能目录，例如：

```bash
cp -r disk-checkup ~/.claude/skills/
```

不需要安装依赖，只用 Python 3 标准库。

## 直接用脚本

```bash
python3 scripts/checkup.py scan       # 只读扫描，约 5 分钟
python3 scripts/checkup.py diff       # 对比最近两次扫描
python3 scripts/checkup.py history    # 历史记录
python3 scripts/checkup.py delete --id 1 3 --confirm "确认原话" --dry-run
```

报告和历史存在 `~/.disk-checkup/`。

## 安全设计

- 扫描是只读的
- `~/Movies` 和 `~/Documents` 默认是私人目录：只统计大小，不读文件名。可在 `scripts/rules.json` 里改
- 归类看文件内容的构成，不看文件夹名。名字叫 model 但里面是视频的目录会被标出来
- 删除必须带 `--confirm`，并拒绝：个人目录外的路径、顶层系统文件夹、私人目录、正在被进程使用的路径
- 删除会对照最近一次扫描报告：「零散小项合计」只展示、没有编号，删不了；会连带删掉其他单列条目的上级目录、比扫描时明显变大的条目也会被拒绝
- 删除不进废纸篓，每一笔都写进历史

## 测试

```bash
python3 -m unittest discover -s tests
```

## 自定义

识别规则都在 `scripts/rules.json`：私人目录、虚拟机和模型的特征、已知缓存路径及对应的清理命令。新装了什么工具，在 `paths` 里加一行即可。

## 局限

只支持 macOS。「最后写入时间」不等于「最后使用时间」。APFS 克隆文件会被重复计数。
