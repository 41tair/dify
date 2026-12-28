# Dify Desktop · Linux 技术验证

Desktop 保存 Studio 发送的已发布工作流。用户点「运行工作流」后，Graphon 在本机调度节点。接收 App 不触发运行。

## 先在本地试用

在仓库根目录运行，使用 uv 和 Python 3.12 或 3.13。首次运行需要下载依赖。

```sh
uv run --project dify-desktop dify-desktop/main.py --demo
```

离线模式包含 18 个可运行的示例，退出后自动清理。单击「文本归档」，修改标题，再点「运行工作流」。示例读取临时目录中的 `input.txt`，用模板添加标题，写入 `output.md`。点击运行窗口中的目录可以修改或撤销授权。

## 输入与结果

左侧填写参数。参数较多时用左右箭头翻页，翻页会保留已填内容。运行时如果发现漏填或格式错误，表单会跳到对应字段。

右侧在运行时显示执行过程，完成后切回结果。正文支持 Markdown 标题和列表，多字段结果分段显示。点「复制」可复制正文并保留 Markdown 标记。工作流直接输出本地文件写入节点的单个路径时，底部会显示文件名，可单独复制相对于授权目录的路径。

点「执行过程」查看节点顺序。右上角的时钟可以查看历史结果和执行过程，较长的历史记录只保留预览。

## 整理应用

- 点搜索框或按 `Ctrl+K`，输入应用名或分类名，按回车打开第一个结果。按 `Esc` 清空搜索或返回全部应用。滚轮、触控板和 `PgUp` / `PgDn` 可以翻页。
- 点击分类栏左端的文件夹图标切换到文件夹视图。点分类名查看该分类下的应用。首次接收时，客户端根据应用名称和节点类型自动分类。
- 把图标拖到分类名可以移动应用。拖到另一个应用上可以将两者放入新分类。点击「+」也可以新建分类。右键分类名可重命名或删除，删除后应用移入「未分类」。
- 右键应用可以移动分类、更换图标、管理文件权限。右上角的时钟图标打开运行记录。

## 连接自己的 Dify

1. 在可信网络中启动包含本次更改的 API 和 Web。给 API 设置 `DESKTOP_WORKSPACE_ID` 为目标工作区 UUID，重启 API。留空时拒绝注册。API 需要 Redis 和支持 WebSocket 的启动方式，例如在仓库根目录执行 `uv run --project api python api/app.py`。反向代理需转发 `/socket.io/` 和 `/console/api/`。
2. 在仓库根目录执行以下命令，在「设备设置」填写 API 的根地址，例如 `http://127.0.0.1:5001`，点「连接并注册」。
3. 在 Studio 导入 [demo.yml](./demo.yml)，发布后打开「发布 → 发送到 Desktop」，选择当前主机名。发布新版本后重新发送即可更新。相同服务地址和 App ID 的应用会保留本地分类、自选图标、授权目录和读写权限。
4. 在本机新建一个测试目录，放入 UTF-8 的 `input.txt`。为收到的 App 选择该目录并打开读写权限，手动运行。检查生成的 `output.md` 和「运行记录」。

```sh
uv run --project dify-desktop dify-desktop/main.py
```

## 在 Studio 里运行 Test Run

单节点预览由 API 执行，完整 Test Run 由监听 `workflow_based_app_execution` 队列的 Celery Worker 执行。新增本地文件节点后，API 和所有监听该队列的 Worker 都要加载同一版代码。开发环境可在仓库根目录用 `./dev/start-worker` 启动 Worker。已有旧进程时先重启它，避免新旧进程交替领取任务。

如果单节点预览成功，完整运行却提示 `No class mapping found for node type: local-file`，请检查 Worker 是否已更新并重启。Studio 调试不需要连接 Desktop，读取使用预览文本，写入只返回路径。

## 验证混合执行

导入 [hybrid.yml](./hybrid.yml)。工作区需要安装官方 Maths 插件，配置 DeepSeek 的 `deepseek-v4-flash` 或在 LLM 节点换成可用的聊天模型，并能访问 Dify Sandbox。此示例会把输入文件的内容发给模型，请使用测试文本。

1. 在 Studio 使用默认算式 `6*7` 执行完整 Test Run。确认输出正文包含预览编号 `DEMO001` 和计算结果 `42`，文件路径为 `output.md`。发布并发送到 Desktop，确认只收到应用，没有产生运行记录。
2. 在新的授权目录中创建 `input.txt`，写入「本次验收编号是 FOX742。」。给应用开启读写权限，输入标题「桌面验收」，保留算式 `6*7`，点「运行工作流」。
3. Desktop 读取文件并填充提示词。Dify 调用 Maths 计算算式、调用模型提取编号，再在 Sandbox 运行 Python 整理结果。检查 Desktop 写出的 `output.md` 是否包含标题、`FOX742` 和 `42`。LLM 的 `reasoning_format` 设为 `separated`，Code 只使用正文。
4. 发布新版本并重新发送，确认应用只有一个图标，文件授权保持不变。手动改为只读并再次运行，流程应在保存步骤失败，原文件保持不变。更新后新增的节点也只能使用本机已授权的范围。

## 范围和限制

- 适用于可信的单工作区 Demo。任何能连到服务的设备均可用自报主机名注册。请确认接收方，勿暴露到公网。发送依赖 Studio 的发布和运行权限。设备无需输入令牌，每次分发自动签发仅用于该工作流版本的 24 小时凭据，过期后重新发送。
- 文件节点只读写授权目录内已有子目录中的 UTF-8 普通文件，单文件上限 4 MiB。使用相对路径，如 `reports/input.txt`。支持路径中使用 `{{#节点ID.变量名#}}`。读操作的 `output` 是文件内容，写操作覆盖目标并返回相对路径。Studio 仅返回预览文本或目标路径，不访问设备。
- 文件权限只约束本地文件节点。远程节点接收引用的数据，HTTP 节点使用桌面网络。普通模式在 `$XDG_DATA_HOME/dify-desktop/library.json`（默认 `~/.local/share/dify-desktop/library.json`）保存快照、凭据、目录授权和最近 50 次运行记录。文件权限为 0600，内容未加密。
- 使用 Graphon 0.10.0，桌面扩展位于 [runtime.py](./runtime.py)，无需修改或安装仓库外的 Graphon 副本。支持手动开始、文本、数字、布尔、下拉和 JSON 输入，基础控制流、模板及无认证 HTTP 请求。LLM 仅覆盖普通文本聊天提示词。Code、工具、问题分类、参数提取和经典知识检索通过 Dify 单节点运行。暂不支持文件上传、Agent、人工介入、触发器、环境密钥引用和完整对话上下文。

## 本地检查

```sh
QT_QPA_PLATFORM=offscreen uv run --project dify-desktop python -m unittest discover -s dify-desktop
uv run --project api pytest --no-cov api/tests/unit_tests/adapters/test_desktop_preview.py api/tests/unit_tests/adapters/test_desktop_workflow.py
```
