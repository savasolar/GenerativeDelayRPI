#pragma once

#include <JuceHeader.h>
#include "cPdct.h"
#include "cPdctOutput.h"
#include "dywapitchtrack.h"
#include <utility>
#include <set>
#include <vector>
#include <map>
#include <atomic>
#include "PedalboardControls.h"
#include "MlPitchClient.h"
#include <array>
#include <thread>
#include <mutex>
#if JUCE_LINUX
 #include <pthread.h>
#endif

// REAL-TIME: detectedNotesLock is shared by the real-time audio thread and the
// normal-priority background pitch thread. On Linux it is a recursive mutex with
// priority inheritance, so a thread holding it is boosted to the audio thread's
// priority and cannot be kept off the CPU by guitar-ml while the audio thread waits.
class PriorityLock
{
public:
    PriorityLock() noexcept
    {
       #if JUCE_LINUX
        pthread_mutexattr_t attr;
        pthread_mutexattr_init (&attr);
        pthread_mutexattr_settype (&attr, PTHREAD_MUTEX_RECURSIVE);
        pthread_mutexattr_setprotocol (&attr, PTHREAD_PRIO_INHERIT);
        pthread_mutex_init (&mutex, &attr);
        pthread_mutexattr_destroy (&attr);
       #endif
    }

    ~PriorityLock() noexcept
    {
       #if JUCE_LINUX
        pthread_mutex_destroy (&mutex);
       #endif
    }

    void enter() const noexcept
    {
       #if JUCE_LINUX
        pthread_mutex_lock (&mutex);
       #else
        lock.enter();
       #endif
    }

    void exit() const noexcept
    {
       #if JUCE_LINUX
        pthread_mutex_unlock (&mutex);
       #else
        lock.exit();
       #endif
    }

    using ScopedLock = juce::GenericScopedLock<PriorityLock>;

private:
   #if JUCE_LINUX
    mutable pthread_mutex_t mutex {};
   #else
    mutable juce::CriticalSection lock;
   #endif

    PriorityLock (const PriorityLock&) = delete;
    PriorityLock& operator= (const PriorityLock&) = delete;
};

class PPDAudioProcessor  : public juce::AudioProcessor
{
public:
    PPDAudioProcessor();
    ~PPDAudioProcessor() override;

    void prepareToPlay (double sampleRate, int samplesPerBlock) override;
    void releaseResources() override;
   #ifndef JucePlugin_PreferredChannelConfigurations
    bool isBusesLayoutSupported (const BusesLayout& layouts) const override;
   #endif
    void processBlock (juce::AudioBuffer<float>&, juce::MidiBuffer&) override;
    juce::AudioProcessorEditor* createEditor() override;
    bool hasEditor() const override;
    const juce::String getName() const override;
    bool acceptsMidi() const override;
    bool producesMidi() const override;
    bool isMidiEffect() const override;
    double getTailLengthSeconds() const override;
    int getNumPrograms() override;
    int getCurrentProgram() override;
    void setCurrentProgram (int index) override;
    const juce::String getProgramName (int index) override;
    void changeProgramName (int index, const juce::String& newName) override;
    void getStateInformation (juce::MemoryBlock& destData) override;
    void setStateInformation (const void* data, int sizeInBytes) override;

    std::vector<int> getDetectedNotes() const;

    std::vector<int> getSoundingNotes() const;


    // Pot-driven params (atomics). Same names processBlock / syncPpd already call.
    void setChaosFloat(float v) { chaosAtomic.store(juce::jlimit(0.0f, 1.0f, v), std::memory_order_relaxed); }

    float getBloomFloat() const { return bloomAtomic.load(std::memory_order_relaxed); }
    void setBloomFloat(float v) { bloomAtomic.store(juce::jlimit(0.0f, 1.0f, v), std::memory_order_relaxed); }

    int getTimeMsInt() const { return timeMsAtomic.load(std::memory_order_relaxed); }
    void setTimeMsInt(int v) { timeMsAtomic.store(juce::jlimit(80, 800, v), std::memory_order_relaxed); }

    float getStereoFloat() const { return stereoAtomic.load(std::memory_order_relaxed); }
    void setStereoFloat(float v) { stereoAtomic.store(juce::jlimit(0.0f, 1.0f, v), std::memory_order_relaxed); }

    float getMixFloat() const { return mixAtomic.load(std::memory_order_relaxed); }
    void setMixFloat(float v) { mixAtomic.store(juce::jlimit(0.0f, 1.0f, v), std::memory_order_relaxed); }

    bool isEffectEnabled() const { return effectEnabled.load(std::memory_order_relaxed); }
    void setEffectEnabled(bool on) { effectEnabled.store(on, std::memory_order_relaxed); }

    // internal plugin hosting
    juce::AudioPluginFormatManager pluginFormatManager;
    std::function<void()> pluginChanged;
    void setNewPlugin(const juce::PluginDescription& pd, const juce::MemoryBlock& mb = {});
    bool isPluginLoaded() const;
    juce::String getLoadedPluginName() const;
    void clearPlugin();
    void loadDefaultPlugin();


private:
    // MONO-PHONIC PITCH DETECTION
    dywapitchtracker mpPitchTracker;
    juce::AudioBuffer<float> mpAnalysisBuffer{ 1, 1024 };
    int mpPitchDetectorFillPos = 0;
        double mpPitch = 0.0;
    double lastValidPitch = 0.0;
    int lastChosenNote = 0;
    double monoHoldRemainingMs = 0.0;
    static constexpr double kMonoHoldMs = 250.0;
    std::vector<float> mpDetectedFrequencies;
    std::vector<int> mpDetectedNoteNumbers;
    inline int frequencyToMidiNote(float frequency)
    {
        if (frequency <= 20.0f || frequency > 5000.0f) return -1;
        const int note = static_cast<int>(std::round(12.0f * std::log2(frequency / 440.0f) + 69.0f));
        if (note < 0 || note > 127) return -1;
        return note;
    }


    // apparently, at the end of a "cycle" (in this case, a single note?) -- RESET pitchDetectorFillPos, clear detectedFrequencies, detectedNoteNumbers, and don't touch analysisBuffer


    // POLY-PHONIC PITCH DETECTION
    class NoteListener : public cPdctOutput
    {
    public:
        explicit NoteListener(PPDAudioProcessor& ownerIn) : owner(ownerIn) {}
        void onDetectNoteOn(int note, int velocity) override
        {
            juce::ignoreUnused(velocity);
            owner.noteOn(note);
        }
        void onDetectNoteOff(int note, int velocity) override
        {
            juce::ignoreUnused(velocity);
            owner.noteOff(note);
        }
    private:
        PPDAudioProcessor& owner;
    };

    // The original processBlock, now called with the sound card's block size.
    void processGrid(juce::AudioBuffer<float>& buffer, juce::MidiBuffer& midiMessages);
    int preparedBlockSize = 512;        // block size the hosted synth was prepared for

    // BACKGROUND PITCH DETECTION: the audio thread copies the dry input into
    // pitchFifo; pitchThread runs dywapitch and cPdct on it, 512 samples at a time.
    static constexpr int kPitchBlockSamples = 512;
    static constexpr int kPitchRingSamples = 16384;
    juce::AbstractFifo pitchFifo { kPitchRingSamples };
    juce::AudioBuffer<float> pitchRing { 2, kPitchRingSamples };
    juce::AudioBuffer<float> pitchBlock { 2, kPitchBlockSamples };
    int pitchChannels = 1;
    juce::WaitableEvent pitchWake;
    std::atomic<bool> pitchStop { false };
    std::mutex pitchMutex;              // keeps prepareToPlay from resetting the detectors mid-analysis
    std::thread pitchThread;
    void pitchThreadMain();
    void analysePitchBlock();

    void noteOn(int note);
    void noteOff(int note);

    // Must be called with detectedNotesLock already held.
    void syncPpd();
    void tickPpd();
    double currentSampleRate = 44100.0;

    static constexpr double kConfirmationSeconds = 0.18;  // RAISED FROM 0.1 FOR SLIGHTLY IMPROVED ACCURACY

    static constexpr double kContextHoldSeconds = 3.0;

    cPdct pdct;
    NoteListener pdctListener{ *this };

    std::vector<double> pdctScratch;

    mutable PriorityLock detectedNotesLock;
    std::set<int> activeNotes;
    std::map<int, double> pendingOnsets;
    std::map<int, double> lingeringNotes;
	
	
    // GUITAR-ML (third layer; the service is in ml_service/). Used on the audio
    // thread only, under detectedNotesLock. The background thread never touches these.
    MlPitchClient mlClient;
    MlPitchClient::Result mlResult;           // newest guitar-ml result in use
    MlPitchClient::Result mlIncoming;         // scratch copy; only used if it is complete
    bool mlHasResult = false;
    double mlResultAt = 0.0;                  // cPdct clock (s) when that result arrived
    static constexpr double kMlStaleSeconds = 6.0; // no new result for this long = guitar-ml offline
    std::array<double, 128> mlReportedAt{};   // cPdct clock (s) of the last guitar-ml update that reported each note, or -1
    // Where each pool note came from: 0 = not in the pool, 1 = guitar-ml,
    // 2 = cPdct while guitar-ml has no notes, 3 = cPdct while guitar-ml is offline (exactly the old behaviour).
    std::array<uint8_t, 128> poolSource{};
    std::array<uint8_t, 128> computePoolSources(double now) const;
	
    std::vector<int> detectedNotes;

    juce::Random noteRandom;

    struct SoundingNote
    {
        int note = 0;
        double remainingMs = 0.0;
    };
    std::vector<SoundingNote> soundingNotes;

    double velSumSq = 0.0;
    int velSamples = 0;








    // APVTS removed — pots + atomics own Chaos/Bloom/TimeMs/Mix/Stereo.





    // time flies
    bool triggerCycle = false;
    bool stereoLeftNext = true;
    static constexpr int kStereoPanCc = 10;



    int testN = 0;
    double msElapsed = 0.0;
    double rmeScale = 1.0;


    // PLAYBACK VARS
    juce::dsp::DryWetMixer<float> dryWetMixer;


#ifdef DEMO_BUILD
    void applyDemoFade(juce::AudioBuffer<float>& buffer);
    double demoSeconds = 0.0;
    double lastDemoProcessMs = 0.0;
    static constexpr double kDemoFullSeconds  = 45.0;
    static constexpr double kDemoFadeSeconds  = 5.0;
    static constexpr double kDemoCycleSeconds = kDemoFullSeconds + kDemoFadeSeconds * 2.0; // 55
#endif



    bool active = false;
    juce::CriticalSection innerMutex;
    std::unique_ptr<juce::AudioPluginInstance> innerPlugin;

    juce::File findDefaultPluginFile() const;

    std::atomic<float> chaosAtomic { 0.0f };
    std::atomic<float> bloomAtomic { 0.0f };
    std::atomic<int>   timeMsAtomic { 200 };
    std::atomic<float> stereoAtomic { 0.0f }; // fixed unused — always 0
    std::atomic<float> mixAtomic { 0.5f };
    std::atomic<bool>  effectEnabled { false }; // start bypassed
    juce::AudioBuffer<float> bypassScratch; // synth renders here (unheard) while the footswitch is OFF

    PedalboardControls pedalboardControls;

    // LATE AUDIO LOG: finds callbacks that ran late, so crackles can be checked
    // against missed audio deadlines. The audio thread only writes numbers into
    // a lock-free ring; lateLogThread prints them with CT_LOG.
    struct LateLogEvent
    {
        double atSec = 0.0;     // seconds since the log thread started
        float tookMs = 0.0f;    // time spent inside this processBlock call
        float allowedMs = 0.0f; // this block's time: numSamples / sample rate
        float gapMs = 0.0f;     // from the previous callback's start to this one's start
        int lateGap = 0;        // how many callback starts in a row were more than one block apart
        int samples = 0;
        int grid = 0;           // unused now that pitch detection runs in the background
        int slow = 0;           // 1 if tookMs > allowedMs
    };
    static constexpr int kLateLogRing = 64;
    LateLogEvent lateLogRing[kLateLogRing];
    std::atomic<unsigned int> lateLogWrite { 0 };
    std::atomic<unsigned int> lateLogRead { 0 };
    std::atomic<int> lateLogDropped { 0 };
    std::atomic<juce::int64> lateLogSkipUntil { 0 }; // high-res ticks; callbacks before this are not checked
    std::atomic<bool> lateLogStop { false };
    std::thread lateLogThread;
    void lateLogThreadMain();










    JUCE_DECLARE_NON_COPYABLE_WITH_LEAK_DETECTOR (PPDAudioProcessor)
};
