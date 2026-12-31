# uv-ws-release

[English](./README.md) | 简体中文

面向 `uv` 多包工作区（workspace）的零运行时依赖 Python 3.11+ CLI 与 GitHub Action，提供**拓扑发布波次规划、发布前依赖审计、PyPI/TestPyPI 幂等存在性检查，以及分波次（wave-by-wave）构建与发布**能力。

## 为什么需要 uv-ws-release？

将包含多个子包的 `uv` workspace 发布到 PyPI 或 TestPyPI 时，目前仍有几个常见坑（参见 [`astral-sh/uv#9811`](https://github.com/astral-sh/uv/issues/9811) 与 [`astral-sh/uv#16029`](https://github.com/astral-sh/uv/issues/16029)）：

1. **必须按拓扑顺序发布**：上层包依赖内部子库时，底层子库必须先完成构建、上传并在索引上可见，才能继续发布依赖方。
2. **`[tool.uv.sources]` 容易漏写版本约束**：本地开发时配置 `core-lib = { workspace = true }` 后，很容易直接写 `dependencies = ["core-lib"]`。但执行 `uv build --no-sources` 时 `tool.uv.sources` 会被剥离，最终上传到 PyPI 的包元数据会变成没有任何版本限制的 `Requires-Dist: core-lib`。
3. **部分失败后难以重跑**：如果 Wave 1 中途发布失败，简单的串行循环脚本重新执行时，会在已经上传过的 Wave 0 包上再次报错。
4. **索引 CDN 存在传播延迟**：Wave 0 刚上传完成就立即发布 Wave 1，在索引 CDN 尚未刷新新版本前，下游校验或安装可能会失败。

`uv-ws-release` 仅使用 Python 3.11+ 标准库（`tomllib`、`urllib.request`、`argparse`、`subprocess`），**零第三方运行时依赖**，且发布命令**严格默认 `--dry-run`**，避免误操作直接上传。

## 快速开始

发布到 PyPI 后，可直接通过 `uvx` 运行，无需全局安装：

```bash
# 1. 查看拓扑发布波次，并检查未锁定版本的内部 sibling 依赖
uvx uv-ws-release plan --root . --fail-on-unpinned

# 2. 检查各个子包的当前版本是否已存在于 PyPI（或 TestPyPI）
uvx uv-ws-release check --root . --index-base https://pypi.org/pypi

# 3. 预览分波次 uv build / uv publish 命令（默认 dry-run，不会真正执行）
uvx uv-ws-release publish --root . --skip-existing --wait-index

# 4. 按波次执行真实构建与发布（必须显式传入 --execute）
uvx uv-ws-release publish --root . --execute --skip-existing --wait-index
```

也可以在本地代码仓库中直接运行：

```bash
PYTHONPATH=src python -m uv_ws_release plan --root tests/fixtures/diamond_workspace
```

## CLI 参考

### `plan`

自动发现根 `pyproject.toml` 中的 `[tool.uv.workspace]`（支持 `members` 与 `exclude` glob 匹配），构建内部依赖有向无环图（DAG），通过 Kahn 算法将成员划分为可并行的拓扑发布波次（`Wave 0 -> Wave 1 -> ...`），检测循环依赖，并审计缺少版本约束的内部 sibling 依赖。

```bash
uv-ws-release plan \
  --root . \
  --format text \        # text | json | markdown
  --step-summary \       # 将 Markdown 波次表追加写入 $GITHUB_STEP_SUMMARY
  --fail-on-unpinned     # 检测到未锁定版本约束的内部依赖时以退出码 2 终止
```

4 包菱形依赖工作区（`acme-core` <- `acme-auth`、`acme-storage` <- `acme-cli`）的示例输出：

```text
uv-ws-release 0.1.0 — Release Plan
Workspace: /repo
Packages: 4 | Waves: 3 | Unpinned siblings: 0

Wave 0 (1 package(s)):
  - acme-core==0.1.0 (packages/acme-core)
Wave 1 (2 package(s)):
  - acme-auth==0.1.0 (packages/acme-auth) <- [acme-core]
  - acme-storage==0.1.0 (packages/acme-storage) <- [acme-core]
Wave 2 (1 package(s)):
  - acme-cli==0.2.0 (packages/acme-cli) <- [acme-auth, acme-storage]
```

### `check`

查询 PyPI、TestPyPI 或任意兼容 PyPI 规范的 JSON API（`{index_base}/{pkg}/json`），按拓扑波次将每个子包标记为 `PUBLISH` 或 `SKIP`。

```bash
# 查询 PyPI
uv-ws-release check --root . --format markdown

# 查询 TestPyPI
uv-ws-release check --root . --index-base https://test.pypi.org/pypi

# 离线预检（不发起任何 HTTP 请求）
uv-ws-release check --root . --offline
```

### `publish`

按波次为每个子包生成并（在显式启用时）执行 `uv build --package <name> --no-sources --clear --out-dir dist/<pkg>` 与 `uv publish` 命令。

- **严格默认 `--dry-run`**：只有显式传入 `--execute` 时才会真正调用 `uv build` 与 `uv publish` 子进程。
- **`--skip-existing`**：跳过当前 `(name, version)` 已存在于目标索引的包，支持部分失败后的幂等重试。
- **`--wait-index`**：在相邻波次之间轮询索引 JSON API（可通过 `--wait-timeout`、`--wait-interval` 配置超时与间隔），确保 Wave `N` 可见后再进入 Wave `N+1`。
- **`--publish-url` / `--index-url`**：支持发布至 TestPyPI 或私有索引（`--publish-url` 传递给 `uv publish --publish-url`；`--index-url` 传递给 `uv publish --check-url`）。

```bash
# TestPyPI dry-run 预览
uv-ws-release publish \
  --root . \
  --publish-url https://test.pypi.org/legacy/ \
  --index-url https://test.pypi.org/simple/ \
  --index-base https://test.pypi.org/pypi \
  --skip-existing \
  --wait-index \
  --fail-on-unpinned
```

### 退出码

| 退出码 | 说明 |
| -----: | ---- |
| `0` | 执行成功 |
| `1` | 运行时错误（未找到 workspace、存在循环依赖、索引请求失败、构建/发布失败或等待索引超时） |
| `2` | 策略审计未通过（触发 `--fail-on-unpinned`）或 CLI 参数错误 |

## GitHub Action（PyPI OIDC Trusted Publishing）

`uv-ws-release` 内置基于 [`astral-sh/setup-uv`](https://github.com/astral-sh/setup-uv) 的复合 GitHub Action，可将 Markdown 发布波次表自动写入 `$GITHUB_STEP_SUMMARY`，并导出 `waves-json`、`package-count` 与 `unpinned-count` 三个输出变量。

### Pull Request 发布前检查

```yaml
name: Workspace Release Audit
on: [pull_request]

permissions:
  contents: read

jobs:
  audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - id: plan
        uses: 19129211410/uv-ws-release@v0.1.0
        with:
          command: plan
          fail-on-unpinned: "true"
          step-summary: "true"
      - run: echo "Discovered ${{ steps.plan.outputs.package-count }} packages"
```

### Tag 发布与 PyPI OIDC Trusted Publishing

在 PyPI 为工作区中的各个子包配置 [PyPI Trusted Publisher](https://docs.pypi.org/trusted-publishers/) 后，只需为发布 Job 授予 `id-token: write` 权限，无需保存长期有效的 `PYPI_TOKEN` 密钥：

```yaml
name: Publish Workspace
on:
  push:
    tags: ["v*"]

permissions:
  contents: read
  id-token: write

jobs:
  publish:
    runs-on: ubuntu-latest
    environment: pypi
    steps:
      - uses: actions/checkout@v4
      - uses: 19129211410/uv-ws-release@v0.1.0
        with:
          command: publish
          execute: "true"
          skip-existing: "true"
          wait-index: "true"
          fail-on-unpinned: "true"
          step-summary: "true"
```

## 本地开发

```bash
python -m unittest discover -s tests -v
uv build
```

贡献规范与安全漏洞披露方式请参见 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [SECURITY.md](SECURITY.md)。

## 许可证

采用 MIT 许可证，详见 [LICENSE](LICENSE)。
