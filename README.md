# aaa.zip 逐层剥离（GitHub Actions 版）

`D:\Downloads\aaa.zip` 其实是 **7z** 改的名，里面套着 `文本.iso`（zip）→ `文本.zip`（7z）→ …
每层都是单文件、扩展名随机骗人，体积每层掉几 KB，按趋势推算**约 7000～8000 层**。
本机硬跑 = 数千次 38MB 写盘，所以改成：**内存做磁盘 + 云端 GitHub Actions 跑**。

## 文件

| 文件 | 作用 |
|---|---|
| `peel.py` | 主力。整份数据留在内存里逐层剥，解完一层删一层；zip 层走 CPython zlib（C 速度），7z 层才落一份到 tmpfs 并立刻删 |
| `peel.sh` | 纯 7z 版兜底，逻辑相同（慢，但只依赖 7z） |
| `.github/workflows/peel.yml` | 云端流程：挂 1G tmpfs → 剥离 → 汇总 → artifact + release |

## 防炸设计

- 临时盘是 **tmpfs（1G 上限）**，机器内存 16G，峰值只占约 2 个文件的体积；
- 每剥完一层立刻删上一层（`del buf` / `rm -rf lane`）；
- 三道红线，触线立即收手并把当前层落盘：单层 >2G、进程 RSS >6G、tmpfs 剩余 <256M；
- 层数上限 5 万，job 超时 350 分钟。

## 多线程说明（说实话）

层与层是**严格串行**的——下一层的字节就藏在这一层里，所以跨层并行是伪命题。真正吃到多核的只有：

1. 7z 层解包走 `-mmt=<nproc>`（LZMA2 多线程解码）；
2. zip 层解压走 zlib（C 实现、释放 GIL）；
3. 后台线程池做临时文件清理，和主线程剥下一层重叠。

亲测：40 层小样，`peel.py` 0.8s vs `peel.sh` 31s（省掉每层两次外部进程 + 磁盘往返）。

## 怎么跑

```powershell
# 1) 授权（推荐 gh CLI，浏览器点一下就行）
winget install --id GitHub.cli
gh auth login          # 选 GitHub.com → HTTPS → Login with a web browser

# 2) 建仓 + 推文件（会触发 Actions）
.\go.ps1 -Repo aaa-peel

# 3) 看进度 / 取产物
gh run watch
gh run download -n peel-result -D .\result
```

不想用 gh 也行：新建一个 **public** 仓库，把 `peel.py`、`peel.sh`、`.github/`、`aaa.zip` 一起上传到 `main`，Actions 会自动跑；
跑完产物在 **Releases**（`peel-N` 标签）和 Actions 页面底部的 artifact 里。

> 注意：仓库是 public 的，`aaa.zip` 和解出来的东西都公开可见。跑完可以把仓库 **Archive**（read-only）或直接删掉。
