# 离线 .deb 装包规划（offline-deb-web）

两台同架构、不能联网的 Debian 主机共用一只 U 盘补装软件时，用这个 FastAPI
网页做装包规划：填两台主机的已装包版本、要补装的包名和 U 盘可留给 .deb 的
字节数，服务端按 Debian 版本规则求解依赖，在容量允许时给出两台各自的装包
清单和一份去重 ZIP；无解时区分“卡在依赖”还是“卡在空间”，且不提供下载。

## 功能对照需求

| 需求 | 实现 |
| --- | --- |
| 预置至多 12 个 .deb 及 Packages 索引 | `repo/Packages` + `repo/pool/main/*.deb`；`scripts/build_repo.py` 生成 12 个演示 .deb（其中 1 个故意损坏） |
| 网页录入两台主机信息 | `app/static/index.html`：已装包 `name=version`、补装包名、U 盘字节数、架构/外部架构 |
| 已装包沿用原版本 | 求解器禁止用索引里的同名 .deb 覆盖已装包，只按已装版本参与版本约束判断（`app/solver.py`） |
| Debian 版本规则 | `app/version.py` 为 dpkg `verrevcmp` 的直接移植，已用系统 `dpkg --compare-versions` 对 1056 对版本全量核对一致 |
| Depends 并列项与备选项 | 逗号 = 并列（全部满足），`|` = 备选（任选其一）；支持 `Pre-Depends`、版本约束、`:any/:native/:arch`、`[arch]` 限制、虚拟包 `Provides` |
| 两台共用文件只占一份 | 以 `(包名,版本)` 求并集，ZIP 内每个 .deb 只写一次，`union_bytes` 按并集计 |
| 有符合容量的组合才给清单和 ZIP | 枚举两台主机的可行选择，找并集 ≤ 预算的最小组合；ZIP 含去重包池、两台 manifest、安装顺序、SHA256SUMS |
| SHA-256 不符则排除后重选 | 加载索引时逐个哈希，缺失/不符的条目从求解数据中剔除并在网页展示；备选项因此自动改选；打包时再做一次哈希复核 |
| 无解时说明卡点且不提供下载 | 依赖无解返回具体失败关系与原因；空间无解返回最小需要字节数；`/api/download` 对无解请求返回 409 |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`，仓库以只读卷挂载到 `/data` |

## 目录结构

```
app/
  version.py       dpkg 版本比较与关系判断
  dependencies.py  deb822 依赖/Provides 解析
  repo.py          Packages 索引加载、SHA-256 校验与排除
  solver.py        回溯依赖求解 + 双主机容量枚举 + 失败诊断
  packaging.py     安装顺序拓扑排序、去重 ZIP 打包
  main.py          FastAPI 路由与请求校验
  static/index.html  单页前端（无外部 CDN，离线可用）
repo/              演示仓库（11 个有效 + 1 个损坏条目）
scripts/build_repo.py  重建演示仓库
tests/             76 个 pytest 用例（版本、解析、仓库、求解、打包、HTTP）
Dockerfile, docker-compose.yml, requirements.txt
```

## Docker 运行（推荐）

```bash
docker compose up --build
# 浏览器打开 http://<主机>:8000
```

`./repo` 以只读卷挂到容器 `/data`。换真实仓库时，把 Packages 和 pool 放进
`./repo`（或改 compose 里的卷路径），无需重建镜像。环境变量
`DEB_REPO_ROOT`、`DEB_INDEX_NAME` 可改索引位置。

## 本地直接运行

```bash
python3 -m venv --without-pip .venv       # 若系统 Python 带 ensurepip 可省略 --without-pip
# .venv/bin/python get-pip.py              # 仅在 venv 无 pip 时需要
.venv/bin/pip install -r requirements.txt
DEB_REPO_ROOT=./repo .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API 摘要

- `GET  /api/health`：有效包数、排除条目数
- `GET  /api/repository`：索引包列表与被排除条目（含原因）
- `POST /api/plan`：提交两台主机与预算，返回方案或诊断
- `POST /api/download`：同入参；有方案时返回 `offline-deb-bundle.zip`，无方案返回 409

请求示例：

```json
{
  "usb_bytes": 3000000,
  "host_a": {"name":"host-a","architecture":"amd64","foreign_architectures":[],
             "installed":[{"name":"libc6","version":"2.36-9+deb12u3"}],
             "wanted":["webapp"]},
  "host_b": {"name":"host-b","architecture":"amd64","foreign_architectures":[],
             "installed":[{"name":"libc6","version":"2.36-9+deb12u3"}],
             "wanted":["sys-utils","webapp"]}
}
```

## 重建演示仓库与自测

```bash
python3 -I scripts/build_repo.py
.venv/bin/python -I -m pytest -q
```

## 设计边界（未覆盖项见交付说明）

- 演示 .deb 是占大小的占位 payload，不是真 ar 包；本工具只做规划与打包，
  不执行 dpkg。真实使用时换成真 .deb 并由真 Packages 索引提供哈希即可。
- 回溯设了 200 个可行解 / 20 万节点的保护上限；12 个预置包规模下足够。
- `Conflicts`/`Breaks`/`Recommends` 未参与求解（需求只要求 Depends/Pre-Depends）。
