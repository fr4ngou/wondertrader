"""独立生产者和消费者进程比较槽数与唤醒方式。数据、IPC、校验均为测试专用。"""
import ctypes
import json
import math
import multiprocessing as mp
import struct
import time
import zlib

# Windows Python 3.10 的 monotonic 可能只有系统时钟粒度，短传输使用跨进程性能计数器。

def p95(values):
    return round(sorted(values)[math.ceil(.95*len(values))-1]/1e6,3)

def receive(mem, capacity, count, size, free, used, start, result, mode, checks):
    """信号量提供已写入/已释放槽数。消费时逐帧验证序号和有效载荷的 CRC。"""
    data = memoryview(mem).cast('B')
    stride = size+16
    start.set()
    durations=[]
    for expected in range(count):
        if mode == 'poll5':
            while not used.acquire(False):
                time.sleep(.005)
        else:
            if not used.acquire(timeout=5):
                raise TimeoutError('producer stalled')
        pos=(expected % capacity)*stride
        seq, offered = struct.unpack_from('<QQ',data,pos)
        if seq!=expected or zlib.crc32(data[pos+16:pos+stride]) != checks[seq%17]:
            raise RuntimeError('payload or sequence mismatch')
        durations.append(time.perf_counter_ns()-offered)
        free.release()
    result.send((p95(durations),len(durations)))
    result.close()

def measure(size, count, slots, mode):
    """从尝试取得空槽开始计时，包含生产者的背压等待。两进程共用单调时钟。"""
    ctx=mp.get_context('spawn')
    stride=size+16
    mem=ctx.RawArray(ctypes.c_ubyte, slots*stride)
    free,used=ctx.Semaphore(slots),ctx.Semaphore(0)
    ready=ctx.Event()
    r,w=ctx.Pipe(duplex=False)
    payloads=[bytes([i])*size for i in range(17)]
    checks=[zlib.crc32(buf) for buf in payloads]
    proc=ctx.Process(target=receive,args=(mem,slots,count,size,free,used,ready,w,mode,checks))
    proc.start()
    try:
        if not ready.wait(5): raise TimeoutError('startup')
        data=memoryview(mem).cast('B')
        blocked=[]
        begin=time.perf_counter_ns()
        for seq in range(count):
            stamp=time.perf_counter_ns()
            if not free.acquire(timeout=5):raise TimeoutError('consumer stalled')
            blocked.append(time.perf_counter_ns()-stamp)
            pos=(seq%slots)*stride
            struct.pack_into('<QQ',data,pos,seq,stamp)
            data[pos+16:pos+stride]=payloads[seq%17]
            used.release()
        if not r.poll(5):raise TimeoutError('missing receipt')
        latency,n=r.recv()
        duration=(time.perf_counter_ns()-begin)/1e9
        proc.join(5)
        if proc.exitcode!=0 or n!=count:raise RuntimeError('incomplete test')
        print(json.dumps(dict(bytes=size,slots=slots,wake=mode,frames=n,MBps=round(n*size/duration/1e6,2),
                              frames_per_second=round(n/duration),producer_wait_p95_ms=p95(blocked),frame_p95_ms=latency)),flush=True)
    finally:
        if proc.is_alive(): proc.terminate();proc.join()
        r.close()
        w.close()
if __name__=='__main__':
    for size,count in [(4096,512),(65536,512),(2097152,128)]:
        for mode in ['poll5','signal']:
            for slots in [1,8]: measure(size,count,slots,mode)
