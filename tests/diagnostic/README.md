# 测试诊断工具

本目录包含系统诊断和测试脚本。

## 运行环境

请先切换到项目根目录，并使用 `hongwai` conda 环境运行：

```bash
conda activate hongwai
cd D:\HongWai\hongwai
```

以下脚本支持直接路径运行；也可以使用模块方式，例如：

```bash
python -m tests.diagnostic.test_vad_local
```

依赖检查请优先使用项目脚本，而不是裸 `pip check`：

```bash
python scripts/check_deps.py
```

GPU 部署使用 `onnxruntime-gpu`。部分上游包的元数据只声明 `onnxruntime`，所以裸 `pip check` 可能报告 `requires onnxruntime`；只要 `check_deps.py` 和 `diagnose.py` 显示 `CUDAExecutionProvider` / `ONNX Runtime ... (CUDA)`，运行时就是正确的。不要为了消除该元数据噪音安装 CPU 版 `onnxruntime` 覆盖 GPU 包。

## 诊断脚本

### check_deps.py
检查 Python 包、ONNX Runtime Provider、模型文件和已知依赖元数据噪音。

```bash
python scripts/check_deps.py
```

### test_vp_load.py
测试声纹模型加载是否正常。

```bash
python tests/diagnostic/test_vp_load.py
```

### test_vp_detailed.py
详细测试声纹模型加载过程，显示调试信息。

```bash
python tests/diagnostic/test_vp_detailed.py
```

### test_vad_local.py
测试 Silero VAD 模型加载和功能。

```bash
python tests/diagnostic/test_vad_local.py
```

### test_offline_vad.py
测试离线 VAD 功能。

```bash
python tests/diagnostic/test_offline_vad.py
```

### test_timing.py
测试音频处理各阶段耗时。

```bash
python tests/diagnostic/test_timing.py
```

### test_voiceprint.py
测试声纹识别完整流程。

```bash
python tests/diagnostic/test_voiceprint.py
```

## 使用场景

### 启动问题诊断
如果服务器启动后模型未加载，运行：

```bash
python scripts/diagnose.py
```

### 性能分析
查看各组件耗时：

```bash
python tests/diagnostic/test_timing.py
```

### VAD 功能测试
验证静音检测：

```bash
python tests/diagnostic/test_vad_local.py
```

## 添加新测试

新建测试文件时，请遵循：
- 文件名：`test_<功能>.py`
- 包含清晰的使用说明
- 提供预期输出示例
- 处理异常情况
