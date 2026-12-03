"""测试用被测进程：按参数制造内存 / FD / 线程增长，或保持平稳。"""
import os, sys, time, threading
mode = sys.argv[1] if len(sys.argv) > 1 else "flat"
hold, fds, ths = [], [], []
base = bytearray(8 * 1024 * 1024)  # 8MB 基线
for i in range(10**6):
    if mode == "leak":
        hold.append(bytearray(1024 * 1024))           # 每 0.2s +1MB
        if i % 2 == 0:
            fds.append(os.open(os.devnull, os.O_RDONLY))  # 每 0.4s +1 FD
        if i % 10 == 0:
            t = threading.Thread(target=time.sleep, args=(3600,), daemon=True); t.start(); ths.append(t)
    elif mode == "step":
        if i in (20, 21, 22):
            hold.append(bytearray(16 * 1024 * 1024))   # 一次性分配后平稳（缓存预热）
    time.sleep(0.2)
