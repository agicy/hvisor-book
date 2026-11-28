# QEMU RISC-V 快速上手

本文在 QEMU `riscv64/qemu-aia` 上运行 `hvisor`，启动 Zone 0（管理 Linux）与 Zone 1（非根 Linux），Zone 1 使用独立的第二块盘与 VirtIO 控制台。

![双盘的归属与可见性](./img/qemu-dual-disk-blk.svg)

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

**方式 B：本机安装（Ubuntu 26.04 / Debian 13）**。RISC-V 默认使用 `-cpu rva23s64`，需要 **QEMU >= 10.1**，26.04 的 `qemu-system-hwe` 是 10.2.x。

```bash
sudo apt update
sudo apt install -y qemu-system-hwe qemu-utils-hwe \
    git build-essential flex bison bc libssl-dev libelf-dev \
    python3 python3-venv device-tree-compiler \
    gcc-riscv64-linux-gnu e2fsprogs tio
curl https://sh.rustup.rs -sSf | sh -s -- -y
source "$HOME/.cargo/env"
```

> Ubuntu 22.04 / 24.04 的官方 backports 只到 QEMU 9.0，不支持 `rva23s64`，这两种系统请用方式 A 的容器。

### 3. 国内网络：镜像站

上面的构建命令已经用 `docker.1ms.run`（实测可用，`ubuntu:26.04` 实际是 26.04.1，QEMU 10.2.x）和 rsproxy 的 Rust 源。换站点时逐个试：

```bash
for m in docker.1ms.run docker.m.daocloud.io dockerproxy.net; do
    docker pull "$m/library/ubuntu:26.04" >/dev/null 2>&1 \
        && echo "可用: $m" || echo "不可用: $m"
done
```

> `docker.xuanyuan.me` 实测返回 403。镜像站都不通时，可先在能访问 Docker Hub 的机器上 `docker save` / `docker load` 搬运，或改用方式 B 直接在本机安装。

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

```bash
cd "$WS"
git clone https://github.com/syswonder/hvisor.git
git -C "$WS/hvisor" submodule update --init --recursive

git clone --depth=1 -b v6.18.65 https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git
cd "$WS/linux"
make ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- defconfig

# 没有 initramfs，VirtIO 驱动必须内建（=y）才能挂载根文件系统；
# CONFIG_TUN 用于在 Zone 0 里创建 virtio-net 后端的 tap 设备
./scripts/config --enable CONFIG_VIRTIO_PCI --enable CONFIG_VIRTIO_MMIO \
    --enable CONFIG_VIRTIO_BLK --enable CONFIG_VIRTIO_NET --enable CONFIG_VIRTIO_CONSOLE \
    --enable CONFIG_TUN
make ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- olddefconfig

make ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- Image modules_prepare -j"$(nproc)"
```

```bash
cd "$WS/hvisor"
export BOARD=qemu-aia
make BID=riscv64/${BOARD} dtb
make -C hvisor-tool/driver ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- KDIR="$WS/linux"
make -C hvisor-tool/tools ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- LOG=LOG_INFO
```

## 三、制作根文件系统

用 `mmdebstrap` 生成一份带 `systemd` 的 Debian 13 最小根文件系统。

> `ubuntu-base` 这类最小 rootfs 不含 `systemd`（没有 `/sbin/init`，也没有 `/lib/systemd/`），直接当根会以 `No working init found` 启动失败。

```bash
cd "$WS"
sudo apt install -y mmdebstrap debian-archive-keyring

# 国际网络可去掉最后的镜像站参数，默认走 deb.debian.org
sudo mmdebstrap --architectures=riscv64 --variant=minbase \
    --include="systemd-sysv,udev,kmod,dbus,iproute2,iputils-ping,procps,tio,busybox-static" \
    trixie rootfs https://mirrors.tuna.tsinghua.edu.cn/debian
```

`systemd` 会根据内核命令行的 `console=` 自动生成对应的 getty，但默认会停在 `login:` 等你输入用户名和密码。写两个自动登录的 drop-in：

```bash
for tty in ttyS0 hvc0; do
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

> `ttyS0` 给 Zone 0，`hvc0` 给 Zone 1 的 VirtIO 控制台；两个 Zone 共用同一个镜像。

把 Zone 1 的启动资产放进 `/root`，然后用 `mke2fs -d` 直接打包成 ext4（无需 `mount`）：

```bash
sudo mkdir -p rootfs/root
sudo cp linux/arch/riscv/boot/Image \
        hvisor/platform/riscv64/${BOARD}/image/dts/zone1-linux.dtb \
        hvisor/platform/riscv64/${BOARD}/configs/zone1-linux-virtio.json \
        hvisor/platform/riscv64/${BOARD}/configs/virtio-backend.json \
        rootfs/root/

# rootfs 里的文件属主是 root，mke2fs -d 要用 sudo 才能读全；
# 生成后把镜像交还给当前用户，后续 debugfs / make run 都不再需要 sudo
sudo mke2fs -t ext4 -d rootfs -L zone0_root -F rootfs1.ext4 512M
sudo mke2fs -t ext4 -d rootfs -L zone1_root -F rootfs2.ext4 384M
sudo chown "$(id -u):$(id -g)" rootfs1.ext4 rootfs2.ext4
```

## 四、用 debugfs 放入 `hvisor.ko` 与 `hvisor`

`debugfs -w` 在用户态直接读写 ext4 镜像，**镜像不能被 QEMU 同时占用**：

```bash
cd "$WS"
debugfs -w rootfs1.ext4 -R "write hvisor/hvisor-tool/driver/hvisor.ko /root/hvisor.ko"
debugfs -w rootfs1.ext4 -R "write hvisor/hvisor-tool/tools/hvisor /root/hvisor"
debugfs -w rootfs1.ext4 -R "sif /root/hvisor mode 0100755"
```

常用子命令：`ls -l /root` 查看、`rm /root/x` 删除、`write 本地文件 镜像内路径` 写入、`sif 路径 mode 0100755` 改权限。

## 五、运行

```bash
cd "$WS/hvisor"
mkdir -p platform/riscv64/${BOARD}/image/kernel \
         platform/riscv64/${BOARD}/image/virtdisk
cp "$WS/linux/arch/riscv/boot/Image" platform/riscv64/${BOARD}/image/kernel/
cp "$WS/rootfs1.ext4" "$WS/rootfs2.ext4" platform/riscv64/${BOARD}/image/virtdisk/

make BID=riscv64/${BOARD} LOG=info run
```

> `rootfs2.ext4` 必须一起放进来：默认配置把它接成 Zone 0 的 `/dev/vdb`，作为 `virtio` 后端的块设备。缺了这个文件，`hvisor virtio add` 会报找不到 `/dev/vdb`。

> `qemu-plic` 保留了 `-S` 调试暂停参数：启动后按 `Ctrl+a` 松开再按 `c`，输入 `c` 回车继续引导。

进入 Zone 0（`root` 自动登录）后执行：

```bash
cd /root
insmod hvisor.ko

ip tuntap add tap0 mode tap && ip link set tap0 up
ip addr add 192.168.100.1/24 dev tap0

./hvisor virtio start > /tmp/virtio.log 2>&1 &
until [ -S /run/hvisor-virtio.sock ]; do sleep 0.1; done

./hvisor virtio add virtio-backend.json
./hvisor zone start zone1-linux-virtio.json
./hvisor zone list

grep "char device" /tmp/virtio.log   # 守护进程为 Zone 1 分配的控制台
```

`virtio start` 会打印控制台 `/dev/pts/N`，用 `tio /dev/pts/N` 连进 Zone 1（`Ctrl+t` 再按 `q` 返回）：

```bash
lsblk
ip link                                 # 确认网卡名，下面假设是 eth0
ip addr add 192.168.100.2/24 dev eth0
ping -c 3 192.168.100.1
```

关机与二次启动：

```bash
./hvisor zone shutdown -id 1
./hvisor virtio add virtio-backend.json
./hvisor zone start zone1-linux-virtio.json
```

## 可选：Zone 0 用 initramfs 加载驱动后挂载 ext4 根

上面把 VirtIO 驱动编成 `=y`，内核可以直接挂 `root=/dev/vda`。如果改成 `=m`，就必须由 initramfs 在内核挂根之前加载模块，再 `switch_root` 到 ext4 根。**Zone 0 仍然使用 ext4 根文件系统。**

```bash
cd "$WS/linux"
./scripts/config --module CONFIG_VIRTIO_PCI --module CONFIG_VIRTIO_MMIO \
    --module CONFIG_VIRTIO_BLK --module CONFIG_VIRTIO_NET --module CONFIG_VIRTIO_CONSOLE
make ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- olddefconfig
make ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- Image modules -j"$(nproc)"

# 内核版本号用 kernelrelease 取，避免写死
KREL=$(make -s ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- kernelrelease)
rm -rf "$WS/initramfs" && mkdir -p "$WS/initramfs"
make ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- \
    modules_install INSTALL_MOD_PATH="$WS/initramfs"
depmod -b "$WS/initramfs" "$KREL"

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

cd "$WS/initramfs"
sudo find . -print0 | cpio --null -ov --format=newc | gzip -9 > "$WS/initrd.cpio.gz"
cp "$WS/initrd.cpio.gz" "$WS/hvisor/platform/riscv64/${BOARD}/image/kernel/"
```

`platform/riscv64/${BOARD}/platform.mk` 加一行（`0x92000000` 在 Zone 0 的 RAM `0x85000000` 起、kernel `0x90000000` 之后）：

```make
zone0_initrd := $(image_dir)/kernel/initrd.cpio.gz
QEMU_ARGS += -device loader,file="$(zone0_initrd)",addr=0x92000000,force-raw=on
```

`image/dts/zone0.dts` 的 `/chosen` 加：

```dts
linux,initrd-start = <0x0 0x92000000>;
linux,initrd-end   = <0x0 0x94000000>;   // 预留 32 MiB
```

重新 `make BID=riscv64/${BOARD} dtb` 后正常 `make run`，验证方式同 AArch64：`lsmod | grep virtio_blk`、`findmnt /`。

## 常见问题

- **`hvisor virtio add` 报 MMIO 冲突**：先执行 `./hvisor zone shutdown -id 1` 回收该 Zone 的设备。
- **启动报 `rva23s64` 不支持**：QEMU 版本低于 10.1，换用 Ubuntu 26.04 / Debian 13 或容器环境。
- **切换到 `qemu-plic`**：`export BOARD=qemu-plic` 后重跑第三节与第五节即可，其余不变。