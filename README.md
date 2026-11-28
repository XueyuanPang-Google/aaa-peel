# aaa.zip 逐层剥离（GitHub Actions 版）

`D:\Downloads\aaa.zip` 其实是 **7z** 改的名，里面套着 `文本.iso`（zip）→ `文本.zip`（7z）→ …
每层都是单文件、扩展名随机骗人。本机硬跑 = 三万多次 38MB 写盘，所以改成：
**内存做磁盘 + 云端 GitHub Actions 跑**。

## 结论（已完成）

| 项目 | 结果 |
|---|---|
| 嵌套层数 | **33,282 层**（zip×22,138 / 7z×11,143 / 最内层 1） |
| 真实格式 | 只有两族：zip 与 7z，全部用假扩展名伪装（.iso/.rar/.tar/.gz/.cab） |
| 云端耗时 | **400.3 秒**（job 6m54s，4 核） |
| 最终内容 | `文本.txt`，24 字节：**「恭喜你看到了文本」** |
| 本地开销 | 零计算；只用了上行带宽推 40MB |

- 运行记录：https://github.com/XueyuanPang-Google/aaa-peel/actions/runs/46145267449
- 产物下载：https://github.com/XueyuanPang-Google/aaa-peel/releases/tag/peel-1
- 仓库已 **archive**（只读）。要彻底不留痕：`gh repo delete XueyuanPang-Google/aaa-peel --yes`

## 文件

| 文件 | 作用 |
|---|---|
| `peel.py` | 主力。整份数据留在内存里逐层剥，解完一层删一层；zip 层走 CPython zlib（C 速度），7z 层才落一份到 tmpfs 并立刻删 |
| `peel.sh` | 纯 7z 版兜底，逻辑相同（慢，但只依赖 7z） |
| `.github/workflows/peel.yml` | 云端流程：挂 1G tmpfs → 剥离 → 汇总 → artifact + release |
| `go.ps1` | 本地一键：建仓 → push 触发 → 等 → 下载产物 → archive |
| `test-make.sh` | 造 N 层嵌套小样，用来验证脚本 |

## 防炸设计

- 临时盘是 **tmpfs（1G 上限）**，机器内存 16G，峰值只占约 2 个文件的体积；
- 每剥完一层立刻删上一层（`del buf` / `rm -rf lane`）；
- 三道红线，触线立即收手并把当前层落盘：单层 >2G、进程 RSS >6G、tmpfs 剩余 <256M；
- 层数上限 5 万，job 超时 350 分钟。

## 多线程说明（说实话）

层与层是**严格串行**的——下一层的字节就藏在这一层里，跨层并行是伪命题。真正吃到多核的只有：

1. 7z 层解包走 `-mmt=<nproc>`（LZMA2 多线程解码）；
2. zip 层解压走 zlib（C 实现、释放 GIL）；
3. 后台线程池做临时文件清理，与主线程剥下一层重叠。

实测对比（40 层小样）：`peel.py` 0.8s vs `peel.sh` 31s —— 省掉每层两次外部进程 + 磁盘往返。

## 重跑

```powershell
# gh 已登录（XueyuanPang-Google）。gh 在 C:\Program Files\GitHub CLI，不在 PATH 里，用全路径或先加 PATH
$env:PATH = "C:\Program Files\GitHub CLI;" + $env:PATH
gh repo unarchive XueyuanPang-Google/aaa-peel   # 仓库是只读的，先解档
.\go.ps1 -Repo aaa-peel -Source "D:\Downloads\aaa.zip" -OutDir "D:\Downloads\peeled" -Archive
```

## 速度版（peel2.py）实测

| 版本 | 33,282 层耗时 | zip 层吞吐 | 7z 层吞吐 |
|---|---|---|---|
| peel.py（v1） | 400.3 s | ~0.5 GB/s（每次 38MB memcpy+CRC） | 387 MB/s（子进程 + tmpfs 往返） |
| **peel2.py（v2）** | **77.9 s** | **4780 MB/s**（零拷贝+raw inflate） | **2981 MB/s**（liblzma 进程内解码） |

三层提速来源：
1. zip 层：手解 EOCD→中央目录→本地头，store 直接 memoryview 切片（O(1)）、deflate 用 zlib raw，跳过 CRC 复验；
2. 7z 层：按 7z SDK 的 NID 表解析 PackInfo/UnpackInfo，用 liblzma 的 LZMA2/LZMA1 raw 解码，不再起子进程；
   注意 kCRC = 0x0A（PackInfo / UnpackInfo / SubStreamsInfo 三处一致），kCodersUnpackSize = 0x0C；
3. 全局：disk_usage/RSS 巡检从每层改成每 500 层。
