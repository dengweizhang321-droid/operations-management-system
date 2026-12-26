# 登录滑块/验证码本地处理 worker

来源：用户提供的 `天猫京东过滑块-2026-12-26.zip`。

- `slider_assist.py`：最新天猫 NoCaptcha「向右滑动验证」全文滑块，原样保留；由
  `tmall_slider_runner.py` 通过店铺 Chrome 的 loopback CDP 端口接管现有页面并调用
  `try_solve`。旧的 TypeScript 滑块实现已移除，`tools/tmall-slider-assist.ts` 只做启动、
  解析短 JSON 和保管工具接线。
- `jd_slider_assist.py`、`jd_icon_assist.py`：原包京东脚本，保留原样；本仓库只调用其中的
  `locate_offset`（ddddocr 拼图缺口）和 `locate_click_point`（U2NetP + OpenCV 图标定位）。
- `vision_worker.py`：京东图像识别薄入口，stdin 收图片 base64，stdout 只回短 JSON；不接触
  浏览器、Cookie、账号或密码。
- `jd_icon_assets/u2netp.onnx`：原包模型，SHA-256
  `309c8469258dda742793dce0ebea8e6dd393174f89934733ecc8b14c76f4ddd8`，出处与许可见
  `jd_icon_assets/README.md`。
- 京东的 DOM 检查、鼠标拖动/点击、结果等待和刷新由 `tools/jd-*.ts` 处理，Python 只做图像识别。

依赖：`patchright==1.62.3`（仅用于最新天猫 `slider_assist.py` 的 CDP 连接，不下载浏览器）、
`ddddocr==1.6.1`（带入 onnxruntime、opencv-python、numpy、Pillow）。
