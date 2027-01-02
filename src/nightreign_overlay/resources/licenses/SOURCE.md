# Corresponding source / 对应源码

## 中文

项目源码可从 https://github.com/NeuraXmy/nightreign-overlay-helper 获取。程序目录的
`SOURCE.md` 和 `licenses/source-manifest.json` 提供本次构建的 Git 提交链接。
清单还列出 PyQt6、PyQt6-Fluent-Widgets、pykakasi 和 pypinyin 对应的源码下载地址、版本、
SHA-256 及 Fluent Widgets 可编辑 Qt 资源的固定上游提交。转发程序时请保留许可证、
版权声明、本说明和对应源码获取入口。

构建主程序：解压项目源码，在 Windows x64 安装 Git、uv 和 .NET 8 SDK，
从干净 Git 工作区运行 `build.bat`。源码 ZIP 不含 `.git`，可先运行 `git init`、
`git add .` 和 `git commit` 创建本地快照再构建；新提交 SHA 与原发布不同。
脚本使用 Python 3.13 与锁定依赖。详情见源码中的 `docs/development/releases/README.md`。

构建 PyQt6：按 sdist 内 README 和 `pyproject.toml` 的 SIP 配置准备匹配的 Qt 开发环境。
Fluent Widgets 1.11.3 使用 setuptools，可通过 `python -m pip wheel --no-deps .` 构建。
上游地址及许可见 `licenses/THIRD-PARTY-NOTICES.md`。

上述材料覆盖项目和列出的依赖；Qt、.NET 及其他依赖的许可与源码要求需分别核对。

## English

Project source is available at https://github.com/NeuraXmy/nightreign-overlay-helper.
The runtime folder contains the exact commit link in `SOURCE.md` and `licenses/source-manifest.json`.
The manifest lists pinned source URLs, versions and SHA-256 hashes for PyQt6, PyQt6-Fluent-Widgets,
pykakasi and pypinyin, including the Fluent Widgets repository with editable Qt resources.
Keep license texts, copyright notices and access to the corresponding source when redistributing.

To build the application, install Git, uv and .NET 8 SDK on Windows x64 and run `build.bat`
from a clean Git worktree. The source snapshot has no `.git`; initialize and commit a local
repository first when building from the ZIP. This creates a different commit SHA. The build
uses Python 3.13 and locked dependencies. See `docs/development/releases/README.md`.

To build PyQt6, follow its README and SIP configuration with a matching Qt development
environment. Fluent Widgets 1.11.3 uses setuptools: `python -m pip wheel --no-deps .`.
See `licenses/THIRD-PARTY-NOTICES.md` for upstream locations and license details.
These materials cover the application and the listed dependencies; other runtimes,
including Qt and .NET, have separate notice and source requirements.
