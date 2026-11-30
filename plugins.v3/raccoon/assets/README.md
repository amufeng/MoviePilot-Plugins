# assets 出处说明

本目录的两个数据文件都不是本项目原创，来源与许可如下。

## face_detection_yunet_2023mar.onnx

人脸检测模型 YuNet（2023 年 3 月版），来自 OpenCV Zoo：
<https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet>
许可：Apache-2.0。插件用它在成人封面裁切时定位人脸（onnxruntime
推理），只在本机运行，不联网回传。

## ave_index.json

AVEntertainments 商品编号索引：619 条「番号 → 站内商品编号（pro）」
映射，2026-11-29 构建。构建方法见同目录 `build_ave_index.py`：
从 Common Crawl 的公开归档里取 AVEntertainments 详情页存档，
读每页自带的大封面图 URL 反推该页的番号，与页面 URL 里的商品
编号配对。数据本身是该站公开页面的事实性索引（番号与编号的
对应关系），插件用它在 JavDB 未收录某片时直达 AVE 详情页取
公开元数据。

## build_ave_index.py

上面这份索引的构建脚本（在 NAS 主机上运行，Common Crawl 的
归档从那条线路取数最快）。索引是静态快照，新片不在表内时
插件自动跳过 AVE 整源路线，不影响其他刮削路径。
