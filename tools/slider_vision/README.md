# JD jcap 图像识别 worker

来源：用户提供的 `天猫京东过滑块-2026-12-26.zip`。

- `jd_slider_assist.py`、`jd_icon_assist.py`：原包脚本，保留原样；本仓库只调用其中的
  `locate_offset`（ddddocr 拼图缺口）和 `locate_click_point`（U2NetP + OpenCV 图标定位）。
- `jd_icon_assets/u2netp.onnx`：原包模型，SHA-256
  `309c8469258dda742793dce0ebea8e6dd393174f89934733ecc8b14c76f4ddd8`，出处与许可见
  `jd_icon_assets/README.md`。
- `vision_worker.py`：本仓库新增的薄入口，stdin 收一张图片的 base64，stdout 只回短 JSON；
  不接触浏览器、Cookie、账号或密码。
- 天猫「向右滑动验证」仍由 `tools/tmall-slider-assist.ts` 处理；京东的 DOM 检查、鼠标拖动/点击、
  结果等待和刷新由 `tools/jd-*.ts` 处理，Python 只做图像识别。

依赖：`ddddocr==1.6.1`（会带入 onnxruntime、opencv-python、numpy、Pillow）。原包的
`patchright` 仅用于其 demo 自带浏览器；本仓库复用现有 Node playwright-core 页面，不安装
patchright。
