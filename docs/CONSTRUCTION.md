# 施工记录

开发目录：C:/hongwai-next；保护目录：C:/hongwai（禁止写入）。
分支 develop/h0-isolated，基于 baseline-2026-11-16。

S0 已完成：Gogs基线与本地完整备份、远端克隆恢复校验。
H0 进行中：独立端口35889/35888、默认回环监听、默认关闭PPT自动录音；串口有限写超时和短写失败；快速路径不复用旧身份。
待完成：统一PPT目标路由、API/WS认证与来源校验、H0回归；之后才开始P0 RustDesk构建/多屏原型。

开发目录不链接旧目录的data/models，不调用旧启动脚本。不启动硬件联调，除非先有独立运行配置及明确的设备测试安排。
当前默认回环监听不等于完成接口认证。只通过离线模拟测试不能宣称H0验收完成。

首批验证：7项离线模拟回归通过；app下22个Python AST通过；git diff --check通过；原目录源码与Git文件哈希未变化。尚未启动应用或硬件。

## H0 第二批（2026-11-16）

- PresentationRouter单例：手动next/prev/goto、语音goto、测试跳页及HTML专用接口共用；状态轮询读取已选后端。
- 页面顶部显式选择后端；未选拒绝动作，HTML掉线冻结，跟页运行时禁止换后端。手动发送完成不据此伪造已确认页码。
- 新增主/备用入口共用ASGI鉴权，覆盖API、文档和WebSocket；同源浏览器登录使用HttpOnly/SameSite cookie，脚本客户端可用Bearer。每次启动生成新令牌，不写入日志和URL；拒绝不在白名单中的Origin，移除CORS通配。
- 开发启动器通过父进程临时环境传令牌，启动窗口显示一次；默认不对局域网提供服务。跨源HTML演示部署需后续受控配置，不能直接沿用旧部署说明。
- 开发手动台固定同源，不继承旧manual_api_base；portal/chrome/HTML桥/代理模板指向新端口，避免误入旧服务。
- 旧PPT诊断原先构造已废弃的_segments字段并断言旧角色隔离，已改为内存_merged时间线及当前跨角色去重语义；不连接运行数据库。

验证：23项unit回归通过；PPT诊断5组通过；ego-browser对35991模拟设备fixture实际验证未登录跳转、登录、选择HTML和状态反馈。模拟fixture已停止；未启动真实app.main、模型、麦克风、串口或PPT。

待验收：真实新副本启动/界面与PPT/HTML联调；原生文稿身份绑定和HTML动作ACK仍属P2，不能把后端选择当成固定deck。H0代码已推进，不宣称现场验收完成。P0接下来核查RustDesk固定版本、Windows构建工具链和原版构建；缺实机/来源端的验收项单独标记待测。

## P0准备（2026-11-16）

RustDesk 1.5.3及子模块已检出到C:/hongwai-next-rustdesk，未修改上游业务源码。隔离工具目录C:/hongwai-next-tools，Rust1.75.0、Flutter3.24.5/Dart3.5.4、固定vcpkg已运行验证。锁文件、许可证和上游工作流哈希见docs/p0/rustdesk-lock.json。

MSVC安装权限确认被取消，日志0x80070642，未安装；LLVM/WindowsSDK、vcpkg原生依赖、对应提交bridge CI产物与定制引擎仍缺。preflight明确返回未就绪；尚未构建RustDesk、未做多屏/网络实测。按固定源码已定位上游多UI共享连接与RGBA分发路径，先验证已有机制，再决定新增渲染代码。

后续顺序：补齐构建依赖及来源凭据→原版构建→单路/双UI单连接单解码验证→2/4路与三电视实测。未过P0不进入产品化开发。


## P0准备第三批

LLVM15.0.6通过便携解包完成并验证clang运行；Flutter Windows库预缓存完成；定制引擎在隔离SDK中备份后覆盖，10个文件哈希一致。原运行目录未改动。

Dart锁定依赖取得，但Flutter插件链接被Windows符号链接权限阻止；等待用户决定是否启用开发者模式。MSVC/WindowsSDK仍缺。Rust锁定依赖首次下载遇到TLS错误，正在使用进程级OpenSSL后端重试，不关闭证书校验、不改系统Git配置。固定commit的桥接产物仍缺。构建前置检查继续明确未就绪。
