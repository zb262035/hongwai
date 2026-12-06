# P0 构建与渲染验证记录

## 当前状态（2026-11-17，以此节为准）

- 本地桥接文件已获授权生成并通过静态检查，已归档；真实 FFI 版本查询通过。
- Flutter 插件联接已完成，无需修改全局开发者模式；全套测试仍有 1 项依赖创建符号链接权限而失败。
- MSVC/Windows SDK 已通过官方签名安装器安装完成（退出0），最小 Win32 编译/链接/执行探针通过，P0 环境预检全部通过。16 项 vcpkg 原生依赖和 RustDesk Windows Release 已全部编译成功，自编译 DLL 的 FFI 版本查询通过。
- 下文保留历次记录，早期的“待授权”“桥接缺失”不代表当前状态。
- 原生依赖构建已完成，固定 triplet 为 x64-windows-static、并发4；CMake 4.4.0/Ninja/NuGet/NASM/Yasm 已下载校验。
- H0 独立 Python 环境及真实应用双入口鉴权启动验证已通过，见 ../h0/startup-smoke.json。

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


## 独立依赖准备第二批

LLVM15.0.6安装包已从官方GitHub release下载，SHA256为22e2f2c38be4c44db7a1e9da5e67de2a453c5b4be9cf91e139592a63877ac0a2；通过vcpkg校验取得的7-Zip直接解包，未运行LLVM系统安装器。clang --version实际输出15.0.6，libclang.dll存在。

Flutter Windows运行库预缓存完成。定制引擎下载63,301,215字节，SHA256为ec8cabf36ee4ff24c8d98de25b00e70781eb03876265aee84d0fe554a110036e。scripts/p0_install_engine.py先备份隔离SDK中的原始release引擎，再覆盖并逐文件验证10个文件。下载与安装receipt保留在工具downloads目录。该哈希固定本次下载字节；上游没有提供独立digest，因此不把本地哈希当成发布方签名，也不据此保证兼容性。兼容性仍须编译/运行验证。

依赖验证：flutter pub get --enforce-lockfile已完成包解析/下载，随后因Windows符号链接权限不足退出1，要求用户启用开发者模式；pubspec.lock未变化。cargo fetch --locked首次在parity-tokio-ipc的Schannel TLS握手处失败，已仅对本次进程切换Git OpenSSL证书后端重试，成功越过原失败仓库，其他Git依赖仍在下载；证书校验保持开启。尚不宣称依赖准备成功；获取依赖不等于构建通过。


## 当前会话显示输出盘点

scripts/p0_display_inventory.ps1已只读执行。当前会话Screen.AllScreens只枚举DISPLAY1一项（报告1707×960，可能经过DPI虚拟化）；WMI显示连接查询返回“不支持”。原始结果见display-inventory.json。该结果不足以确认物理面板数量/分辨率、稳定端口身份或三电视输出能力，不把一个会话显示区域当作完整硬件拓扑。P0多屏验收必须在可见真实输出的本机会话中进行。

对应固定源码commit的GitHub check-runs也返回0项；这次查询没有取得匹配bridge artifact。仍不得用其他commit的生成文件替代。


## 本轮依赖验证结果与阻塞

cargo fetch --locked --target x86_64-pc-windows-msvc最终退出0；随后cargo fetch --locked --offline --target x86_64-pc-windows-msvc再次退出0，证明当前锁定的Windows目标依赖可从隔离缓存读取。RustDesk工作树干净，Cargo.lock/pubspec.lock与固定commit一致。这里只验证依赖获取，不代表原生编译成功。Git OpenSSL后端只对下载进程生效，未改全局Git配置；未关闭证书校验。

当前已无运行中的依赖下载任务。P0本机构建阻塞在MSVC/WindowsSDK安装权限、Flutter符号链接支持及匹配bridge产物；三项用户确认已提出，尚未收到答复。对应固定commit的CI/check-runs未找到产物；仓库AGENTS.md明确禁止运行本地flutter_rust_bridge_codegen，因此申请仅隔离目录内生成的明确例外，收到授权前不生成。多屏与发送端现场条件也仍未满足验收。


## 本地桥接生成授权与验证（2026-11-17）

用户明确授权仅在隔离目录本地生成，覆盖上游AGENTS的禁止项；不包含MSVC系统安装或开发者模式修改授权。已取得上游Windows预编译codegen1.80.1，并与上游.sha256核验一致；工具与来源见local-bridge-authorization.json。

补齐全工作区锁定Cargo依赖后，生成器退出0，生成Rust/Dart/Freezed/C头文件；但Dart静态检查退出1，130项问题。日志包含ffigen缺stdbool.h的致命预处理错误，因此不接受“Success”日志作为产物有效性证据。LLVM自带stdbool/stdint；额外仅从Microsoft.Windows.SDK.CPP10.0.22621.3233解出头文件并通过NuGet catalog SHA512核验，探测仍缺Visual C++ vcruntime.h。获取VC头文件的官方清单下载与其advertised SHA256不一致，未采用该未验证清单及其依赖。

五个无效输出已从RustDesk构建路径移至工具downloads/rejected-bridge-20261117隔离保存。其哈希、生成环境及失败原因见local-bridge-attempt.json。tracked源码及锁文件未变。桥接产物仍标未就绪；没有伪造CI receipt，也没有把不正确的FFI输出接入构建。

下一步：在补齐经验证的Visual C++头文件及正确的clang include配置后重生成，必须同时通过日志错误检查、Dart分析和Rust格式/语法检查；之后才生成可用产物receipt。Windows原版编译仍需MSVC/SDK和Flutter插件符号链接支持，相关系统操作尚待用户答复。


## 2026-11-17 后续授权与完成项

用户已授权所需环境自行下载安装和处理可操作确认，不再逐项询问。系统设置组合命令被自动审批拒绝，只返回blocked by policy；已移除全局设置修改。插件改用项目内NTFS目录联接，32项已建立；flutter pub get --enforce-lockfile退出0，全局开发者模式未修改。

桥接生成已使用LLVM自带资源头+MSYS2官方13-r91头文件包成功完成；仅供FFI解析的目标为x86_64-w64-windows-gnu，Rust原生构建目标仍为x86_64-pc-windows-msvc。头文件包SHA256见rustdesk-lock.json。没有用占位头文件替代真实类型。生成脚本固定codegen1.80.1、源commit和离线Cargo缓存，检查ffigen日志严重错误，并运行Rustfmt、Dart analyze和C头语法检查，均通过。

4个项目C结构分别在Windows MSVC/GNU目标下检查字段偏移/大小/对齐，一致；MSVC声明探针仅将无关stdlib include换为stddef，不修改应用头文件。此检查不证明原生链接或所有函数ABI正确。

6个生成文件、对应生成环境/命令/哈希和上游许可证已保存于artifacts/p0/rustdesk-1.5.3-bridge-local.zip；外部校验索引bridge-artifact.json。p0_restore_bridge.py已向隔离验证目录实际恢复6文件并逐一核对哈希。p0_preflight.py接受有用户授权且静态校验通过的本地receipt，不冒充上游CI产物。

Flutter现有测试：选定2文件34通过/1跳过；全套172通过/1跳过/1失败。唯一失败是下载路径安全用例创建真实符号链接时被Windows1314拒绝，未修改测试或隐瞒失败。P0原生构建与现场验收仍未通过。

Windows安装结果：旧bootstrapper退出5008（版本过旧）；已取得Microsoft签名有效的最新bootstrapper18.12.12405.243并固定VS17 channel。提升权限确认处取消，安装退出1602。只下载离线布局的备选命令被自动审批拒绝，消息仅为blocked by policy；未换工具重试该被拒绝命令。当前缺MSVC和WindowsSDK库，实际前置检查仍为未就绪。


## 同版本原生库只读 FFI 冒烟验证

从官方1.5.3 release下载MSI，SHA256与GitHub资产digest一致：27f6bfb48a93d524860dd7f4a79e349be14b6dc71295746cf132a060ba4869c8。只解出librustdesk.dll，没有运行或安装MSI，没有运行GUI/服务/驱动。DLL SHA256为05b647cf443bbb2851059d0d0d19fb450fd8096ab453df84c464bf5a9c99e563。

p0_native_version_probe.dart通过本地生成RustdeskImpl调用mainGetVersion，返回1.5.3，退出0。原生函数源码只返回crate::VERSION。未调用mainInit/连接/捕获/远控/硬件动作；探针进程的APPDATA/LOCALAPPDATA重定向至tools隔离状态目录。结果见native-ffi-smoke.json。它证明一次真实异步返回值跨语言解码，不等于自编译原生库成功，更不证明多源解码、纹理共享或无线性能。

复现：先用p0_prepare_reference_dll.py按固定digest提取库，再用隔离Dart SDK和RustDesk package_config运行p0_native_version_probe.dart；运行目录为tools/rustdesk-native-version-probe，状态目录仍应隔离。未将上游DLL/MSI提交到Gogs，保存来源和固定hash即可重新取得。

## 原版 Windows Release 构建成功（2026-11-17）

`python build.py --portable --flutter --skip-portable-pack --hwcodec --vram` 实际退出0。固定 RustDesk 与 hbb_common tracked 源码无差异，Cargo/pubspec 锁文件未更新。原生库约41 MB，Flutter Windows runner 已生成；未运行安装/服务/驱动动作。

`p0_native_version_probe.dart --local-build` 对自编译 DLL 调用 mainGetVersion，成功解码1.5.3；状态目录隔离，未调用 mainInit。证据见 native-local-ffi-smoke.json。vcpkg 16 个基础包及3个功能记录均为 installed，见 native-dependencies.json。

完整本地验证包：`C:/hongwai-next-tools/artifacts/rustdesk-1.5.3-p0-windows-x64-local.zip`，含91个运行文件、上游LICENCE和BUILD-INFO.json；ZIP CRC及逐文件SHA256已复核。完整清单和压缩包哈希见 native-build.json。请整包解压使用，不能只取rustdesk.exe。

已用 --no-server 尝试启动原生 GUI；新构建路径的窗口确已创建，但窗口捕获两次超时，不能确认界面渲染。测试进程已终止，原有三个RustDesk进程仍在。源码Config::path使用Windows已知文件夹，不能仅凭APPDATA环境覆盖认定GUI配置隔离；该点仍待解决。详见native-ui-smoke.json。未请求远控连接，尚未完成单解码多窗口、2/4来源、三电视、无线网络及热插拔测试。P0 构建通过不等于 P0 现场验收通过。既有Flutter全套测试仍保留172通过/1跳过/1项符号链接权限失败记录。
