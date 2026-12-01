# U 盘写盘挂载样例目录（usb-sample）

这个目录是 `docker-compose.yml` 里的写盘挂载样例：

```yaml
volumes:
  - ./repo:/data:ro        # 离线 .deb 仓库（只读）
  - ./usb-sample:/usb      # 班次写盘目标（读写）
environment:
  DEB_USB_ROOT: /usb
```

`docker compose up --build` 后，网页“💾 写盘到 U 盘 · 班次装包档案”卡片里
填写班次编号并点“把当前方案写入 U 盘”，文件就会落到本目录：

```
usb-sample/
  pool/main/<包名>_<版本>_<架构>.deb        # 去重后的 .deb 包池
  pool/.content-index.json                   # SHA-256 -> 路径 索引
  shifts/<班次编号>/shift.json               # 冻结的原方案与请求
  shifts/<班次编号>/state.json               # 逐包写入/核验进度（断点续传依据）
  shifts/<班次编号>/READY                   # 两份清单一起发布的提交标记
  shifts/<班次编号>/manifests/
    host-1-<主机名>.manifest
    host-1-<主机名>.install-order.txt       # 路径相对 manifests 目录，可直接 dpkg -i
    host-2-<主机名>.manifest
    host-2-<主机名>.install-order.txt
    SHA256SUMS
    README.txt
```

## 三种试用方式

### 1. 直接用本目录（最简单，无需 root / 真 U 盘）

本目录就是宿主机上的普通目录，容器以读写方式挂到 `/usb`，启动后即可试写。
试写产生的 `pool/`、`shifts/` 已被根目录 `.gitignore` 忽略，不会污染版本库；
想清空样例只需删除其中的 `pool/`、`shifts/`、`USB-STICK.json`、`.write.lock`。

### 2. 挂一只真实 ext4 U 盘

```bash
# 假设 U 盘分区是 /dev/sdX1（先 lsblk 确认，切勿写错设备）
sudo mkfs.ext4 -L offline-deb-usb /dev/sdX1      # 如已是 ext4 可跳过
sudo mount /dev/sdX1 /workspace/usb-sample       # 直接挂到本样例目录
sudo chown "$(id -u):$(id -g)" /workspace/usb-sample
```

然后照常 `docker compose up`，容器内 `/usb` 就是这只 ext4 U 盘。
也可以把 `docker-compose.yml` 的卷改成你的挂载点，例如
`- /media/<user>/OFFLINE-USB:/usb`。

### 3. 用 ext4 镜像做“假 U 盘”（无物理盘时验证 ext4 行为）

```bash
bash scripts/setup_ext4_sample.sh setup     # 生成 128MiB ext4 镜像并 loop 挂载到 usb-sample/ext4
# 把 docker-compose.yml 中的卷改为 ./usb-sample/ext4:/usb 后启动；
# 或本地直接运行：DEB_USB_ROOT=$PWD/usb-sample/ext4 .venv/bin/python -m uvicorn app.main:app
bash scripts/setup_ext4_sample.sh teardown  # 卸载（镜像文件保留）
```

> 说明：本工具只做规划、写盘、SHA-256 核验与清单生成，不在 U 盘或主机上
> 执行 dpkg；清单里的安装顺序供值班员在两台离线主机上按序安装。
