# JD jcap 图标点选（tp=2）用的 U2NetP 模型

`u2netp.onnx` 是 U-2-Net 的轻量显著目标检测模型。`jd_icon_assist.py` 先用它对
「请点击上图中的：」右边那张 108×36 的提示图做显著性分割，抠出目标图标（带 mask），
再在 275×170 的主图里做多尺度带 mask 模板匹配，得到点击坐标。

来源：[cv-cat/JdApis](https://github.com/cv-cat/JdApis)
`static/jcap/run/models/u2netp.onnx`，取回提交
`89b5daa5597ff968f39f69e02200dcb5118b78e6`。
SHA-256 `309c8469258dda742793dce0ebea8e6dd393174f89934733ecc8b14c76f4ddd8`。
模型为上游 U-2-Net（Apache-2.0）的 u2netp 权重；这里只用于验证码图像内的图标定位。

`sample_main.jpg` / `sample_tip.jpg`：2026-12-23 京东登录现场抓的帽子题；
`sample_bird_main.png` / `sample_bird_tip.png`：同一晚的紫夜湖「鸟」题，用来钉
「同形图标要靠颜色直方图重排」这一条（只有主图/提示图，画面里没有账号信息）。
