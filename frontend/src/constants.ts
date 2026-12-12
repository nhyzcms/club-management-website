/**
 * 全局常量（前端单一来源）。
 *
 * 校园全景图入口：
 * - 浏览页已是站内 SPA 页 `/#/panorama`（服务端切片 + 多级瓦片，见 ADR-0022），
 *   「关于 → 校园一览」下方固定按钮指向它；
 * - 旧的静态页 `/static/panorama/index.html` 仍在仓库与发布包里（可直接访问，作为兜底），
 *   但已不再挂入口；退役前必须先把 `marzipano.js` 迁到新位置并同步 PANORAMA_RENDERER_URL，
 *   同时更新 scripts/pack-release.sh 与 scripts/check_panorama_static.py。
 */
export const PANORAMA_PAGE_URL = "/#/panorama";

/**
 * Marzipano 渲染器（自托管静态资源，勿改成 CDN）。
 *
 * 与旧静态全景页共用同一份文件，且被 scripts/pack-release.sh 与
 * scripts/check_panorama_static.py 纳入发布完整性校验。
 */
export const PANORAMA_RENDERER_URL = "/static/panorama/marzipano.js";

/**
 * 生产站与 test 环境入口（单部署，地址固定）。
 *
 * test 环境走 52603：宿主 nginx 做 TLS 终结（复用生产那张 IP 证书）后反代到只绑
 * 127.0.0.1 的容器，外层再套 HTTP Basic；前端只负责给链接，不在客户端做任何鉴权。
 * 生产页脚用它给出「测试环境」入口；test 横幅用它「返回生产」。
 */
export const PRODUCTION_URL = "https://8.153.145.175/";
export const TEST_ENV_URL = "https://8.153.145.175:52603/";
