#include "MlPitchClient.h"

#include "CtLog.h"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <cstring>

#if defined(__linux__)
#include <cerrno>
#include <poll.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#endif

namespace
{
constexpr const char* kDefaultSocket = "/run/countertune-ml/ml.sock";
constexpr uint32_t kMagic = 0x4C4D5443; // "CTML"
constexpr uint32_t kReqAudio = 1, kResult = 2, kAudio = 3;
constexpr int kSilenceTimeoutMs = 15000; // no message for 15 s = service is stuck: reconnect
constexpr uint32_t kMaxPayload = 1u << 20;

template <typename T> void put(std::vector<char>& b, const T& v)
{
    const char* p = reinterpret_cast<const char*>(&v);
    b.insert(b.end(), p, p + sizeof(T));
}
template <typename T> T get(const char* p) { T v; std::memcpy(&v, p, sizeof(T)); return v; }

juce::String noteList(const std::array<uint8_t, 128>& src, uint8_t which)
{
    juce::String s;
    for (int n = 0; n < 128; ++n)
        if (src[(size_t) n] == which)
            s << (s.isEmpty() ? "" : " ") << n;
    return s.isEmpty() ? juce::String("-") : s;
}
} // namespace

MlPitchClient::MlPitchClient()
    : ring_((size_t) kRingSize, 0.0f)
{
    for (auto& a : resLastHeard_) a.store(-1, std::memory_order_relaxed);
    for (auto& a : resSounding_) a.store(0, std::memory_order_relaxed);
    for (auto& a : poolSource_) a.store(0, std::memory_order_relaxed);
}

void MlPitchClient::start()
{
#if defined(__linux__)
    stop();
    const char* dbg = std::getenv("COUNTERTUNE_ML_DEBUG");
    debug_ = dbg != nullptr && std::atoi(dbg) != 0;
    running_.store(true);
    worker_ = std::thread([this] { threadMain(); });
#endif
}

void MlPitchClient::stop()
{
    running_.store(false);
    if (worker_.joinable())
        worker_.join();
    online_.store(false);
}

void MlPitchClient::reset(double sampleRate)
{
    // The audio is stopped while this runs. The background thread may be copying audio
    // right now; the generation number tells it (and the service) to throw that copy away.
    generation_.fetch_add(1, std::memory_order_acq_rel);
    sampleRate_.store(sampleRate > 0.0 ? sampleRate : 44100.0, std::memory_order_release);
    written_.store(0, std::memory_order_release);
}

void MlPitchClient::pushInput(const float* samples, int n) noexcept
{
    if (samples == nullptr || n <= 0)
        return;
    const int64_t w = written_.load(std::memory_order_relaxed);
    const int pos = (int) (w & (kRingSize - 1));
    const int first = std::min(n, kRingSize - pos);
    std::memcpy(ring_.data() + pos, samples, (size_t) first * sizeof(float));
    if (n > first)
        std::memcpy(ring_.data(), samples + first, (size_t) (n - first) * sizeof(float));
    written_.store(w + n, std::memory_order_release);
}

bool MlPitchClient::readResult(uint64_t lastSeq, Result& out) const noexcept
{
    const uint64_t s1 = resSeq_.load(std::memory_order_acquire);
    if ((s1 & 1u) != 0 || s1 == lastSeq)
        return false;
    const int64_t gen = resGeneration_.load(std::memory_order_relaxed);
    out.verdictUpTo = resVerdict_.load(std::memory_order_relaxed);
    out.windowEnd = resWindowEnd_.load(std::memory_order_relaxed);
    for (size_t n = 0; n < 128; ++n)
    {
        out.lastHeard[n] = resLastHeard_[n].load(std::memory_order_relaxed);
        out.sounding[n] = resSounding_[n].load(std::memory_order_relaxed);
    }
    std::atomic_thread_fence(std::memory_order_acquire);
    if (resSeq_.load(std::memory_order_relaxed) != s1)
        return false; // caught it mid-write; the next block will get it
    if (gen != generation_.load(std::memory_order_acquire))
        return false; // from before the last audio restart
    out.seq = s1;
    return true;
}

void MlPitchClient::publishPool(const std::array<uint8_t, 128>& source) noexcept
{
    const uint64_t s = poolSeq_.load(std::memory_order_relaxed);
    poolSeq_.store(s + 1, std::memory_order_relaxed);
    std::atomic_thread_fence(std::memory_order_release);
    for (size_t n = 0; n < 128; ++n)
        poolSource_[n].store(source[n], std::memory_order_relaxed);
    poolSeq_.store(s + 2, std::memory_order_release);
}

void MlPitchClient::storeResult(int64_t generation, int64_t verdictUpTo, int64_t windowEnd, const std::vector<int32_t>& midi,
                                const std::vector<int32_t>& sounding, const std::vector<int64_t>& lastHeard)
{
    const uint64_t s = resSeq_.load(std::memory_order_relaxed);
    resSeq_.store(s + 1, std::memory_order_relaxed);
    std::atomic_thread_fence(std::memory_order_release);
    for (size_t n = 0; n < 128; ++n)
    {
        resLastHeard_[n].store(-1, std::memory_order_relaxed);
        resSounding_[n].store(0, std::memory_order_relaxed);
    }
    for (size_t i = 0; i < midi.size(); ++i)
    {
        if (midi[i] < 0 || midi[i] > 127)
            continue;
        resLastHeard_[(size_t) midi[i]].store(lastHeard[i], std::memory_order_relaxed);
        resSounding_[(size_t) midi[i]].store(sounding[i] != 0 ? 1 : 0, std::memory_order_relaxed);
    }
    resGeneration_.store(generation, std::memory_order_relaxed);
    resVerdict_.store(verdictUpTo, std::memory_order_relaxed);
    resWindowEnd_.store(windowEnd, std::memory_order_relaxed);
    resSeq_.store(s + 2, std::memory_order_release);
}

void MlPitchClient::logPoolIfChanged()
{
    const uint64_t s1 = poolSeq_.load(std::memory_order_acquire);
    if ((s1 & 1u) != 0)
        return;
    std::array<uint8_t, 128> now{};
    for (size_t n = 0; n < 128; ++n)
        now[n] = poolSource_[n].load(std::memory_order_relaxed);
    std::atomic_thread_fence(std::memory_order_acquire);
    if (poolSeq_.load(std::memory_order_relaxed) != s1 || now == lastLoggedPool_)
        return;
    lastLoggedPool_ = now;
    CT_LOG ("ML pool: cPdct(octave from guitar-ml) [" << noteList(now, 1) << "]  cPdct(guitar-ml has no notes) [" << noteList(now, 2)
            << "]  cPdct-only(ML offline) [" << noteList(now, 3) << "]");
}

#if defined(__linux__)
namespace
{
bool sendAll(int fd, const char* p, size_t n)
{
    while (n > 0)
    {
        const ssize_t k = ::send(fd, p, n, MSG_NOSIGNAL); // never SIGPIPE if the service died
        if (k < 0 && errno == EINTR)
            continue;
        if (k <= 0)
            return false;
        p += k;
        n -= (size_t) k;
    }
    return true;
}

bool recvAll(int fd, char* p, size_t n)
{
    while (n > 0)
    {
        const ssize_t k = ::recv(fd, p, n, 0);
        if (k < 0 && errno == EINTR)
            continue;
        if (k <= 0)
            return false; // closed, error or 5 s timeout (SO_RCVTIMEO)
        p += k;
        n -= (size_t) k;
    }
    return true;
}
} // namespace

void MlPitchClient::threadMain()
{
    const char* env = std::getenv("COUNTERTUNE_ML_SOCKET");
    const std::string path = (env != nullptr && *env != 0) ? env : kDefaultSocket;
    bool saidWaiting = false;

    while (running_.load())
    {
        const int fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        std::strncpy(addr.sun_path, path.c_str(), sizeof(addr.sun_path) - 1);
        if (fd < 0 || ::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0)
        {
            if (fd >= 0)
                ::close(fd);
            if (!saidWaiting)
                CT_LOG ("ML: guitar-ml service not running (" << juce::String(path)
                        << "). Using dywapitch + cPdct only. Retrying every second.");
            saidWaiting = true;
            for (int i = 0; i < 10 && running_.load(); ++i)
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
            continue;
        }
        saidWaiting = false;

        timeval tv{ 5, 0 };
        ::setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        ::setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
        CT_LOG ("ML: connected to guitar-ml service");
        online_.store(true, std::memory_order_release);
        serveConnection(fd);
        online_.store(false, std::memory_order_release);
        ::close(fd);
        CT_LOG ("ML: guitar-ml service disconnected. Using dywapitch + cPdct only until it is back.");
    }
}

bool MlPitchClient::serveConnection(int fd)
{
    int quietMs = 0;
    std::vector<char> body;
    std::vector<int32_t> midi, sounding;
    std::vector<int64_t> lastHeard;

    while (running_.load())
    {
        if (debug_)
            logPoolIfChanged();

        pollfd pfd{ fd, POLLIN, 0 };
        const int pr = ::poll(&pfd, 1, 100);
        if (pr < 0 && errno == EINTR)
            continue;
        if (pr < 0 || ((pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) != 0 && (pfd.revents & POLLIN) == 0))
            return false;
        if (pr == 0)
        {
            quietMs += 100;
            if (quietMs >= kSilenceTimeoutMs)
            {
                CT_LOG ("ML: no message from the service for " << kSilenceTimeoutMs / 1000 << " s");
                return false;
            }
            continue;
        }
        quietMs = 0;

        char hdr[12];
        if (!recvAll(fd, hdr, sizeof(hdr)))
            return false;
        const uint32_t magic = get<uint32_t>(hdr), type = get<uint32_t>(hdr + 4), size = get<uint32_t>(hdr + 8);
        if (magic != kMagic || size > kMaxPayload)
            return false;
        body.resize(size);
        if (size > 0 && !recvAll(fd, body.data(), size))
            return false;

        if (type == kReqAudio && size >= 4)
        {
            if (!sendAudio(fd, get<float>(body.data())))
                return false;
        }
        else if (type == kResult && size >= 36)
        {
            const int64_t gen = get<int64_t>(body.data());
            const int64_t windowEnd = get<int64_t>(body.data() + 8);
            const int64_t verdict = get<int64_t>(body.data() + 16);
            const float inferMs = get<float>(body.data() + 24);
            const uint32_t count = get<uint32_t>(body.data() + 32);
            if (count > 128 || size < 36 + count * 16)
                return false;
            midi.resize(count);
            sounding.resize(count);
            lastHeard.resize(count);
            for (uint32_t i = 0; i < count; ++i)
            {
                const char* p = body.data() + 36 + i * 16;
                midi[i] = get<int32_t>(p);
                sounding[i] = get<int32_t>(p + 4);
                lastHeard[i] = get<int64_t>(p + 8);
            }
            if (gen != generation_.load(std::memory_order_acquire))
                continue; // analyzed audio from before the last restart
            storeResult(gen, verdict, windowEnd, midi, sounding, lastHeard);

            if (debug_ && (count > 0 || inferMs > 0.0f))
            {
                const double sr = sampleRate_.load();
                const double nowSec = (double) written_.load(std::memory_order_acquire) / sr;
                juce::String s;
                for (uint32_t i = 0; i < count; ++i)
                    s << (i ? " " : "") << midi[i] << (sounding[i] ? "*" : "");
                CT_LOG ("ML result: window " << juce::String((double) windowEnd / sr - 2.0, 2) << "-"
                        << juce::String((double) windowEnd / sr, 2) << " s, arrived "
                        << juce::String(nowSec - (double) windowEnd / sr, 2) << " s after the window ended (model "
                        << (int) inferMs << " ms), notes [" << (s.isEmpty() ? "-" : s)
                        << "] (* = still sounding)");
            }
        }
        else
        {
            return false;
        }
    }
    return true;
}

bool MlPitchClient::sendAudio(int fd, float seconds)
{
    const double sr = sampleRate_.load(std::memory_order_acquire);
    const int n = juce::jlimit(1, kRingSize / 2, (int) std::lround((double) seconds * sr));
    const size_t headerBytes = 12 + 8 + 8 + 8 + 4;

    std::vector<char> msg;
    msg.reserve(headerBytes + (size_t) n * sizeof(float));
    sendBuf_.resize((size_t) n);

    for (int attempt = 0; attempt < 3; ++attempt)
    {
        const int64_t gen = generation_.load(std::memory_order_acquire);
        const int64_t end = written_.load(std::memory_order_acquire);
        const int64_t start = end - n;
        for (int i = 0; i < n; ++i)
        {
            const int64_t idx = start + i;
            sendBuf_[(size_t) i] = idx < 0 ? 0.0f : ring_[(size_t) (idx & (kRingSize - 1))];
        }
        // If the audio thread lapped us or the audio restarted during the copy, copy again.
        if (gen != generation_.load(std::memory_order_acquire)
            || written_.load(std::memory_order_acquire) - start > (int64_t) kRingSize)
            continue;

        msg.clear();
        put(msg, kMagic);
        put(msg, kAudio);
        put(msg, (uint32_t) (headerBytes - 12 + (size_t) n * sizeof(float)));
        put(msg, gen);
        put(msg, end);
        put(msg, sr);
        put(msg, (uint32_t) n);
        const char* p = reinterpret_cast<const char*>(sendBuf_.data());
        msg.insert(msg.end(), p, p + (size_t) n * sizeof(float));
        return sendAll(fd, msg.data(), msg.size());
    }
    return false;
}
#else
void MlPitchClient::threadMain() {}
bool MlPitchClient::serveConnection(int) { return false; }
bool MlPitchClient::sendAudio(int, float) { return false; }
#endif