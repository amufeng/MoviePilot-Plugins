# MoviePilot-Plugins

[MoviePilot](https://github.com/jxxghp/MoviePilot) 第三方插件仓库，当前面向 MoviePilot V3 维护：

<https://github.com/amufeng/MoviePilot-Plugins>

本仓库收录两个相互独立的插件——「浣熊」与「浣熊成人刮削」，各自独立安装、独立配置；配置项和使用步骤以各自目录下的 README 为准。

## 版本与目录

| MoviePilot 版本 | 插件目录 | 插件索引 | 状态 |
| --- | --- | --- | --- |
| V3 | `plugins.v3/` | `package.v3.json` | 持续维护，下文的插件说明以此为准 |

MoviePilot 会按自身版本读取对应的插件索引，插件市场只读取仓库 `main` 分支。

## 安装

在 MoviePilot 的插件页打开「插件市场设置」，把下面的地址加入「插件仓库地址」后同步插件源，即可在插件市场中看到本仓库的插件，搜索插件名即可安装并启用。

```text
https://github.com/amufeng/MoviePilot-Plugins
```

也可以通过环境变量 `PLUGIN_MARKET` 配置，多个仓库地址用英文逗号分隔，例如：

```text
PLUGIN_MARKET=https://github.com/jxxghp/MoviePilot-Plugins,https://github.com/amufeng/MoviePilot-Plugins
```

## 插件列表

| 图标 | 插件 | 版本 | 说明 |
| --- | --- | --- | --- |
| <img src="icons/raccoon.png" width="48" alt="浣熊"> | [浣熊](plugins.v3/raccoon/README.md) | v0.9.120 | 删片删歌腾空间、清死种、成人刮削入库，一手包办。适配飞牛影视。 |
| <img src="icons/raccoonadult.png" width="48" alt="浣熊成人刮削"> | [浣熊成人刮削](plugins.v3/raccoonadult/README.md) | v0.1.0 | 成人内容自动刮削入库，支持飞牛、Emby |

两个插件的区别：「浣熊」是全功能版（联动删资源、清死种，附带成人刮削）；「浣熊成人刮削」是从中独立出来的成人刮削专版。两者各自独立，不要同时对同一个成人目录开启成人整理。

## 仓库结构

```text
MoviePilot-Plugins/
├── plugins.v3/        # V3 插件源码，一个插件一个目录，各自带 README
├── package.v3.json    # V3 插件市场索引
├── icons/             # 插件图标
└── LICENSE            # GPL-3.0
```

## 作者与许可

作者：feng & Muse · GPL-3.0，见 [LICENSE](LICENSE)。

## 相关链接

- [MoviePilot](https://github.com/jxxghp/MoviePilot)
- [MoviePilot 官方插件仓库](https://github.com/jxxghp/MoviePilot-Plugins)
