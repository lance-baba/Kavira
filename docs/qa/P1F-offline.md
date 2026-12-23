# Kavira 1.5.0 中文离线候选

基于 P1E 的 0198bc8。轻量版和完整离线版共用源码、授权校验、资料格式与检索模型。仅限独立验收，未授权对外发货。本分支不包含买家资料、签发工具私钥、个人模型库或运行时。

## 维护者构建

在已准备好 P1E 嵌入式 Python 和 E5 的 Windows x64 工作区执行。两个命令的输出目录均须无同名旧产物。

~~~powershell
python -B scripts/build_release.py --platform win-x64 --strict --lang zh --zip --output $Output
python -B scripts/build_release.py --platform win-x64 --strict --lang zh --zip --output $Output --local-ai $VerifiedCPU
~~~

第二个命令只从独立目录复制 [固定文件清单](../../app/core/offline_payload.json) 中的资源，保留相对层级。目录下有 runner/ollama.exe、runner/lib/ollama 和 models。每个复制件按大小及 SHA256 验证。构建不联网，未传入资源目录时即为轻量版。离线版 ZIP64 内模型不再次压缩，安装先深校验介质，再复核暂存副本，最后切换应用。正式批准前不可改用浮动 latest 标签。

## 用户体验与边界

1. 先完整解压到 NTFS 或 exFAT，双击 installer/install.bat。首次建议 SSD、16 GB 内存、同盘预留至少 16 GB。数值是验收建议，尚未确定最低规格。
2. 问答页分别提示授权、检索和生成状态。默认设置下完整包在后台加载内置 Qwen，真实生成检查通过才显示就绪。准备中仍可保存和搜原文。激活后方可问答。首次启动无需安装 Python、系统 Ollama 或下载模型。
3. 已选模型、自定义地址、关闭自启动、非默认向量源或已填云端密钥的用户保留现有服务。要改用随包服务，选“仅用内置 Qwen（离线）”并保存。需要纯本地处理时同时检查向量源为本地 E5。外部服务、主动网页抓取等功能应单独核对。
4. 本地进程绑定随机回环端口，检查服务版本和模型清单摘要，关闭云模型并禁用 GPU 路径。运行目录相对引用模型，临时用户目录建在程序资源目录内。Windows 作业对象随主进程退出释放子进程。服务无单独的本机客户端鉴权，勿在不信任的共享账户上使用。正常退出等待资源释放再拔盘。异常断电后可能留下临时目录。启动只复核小文件和大文件长度，更换介质或怀疑损坏时须重新深校验。
5. 同目录升级前请先导出资料并退出，另存完整资料库、旧安装介质和配置。安装器只在本机旧程序存在时保留原 config.ini，切勿将它发给他人。授权独立保存在原用户状态目录。安装失败会尝试恢复旧程序。若要降回 P1E，安装原轻量版到另一目录，复制升级前的备份并在副本上核对原件、引用和授权，勿让两版同时打开同一个库。卸载选保留资料。配置可能含密钥，应只在原设备上恢复。
6. 模型加载失败先关闭大内存程序并重试，校验失败使用完整介质重装。选择“纯离线，不调用 AI”保存后可释放内置服务，资料检索继续可用。

## 许可核对

- [Qwen2.5-7B-Instruct](https://huggingface.co/Qwen/Qwen2.5-7B-Instruct/blob/main/LICENSE) 采用 [Apache 2.0](https://www.apache.org/licenses/LICENSE-2.0)。允许商用和按条件再分发。保留许可全文、适用的版权与归属声明、上游 NOTICE（如有），修改文件须标明变更。不得暗示背书或获得商标权。此次沿用 [Ollama 量化模型](https://ollama.com/library/qwen2.5:7b-instruct) 的原始文件，未自行修改权重。仅适用于清单内版本，不外推到其余 Qwen。
- [Ollama 0.30.6](https://github.com/ollama/ollama/releases/tag/v0.30.6) 的 [MIT](https://github.com/ollama/ollama/blob/v0.30.6/LICENSE) 要求保留版权及许可声明。仅复制 CPU 命令行程序及动态库，不含桌面程序、显卡后端、驱动或本机账号。按 [官方说明](https://docs.ollama.com/faq) 设置 OLLAMA_NO_CLOUD=1。这项设置不能替代物理断网实测。
- [llama.cpp b9509](https://github.com/ggml-org/llama.cpp/blob/b9509/LICENSE)、[LLVM](https://llvm.org/LICENSE.txt)、[winpthreads](https://github.com/mingw-w64/mingw-w64/blob/master/mingw-w64-libraries/winpthreads/COPYING)、Go 和第三方模块的许可文本汇入 [第三方声明](../../vendor/licenses/local-ai-THIRD-PARTY.txt)，构建时同时写入介质 LICENSES 与安装后 resources/local-ai。原有 E5 和 Python 组件仍单独保留其许可。
- 命令行程序构建信息对应 Ollama 发布修订 87cff95af86a1d8be1d81ce75fafc9bb4e67d002。按内嵌 Go 模块版本和 h1 摘要逐项核对 70 个模块，69 个带许可文件。go-localereader v0.0.1 的 [版本说明](https://github.com/mattn/go-localereader/tree/v0.0.1) 指明 MIT，另附上游后续许可文本。部分本机 DLL 没有精确编译版本，所附 LLVM 等文本按上游项目归集，尚缺完整二进制构建来源映射与最终法务签核。文件哈希只证明与冻结的本机资源一致。正式发货前须复核该范围与所有随包声明。

## 模型选型

本轮优先固定已验证的 7.6B Q4_K_M。官方 [Qwen3.6](https://ollama.com/library/qwen3.6) 所列本地包约 18 至 23 GB，超出本次 16 GB 机器的舒适范围。较新的 [Qwen3.5 4B](https://ollama.com/library/qwen3.5) 约 3.3 至 4.0 GB，可作为下轮低内存对照。本轮没有下载、替换或推断其准确率。切换前应按相同题库、相同 CPU、同等上下文、实际首字及峰值内存做对照，并独立核许可。保留当前 CPU 包作回退。

## 复验

使用嵌入式 Python 执行 tests/test_suite.py、tests/test_p1f.py 的 unittest 套件和其余独立回归。同目录 Node 测试启用 --unhandled-rejections=strict 并等待自然退出。固定题按 P1D 手册录入，每题新会话，采集每次响应及可回查证据。另用 tests/fixtures/p1e 和 tests/fixtures/p1f 里的独立留出题，跨主题题另建资料库。勿把脚本回环、浏览器比例模拟或本机 CPU 模式当作换电脑、物理断网和无显卡机器实测。
