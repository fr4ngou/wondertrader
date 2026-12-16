#pragma once

#include <grpcpp/client_context.h>
#include <chrono>
#include <condition_variable>
#include <mutex>
#include <thread>

namespace guanheng::qmt
{
// Watch RPC 的无进展期限从开流起计，每收到一个业务帧或心跳重新计时。
class StreamWatchdog
{
public:
    StreamWatchdog(grpc::ClientContext& context, std::chrono::milliseconds idle)
        : context_(context), idle_(idle), expires_(Clock::now() + idle), worker_([this] { wait(); }) {}
    ~StreamWatchdog()
    {
        {
            std::lock_guard<std::mutex> lock(mutex_);
            stopping_ = true;
            changed_.notify_all();
        }
        worker_.join();
    }
    void progress()
    {
        std::lock_guard<std::mutex> lock(mutex_);
        expires_ = Clock::now() + idle_;
        // 等待者在先前的期限醒来后，自行检查续期后的时间。
    }
private:
    using Clock = std::chrono::steady_clock;
    void wait()
    {
        std::unique_lock<std::mutex> lock(mutex_);
        while (!stopping_)
        {
            if (Clock::now() >= expires_)
            {
                context_.TryCancel();
                return;
            }
            auto deadline = expires_;
            changed_.wait_until(lock, deadline);
        }
    }
    grpc::ClientContext& context_;             // 比监控对象晚析构的单次流上下文。
    std::chrono::milliseconds idle_;           // 配置允许的最大无帧间隔。
    Clock::time_point expires_;                // 当前单调时钟截止。
    std::mutex mutex_;                         // 保护截止及停机状态。
    std::condition_variable changed_;          // 析构时提前唤醒等待者。
    bool stopping_ = false;                    // 本次流正在正常退出。
    std::thread worker_;                       // 同步 gRPC 读阻塞时仍能取消。
};
}
