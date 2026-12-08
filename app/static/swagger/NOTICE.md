# 第三方静态资源：Swagger UI（本地化托管）

本目录中的以下文件为 **vendored** 第三方资源，用于让 FastAPI 的 `/docs`
在无外网/CDN 受限的环境中也能完整渲染：

- `swagger-ui-bundle.js`
- `swagger-ui.css`
- `swagger-ui-bundle.js.LICENSE.txt`（打包内各第三方库的许可证汇总）

来源与版本：

- npm 包 `swagger-ui-dist` **5.36.0**
- 下载自 `https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.36.0/`
- Swagger UI 本体许可证：Apache License 2.0
- 打包内含的第三方组件许可证见 `swagger-ui-bundle.js.LICENSE.txt`

这些文件仅由 FastAPI 的 `StaticFiles` 作为静态资源提供，不参与本项目的
Python 逻辑。升级方式：重新从上述 CDN/ npm 包下载同名文件覆盖。
