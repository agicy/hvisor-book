# QEMU AArch64 快速上手

本文在 QEMU `aarch64/qemu-gicv3` 上运行 `hvisor`，启动 Zone 0（管理 Linux）与 Zone 1（非根 Linux），Zone 1 使用独立的第二块盘与 VirtIO 控制台。

![QEMU 下的 Zone 分区结构](./img/qemu-partition-overview.svg)

## 一、环境准备

### 1. 获取源码

先把路径统一成变量，下文所有命令可直接复制：

```bash
export WS="$HOME/hvisor-quickstart"
mkdir -p "$WS" && cd "$WS"
git clone https://github.com/syswonder/hvisor.git
git -C "$WS/hvisor" submodule update --init --recursive
```

### 2. 准备工具链（二选一）

**方式 A：本地构建开发容器（推荐）**。环境完全由仓库里的 `docker/Dockerfile` 决定，构建一次后长期复用，不需要任何预发布镜像。

```bash
cd "$WS/hvisor"
# 国内网络用下面的镜像参数；国际网络去掉四行 --build-arg 即可
docker build -t hvisor-dev -f docker/Dockerfile \
    --build-arg BASE_IMAGE=docker.1ms.run/library/ubuntu:26.04 \
    --build-arg RUSTUP_INIT_URL=https://rsproxy.cn/rustup-init.sh \
    --build-arg RUSTUP_DIST_SERVER=https://rsproxy.cn \
    --build-arg RUSTUP_UPDATE_ROOT=https://rsproxy.cn/rustup \
    .
./tools/dev.sh bash          # 进入容器

# 进入容器后设置工作区，后面的命令都在容器里执行
export WS=/ws
```

**方式 B：本机安装（Ubuntu 26.04 / Debian 13）**。默认源自带 QEMU 10.x 与交叉工具链。

```bash
sudo apt update
sudo apt install -y qemu-system-hwe qemu-utils-hwe \
    git build-essential flex bison bc libssl-dev libelf-dev \
    python3 python3-venv device-tree-compiler u-boot-tools \
    gcc-aarch64-linux-gnu e2fsprogs tio
curl https://sh.rustup.rs -sSf | sh -s -- -y
source "$HOME/.cargo/env"
```

> Ubuntu 22.04 / 24.04 本机安装：先 `sudo add-apt-repository -y ppa:canonical-server/server-backports && sudo apt update`，把 `qemu-system-hwe` 换成 `qemu-system-arm`，其余包相同。

### 3. 国内网络：镜像站

上面的构建命令已经用 `docker.1ms.run`（实测可用，`ubuntu:26.04` 实际是 26.04.1，QEMU 10.2.x）和 rsproxy 的 Rust 源。换站点时逐个试：

```bash
for m in docker.1ms.run docker.m.daocloud.io dockerproxy.net; do
    docker pull "$m/library/ubuntu:26.04" >/dev/null 2>&1 \
        && echo "可用: $m" || echo "不可用: $m"
done
```

> `docker.xuanyuan.me` 实测返回 403；`docker.m.daocloud.io` 的 manifest 能解析但拉取大层可能要等较久。都不通时，用 `docker run -it --rm -v "$WS:/ws" -w /ws ubuntu:26.04 bash` 先拿到一个能用的 base，再在容器里按方式 B 安装。

容器内 `cargo build` 拉 crates 慢的话，配置 sparse 源：

```bash
mkdir -p ~/.cargo
cat > ~/.cargo/config.toml <<'EOF'
[source.crates-io]
replace-with = "rsproxy-sparse"

[source.rsproxy-sparse]
registry = "sparse+https://rsproxy.cn/index/"
EOF
```

## 二、编译内核与 hvisor

拉取源码，并编译 Linux 6.18 LTS（Zone 0 与 Zone 1 共用同一个 `Image`，该目录同时作为 `hvisor.ko` 的 `KDIR`）：

```bash
cd "$WS"
git clone --depth=1 -b v6.18.65 https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git
cd "$WS/linux"
make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- defconfig

# 没有 initramfs，VirtIO 驱动必须内建（=y）才能挂载根文件系统；
# CONFIG_TUN 用于在 Zone 0 里创建 virtio-net 后端的 tap 设备
./scripts/config --enable CONFIG_VIRTIO_MMIO --enable CONFIG_VIRTIO_BLK \
    --enable CONFIG_VIRTIO_NET --enable CONFIG_VIRTIO_CONSOLE --enable CONFIG_TUN
make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- olddefconfig

make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- Image modules_prepare -j"$(nproc)"
```

再编译设备树、`hvisor.ko` 和管理工具 `hvisor`：

```bash
cd "$WS/hvisor"
make BID=aarch64/qemu-gicv3 dtb
make -C hvisor-tool/driver ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- KDIR="$WS/linux"
make -C hvisor-tool/tools ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- LOG=LOG_INFO
```

## 三、制作根文件系统

用 `mmdebstrap` 生成一份带 `systemd` 的 Debian 13 最小根文件系统。

> `ubuntu-base` 这类最小 rootfs 不含 `systemd`（没有 `/sbin/init`，也没有 `/lib/systemd/`），直接当根会以 `No working init found` 启动失败。

```bash
cd "$WS"
sudo apt install -y mmdebstrap debian-archive-keyring

# 国际网络可去掉最后的镜像站参数，默认走 deb.debian.org
sudo mmdebstrap --architectures=arm64 --variant=minbase \
    --include="systemd-sysv,udev,kmod,dbus,iproute2,iputils-ping,procps,tio,busybox-static" \
    trixie rootfs https://mirrors.tuna.tsinghua.edu.cn/debian
```

`systemd` 会根据内核命令行的 `console=` 自动生成对应的 getty，但默认会停在 `login:` 等你输入用户名和密码。写两个自动登录的 drop-in：

```bash
for tty in ttyAMA0 hvc0; do
  sudo mkdir -p "rootfs/etc/systemd/system/serial-getty@${tty}.service.d"
  sudo tee "rootfs/etc/systemd/system/serial-getty@${tty}.service.d/autologin.conf" <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin root --noclear %I $TERM
EOF
done

# root 默认锁定，清空密码
sudo sed -i 's/^root:[^:]*:/root::/' rootfs/etc/shadow
```

> `ttyAMA0` 给 Zone 0，`hvc0` 给 Zone 1 的 VirtIO 控制台；两个 Zone 共用同一个镜像。

把 Zone 1 的启动资产放进 `/root`，然后用 `mke2fs -d` 直接打包成 ext4（无需 `mount`）：

```bash
sudo mkdir -p rootfs/root
sudo cp linux/arch/arm64/boot/Image \
        hvisor/platform/aarch64/qemu-gicv3/image/dts/zone1-linux.dtb \
        hvisor/platform/aarch64/qemu-gicv3/configs/zone1-linux.json \
        hvisor/platform/aarch64/qemu-gicv3/configs/zone1-linux-virtio.json \
        rootfs/root/

# rootfs 里的文件属主是 root，mke2fs -d 要用 sudo 才能读全；
# 生成后把镜像交还给当前用户，后续 debugfs / make run 都不再需要 sudo
sudo mke2fs -t ext4 -d rootfs -L zone0_root -F rootfs1.ext4 512M
sudo mke2fs -t ext4 -d rootfs -L zone1_root -F rootfs2.ext4 384M
sudo chown "$(id -u):$(id -g)" rootfs1.ext4 rootfs2.ext4
```

## 四、用 debugfs 放入 `hvisor.ko` 与 `hvisor`

镜像已经生成，之后修改内容不必重新打包。`debugfs -w` 可以在用户态直接读写 ext4 镜像（**注意镜像不能被 QEMU 同时占用**）：

```bash
cd "$WS"
debugfs -w rootfs1.ext4 -R "write hvisor/hvisor-tool/driver/hvisor.ko /root/hvisor.ko"
debugfs -w rootfs1.ext4 -R "write hvisor/hvisor-tool/tools/hvisor /root/hvisor"
debugfs -w rootfs1.ext4 -R "sif /root/hvisor mode 0100755"
```

常用子命令：`ls -l /root` 查看、`rm /root/x` 删除、`write 本地文件 镜像内路径` 写入、`sif 路径 mode 0100755` 改权限。

## 五、运行

把镜像放进平台目录，然后启动：

```bash
cd "$WS/hvisor"
mkdir -p platform/aarch64/qemu-gicv3/image/kernel \
         platform/aarch64/qemu-gicv3/image/virtdisk
cp "$WS/linux/arch/arm64/boot/Image" platform/aarch64/qemu-gicv3/image/kernel/
cp "$WS/rootfs1.ext4" "$WS/rootfs2.ext4" platform/aarch64/qemu-gicv3/image/virtdisk/

make BID=aarch64/qemu-gicv3 LOG=info run
```

> `rootfs2.ext4` 必须一起放进来：默认配置把它接成 Zone 0 的 `/dev/vdb`，作为 `virtio` 后端的块设备。缺了这个文件，`hvisor virtio add` 会报找不到 `/dev/vdb`。

U-Boot 停在 `=>` 后输入：

```text
bootm 0x40400000 - 0x40000000
```

这条命令的格式是 `bootm <内核地址> <initramfs 地址> <设备树地址>`，中间的 `-` 表示没有 initramfs（用了可选章节的 initramfs 时才会换成具体地址）。

等 Zone 0 自动以 `root` 登录，在其中执行：

```bash
cd /root
insmod hvisor.ko

# 创建 virtio-net 需要的 tap 设备（IP 配在 tap0 上，Zone 1 的 eth0 才能互通）
ip tuntap add tap0 mode tap && ip link set tap0 up
ip addr add 192.168.100.1/24 dev tap0

# 空载启动守护进程，等控制套接字就绪（比 sleep 可靠）
./hvisor virtio start > /tmp/virtio.log 2>&1 &
until [ -S /run/hvisor-virtio.sock ]; do sleep 0.1; done

./hvisor virtio add zone1-linux-virtio.json
./hvisor zone start zone1-linux.json
./hvisor zone list

grep "char device" /tmp/virtio.log   # 守护进程为 Zone 1 分配的控制台
```

`virtio start` 会把分配到的控制台打印成 `/dev/pts/N`，用 `tio /dev/pts/N` 连进 Zone 1（`Ctrl+t` 再按 `q` 返回）。Zone 1 中可验证独立根盘与网络：

```bash
lsblk                                   # Zone 1 的 / 是独立磁盘
ip link                                 # 确认网卡名，下面假设是 eth0
ip addr add 192.168.100.2/24 dev eth0
ping -c 3 192.168.100.1
```

关机与二次启动（`virtio add` 可重复执行，无需重启守护进程）：

```bash
./hvisor zone shutdown -id 1
./hvisor virtio add zone1-linux-virtio.json
./hvisor zone start zone1-linux.json
```

## 可选：Zone 0 用 initramfs 加载驱动后挂载 ext4 根

上面把 VirtIO 驱动编成 `=y`，内核可以直接挂 `root=/dev/vda`。如果改成 `=m`（发行版内核的默认做法），就必须由 initramfs 在内核挂根之前加载模块，再 `switch_root` 到 ext4 根。**Zone 0 仍然使用 ext4 根文件系统，initramfs 只承担“加载驱动 + 挂根”这一段。**

### 1. 驱动改为模块并安装

```bash
cd "$WS/linux"
./scripts/config --module CONFIG_VIRTIO_MMIO --module CONFIG_VIRTIO_BLK \
    --module CONFIG_VIRTIO_NET --module CONFIG_VIRTIO_CONSOLE
make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- olddefconfig
make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- Image modules -j"$(nproc)"

# 内核版本号用 kernelrelease 取，避免写死
KREL=$(make -s ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- kernelrelease)
rm -rf "$WS/initramfs" && mkdir -p "$WS/initramfs"
make ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- \
    modules_install INSTALL_MOD_PATH="$WS/initramfs"
depmod -b "$WS/initramfs" "$KREL"
```

### 2. 放一个静态 busybox 和 `/init`

```bash
sudo apt install -y busybox-static
sudo mkdir -p "$WS/initramfs/bin" "$WS/initramfs/mnt"
sudo cp /bin/busybox "$WS/initramfs/bin/"

sudo tee "$WS/initramfs/init" <<'EOF'
#!/bin/busybox sh
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
modprobe virtio_blk
for i in $(seq 1 50); do [ -b /dev/vda ] && break; sleep 0.1; done
mount -t ext4 -o rw /dev/vda /mnt
exec switch_root /mnt /sbin/init
EOF
sudo chmod +x "$WS/initramfs/init"
```

### 3. 打包 initramfs

```bash
cd "$WS/initramfs"
sudo find . -print0 | cpio --null -ov --format=newc | gzip -9 > "$WS/initrd.cpio.gz"
cp "$WS/initrd.cpio.gz" "$WS/hvisor/platform/aarch64/qemu-gicv3/image/kernel/"
```

### 4. 告诉 QEMU 和内核 initrd 在哪

`platform/aarch64/qemu-gicv3/platform.mk` 加一行（`0xa2000000` 在 Zone 0 的 RAM 内、kernel `0xa0400000` 之后）：

```make
zone0_initrd := $(image_dir)/kernel/initrd.cpio.gz
QEMU_ARGS += -device loader,file="$(zone0_initrd)",addr=0xa2000000,force-raw=on
```

`platform/aarch64/qemu-gicv3/image/dts/zone0.dts` 的 `/chosen` 加两个属性：

```dts
linux,initrd-start = <0x0 0xa2000000>;
linux,initrd-end   = <0x0 0xa4000000>;   // 预留 32 MiB，cpio 不超过即可
```

重新 `make BID=aarch64/qemu-gicv3 dtb` 后正常 `make run`。内核会先进 initramfs、加载 `virtio_blk`、挂上 `/dev/vda`，再切到 ext4 根。验证：

```bash
lsmod | grep virtio_blk      # 应显示为模块（而非内建）
findmnt /                    # 应显示 /dev/vda 挂载在 /
```

## 配置对照与常见问题

改地址或中断时，对照下图确认三份配置是否同步：

![同一资源在三份配置里的位置](./img/qemu-config-mapping.svg)

- **`hvisor virtio add` 报 MMIO 冲突**：该 Zone 的设备还没被 `zone shutdown` 回收，先执行 `./hvisor zone shutdown -id 1`。
- **Zone 1 起不来**：检查 `zone1-linux.json` 中 `interrupts` 是否为 `[75, 76, 78]`。ARM GIC 的 JSON 填全局 `INTID`，等于设备树中 SPI 编号 `+ 32`。
- **Zone 1 没有网络**：确认 Zone 0 里 `tap0` 已创建且配了 `192.168.100.1/24`，Zone 1 里 `eth0` 配了 `192.168.100.2/24`。
- **改了根文件系统内容**：重新执行第四节的两条 `debugfs` 命令即可，不需要重新 `mke2fs`。