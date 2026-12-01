# 本机开发环境

检查日期：2026 年 11 月 19 日。内存、交换空间和磁盘用量为检查时的快照。

## 系统与硬件

| 项目 | 检查结果 |
| --- | --- |
| 宿主系统 | SteamOS 3.9.5（稳定版），构建号 `20261023.100`，系统只读保护已启用 |
| 内核 | Linux `7.2.7-valve2-2-neptune-72-g31504582a073` |
| CPU | AMD Custom APU 0405，x86_64，4 核 8 线程 |
| 内存 | 系统可见约 14 GiB，检查时可用 9.7 GiB |
| 交换空间 | 8.2 GiB，检查时未使用 |
| 磁盘 | NVMe 约 477 GiB，项目所在的 `/home` 使用 ext4，可用 247 GiB，已用 47% |
| 编辑器环境 | VS Code Flatpak，Freedesktop SDK 26.08 |

## 开发工具

| 工具 | SteamOS 宿主机 | VS Code Flatpak |
| --- | --- | --- |
| Git | 2.55.0 | 2.56.0 |
| Python 3 | 3.14.6 | 3.14.9 |
| GCC | 当前 PATH 未发现 | 16.2.0 |
| Make | 当前 PATH 未发现 | 4.4.1 |
| CMake | 当前 PATH 未发现 | 4.4.4 |
| Podman | 6.0.2 | 当前 PATH 未发现 |
| Node.js、npm、Docker | 当前 PATH 未发现 | 当前 PATH 未发现 |

## 版本管理准备

- 检查时，`/home/deck/Documents/project` 尚未被 Git 识别为仓库。开始开发后可用 Git 管理源码，并用标签标记发布版本。
- 按项目固定运行时和依赖版本，并记录构建和测试命令使用 SteamOS 宿主机还是 VS Code Flatpak。两边的 Git 和 Python 版本已有差异。
