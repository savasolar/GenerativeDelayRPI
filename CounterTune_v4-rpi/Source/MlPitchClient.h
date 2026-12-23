#pragma once

#include <array>
#include <atomic>
#include <cstdint>
#include <thread>
#include <vector>

// Link to the guitar-ml note service (ml_service/countertune_ml_service.py).
//
// Same idea as PedalboardControls: a background thread does all the slow work.
//
// Audio thread (real-time) only ever does two things here, both lock-free:
//   pushInput()  copy the dry input into a ring buffer (no locks, no allocation)
//   readResult() copy the newest note list, if a new one arrived (no locks, no waiting)
// Background thread: connects to the service's socket, sends the newest 2.0 s of
// input whenever the service asks, and receives the notes it heard.
//
// If the service is not running or crashes, the thread just retries every second,
// isOnline() is false, and the pedal works exactly as it did without it.
class MlPitchClient
{
public:
    // One guitar-ml result. Times are in samples since the last reset(), the same
    // clock as cPdct::getCurrentTime() * sample rate.
    struct Result
    {
        uint64_t seq = 0;               // counts up by one per result
        int64_t verdictUpTo = 0;        // the service has analyzed the audio up to this sample (for logs/checks)
        int64_t windowEnd = 0;          // end of the 2.0 s window it analyzed
        std::array<int64_t, 128> lastHeard{}; // per MIDI note: last sample it was heard, or -1
        std::array<uint8_t, 128> sounding{};  // per MIDI note: 1 if still sounding at the window end
    };

    // What the pool currently holds, by source (for the debug log only).
    struct PoolView
    {
        uint64_t seq = 0;
        std::array<uint8_t, 128> source{}; // 0 = not in pool, 1 = guitar-ml, 2 = cPdct (guitar-ml has no notes), 3 = cPdct (guitar-ml offline)
    };

    MlPitchClient();
    ~MlPitchClient() { stop(); }

    void start();
    void stop();

    // Not real-time. Call from prepareToPlay() while the audio is stopped.
    void reset(double sampleRate);

    // Audio thread. n samples of dry mono input.
    void pushInput(const float* samples, int n) noexcept;

    // Audio thread. Copies the newest result into out and returns true if it is newer
    // than lastSeq and belongs to the current audio stream. Never blocks.
    bool readResult(uint64_t lastSeq, Result& out) const noexcept;

    // Audio thread. True while connected to the service.
    bool isOnline() const noexcept { return online_.load(std::memory_order_acquire); }

    // Audio thread. Publishes the pool's sources for the debug log. Never blocks.
    void publishPool(const std::array<uint8_t, 128>& source) noexcept;

private:
    void threadMain();
    bool serveConnection(int fd);
    bool sendAudio(int fd, float seconds);
    void storeResult(int64_t generation, int64_t verdictUpTo, int64_t windowEnd, const std::vector<int32_t>& midi,
                     const std::vector<int32_t>& sounding, const std::vector<int64_t>& lastHeard);
    void logPoolIfChanged();

    static constexpr int kRingSize = 1 << 18; // 262144 samples = 5.9 s at 44.1 kHz
    std::vector<float> ring_;                 // allocated once, in the constructor
    std::atomic<int64_t> written_{0};         // samples pushed since reset()
    std::atomic<int64_t> generation_{0};      // bumped by reset(): old results are thrown away
    std::atomic<double> sampleRate_{44100.0};

    // Newest result, published with a sequence lock: the writer makes seq odd while writing.
    // The audio thread retries on the next block if it catches a write in progress.
    std::atomic<uint64_t> resSeq_{0};
    std::atomic<int64_t> resGeneration_{-1};
    std::atomic<int64_t> resVerdict_{0};
    std::atomic<int64_t> resWindowEnd_{0};
    std::array<std::atomic<int64_t>, 128> resLastHeard_;
    std::array<std::atomic<uint8_t>, 128> resSounding_;
    uint64_t resCount_ = 0;

    // Pool view for the debug log, same sequence lock.
    std::atomic<uint64_t> poolSeq_{0};
    std::array<std::atomic<uint8_t>, 128> poolSource_;
    std::array<uint8_t, 128> lastLoggedPool_{};

    std::atomic<bool> online_{false};
    std::atomic<bool> running_{false};
    std::thread worker_;
    bool debug_ = false;
    std::vector<float> sendBuf_;
};