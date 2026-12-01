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
| 多班次写同一只 U 盘 | 方案页新增“写盘到 U 盘”入口，填班次编号即把页面方案的去重 .deb 池与两台主机清单写入 `DEB_USB_ROOT`（compose 挂 `./usb-sample:/usb`）；`app/usbwrite.py` |
| 盘上包按 SHA-256 核对、内容去重、同名异摘要并存 | 写入流式哈希后原子落盘；`pool/.content-index.json` 按摘要去重，相同内容只存一份；同名不同摘要存为 `<名>__<sha12>.deb`；重试/核验逐包再哈希 |
| 字节上限累计计数、余量只够缺包也能备盘 | 盘上全部 `*.deb` 与在写 `*.part` 都计入 `usb_bytes` 上限；仅对“盘上没有核验通过”的缺口计新字节，`已有+在写+缺口 ≤ 上限` 才放行 |
| 写入中/超限/中断不影响旧班次 | 每班独立 `shifts/<班次>/` 目录；新班次失败只写自己的 `state.json`；旧班次 READY 标记与清单原样可取；超限/ENOSPC 落 `failed` 状态 |
| 两台包全核验后两份清单才一起可用 | 全部并集包核验通过后，清单目录整体换入 `manifests/` 并最后写 `READY` 标记；API 仅对 ready 班次开放清单下载 |
| 班次方案冻结、重启可续传 | `shift.json` 冻结原始请求与解析方案指纹；同班次不同方案返回 409；重试只补缺失/哈希失败的包，已核验文件跳过，被篡改的原路径就地修复 |
| Docker Compose 启动 + 可试写挂载样例 | `Dockerfile` + `docker-compose.yml`（`./repo:/data:ro`、`./usb-sample:/usb`）；`usb-sample/README.md` 与 `scripts/setup_ext4_sample.sh`（可建 128MiB ext4 镜像 loop 挂载） |

## 目录结构

```
app/
  version.py       dpkg 版本比较与关系判断
  dependencies.py  deb822 依赖/Provides 解析
  repo.py          Packages 索引加载、SHA-256 校验与排除
  solver.py        回溯依赖求解 + 双主机容量枚举 + 失败诊断
  packaging.py     安装顺序拓扑排序、去重 ZIP 打包、U盘清单渲染复用
  usbwrite.py      U 盘班次写盘引擎：布局、SHA 核对、内容去重、容量记账、
                   原子发布、冻结方案与断点续传（不依赖 FastAPI）
  main.py          FastAPI 路由与请求校验（规划/ZIP/USB 写盘 API）
  static/index.html  单页前端（无外部 CDN，离线可用；含写盘卡片与班次表）
repo/              演示仓库（11 个有效 + 1 个损坏条目）
usb-sample/        Docker Compose 的可试写挂载样例目录（含使用说明）
scripts/build_repo.py  重建演示仓库
scripts/setup_ext4_sample.sh  生成并 loop 挂载 ext4 试写镜像（需 root）
tests/             97 个 pytest 用例（版本、解析、仓库、求解、打包、HTTP、
                   USB 引擎 11 例、USB HTTP 10 例）
Dockerfile, docker-compose.yml, requirements.txt
```

## 写盘到 U 盘（多班次留档）

在方案页填好两台主机与字节上限、跑出可行方案后，在“💾 写盘到 U 盘 · 班次装包
档案”卡片填**班次编号**（如 `20261201-白班`、`day-01`，支持中文），点
“把当前方案写入 U 盘”。服务端会用同一份表单数据重新求解，然后把方案写入
`DEB_USB_ROOT` 指向的挂载目录（Compose 中为容器内 `/usb`，宿主机对应
`./usb-sample`）。盘上布局：

```
<U盘根>/
  pool/main/<原名>.deb                 # 人类可读命名；同名不同摘要加 __<sha12> 后缀并存
  pool/.content-index.json             # sha256 -> 路径，内容去重索引
  shifts/<班次>/shift.json             # 冻结的原始请求 + 解析方案指纹（不可变）
  shifts/<班次>/state.json             # 逐包 pending/verified/failed、记账与进度
  shifts/<班次>/READY                  # 两份清单一起发布的提交标记
  shifts/<班次>/manifests/             # 全部包核验通过后才整体换入
    host-1-<主机>.manifest             # 含 name/version/arch/size/sha256/stick_path
    host-1-<主机>.install-order.txt   # 相对 manifests 目录的 ../../../pool/... 路径
    host-2-<主机>.manifest
    host-2-<主机>.install-order.txt
    SHA256SUMS                         # 可在 manifests 目录直接 sha256sum -c
    README.txt
```

关键规则（均有自动化测试）：

- **核验**：每个包流式复制时计算 SHA-256，与索引一致才原子改名落盘；盘上已有的
  包复用前也要重新哈希；`POST /api/usb/shifts/<id>/verify` 可随时全盘复核。
- **去重/并存**：同一 SHA-256 全只存一份（跨班次、跨主机）；同一文件名但摘要不同
  时写 `<原名去后缀>__<摘要前12位>.deb`，两份清单分别指向各自文件。
- **容量记账**：`已有 *.deb 字节 + 在写 *.part 字节 + 本次缺口字节` 与网页填写的
  `usb_bytes` 比较；已核验在盘的包不计新字节，所以“余量只够缺的包”也能写。
  超限或文件系统满会把班次置为 `failed`（带 `capacity_exceeded`/`disk_full` 与
  明细），不发布清单；清理后点“重试/续传”即可。
- **旧班次不受影响**：每班目录独立，写新班次不会修改旧班次的任何文件；旧清单在
  写入期间、新班次超限或中断后都可通过页面/API 取用。
- **一起可用**：两台主机并集的所有包全部 `verified` 后，清单目录才原子换入并写
  `READY`；在此之前清单 API 返回 409。
- **原方案锁定与续传**：同一班次编号再次提交不同解析方案返回 409；`retry` 读取
  冻结的 `shift.json`，已核验且哈希完好的包跳过，缺失/篡改的包重新复制（篡改的
  记录路径就地修复，不产生碰撞副本）。进程重启后状态都在盘上，直接重试即可。

离线主机上的用法（清单文件头与 `README.txt` 也有说明）：

```bash
cd <U盘挂载点>/shifts/<班次>/manifests
sha256sum -c SHA256SUMS
sudo dpkg -i $(cat host-1-<主机名>.install-order.txt)   # 另一台用 host-2-*
```

## Docker 运行（推荐）

```bash
docker compose up --build
# 浏览器打开 http://<主机>:8000
```

`./repo` 以只读卷挂到容器 `/data`；`./usb-sample` 以读写卷挂到容器 `/usb`
（`DEB_USB_ROOT=/usb`），页面写盘就落在宿主机 `./usb-sample`，可直接试写。
换真实仓库时，把 Packages 和 pool 放进 `./repo`（或改 compose 里的卷路径），
无需重建镜像。环境变量 `DEB_REPO_ROOT`、`DEB_INDEX_NAME` 可改索引位置，
`DEB_USB_ROOT` 可改写盘根目录。

真实 ext4 U 盘的两种挂法：

```bash
# 1) 把 ext4 U 盘直接挂到样例目录（设备名用 lsblk 确认，勿写错）
sudo mount /dev/sdX1 /workspace/usb-sample
sudo chown "$(id -u):$(id -g)" /workspace/usb-sample
# 2) 没有物理盘时，用脚本建一个 128MiB ext4 镜像并 loop 挂到 usb-sample/ext4
bash scripts/setup_ext4_sample.sh setup
#    然后把 docker-compose.yml 的 USB 卷改成 ./usb-sample/ext4:/usb
bash scripts/setup_ext4_sample.sh teardown
```

> 本环境未安装 Docker、也无 loop 挂载权限，因此 Docker 路径未在本机实跑；
> 已用等价的本地 uvicorn + 真实目录完成全部写盘流程实测（见文末交付说明）。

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
- `GET  /api/usb/status`：写盘根目录、可写性、文件系统剩余、盘上 .deb/临时文件
  累计字节与全部班次摘要
- `GET  /api/usb/shifts` / `GET /api/usb/shifts/<班次>`：班次列表 / 单班详情
  （逐包状态、容量记账、错误码、清单文件名）
- `POST /api/usb/write`：在 `PlanRequest` 基础上加 `shift_id`；服务端重新求解并
  写盘。成功（含盘侧超限/失败状态）返回班次视图，`status` 为 `ready`/`failed`；
  方案本身不可行返回 409，同班次异方案返回 409
- `POST /api/usb/shifts/<班次>/retry`：用冻结原方案续传（只补缺失/核验失败包）
- `POST /api/usb/shifts/<班次>/verify`：对盘上该班次全部包重新计算 SHA-256
- `GET  /api/usb/shifts/<班次>/manifests`：清单文件索引（未就绪返回 `ready:false`）
- `GET  /api/usb/shifts/<班次>/manifests/<文件名>`：读取清单文本（仅 ready 班次；
  文件名白名单）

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
.venv/bin/python -I -m pytest -q          # 97 个用例全部通过
```

USB 写盘的手工实测（本机无 Docker 时的等价验证）：

```bash
DEB_REPO_ROOT=./repo DEB_USB_ROOT=./usb-sample \
  .venv/bin/python -I -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 浏览器开 http://127.0.0.1:8000 -> 填示例数据 -> 填班次编号 -> 写入 U 盘
# 命令行核对：
cd usb-sample/shifts/<班次>/manifests && sha256sum -c SHA256SUMS
```

## 设计边界（未覆盖项见交付说明）

- 演示 .deb 是占大小的占位 payload，不是真 ar 包；本工具只做规划、写盘与清单，
  不执行 dpkg。真实使用时换成真 .deb 并由真 Packages 索引提供哈希即可。
- 回溯设了 200 个可行解 / 20 万节点的保护上限；12 个预置包规模下足够。
- `Conflicts`/`Breaks`/`Recommends` 未参与求解（需求只要求 Depends/Pre-Depends）。
- 写盘为单进程同步引擎 + 目录级 `flock`；Compose 默认单 uvicorn worker。多进程
  同时写同一只盘时锁会让第二个请求得到 409，而不是交错写同一索引。
- 容量记账按“字节数”上限（网页字段）与文件系统剩余空间双重检查；不解析 ext4
  特有配额（project quota）。U 盘挂载/格式化由值班员在宿主机完成，容器只负责
  写挂载目录。
- 未做浏览器端到端自动化（环境无浏览器）；前端 JS 已通过 `node --check`，
  后端 HTTP 行为由 TestClient 用例与真实 uvicorn + curl/urllib 实测覆盖。
