#!/usr/bin/env bash
# =============================================================================
# SandboxHub CI：在本机跑，提 PR 前跑一遍，全部通过才合。
#
#   deps   venv 依赖与 pyproject.toml、容器 app 基础依赖对齐（按哈希，变了才补装）
#   sync   把工作区同步进仓外快照
#   unit   编排层 tests/（unit + integration）：串行跑（本仓约定：串行更快），临时 WORK_AREA_ROOT
#   app    容器 app 测试 images/ubuntu/tests：-n auto
#
# 测的是本 checkout（主检出或 worktree）的当前工作区：已跟踪与未忽略的未跟踪文件，含未提交改动；
# .gitignore 忽略的文件（.env 等）不进快照。快照在仓外，跑的时候不改仓库文件，也可以继续改代码。
# pytest 失败时只把失败的用例串行重跑（最多 2 次）：重跑通过记为不稳定用例，不算失败（容器 app 里
# tmux、后台任务相关的几个用例对时序敏感，偶发失败）。
#
# 用法：scripts/ci.sh [--list] [检查项...]   （不写检查项 = 全部）
#   --list   列出检查项（<项>:<名称>，每行一项）后退出
# 环境变量：
#   CI_WORK_DIR  快照根目录（默认 ~/.cache/createrole-ci），快照为 <根>/<仓库名>[--<worktree 目录名>]；
#                worktree 删除后，下次运行时清掉它的快照
#   CI_LOG_DIR   本次日志目录（默认 <根>/logs/<快照名>/<时间>，保留最近 10 次）
#   CI_PYTHON    Python 解释器（默认主检出的 .venv/bin/python，worktree 共用）
# 结果：每项日志 <日志目录>/<项>.log；结果行 <日志目录>/results.tsv（项、退出码、毫秒）；不稳定用例
# <日志目录>/<项>.flaky。全部通过退出 0，有失败退出 1，用法错误退出 2。
# =============================================================================
set -uo pipefail

STEPS=(deps:依赖 sync:同步快照 unit:编排层测试 app:容器app测试)
CHECKS=(unit app)  # 可单独选的检查项；deps、sync 总会先跑
KEEP_LOGS=10

ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
MAIN="$(dirname "$(git -C "$ROOT" rev-parse --path-format=absolute --git-common-dir)")"

if [ -t 1 ]; then C_G=$'\e[32m'; C_R=$'\e[31m'; C_Y=$'\e[33m'; C_B=$'\e[1m'; C_0=$'\e[0m'; else C_G=; C_R=; C_Y=; C_B=; C_0=; fi
die() { echo "${C_R}错误:${C_0} $*" >&2; exit 2; }

ONLY=()
while [ $# -gt 0 ]; do
    case "$1" in
        --list) printf '%s\n' "${STEPS[@]}"; exit 0 ;;
        -h|--help) awk 'NR<=2{next} /^# ====/{exit} {sub(/^# ?/,""); print}' "$0"; exit 0 ;;
        -*) die "未知参数：$1（scripts/ci.sh --help 查看用法）" ;;
        *) [[ " ${CHECKS[*]} " == *" $1 "* ]] || die "未知检查项：$1（可选：${CHECKS[*]}）"; ONLY+=("$1") ;;
    esac
    shift
done
wants() { [ ${#ONLY[@]} -eq 0 ] || [[ " ${ONLY[*]} " == *" $1 "* ]]; }

WORK="${CI_WORK_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/createrole-ci}"
NAME="$(basename "$MAIN")"; [ "$ROOT" = "$MAIN" ] || NAME="$NAME--$(basename "$ROOT")"
SNAP="$WORK/$NAME"
PY="${CI_PYTHON:-$MAIN/.venv/bin/python}"
[ -x "$PY" ] || die "找不到 Python 解释器 $PY（在主检出建 .venv，或设 CI_PYTHON）"
RUN_ID="$(date +%Y%m%d-%H%M%S)-$$"
OUT="${CI_LOG_DIR:-$WORK/logs/$NAME/$RUN_ID}"
RESULTS="$OUT/results.tsv"
mkdir -p "$OUT" || die "无法创建日志目录 $OUT"
: > "$RESULTS"
# 测试临时目录放内存盘，跑完删除
if [ -w /dev/shm ]; then SCRATCH="$(mktemp -d /dev/shm/cr-ci.XXXXXX)"; else SCRATCH="$(mktemp -d)"; fi
trap 'chmod -R u+w "$SCRATCH" 2>/dev/null; rm -rf "$SCRATCH"' EXIT

now_ms() { date +%s%3N; }

# step <项> <命令...>：执行一项，输出进 <日志目录>/<项>.log，结果追加到 results.tsv
step() {
    local id="$1" t0 rc; shift
    t0=$(now_ms)
    STEP_ID="$id" "$@" >"$OUT/$id.log" 2>&1; rc=$?
    printf '%s\t%s\t%s\n' "$id" "$rc" "$(( $(now_ms) - t0 ))" >>"$RESULTS"
    return "$rc"
}

# sync_repo：把工作区里 git 认的文件（已跟踪 + 未忽略的未跟踪，去掉已删除的）同步进快照，上次有、
# 这次没有的文件从快照删除；快照里的产物和缓存保留。快照本身是共享对象库的独立 git 仓库
# （alternates 指向原仓库，不登记 worktree），HEAD 与远程分支引用对齐原仓库，merge-base 等照常可用。
sync_repo() {
    local list="$SNAP.files" head
    mkdir -p "$SNAP"
    echo "$ROOT" > "$SNAP.src"
    if [ ! -d "$SNAP/.git" ]; then
        git -C "$SNAP" init -q && git -C "$SNAP" remote add origin "$ROOT" || return 1
        echo "$MAIN/.git/objects" > "$SNAP/.git/objects/info/alternates"
    fi
    git -C "$SNAP" fetch -q --no-tags origin '+refs/remotes/origin/*:refs/remotes/origin/*' || return 1
    head="$(git -C "$ROOT" rev-parse HEAD)"
    git -C "$SNAP" update-ref --no-deref HEAD "$head" && git -C "$SNAP" read-tree "$head" || return 1
    comm -z -23 <(git -C "$ROOT" ls-files -co --exclude-standard -z | sort -z) \
                <(git -C "$ROOT" ls-files -d -z | sort -z) > "$list.new" || return 1
    rsync -a --from0 --files-from="$list.new" --ignore-missing-args "$ROOT/" "$SNAP/" || return 1
    [ -f "$list" ] && comm -z -23 "$list" "$list.new" | (cd "$SNAP" && xargs -0 -r rm -f --)
    mv -f "$list.new" "$list"
    echo "已同步 $(tr -cd '\0' < "$list" | wc -c) 个文件：$ROOT → $SNAP（HEAD ${head:0:8}）"
}

# venv 依赖对齐（按哈希，变了才补装）。dev 服务也用这份 venv，以可编辑方式装的是主检出，所以依赖
# 一律按主检出的文件装；分支改了依赖，合入 dev、主检出跟上后这里自动补装。并发跑时加锁。
ensure_deps() {
    local stamp files="pyproject.toml images/ubuntu/app/requirements-base.txt" sum
    stamp="$(dirname "$(dirname "$PY")")/.ci-deps.sha"
    # shellcheck disable=SC2086
    sum="$(cd "$MAIN" && cat $files | sha256sum | cut -d' ' -f1)"
    (
        flock 9
        if [ -f "$stamp" ] && [ "$(cat "$stamp")" = "$sum" ]; then echo "依赖未变"; exit 0; fi
        echo "依赖文件有变化，补装进 $PY 所在的 venv（$files）"
        # 容器 app 测试只需 app 的基础依赖；完整的办公、浏览器依赖只在镜像里装
        cd "$MAIN" && "$PY" -m pip install -q -r images/ubuntu/app/requirements-base.txt -e ".[dev]" && echo "$sum" > "$stamp"
        rc=$?
        git -C "$MAIN" checkout -q -- src/sandboxhub.egg-info 2>/dev/null  # pip install -e 会改写跟踪着的 egg-info
        exit "$rc"
    ) 9>"$stamp.lock"
}

# pytest_retry <命令...>：pytest 失败时只把失败的用例串行重跑（--lf -n 0，最多 2 次）。重跑通过 =
# 不稳定用例：记 <项>.flaky，不算失败；重跑仍失败才算失败。
pytest_retry() {
    local i
    (cd "$SNAP" && "$@") && return 0
    for i in 1 2; do
        echo; echo "════ 第 $i 次只重跑失败的用例（--lf，串行），区分不稳定用例与真失败 ════"
        if (cd "$SNAP" && "$@" --lf -n 0); then
            grep -E '^(FAILED|ERROR) ' "$OUT/$STEP_ID.log" | sed -E 's/ - .*//' | sort -u > "$OUT/$STEP_ID.flaky"
            return 0
        fi
    done
    return 1
}

# 编排层串行跑。python -m 把当前目录（快照根）放在 sys.path 最前，import src 取的是快照里的代码，
# 不是 venv 里可编辑安装的主检出
check_unit() {
    local wa
    wa="$(mktemp -d -p "$SCRATCH" work-area.XXXXXX)"; mkdir -p "$SCRATCH/unit-tmp"
    pytest_retry env WORK_AREA_ROOT="$wa" TMPDIR="$SCRATCH/unit-tmp" "$PY" -m pytest -q --basetemp="$SCRATCH/unit-bt"
}

check_app() {
    mkdir -p "$SCRATCH/app-tmp"
    pytest_retry env PYTHONPATH="$SNAP/images/ubuntu" TMPDIR="$SCRATCH/app-tmp" \
        "$PY" -m pytest -q images/ubuntu/tests -n auto --basetemp="$SCRATCH/app-bt"
}

# ── 主流程 ───────────────────────────────────────────────────────────────────
# 源 worktree 已删除的快照一并清掉
for src in "$WORK"/*.src; do
    [ -f "$src" ] && [ ! -d "$(cat "$src")" ] && rm -rf "${src%.src}" "${src%.src}.files" "$src"
done
echo "${C_B}SandboxHub CI${C_0} ｜ $(git -C "$ROOT" rev-parse --abbrev-ref HEAD)@$(git -C "$ROOT" rev-parse --short HEAD)$(
    [ -n "$(git -C "$ROOT" status --porcelain)" ] && echo "（含未提交改动）") ｜ 日志 $OUT"

T0=$(now_ms)
if step deps ensure_deps && step sync sync_repo; then
    wants unit && step unit check_unit &
    wants app && step app check_app &
    wait
fi
TOTAL=$(( $(now_ms) - T0 ))

# ── 汇总 ─────────────────────────────────────────────────────────────────────
fmt_ms() { printf '%d.%ds' $(( $1 / 1000 )) $(( $1 % 1000 / 100 )); }
FAILED=(); FLAKY=()
echo
for pair in "${STEPS[@]}"; do
    id="${pair%%:*}"; label="${pair#*:}"
    line="$(grep -P "^$id\t" "$RESULTS" | tail -1)"
    if [ -z "$line" ]; then st="${C_Y}跳过${C_0}  "; t=-
    else
        rc="$(cut -f2 <<<"$line")"; t="$(fmt_ms "$(cut -f3 <<<"$line")")"
        if [ "$rc" != 0 ]; then st="${C_R}失败${C_0}  "; FAILED+=("$id")
        elif [ -s "$OUT/$id.flaky" ]; then st="${C_Y}不稳定${C_0}"; FLAKY+=("$id")
        else st="${C_G}通过${C_0}  "; fi
    fi
    pad=$(( 14 - $(printf '%s' "$label" | wc -L) )); [ "$pad" -ge 1 ] || pad=1  # 中文占两列，按显示宽度补齐
    printf '  %s%*s%s %s\n' "$label" "$pad" '' "$st" "$t"
done
echo "总耗时 $(fmt_ms "$TOTAL")"
for id in "${FLAKY[@]}"; do
    echo "${C_Y}$id 有不稳定用例（首次失败、单独重跑通过；不算失败，日志 $OUT/$id.log）：${C_0}"
    sed 's/^/    /' "$OUT/$id.flaky"
done
for id in "${FAILED[@]}"; do
    echo
    echo "${C_R}──── $id 失败，日志末尾（完整：$OUT/$id.log）────${C_0}"
    tail -n 40 "$OUT/$id.log"
done
[ -z "${CI_LOG_DIR:-}" ] && ls -1d "$WORK/logs/$NAME"/*/ 2>/dev/null | sort | head -n -"$KEEP_LOGS" | xargs -r rm -rf

[ ${#FAILED[@]} -eq 0 ] && { echo "${C_G}全部通过${C_0}"; exit 0; }
echo "${C_R}${#FAILED[@]} 项失败${C_0}：${FAILED[*]}"
exit 1
