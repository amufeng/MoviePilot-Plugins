# MoviePilot-Plugins

[MoviePilot](https://github.com/jxxghp/MoviePilot) 第三方插件仓库，面向 MoviePilot V3 维护。

插件的配置和使用步骤，见各自目录下的 README。

## 安装

在 MoviePilot「插件 → 插件市场 → 插件市场设置」里加入本仓库地址，同步后搜索插件名安装：

```text
https://github.com/amufeng/MoviePilot-Plugins
```

也可以用环境变量 `PLUGIN_MARKET` 配置，多个仓库地址用英文逗号分隔。

## 插件列表

| 图标 | 插件 | 版本 | 说明 |
| --- | --- | --- | --- |
| <img src="icons/raccoonlinkclean.png" width="48" alt="浣熊联动清理"> | [浣熊联动清理](plugins.v3/raccoonlinkclean/README.md) | v0.1.1 | 删片联动清理原件与种子记录，巡逻判定死种与孤儿文件，待删清单确认后执行 |
| <img src="icons/raccoonadult.png" width="48" alt="浣熊成人刮削"> | [浣熊成人刮削](plugins.v3/raccoonadult/README.md) | v0.1.10 | 成人内容自动刮削入库，支持飞牛、Emby、绿联 |

## 仓库结构

```text
MoviePilot-Plugins/
├── plugins.v3/        # V3 插件源码，一个插件一个目录，各自带 README
├── package.v3.json    # V3 插件市场索引
├── icons/             # 插件图标
└── LICENSE            # GPL-3.0
```

MoviePilot 按自身版本读取对应的插件索引。插件市场只读取仓库 `main` 分支。

## 作者与许可

作者：feng & Muse · GPL-3.0，见 [LICENSE](LICENSE)。

## 相关链接

- [MoviePilot](https://github.com/jxxghp/MoviePilot)
- [MoviePilot 官方插件仓库](https://github.com/jxxghp/MoviePilot-Plugins)
