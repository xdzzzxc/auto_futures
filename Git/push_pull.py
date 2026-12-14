from pathlib import Path
from public.shared_data import get_data_cache_dir
from git import Repo, GitCommandError

project_path = Path(get_data_cache_dir()).parent.parent


def git_pull_single_file(file_path, branch="main"):
    """
    单独拉取远程分支上的单个文件，覆盖本地对应文件
    不会拉取整个分支、不会重置整个仓库，只覆盖这一个文件
    :param file_path: str/Path 文件路径，相对仓库根目录
    :param branch: 远程分支名
    :return: bool
    """
    try:
        repo = Repo(project_path)
        origin = repo.remote("origin")
        ref_name = f"origin/{branch}"

        # 只 fetch 目标分支，刷新远程追踪
        origin.fetch(branch)

        p = Path(file_path)
        if p.is_absolute():
            rel_p = p.relative_to(project_path)
        else:
            rel_p = p
        rel_p = str(rel_p)

        # 更可靠判断：该文件是否有未提交改动（含 untracked）
        if repo.is_dirty(path=rel_p, untracked_files=True):
            print(f"\r⚠️ 本地文件 {rel_p} 存在未提交改动，禁止覆盖，请先提交或备份", flush=True, end="")
            return False

        target_commit = repo.commit(ref_name)
        short_hash = target_commit.hexsha[:7]
        print(f"\rℹ️ 单文件拉取来源：{ref_name} 提交 {short_hash}", flush=True, end="")

        # 检出远程版本覆盖本地
        repo.git.checkout(ref_name, "--", rel_p)
        print(f"\r✅ 文件 {rel_p} 已从远程 {branch}（{short_hash}）覆盖本地", flush=True, end="")
        return True

    except GitCommandError as ge:
        print(f"\r单独拉取文件 git 命令异常：{ge.stderr}", flush=True, end="")
        return False
    except Exception as e:
        print(f"\r单独拉取文件异常：{e}", flush=True, end="")
        return False


def git_pull(branch="main"):
    try:
        repo = Repo(project_path)
        origin = repo.remote("origin")
        print("正在拉取远程完整代码并覆盖本地...")
        origin.fetch()
        ref = f"origin/{branch}"
        target_commit = repo.commit(ref)
        short_hash = target_commit.hexsha[:7]
        repo.index.reset(commit=ref, hard=True)
        repo.git.clean("-fd")
        print(f"\r✅ 远程代码已完全覆盖本地，对齐提交 {short_hash}", flush=True, end="")
        return True

    except GitCommandError as ge:
        print(f"\r拉取覆盖 git 命令异常：{ge.stderr}", flush=True, end="")
        return False
    except Exception as e:
        print(f"\r拉取覆盖异常：{e}", flush=True, end="")
        return False


def git_push_files(file_list: list, branch="main", commit_msg="auto futures update"):
    """
    只提交并推送指定文件列表
    :param file_list: list[Path/str]，文件相对/绝对路径
    :param branch: 推送分支
    :param commit_msg: 提交备注
    :return: bool
    """
    try:
        repo = Repo(project_path)
        rel_files = []
        for fp in file_list:
            p = Path(fp)
            if p.is_absolute():
                rel_p = p.relative_to(project_path)
            else:
                rel_p = p
            rel_files.append(str(rel_p))

        repo.git.add(rel_files)

        has_change = False
        for f in rel_files:
            if repo.is_dirty(path=f, untracked_files=True):
                has_change = True
                break

        if not has_change:
            print("文件无变更，无需提交推送")
            return True

        new_commit = repo.index.commit(commit_msg)
        short_hash = new_commit.hexsha[:7]
        print(f"已生成本地提交 {short_hash}，正在推送远程更新......")

        origin = repo.remote("origin")
        origin.fetch(branch)
        origin.push(f"{branch}:{branch}", force_with_lease=True)

        # 推送成功后刷新本地远程追踪指针
        origin.fetch(branch)
        print(f"\r✅ 指定文件推送完毕！远程已同步提交 {short_hash}", flush=True, end="")
        return True

    except GitCommandError as ge:
        stderr = ge.stderr
        if "force-with-lease" in stderr.lower() and "rejected" in stderr.lower():
            print(f"\r❌ 推送被拒绝：远端已有新提交，force-with-lease 冲突，先拉取合并", flush=True, end="")
        else:
            print(f"\r推送 git 命令异常：{stderr}", flush=True, end="")
        return False
    except Exception as e:
        print(f"\r推送异常：{e}", flush=True, end="")
        return False


def git_push(branch="main", commit_msg="auto futures update"):
    try:
        repo = Repo(project_path)
        repo.git.add(all=True)

        if repo.is_dirty(untracked_files=True):
            new_commit = repo.index.commit(commit_msg)
            short_hash = new_commit.hexsha[:7]
            print(f"已生成本地提交 {short_hash}，正在推送远程更新......")
        else:
            print("仓库无变更，无需提交推送")
            return True

        origin = repo.remote("origin")
        origin.fetch(branch)
        origin.push(f"{branch}:{branch}", force_with_lease=True)

        # 推送成功后刷新远程追踪
        origin.fetch(branch)
        print(f"\r✅ 推送完毕！远程已同步提交 {short_hash}", flush=True, end="")
        return True

    except GitCommandError as ge:
        stderr = ge.stderr
        if "force-with-lease" in stderr.lower() and "rejected" in stderr.lower():
            print(f"\r❌ 推送被拒绝：远端已有新提交，force-with-lease 冲突，先拉取合并", flush=True, end="")
        else:
            print(f"\r推送 git 命令异常：{stderr}", flush=True, end="")
        return False
    except Exception as e:
        print(f"\r推送异常：{e}", flush=True, end="")
        return False


def git_print_log(limit: int = 10, branch: str = "main"):
    """打印本地分支精简提交记录"""
    try:
        repo = Repo(project_path)
        commits = list(repo.iter_commits(branch, max_count=limit))
        print(f"\n===== 本地 {branch} 最近 {len(commits)} 条提交记录 =====")
        for c in commits:
            short_hash = c.hexsha[:7]
            msg = c.message.strip()
            dt = c.committed_datetime.strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{short_hash}] {dt} | {msg}")
        return True
    except Exception as e:
        print(f"\r读取本地提交日志异常：{e}", flush=True, end="")
        return False


def git_print_remote_log(limit: int = 10, branch: str = "main"):
    """打印远程 origin 分支精简提交记录"""
    try:
        repo = Repo(project_path)
        origin = repo.remote("origin")
        origin.fetch(branch)
        ref = f"origin/{branch}"
        commits = list(repo.iter_commits(ref, max_count=limit))
        print(f"\n===== 远程 {ref} 最近 {len(commits)} 条提交记录 =====")
        for c in commits:
            short_hash = c.hexsha[:7]
            msg = c.message.strip()
            dt = c.committed_datetime.strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{short_hash}] {dt} | {msg}")
        return True
    except Exception as e:
        print(f"\r读取远程提交日志异常：{e}", flush=True, end="")
        return False


def git_show_commit(commit_hash: str):
    """查看单次提交：改动文件列表 + 信息"""
    try:
        repo = Repo(project_path)
        c = repo.commit(commit_hash)
        short_hash = c.hexsha[:7]
        print(f"\n===== 提交 {short_hash} 详情 =====")
        print(f"时间：{c.committed_datetime.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"备注：{c.message.strip()}")
        print("改动文件：")
        diffs = c.diff(c.parents[0] if c.parents else None)
        for d in diffs:
            print(f"  {d.change_type} | {d.a_path}")
        return True
    except Exception as e:
        print(f"\r读取提交详情异常：{e}", flush=True, end="")
        return False


if __name__ == '__main__':
    if __name__ == '__main__':
        # ========== 示例 1：查看本地提交日志 ==========
        # print("==== 示例 1：本地日志 ====")
        # git_print_log(limit=5)

        # ========== 示例 2：查看远程提交日志 ==========
        # print("\n==== 示例 2：远程日志 ====")
        # git_print_remote_log(limit=5)

        # ========== 示例 3：单文件推送（只推送指定文件） ==========
        # print("\n==== 示例 3：推送指定文件列表 ====")
        # # 写相对仓库根目录路径
        # files_to_push = [
        #     "Git/push_pull.py",
        #     "cfg_pool.yaml"
        # ]
        # git_push_files(
        #     file_list=files_to_push,
        #     branch="main",
        #     commit_msg="更新：策略配置和git同步脚本"
        # )
        #
        # # ========== 示例 4：单文件拉取覆盖 ==========
        # print("\n==== 示例 4：单独拉取一个文件 ====")
        # # 远程版本覆盖本地，前提：该文件本地没有未提交改动
        # git_pull_single_file("cfg_pool.yaml", branch="main")
        #
        # # ========== 示例 5：查看某一条提交详情 ==========
        # print("\n==== 示例 5：查看提交详情 ====")
        # # 替换成你自己的短 hash，例如 "a2b3c4d"
        # # git_show_commit("a2b3c4d")

        # ========== 示例 6：全量推送（全部文件） ==========
        # print("\n==== 示例 6：全量推送 ====")
        git_push(branch="main", commit_msg="批量自动更新")
        exit()
        # ========== 示例 7：全量拉取覆盖（谨慎！破坏性） ==========
        print("\n==== 示例 7：全量拉取覆盖 ====")
        # git_pull(branch="main")

