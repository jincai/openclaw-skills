#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回归测试：「零散小项合计」不能被当成可删除条目，删除时不能连带删掉单独列出的条目。

用临时目录充当个人目录跑真实的 scan / delete，不碰本机文件：
    python3 -m unittest discover -s disk-checkup/tests
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

CK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts", "checkup.py")


def write(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(os.urandom(size))


class DeleteGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.home = os.path.realpath(os.path.join(self.tmp, "home"))
        # 一个单独列出的“模型”，加上几个各自低于门槛、合起来超过门槛的小目录
        write(os.path.join(self.home, ".cache", "huggingface", "hub", "model.safetensors"), 8 << 20)
        for i in range(3):
            write(os.path.join(self.home, ".cache", "misc%d" % i, "f"), 700 << 10)
        self.env = dict(os.environ, HOME=self.home)
        self.env.pop("DISK_CHECKUP_HOME", None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_ck(self, *args):
        return subprocess.run([sys.executable, "-I", CK] + list(args), env=self.env,
                              capture_output=True, text=True)

    def scan(self):
        r = self.run_ck("scan", "--threshold", "0.0015", "--no-apps", "--no-dups", "--no-inuse", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_rest_row_has_no_id(self):
        rep = self.scan()
        self.assertTrue(all(not i.get("partial") for i in rep["items"]))
        self.assertEqual([r["path"] for r in rep["rest"]], ["~/.cache"])
        self.assertNotIn("id", rep["rest"][0])
        self.assertIn("~/.cache/huggingface/hub", rep["rest"][0]["listed_separately"])

    def test_delete_rest_path_refused(self):
        self.scan()
        r = self.run_ck("delete", os.path.join(self.home, ".cache"), "--confirm", "删 2")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("零散小项合计", r.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.home, ".cache", "huggingface", "hub", "model.safetensors")))

    def test_delete_ancestor_of_item_refused(self):
        self.scan()
        r = self.run_ck("delete", os.path.join(self.home, ".cache", "huggingface"), "--confirm", "删")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("连带删除", r.stdout)
        self.assertTrue(os.path.isdir(os.path.join(self.home, ".cache", "huggingface", "hub")))

    def test_delete_by_id(self):
        rep = self.scan()
        item = rep["items"][0]
        r = self.run_ck("delete", "--id", str(item["id"]), "--confirm", "删 1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".cache", "huggingface", "hub")))
        self.assertTrue(os.path.isdir(os.path.join(self.home, ".cache", "misc0")))

    def test_ancestor_of_deleted_item_allowed(self):
        # 单列条目已经删掉以后，它不应再挡住对上级目录的操作
        rep = self.scan()
        self.assertEqual(self.run_ck("delete", "--id", str(rep["items"][0]["id"]), "--confirm", "删 1").returncode, 0)
        r = self.run_ck("delete", os.path.join(self.home, ".cache", "huggingface"), "--confirm", "删", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_ancestor_of_private_dir_refused(self):
        os.makedirs(os.path.join(self.home, "work", "secret"))
        rules = os.path.join(self.tmp, "rules.json")
        with open(os.path.join(os.path.dirname(CK), "rules.json"), encoding="utf-8") as f:
            data = json.load(f)
        data["private_dirs"] = ["~/work/secret"]
        with open(rules, "w", encoding="utf-8") as f:
            json.dump(data, f)
        r = self.run_ck("delete", os.path.join(self.home, "work"), "--confirm", "删", "--rules", rules)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("私人目录", r.stdout)
        self.assertTrue(os.path.isdir(os.path.join(self.home, "work", "secret")))

    def test_unknown_id_refused(self):
        self.scan()
        r = self.run_ck("delete", "--id", "99", "--confirm", "删 99")
        self.assertNotEqual(r.returncode, 0)

    def test_grown_since_scan_refused(self):
        rep = self.scan()
        write(os.path.join(self.home, ".cache", "huggingface", "hub", "new.bin"), 300 << 20)
        r = self.run_ck("delete", "--id", str(rep["items"][0]["id"]), "--confirm", "删 1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("内容变了", r.stdout)

    def test_old_report_partial_item_refused(self):
        # 旧版报告里合计行还在 items 里、带编号：照样要拦住
        rep = self.scan()
        old = dict(rep)
        old["items"] = rep["items"] + [dict(rep["rest"][0], id=2, partial=True)]
        old.pop("rest")
        with open(os.path.join(self.home, ".disk-checkup", "latest.json"), "w", encoding="utf-8") as f:
            json.dump(old, f, ensure_ascii=False)
        r = self.run_ck("delete", "--id", "2", "--confirm", "删 2")
        self.assertNotEqual(r.returncode, 0)
        r = self.run_ck("delete", os.path.join(self.home, ".cache"), "--confirm", "删 2")
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(os.path.isdir(os.path.join(self.home, ".cache")))


if __name__ == "__main__":
    unittest.main()
