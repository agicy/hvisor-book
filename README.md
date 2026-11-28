# hvisor 手册

<p align="center">
    <img src="src/chap01/img/hvisor-logo.svg" alt="hvisor-logo" width="500"><br>
</p>

本地部署：

```bash
cargo install mdbook --version "=0.5.4"
mdbook serve --open
```

## 文档格式检查

使用 Pangu 检查中文与英文/数字之间的空格：

```bash
python3 -m venv .venv
.venv/bin/pip install -r tools/requirements-pangu.txt
.venv/bin/python tools/pangu_check.py
```

自动写入：

```bash
.venv/bin/python tools/pangu_check.py --write
```
