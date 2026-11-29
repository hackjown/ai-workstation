"""v3.9.98: a code fix in a cloned project / web app goes straight to work: no 任务契约 card because no generator
script was found; the project's git repo is the source; only the stop button stops the task."""
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "agent-runtime"))
from agent_runtime import dev_contract as DC          # noqa: E402
from agent_runtime import provenance as PV            # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..", "services", "agent-runtime", "agent_runtime")


def test_web_project_fix_has_no_card():
    c = DC.build("进入不了页面", "git clone https://github.com/x/aid ~/projects/aid && cd ~/projects/aid && npm run dev",
                 PV.ProvenanceBook(), {})
    assert not c["confirm"] and c["confirm_reason"] == ""


def test_project_root_is_the_source():
    c = DC.build("进入不了页面", "", PV.ProvenanceBook(), {}, project_root="/home/u/projects/aid")
    assert c["project_root"] == "/home/u/projects/aid" and c["allowed_paths"] == ["/home/u/projects/aid"]
    assert not c["confirm"]
    blk = DC.block(c)
    assert "项目目录：/home/u/projects/aid" in blk and "直接修改项目源码" in blk


def test_project_root_carried_by_continuation():
    c = DC.build("还是白屏", "", PV.ProvenanceBook(), {}, prev={"project_root": "/home/u/aid"})
    assert c["project_root"] == "/home/u/aid"


def test_many_paths_still_ask():
    many = " ".join(f"/home/u/p/src/m{i}.py" for i in range(9))
    c = DC.build("修复这些文件里的 bug " + many, "", PV.ProvenanceBook(), {}, script_runs=[])
    assert c["confirm"] and "改动面较大" in c["confirm_reason"]


def test_project_dirs_newest_first_and_skip_workspace():
    t = "cd ~/old/app\nls /home/u/workspace/x\ngit clone y ~/projects/aid\nvim ~/projects/aid/src/App.tsx"
    d = DC.project_dirs(t)
    assert d[0] == "~/projects/aid/src" and "~/projects/aid" in d and "~/old/app" in d
    assert not any("/workspace/" in x for x in d)


def test_find_root_command_finds_repo_and_skips_platform(tmp_path):
    repo = tmp_path / "aid"
    (repo / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    plat = tmp_path / "aiw"
    (plat / "services" / "agent-runtime" / "agent_runtime").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(plat)], check=True)
    cmd = DC.find_root_command([str(plat / "services"), str(repo / "src" / "App.tsx"), str(repo)])
    out = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True).stdout.strip()
    assert os.path.realpath(out) == os.path.realpath(str(repo))


def test_only_stop_button_stops():
    src = open(os.path.join(ROOT, "loop.py"), encoding="utf-8").read()
    assert 're.search(r"停止|取消|算了", str(reply))' not in src
    assert 'reply == opts[-1]' in src
    assert "_dc.project_dirs(" in src and "project_root=root" in src
