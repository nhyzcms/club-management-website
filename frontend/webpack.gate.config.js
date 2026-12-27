/**
 * 独立打包「站内直出页」（风控挑战页 / 拦截页等）的前端逻辑与样式。
 *
 * 与主 SPA 配置分开：产物只有一个 JS（样式由 style-loader 注入 <style>），
 * 由 Django 模板标签 {% gate_bundle %} 内联进 HTML（单文件、无外部请求）。
 * 不使用 splitChunks / runtimeChunk，避免多出额外文件。
 */
const path = require("path");

module.exports = {
  entry: "./src/gate/index.ts",
  output: {
    path: path.resolve(__dirname, "dist/gate"),
    filename: "gate.[contenthash].js",
    clean: true,
  },
  resolve: {
    extensions: [".ts", ".js"],
  },
  module: {
    rules: [
      {
        test: /\.ts$/,
        use: {
          loader: "ts-loader",
          options: { onlyCompileBundledFiles: true },
        },
        exclude: /node_modules/,
      },
      {
        test: /\.css$/,
        use: ["style-loader", "css-loader"],
      },
      {
        // 吉祥物立绘（古明地觉）：直接内联为 data URI，页面仍是单文件、无外部请求
        test: /\.(webp|png|jpe?g)$/i,
        type: "asset/inline",
      },
    ],
  },
  optimization: {
    splitChunks: false,
    runtimeChunk: false,
  },
};
