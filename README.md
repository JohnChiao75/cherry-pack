# cherry-pack

像 `cherry-pick` 一样管理 Arch Linux 软件包。仅使用 Python 3 标准库，零额外运行时依赖（需要 `pacman`；有 `yay` 时优先使用，否则回退到 `pacman`）。

## 用法

```sh
cherry-pack [--noconfirm]
cherry-pack --continue [--noconfirm]
cherry-pack --abort
```

启动时执行 `pacman -Sy`，根据已安装包生成清单（每包一行 `pick <pkg>`，开头带格式说明），用 `$EDITOR` 打开（依次回退 `vi`、`nano`）。包管理命令优先用 `yay`，未安装 `yay` 时回退 `pacman`（此时包校验范围为已安装包与同步仓库，不含 AUR）。

编辑并保存后，工具与上次清单快照做 diff，按从上到下的顺序逐包生成 job，展示计划与将执行的命令并询问 `Y/n` 确认。

## 清单格式

```
pick <pkg>    确保安装（未装则执行 yay -S --needed <pkg>）
drop <pkg>    卸载该包（yay -Rns <pkg>；若仍被其他包依赖则报错）
drop! <pkg>   级联卸载该包及依赖它的包（yay -Rcns <pkg>）
update <pkg>  更新该包（yay -Syu <pkg>）
```

- 生成的清单会在被其他已安装包依赖的包名后加 ` *` 作为标记，解析时忽略；需要级联卸载时把该行的 `pick` 改为 `drop!`（如 `pick foo *` → `drop! foo`）。
- 注释（`#` 开头或行尾）与空行忽略。
- 相对上次快照删除一行 `pick <pkg>` 视为卸载该包；删除 `drop`/`update` 行不产生 job。
- 将快照中的 `pick <pkg>` 改为 `drop <pkg>` 或 `update <pkg>` 视为合法的状态转换。
- 同一包在编辑后的清单中出现冲突指令（如同时 `pick` 和 `drop`）直接报错中止，不执行任何操作。
- 编辑器退出码非 0、清单无有效内容、解析失败或存在不存在的包时，直接中止且不更新快照。

## 中断与续跑

某个 job 失败时，失败的 job 及其后续 job 会保存为 shell 脚本（`XDG_RUNTIME_DIR` 或 `/tmp` 下的 `cherry-pack-<uid>/pending.sh`）。在清理该状态前无法开启新的 cherry-pack 会话：

- `cherry-pack --continue`：展示并确认后按保存的命令续跑；全部成功才把本次有效清单写回状态快照。
- `cherry-pack --abort`：放弃并清理待续状态（快照保持不变）。

`--noconfirm` 会传递给 `pacman`/`yay`；`--continue` 默认沿用原会话的 `--noconfirm` 设置。

## 状态文件

- 清单快照：`$XDG_STATE_HOME/cherry-pack/manifest`（默认 `~/.local/state/cherry-pack/manifest`），仅在全部成功后写入。
- 临时清单与待续脚本：`$XDG_RUNTIME_DIR`（不可用时回退 `/tmp`），结束后清理。
