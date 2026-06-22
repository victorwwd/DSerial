# DSerial - 串口监视器

一款轻量、高效的桌面串口调试工具，基于 Python + Tkinter 构建。支持多会话并行、关键字高亮/过滤、HEX 收发、定时发送、自动日志、GBK/UTF8编码等嵌入式开发常用功能。

[![Python](https://img.shields.io/badge/Python-3.10+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey.svg)](https://www.microsoft.com/windows)

---

## ✨ 功能特性

### 多会话管理
- **标签页式多会话**：每个标签页独立一个串口连接，互不干扰
- 点击 `+` 新建会话，右键/中键关闭，双击重命名
- 所有会话配置（端口、波特率、高亮规则、发送历史等）自动持久化到 JSON 配置文件

### 串口通信
- **完整串口参数**：波特率（1200~921600）、数据位、停止位、校验位自由配置
- **字符编码切换**：支持 UTF-8 / GBK，运行时可随时切换
- **HEX 模式**：发送和接收均支持十六进制格式，输入实时校验合法性
- **转义支持**：`\r\n` 自动转义为真实换行符
- **热插拔感知**：串口异常断开时自动检测并提示，不会卡死

### 智能断行
- **双重断行机制**：以 `\n` 为主断行符，辅以超时断行（100ms），解决无换行符的数据流
- **字节级拼接**：正确处理 GBK/UTF-8 多字节字符被驱动分包切断的情况

### 数据发送
- **单次发送**：Ctrl+Enter 快捷发送
- **定时循环发送**：设置间隔（ms）后自动循环发送
- **发送历史回溯**：Ctrl+↑/↓ 快速翻阅最近 20 条发送记录
- **快捷指令**：自定义一键发送按钮，支持 HEX 模式，横向滚动展示，右键编辑/删除

### 关键字高亮
- **内置规则**：自动高亮 `ERROR`（红）、`WARNING`（橙）、`OK`/`SUCCESS`（绿）、`DEBUG`（青）、`INFO`（蓝）等常见关键字
- **自定义规则**：支持 8 种颜色（红/黄/绿/蓝/青/橙/粉/紫），可增删、启停、全选/取消
- **优先级机制**：过滤关键字 > 用户自定义规则 > 内置规则，互不覆盖

### 实时过滤
- **表达式语法**：`&` 表示与，`|` 表示或，不区分大小写
  - 示例：`error&timeout | fail` → 同时包含 error 和 timeout，或包含 fail 的行
- 过滤关键字在日志中高亮显示（黄色背景）
- 不匹配的行自动隐藏，而非删除

### 查找
- **Ctrl+F** 打开查找对话框
- 支持上一个/下一个跳转、匹配计数、区分大小写选项

### 日志管理
- **自动保存**：连接时自动创建带毫秒时间戳的 `.log` 文件（`serial_logs/` 目录）
- **手动快照**：将当前窗口显示内容另存为文件
- 日志格式：`[HH:MM:SS.mmm] 数据内容`

### 界面体验
- **暗色日志窗口**：Consolas 等宽字体，深色背景（#1e1e1e），长时间查看不疲劳
- **自动滚动**：新数据自动滚到底部；鼠标上滚暂停，滚回底部自动恢复
- **收发字节统计**：状态栏实时显示 RX/TX 字节数（自动换算 KB/MB）
- **多显示器支持**：记住窗口位置和最大化状态，跨屏使用不丢失
- **显示行数熔断**：超过 10000 行自动裁剪最早的 10%，防止内存溢出

---

## 🚀 快速开始

### 环境要求

- Python 3.10+
- Windows 系统（使用了部分 Win32 API 实现多显示器检测）

### 安装依赖

```bash
pip install pyserial
```

### 运行

```bash
python serial_monitor.py
```

或使用无控制台窗口模式（推荐日常使用）：

```bash
pythonw start.pyw
```

---

## ⌨️ 快捷键

| 快捷键 | 功能 |
|---|---|
| `Ctrl + Enter` | 发送当前输入 |
| `Ctrl + ↑ / ↓` | 翻阅发送历史 |
| `Ctrl + F` | 打开查找对话框 |
| `Enter / Shift+Enter` | 查找下一个 / 上一个 |
| `Esc` | 关闭查找对话框 |
| 鼠标上滚 | 暂停自动滚动 |

---

## 📁 项目结构

```
串口工具/
├── serial_monitor.py            # 主程序（单文件，约 2000 行）
├── start.pyw                    # 无控制台启动器
├── pack.bat                     # .pyc 编译脚本
├── serial_monitor_config.json   # 运行时自动生成的配置文件
├── serial_logs/                 # 自动日志目录
└── serial_debug.log             # 诊断日志（默认关闭）
```

---

## ⚙️ 配置文件

`serial_monitor_config.json` 在退出时自动保存，包含：

- 窗口尺寸、位置、最大化状态
- 每个会话的串口参数（端口、波特率、数据位、停止位、校验位、编码）
- 发送历史（每会话最多 20 条）
- 自定义高亮规则
- 快捷指令列表
- 自动日志开关状态
- 活动标签页索引

---

## 🛠️ 技术架构

| 模块 | 说明 |
|---|---|
| `PacketAssembler` | 字节缓冲 + 双重断行（`\n` + 超时），线程安全 |
| `SerialSession` | 单个串口会话的完整 UI + 状态管理 |
| `SerialMonitorApp` | 主窗口，管理 Notebook 标签页和全局配置 |
| `SearchDialog` | 查找弹窗，基于 Tk Text 底层 search |
| `HighlightDialog` | 高亮规则编辑弹窗 |
| `QuickCommandDialog` | 快捷指令编辑弹窗 |
| `Logger` | 日志文件写入，支持快照导出 |

**线程模型**：后台守护线程负责串口读取 → `queue.Queue` → 主线程 20ms 轮询渲染，`RLock` 保护串口读写。

---

## 📄 License

[Apache-2.0 License](LICENSE)
