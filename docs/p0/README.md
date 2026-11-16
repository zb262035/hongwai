# P0 构建与渲染验证记录

## 固定基线

- Python业务开发：C:/hongwai-next，Gogs develop/h0-isolated。
- RustDesk源码：C:/hongwai-next-rustdesk；标签1.5.3，提交95cca3f661f635b3cc85c04935fe8d96d8f432ef。
- hbb_common子模块：fae47e024dd83cef6aaecde0aa7d11731df11649。
- RustDesk源码没有改动，独立本地分支infrared/p0-baseline。源码及子模块各有Git bundle保存在工具下载目录；目前尚未建立二开远端仓库。
- rustdesk-lock.json保存Cargo/pubspec锁文件、构建工作流及许可证哈希。上游版本选择理由：当前远端可见的正式数字标签1.5.3；尚未证明它最适合导播，需要原版构建与P0实测后确认。

## 已安装与正在准备的工具

工具统一放C:/hongwai-next-tools，未修改系统PATH或旧conda环境。
Rust 1.75.0/cargo 1.75.0已安装并运行验证；Flutter官方Git标签3.24.5（dec2ee5）已引导完成，实际输出Dart3.5.4、Engine a18df97。下载发布清单曾返回404，最终使用官方Git源和SDK自身引导完成。
Windows构建工具安装器已验证Microsoft签名；日志最终记录权限确认取消（0x80070642），安装进程已退出，MSVC未安装。不能根据启动器exit0判定安装成功；后续需用户允许系统权限后再启动安装。
vcpkg已固定到9e593bb18ea69cc5095e012465dcd675a822ed0d并完成bootstrap，实际版本2026-07-27，triplet x64-windows-static；尚未编译原生依赖。LLVM15.0.6、WindowsSDK和原生依赖尚待验证。

进入临时工具环境：PowerShell执行 `. C:/hongwai-next/scripts/enter_p0.ps1`。检查前置条件：`python C:/hongwai-next/scripts/p0_preflight.py --output C:/hongwai-next/docs/p0/preflight-latest.json`。退出码2表示未就绪，不能作为成功验收；本脚本不是完整编译器探针，最终仍需真实构建。

## 桥接产物与引擎闸门

固定版本的AGENTS.md明确要求不运行flutter_rust_bridge_codegen。本地遵循该限制，没有生成桥接代码。其CI使用1.80.1生成4个原生Rust/Dart文件；这些文件被gitignore，不随源码标签提供。需获取对应commit的CI bridge-artifact并验证来源，不能用master或其他版本产物代替。当前通过GitHub连接查询该commit/标签的构建记录未找到对应运行，正式release附件也没有bridge ZIP；仍待进一步取得匹配产物。

x64构建工作流还从rustdesk/engine的main发布下载windows-x64-release.zip，这个URL会变化；必须保存文件SHA256和获取记录，再替换隔离Flutter SDK中的对应引擎。不得覆盖系统或旧环境的Flutter。
原版构建命令按固定工作流为`python build.py --portable --flutter --skip-portable-pack --hwcodec --vram`，只在前置通过后运行；尚未执行，不宣称构建完成。

## 多窗口验证切入点

固定commit的src/flutter.rs:1264附近对session_handlers循环分发解码后的RGBA；:1283附近session_add_existed登记同peer的UI会话；:1390附近session_start_仅在首个UI会话时启动io_loop。Flutter入口在flutter/lib/models/model.dart的sessionAddExistedSync调用处。

这证明上游有复用连接的代码路径，不证明两窗口已共用单解码。P0先用原版“已有会话附加窗口”路径验证，再决定是否需要原生FrameDistributor。逐项记录：

1. 单个来源连接数、io_loop/解码实例数、UI消费者数。
2. 同帧号在两个输出窗口的显示与帧龄；texture_id必须按Flutter engine分别注册。
3. TV1/TV2独立显示；最小化操作窗仍持续呈现。
4. 逐步1→2→4个来源，记录动态fps/延迟分位数/CPU/GPU/显存。
5. TV3本机PPT并行、实际文字清晰度、无线网络与显示器热插拔。

尚无任何上述硬件通过证据。缺发送电脑/电视/AP等现场条件时逐项标待测，不用离线脚本替代。
