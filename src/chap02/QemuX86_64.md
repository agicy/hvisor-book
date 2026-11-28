# QEMU x86_64 快速上手

本文在 QEMU `x86_64/qemu`（Q35 + Intel VT-x + VT-d）上运行 `hvisor`，启动 Zone 0（管理 Linux）与 Zone 1（非根 Linux），Zone 1 使用独立的第二块盘与 VirtIO 控制台。

![双盘的归属与可见性](./img/qemu-dual-disk-blk.svg)

## 一、环境准备

### 0. 硬件检查

需要 **Intel 处理器**（BIOS 开启 VT-x）与 `/dev/kvm` 访问权限（`sudo usermod -aG kvm $USER` 后重新登录）。WSL2 还需在 `%USERPROFILE%\.wslconfig` 中加 `[wsl2]` 与 `nestedVirtualization=true`，再 `wsl --shutdown`。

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

**方式 B：本机安装（Ubuntu 26.04 / Debian 13）**。

```bash
sudo apt update
sudo apt install -y qemu-system-hwe qemu-utils-hwe \
    git build-essential flex bison bc libssl-dev libelf-dev \
    python3 python3-venv grub-common grub-efi-amd64-bin xorriso mtools ovmf \
    e2fsprogs tio
curl https://sh.rustup.rs -sSf | sh -s -- -y
source "$HOME/.cargo/env"
```

> Ubuntu 22.04 / 24.04 本机安装：先 `sudo add-apt-repository -y ppa:canonical-server/server-backports && sudo apt update`，把 `qemu-system-hwe` 换成 `qemu-system-x86`，其余包相同。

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
make ARCH=x86_64 defconfig

# 没有 initramfs，VirtIO 驱动必须内建（=y）；CMDLINE_DEVICES 用于 virtio_mmio.device= 参数；
# CONFIG_TUN 用于在 Zone 0 里创建 virtio-net 后端的 tap 设备
./scripts/config --enable CONFIG_VIRTIO_PCI --enable CONFIG_VIRTIO_MMIO \
    --enable CONFIG_VIRTIO_BLK --enable CONFIG_VIRTIO_NET --enable CONFIG_VIRTIO_CONSOLE \
    --enable CONFIG_VIRTIO_MMIO_CMDLINE_DEVICES --enable CONFIG_ATA --enable CONFIG_SATA_AHCI \
    --enable CONFIG_TUN
make ARCH=x86_64 olddefconfig

make ARCH=x86_64 bzImage modules_prepare -j"$(nproc)"
```

`bzImage` 构建会同时生成 `arch/x86/boot/setup.bin` 与 `vmlinux.bin`。

```bash
cd "$WS/hvisor"
mkdir -p platform/x86_64/qemu/image/kernel
cp "$WS/linux/arch/x86/boot/setup.bin" "$WS/linux/arch/x86/boot/vmlinux.bin" platform/x86_64/qemu/image/kernel/
make BID=x86_64/qemu boot
make -C hvisor-tool/driver ARCH=x86_64 KDIR="$WS/linux"
make -C hvisor-tool/tools ARCH=x86_64 LOG=LOG_INFO
```

## 三、制作根文件系统

用 `mmdebstrap` 生成一份带 `systemd` 的 Debian 13 最小根文件系统。

> `ubuntu-base` 这类最小 rootfs 不含 `systemd`（没有 `/sbin/init`，也没有 `/lib/systemd/`），直接当根会以 `No working init found` 启动失败。

```bash
cd "$WS"
sudo apt install -y mmdebstrap debian-archive-keyring

# 国际网络可去掉最后的镜像站参数，默认走 deb.debian.org
sudo mmdebstrap --architectures=amd64 --variant=minbase \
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

x86 的 `board.rs` 用 `init=/init` 启动，补一个指向 `systemd` 的软链接即可（两个镜像都要）：

```bash
sudo ln -sf /lib/systemd/systemd rootfs/init
```
把 Zone 1 的启动资产放进 `/root`，然后用 `mke2fs -d` 直接打包成 ext4（无需 `mount`）：

```bash
sudo mkdir -p rootfs/root
sudo cp hvisor/platform/x86_64/qemu/image/kernel/vmlinux.bin \
        hvisor/platform/x86_64/qemu/configs/zone1_linux.json \
        hvisor/platform/x86_64/qemu/configs/virtio_cfg.json \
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
mkdir -p platform/x86_64/qemu/image/virtdisk
cp "$WS/rootfs1.ext4" "$WS/rootfs2.ext4" platform/x86_64/qemu/image/virtdisk/

make BID=x86_64/qemu LOG=info run
```

> `rootfs2.ext4` 必须一起放进来：默认配置把它接成 Zone 0 的 `/dev/vdb`，作为 `virtio` 后端的块设备。缺了这个文件，`hvisor virtio add` 会报找不到 `/dev/vdb`。

GRUB 会自动引导 `hvisor` 并拉起 Zone 0。进入 Zone 0（`root` 自动登录）后执行：

```bash
cd /root
insmod hvisor.ko

ip tuntap add tap0 mode tap && ip link set tap0 up
ip addr add 192.168.100.1/24 dev tap0

./hvisor virtio start > /tmp/virtio.log 2>&1 &
until [ -S /run/hvisor-virtio.sock ]; do sleep 0.1; done

./hvisor virtio add virtio_cfg.json
./hvisor zone start zone1_linux.json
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
./hvisor virtio add virtio_cfg.json
./hvisor zone start zone1_linux.json
```

## 可选：Zone 0 用 initramfs 加载驱动后挂载 ext4 根

前两节的写法（QEMU `-device loader` + DTB `/chosen`）在 x86 上不适用：x86 没有设备树，initrd 信息由 `hvisor` 在构造 `boot_params` 时写入，**必须在 `board.rs` 里显式给出地址和大小**。

驱动打包部分与 AArch64 相同（`--module CONFIG_VIRTIO_PCI` / `CONFIG_VIRTIO_BLK` 等、`modules_install`、busybox、`/init`、`cpio`），差异只在最后两步：

### 1. 在 `board.rs` 里声明 initrd 区间

`platform/x86_64/qemu/board.rs` 的 `ROOT_ARCH_ZONE_CONFIG` 里两个字段原本是 `0`：

```rust
// initrd 的 guest 物理地址与大小（大小可写成 cpio 的上界，多留无害）
initrd_load_gpa: 0x1600_0000,
initrd_size: 0x20_0000,        // 2 MiB 预留
```

x86 的 Zone 0 存在固定偏移 **GPA = HPA - 0x500_0000**（例如 [board.rs:41](<hvisor-dual-disk/platform/x86_64/qemu/board.rs#L41>) 的 ACPI 区 `0x3a30_0000 → 0x3530_0000`），所以 `GPA 0x1600_0000` 对应 HPA `0x1b00_0000`，落在 Zone 0 的 RAM 段 `0x1a30_0000` 起 `0x2000_0000` 之内。

hvisor 会把这段标成 e820 reserved，并写入 `boot_params.hdr.ramdisk_image / ramdisk_size`（[boot.rs:224](<hvisor-dual-disk/src/arch/x86_64/boot.rs#L224>)、[boot.rs:630](<hvisor-dual-disk/src/arch/x86_64/boot.rs#L630>)）。

### 2. 把 initrd 加载到对应 HPA

`platform/x86_64/qemu/platform.mk` 加一行：

```make
zone0_initrd := $(image_dir)/kernel/initrd.cpio.gz
QEMU_ARGS += -device loader,file="$(zone0_initrd)",addr=0x1b000000,force-raw=on
```

重新编译 `hvisor`（`board.rs` 是编译期常量）后 `make run`。内核命令行里已经是 `init=/init`，与我们 initramfs 里的 `/init` 一致，不需要额外改。验证：`lsmod | grep virtio_blk`、`findmnt /`。

## 常见问题

- **QEMU 报无法打开 `/dev/kvm`**：确认 CPU 是 Intel 且开启了 VT-x，并把当前用户加入 `kvm` 组。
- **`hvisor virtio add` 报 MMIO 冲突**：先执行 `./hvisor zone shutdown -id 1` 回收该 Zone 的设备。
- **GRUB 菜单后无输出**：确认 `platform/x86_64/qemu/image/kernel/` 下的 `setup.bin` 与 `vmlinux.bin` 已放入。