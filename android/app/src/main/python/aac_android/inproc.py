"""在本进程里跑 tool/ 的脚本，代替桌面版的子进程。

手机上没有可单独启动的 Python。桌面版一步一个子进程（干净的模块状态、自己的 stdout、sys.exit 当退出码），
这里逐条还原：
- 同一时刻只跑一个顶层脚本（可重入锁；脚本里再调脚本在同一线程里嵌套）；
- 顶层脚本开跑前清掉 tool/ 下已加载的模块，效果等同新进程；
- stdout / stderr 按线程分流（引擎不起线程），别的线程照旧写到原来的 stdout；
- 环境变量在脚本运行期间换成调用方给的那一份，结束后换回；
- SystemExit 的 code 就是退出码，未捕获的异常打印堆栈后记 1；
- 停止：向脚本线程投递 KeyboardInterrupt（下一条 Python 字节码生效，阻塞中的命令自带超时）；
- 引擎行在进界面的同时按行镜像一份到 logcat（`LOGCAT_TAG`），界面上看到的仍是原文。
"""
import ctypes
import io
import os
import queue
import runpy
import subprocess
import sys
import threading
import traceback

from . import view

EXECUTABLE = sys.executable or "python"     # 引擎拼 [sys.executable, 脚本, …]，adb.py 按它认出脚本调用
TOOL = ""                                    # setup() 时定下
LOGCAT_TAG = "AacEngine"                     # 引擎原文在 logcat 里的 tag，冒烟产物按它 grep（#1116）
WATCHDOG_INTERVAL = 60                       # 看门狗每 60 秒报一次；抽成常量，用例把它调小就能等到报告
WATCHDOG_FRAMES = 12                         # 报告里最多带 12 层栈；抽成常量，别让切片成为变异点
DEFAULT_TIMEOUT = 180                        # Runner.run 的默认步超时；抽成常量，别让默认值成为变异点
STOP_GRACE = 5                               # 打断后多等 5 秒再报超时；抽成常量，别让宽限成为变异点
_NO_FILE = ""                                # 模块没有 __file__ 时的占位：抽成常量，别跟可杀的 getattr 挤一行

_lock = threading.RLock()
_sinks = {}                                  # 线程 id → [(out, err)]（嵌套捕获时压栈）
_fallback = (sys.stdout, sys.stderr)         # setup() 时换成当时的输出（Chaquopy 接到 logcat 的那一对）
after_run = []                               # 每个顶层脚本结束后调用（机型脚本 / 客户端卸载资源用）

_UNSET = object()
_engine_log = _UNSET                         # 写一行 logcat 的函数；用时才取 Java 接口，电脑上没有


def _logger():
    """`android.util.Log.i`；电脑上没有 Chaquopy，返回 None（镜像随之关掉）。"""
    global _engine_log
    if _engine_log is _UNSET:
        try:
            from java import jclass
            _engine_log = jclass("android.util.Log").i
        except Exception:                    # 没有 java 模块，或取不到 android.util.Log
            _engine_log = None
    return _engine_log


class _Router(io.TextIOBase):
    def __init__(self, index):
        self.index = index

    def _target(self):
        stack = _sinks.get(threading.get_ident())
        return stack[-1][self.index] if stack else _fallback[self.index]

    def write(self, s):
        target = self._target()
        if target is None:
            return len(s)
        return target.write(s)

    def flush(self):
        target = self._target()
        if target is not None and hasattr(target, "flush"):
            target.flush()

    def writable(self):
        return True

    @property
    def encoding(self):
        return "utf-8"


def setup(tool_dir):
    global TOOL
    TOOL = os.path.abspath(tool_dir)
    if TOOL not in sys.path:
        sys.path.insert(0, TOOL)
    global _fallback
    if not isinstance(sys.stdout, _Router):
        _fallback = (sys.stdout, sys.stderr)
        sys.stdout, sys.stderr = _Router(0), _Router(1)


def _purge():
    prefix = TOOL + os.sep
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None) or _NO_FILE
        if f.startswith(prefix):
            del sys.modules[name]


def _script_path(arg):
    if os.path.isabs(arg):
        return arg
    return os.path.join(TOOL, arg)


def _exec(argv):
    """在当前线程跑一个脚本，返回退出码。argv[0] 是脚本路径（或 --cli 脚本名）。"""
    if argv and argv[0] == "--cli":
        argv = argv[1:]
    path = _script_path(argv[0])
    saved_argv = sys.argv
    sys.argv = [path, *argv[1:]]
    try:
        runpy.run_path(path, run_name="__main__")
        return 0
    except SystemExit as e:
        if e.code is None:
            return 0
        if isinstance(e.code, int):
            return e.code
        print(e.code, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已停止", file=sys.stderr)
        return -15
    except BaseException:
        traceback.print_exc()
        return 1
    finally:
        sys.argv = saved_argv


def _push(out, err):
    _sinks.setdefault(threading.get_ident(), []).append((out, err))


def _pop():
    stack = _sinks.get(threading.get_ident())
    if stack:
        stack.pop()
    if not stack:
        _sinks.pop(threading.get_ident(), None)


def call(argv, capture=False):
    """脚本里再调脚本（run.py 的 py() / scan）：同一线程嵌套，输出照旧或单独收集。
    返回 (退出码, stdout, stderr)；不捕获时后两项为空串。"""
    with _lock:
        if not capture:
            return _exec(list(argv)), "", ""
        out, err = io.StringIO(), io.StringIO()
        _push(out, err)
        try:
            rc = _exec(list(argv))
        finally:
            _pop()
        return rc, out.getvalue(), err.getvalue()


def _watchdog(ident, name, done):
    """脚本跑了 60 秒还没完：每 60 秒把它卡在哪一行写进 logcat（只进系统日志，不进界面和上报）。"""
    while not done.wait(WATCHDOG_INTERVAL):
        frame = sys._current_frames().get(ident)
        if frame is not None:
            print(f"[watchdog] {name} 仍在运行：\n" + "".join(traceback.format_stack(frame)[-WATCHDOG_FRAMES:]),
                  file=_fallback[1], flush=True)


def _start_watchdog(argv, done):
    """起看门狗线程并返回它：名字按脚本前 4 个参数拼，守护线程不拖住解释器退出。"""
    thread = threading.Thread(target=_watchdog,
                              args=(threading.get_ident(), " ".join(map(str, argv[:4])), done),
                              daemon=True)
    thread.start()
    return thread


def top(argv, env, out, err):
    """顶层脚本：清模块、换环境变量、跑完换回。out / err 是可写对象。"""
    done = threading.Event()
    _start_watchdog(argv, done)
    try:
        return _top(argv, env, out, err)
    finally:
        done.set()


def _top(argv, env, out, err):
    with _lock:
        _purge()
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(env)
        # Proc 把同一个 sink 当 out 与 err：共用一个镜像，logcat 的行边界才与界面队列一致
        same = _Mirror(out)
        mirror = (same, same) if err is out else (same, _Mirror(err))
        _push(*mirror)
        try:
            return _exec(list(argv))
        finally:
            _pop()
            for fn in after_run:
                try:
                    fn()
                except Exception:
                    traceback.print_exc(file=_fallback[1])
            os.environ.clear()
            os.environ.update(saved)
            for m in mirror:                 # 收尾都做完了才碰镜像：它抛什么都不能挡住还原
                m.close()


class _Mirror:
    """把引擎行按行镜像一份到 logcat，原文照旧交给内层 sink。

    旁路：写 logcat 失败只是这一行没镜像，不影响内层 sink 的内容与顺序，也不改任何判定。
    先转交内层再切行：停止时 `interrupt()` 投的那一下可能落在写 logcat 的那次调用里，已经交出去的
    这一块不能因为镜像而丢。机器行（`view.machine_prefix()`，定义在 `tool/summary.py`）不镜像——
    它们本来就不进界面。

    不设行数上限：这里不攒整轮输出，只留没有换行的半行，所以只影响 logcat 环形缓冲里更早的行。
    `android/smoke.py` 的 `crashes()` 读的是启动前后那份新建的 dump（`launch()` 先 `logcat -c`），
    执行段的镜像碰不到它判 FATAL 要看的行。
    """

    def __init__(self, inner):
        self.inner, self.buf, self.off = inner, "", False
        self.machine = view.machine_prefix()   # 前缀只在构造时取一次（#1189）

    def write(self, s):
        rc = self.inner.write(s)
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self._emit(line)
        return rc

    def flush(self):
        return self.inner.flush()

    def close(self):
        """内层 sink 收尾前把最后一段没有换行的字也镜像出去。"""
        if self.buf:
            self._emit(self.buf)
            self.buf = ""

    def _emit(self, text):
        if self.off or text.startswith(self.machine):
            return
        log = _logger()
        if log is None:
            self.off = True                  # 电脑上没有 logcat：不必每行再试一次
            return
        try:
            log(LOGCAT_TAG, text)
        except Exception:                    # 镜像只是旁路，写不进去就算了
            pass


class _LineSink:
    """spawn 的 stdout：写进来的文本按行放进队列，供 `for line in proc.stdout` 读。"""

    def __init__(self, q):
        self.q, self.buf = q, ""

    def write(self, s):
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self.q.put(line + "\n")
        return len(s)

    def flush(self):
        pass

    def close(self):
        if self.buf:
            self.q.put(self.buf)
            self.buf = ""


class Proc:
    """subprocess.Popen 的替身：Dispatcher 只用 stdout 迭代、wait()、terminate()。"""
    _END = object()

    def __init__(self, argv, env):
        self.q = queue.Queue()
        self.returncode = None
        sink = _LineSink(self.q)

        def work():
            try:
                self.returncode = top(argv, env, sink, sink)
            finally:
                sink.close()
                self.q.put(self._END)

        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()
        self.stdout = iter(self._lines())

    def _lines(self):
        while True:
            line = self.q.get()
            if line is self._END:
                return
            yield line

    def wait(self, timeout=None):
        self.thread.join(timeout)
        return self.returncode

    def poll(self):
        if self.thread.is_alive():
            return None
        return self.returncode

    def terminate(self):
        interrupt(self.thread)

    kill = terminate


_set_async_exc = ctypes.pythonapi.PyThreadState_SetAsyncExc
_set_async_exc.argtypes = (ctypes.c_ulong, ctypes.py_object)
_set_async_exc.restype = ctypes.c_int


def interrupt(thread):
    """让线程在下一条字节码上抛 KeyboardInterrupt（脚本里会落进 _exec 的收容，返回 -15）。"""
    if thread.is_alive():
        _set_async_exc(thread.ident, KeyboardInterrupt)


class Runner:
    """gui/app.py 的 Runner 接口（Api(runner=…) 注入）：run 收集输出，spawn 返回 Proc。"""

    def __init__(self, env_for):
        self.env_for = env_for

    def run(self, script, *args, timeout=DEFAULT_TIMEOUT):
        """与桌面版一样按步计时：超时先打断脚本（与「停止」同一机制），再抛 TimeoutExpired。
        打断只在下一条字节码生效，卡在 Java 调用里的脚本要等它返回，因此多等 5 秒再报。"""
        out, err = io.StringIO(), io.StringIO()
        rc = []
        t = threading.Thread(target=lambda: rc.append(top([script, *args], self.env_for(), out, err)),
                             daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            interrupt(t)
            t.join(STOP_GRACE)
            raise subprocess.TimeoutExpired(script, timeout, output=out.getvalue(), stderr=err.getvalue())
        return out.getvalue(), err.getvalue(), rc[0]

    def spawn(self, script, *args, env_extra=None):
        return Proc([script, *args], dict(self.env_for(), **(env_extra or {})))
