#pragma once

#include <condition_variable>
#include <deque>
#include <functional>
#include <future>
#include <mutex>
#include <thread>

namespace guanheng::qmt
{
// WT 各线程调用及回报统一在此线程执行。WT 同步回调中重入查询时直接在属主运行。
class TradeOwner
{
public:
    TradeOwner() : thread_([this] { run(); }) {}
    ~TradeOwner() { stop(); }
    bool isCurrent() const { return current_ == this; }
    void stop()
    {
        {
            std::lock_guard<std::mutex> lock(mutex_);
            stopping_ = true;
            wake_.notify_all();
        }
        if (thread_.joinable() && std::this_thread::get_id() != thread_.get_id())
            thread_.join();
    }
    void post(std::function<void()> task)
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (stopping_) throw std::runtime_error("trader stopping");
        tasks_.emplace_back(std::move(task));
        wake_.notify_one();
    }

    template<class F> auto call(F action) -> decltype(action())
    {
        if (current_ == this) return action();
        auto task = std::make_shared<std::packaged_task<decltype(action())()>>(std::move(action));
        auto future = task->get_future();
        post([task] { (*task)(); });
        return future.get();
    }

private:
    void run()
    {
        current_ = this;
        for (;;)
        {
            std::function<void()> task;
            {
                std::unique_lock<std::mutex> lock(mutex_);
                wake_.wait(lock, [&] { return stopping_ || !tasks_.empty(); });
                if (tasks_.empty()) return;
                task = std::move(tasks_.front());
                tasks_.pop_front();
            }
            task();
        }
    }
    inline static thread_local TradeOwner* current_ = nullptr; // 识别同一实例 SPI 重入。
    std::mutex mutex_;                              // 保护队列和停机标记。
    std::condition_variable wake_;                  // 进队或退出时通知属主。
    std::deque<std::function<void()>> tasks_;       // 外层同步调用直到任务消耗。
    bool stopping_ = false;                         // 停止接受新任务。
    std::thread thread_;                            // 最后创建，确保其他成员先就绪。
};
}
