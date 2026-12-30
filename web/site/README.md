# HHCortex 产品官网

官网是独立静态页面，入口为 `index.html`。使用 HHCortex 默认的 `web/` 静态目录时，访问 `/site/` 即可查看。根路径 `/` 保留给工作台。

从项目根目录执行以下命令，可在 [本地预览](http://127.0.0.1:4173/site/)。

```sh
python -m http.server 4173 --bind 127.0.0.1 --directory web
```

独立发布时，将本目录的内容放在静态站点根目录下。无需构建、后端服务或第三方 CDN。页面只在浏览器本地运行订单导出演示，选择与结果不会写入工作台。深浅色偏好单独保存在 `hhcortex.site.theme`。

## 内容维护

- 版本与更新说明依据 [CHANGELOG](../../CHANGELOG.md)。升级版本时同步检查更新日志弹窗和部署说明。
- 部署步骤依据[中文部署指南](../../docs/deployment.zh-CN.md)。Compose 快速安装使用上游发布镜像，Python 源码构建使用 `deploy/k8s/Dockerfile`。
- 交付演示默认停在人工验收，可选择节点、查看示例变更和日志，或通过工具栏重置到需求澄清。订单、测试和合并请求均为示例。演示逻辑在 `site.js` 中，无需 Git 凭据。

## 素材与许可

- 交付流程图由 HTML、CSS 和内联 SVG 绘制。品牌标志来自项目的 [favicon.svg](../favicon.svg)。
- 交互图标来自项目 [Harness UI 图标集](../../chatbot/src/harness-icon-definitions.json)，上游版本 `da2e476895331ef4afee30878af0fb3fb1c73131`。随附 [MIT 许可](assets/harness-ui-LICENSE.txt)。
- 编程工具与 GitHub 的品牌图案复制自 [web/images/credentials](../images/credentials/)，来源见 [品牌资源说明](../../chatbot/src/assets/provider-logos/README.md) 和 [Grasp 来源说明](../../chatbot/src/assets/provider-logos/SOURCE.md)。随附 [Grasp 许可](assets/LICENSE.grasp)。品牌与商标归各自权利人所有，仅用于标示对应工具。
