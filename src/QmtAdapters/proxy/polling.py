"""轮询工作线程独占的节拍；时间单位为秒。"""
import math


class AdaptivePoll:
    """配置周期是空闲上界；活跃后经过三次空读回到上界，满批让出通道后立即续取。"""
    def __init__(self, maximum_seconds):
        if type(maximum_seconds) not in (int, float) or not math.isfinite(maximum_seconds) or maximum_seconds <= 0:
            raise ValueError('poll interval must be finite and positive')
        self.maximum = maximum_seconds       # 空闲轮询的最长间隔。
        self.delay = self.maximum            # 最近的有界非零间隔，供下一次空读退避。

    def after(self, active, backlog=False):
        if active or backlog:
            self.delay = self.maximum / 8
        else:
            self.delay = min(self.maximum, self.delay * 2)
        return 0 if backlog else self.delay

    def reset(self):
        self.delay = self.maximum
        return self.delay
