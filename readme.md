这个是一个agent os 演示， 基于早期的Linux版本，

在改Linux的早期版本之上，增加原生的模型调用能力，核心系统方法以mcp和skill的方式被调用，使系统具备初步的自推理能力。

安装和验证只依赖 Docker。需要先启动 Docker Desktop。构建使用本机已有的 Ubuntu 24.04 镜像，避免直接拉取 Docker Hub：

```bash
docker tag mcr.microsoft.com/devcontainers/base:ubuntu agentos-base:local
```

已经有别的 Ubuntu 24.04 镜像时，把上面的源镜像名换成它即可。

代码只在本机修改。宿主侧 Python、技能和启动脚本通过目录挂载进入容器；内核改完后执行 `docker compose build`，由容器里的交叉编译器生成镜像。验证一律在容器里跑：

```bash
docker compose build
docker compose run --rm verify
```

`verify` 退出码为 0 时，内核镜像、用户态启动、COM2 进程表和 `sys_agent_stat` 都已通过。推理回路单独跑：

```bash
docker compose --profile reason run --rm reason
```

没有模型密钥时，这一步按 `skills/diagnose-process/SKILL.md` 直接执行。DeepSeek agent 是另一条回路：系统提示里只放技能名称，正文由 `read_skill` 按需读取，然后循环调用 `list`、`spin`、`renice`、`signal`，直到模型不再要工具。

```bash
export DEEPSEEK_API_KEY=...
docker compose run --rm agent
```

模型调用经过同一个宿主服务：没有密钥就失败，结果按 `call_id` 缓存，密钥不会进入客机。agent 会话写在 `host/sessions/`，`--resume 名称` 从上次未完成的调用继续；客机重启后拒绝重放旧调用。`signal` 要等 COM2 上的 `CONFIRM`，`renice` 可以用 `UNDO` 恢复。

模型默认是 `deepseek-flash`。MCP 按操作系统领域分组：`os.process.*` 管进程，`os.memory.stat` 读空闲页和缓冲区，`os.fs.list` / `os.fs.read` 管文件，`os.app.list` / `os.app.install` 管 `/bin` 里的应用。安装会在 `/bin` 下新建标记文件，同名文件不会被覆盖。

```bash
docker compose --profile mcp run --rm -i mcp
```

系统按四层接在一起。内核提供进程、内存、文件和时钟里的串口轮询；资源层把这些和操作日志、模型、技能检索交给运行时；运行时注册工具并执行调用；应用层是客机里的 `agentos` 命令，MCP 是同一套内核资源的另一条入口。

对话终端是 Docker 的 UTF-8 终端，不再使用 VGA 画面，因此中文回答可以显示。先停掉后台客机：

```bash
docker compose stop guest
docker compose run --rm -it guest console
```

密钥用环境变量 `DEEPSEEK_API_KEY`。没有这个变量时，对话会读取 `~/.dsh/.credentials.yaml`。两处都没有时，终端会立刻说明缺少密钥。智能体通道在本机 `localhost:2202`。控制台输出在 guest 容器的 `/logs/com1.log`。看完后执行 `docker compose down`。