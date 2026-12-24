# 专项执行会话

- [ScriptTypeDecl](../../../../app/plugin/base/script.py) 只需声明正常执行模式。非主桌面由宿主检查自动代理、插件状态和客户端绑定。专项复用同一业务执行流程。
- 普通托管启动读取 `execution_session.target`，队列项的 `Info.ExecutionSession` 为 `inherit` 时继承托管默认值，否则使用该项指定的会话。临时启动选择只作用于本轮。`DesktopSession.Targets` 和队列级 `Info.ExecutionSession` 用于旧配置迁移。`DesktopSession.StartOnOpen` 记录打开分身时一并启动的项目。见 [任务受理](../../../../app/core/task_manager.py)。
- 共享安装目录需要分配槽位时，用 `shared_slots(script, selected)` 在主进程按所选账号 UID 集合计算占用，只传递槽号。所有桌面共用可选的自动代理准备钩子 `prepare_auto_proxy(task, script)`。主进程持托管锁完成准备，失败或取消时不得继续派发子执行器。见 [托管展开](../../../../app/task/script_expander.py)。
- 非主会话由宿主编排子执行器。使用 SDK 的 `ProcessRunner` / `ProcessManager` 启动并标记进程归属，在收尾等待终止。分身与主会话可能共享安装目录和原生配置，复用互斥与恢复逻辑。
- 复用 `tests/core/test_execution_session.py`、`tests/core/test_task_tree_dispatch.py` 和 `tests/platform/test_desktop_session_process_scope.py`。实机检查进程会话 ID，以及停止后本任务进程退出且主会话同名进程仍在。
