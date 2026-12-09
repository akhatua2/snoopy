// audio_finish.cpp — makes the final mic track of a recording.
//
// After a recording stops, AudioHelper.app runs this on the raw mic and the
// laptop's own sound. It uses WebRTC's audio processing (the code Chrome and
// Google Meet use for calls) to:
//   1. take the laptop's sound out of the mic (echo removal)
//   2. turn down steady background noise
//   3. even out the volume, raising only speech
// then, in a second pass, brings your speech to a normal loudness (a laptop
// mic often hears normal talk at -40 dB, and call apps can turn the Mac's
// input volume down) and writes the result as AAC. It runs on files, not live, so it never
// touches the microphone and needs no permission.
//
//   audio_finish <raw mic> <laptop sound | -> <shift samples> <out.m4a>
//   audio_finish mix <mic> <laptop sound> <out.m4a> <start s> <seconds>
//       both sides mixed, a stretch at a time, for transcription
//   audio_finish levels <file>
//       loudness of every 100 ms in dBFS, one per line, for telling who spoke
//
// <shift samples> is how many samples (at 48 kHz) the laptop's sound started
// after the mic; negative if it started first.
//
// Build: see helpers/build_audio_finish.sh (links WebRTC statically).

#include <AudioToolbox/AudioToolbox.h>

#include <algorithm>
#include <cmath>
#include <string>
#include <unistd.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

#include "api/audio/audio_processing.h"

static const double kRate = 48000;
static const int kFrame = 480;  // WebRTC works in 10 ms frames

static void fail(const char* what, OSStatus s = 0) {
    fprintf(stderr, "audio_finish: %s (%d)\n", what, (int)s);
    exit(1);
}

// Reads any audio file as mono float at 48 kHz, in pieces of any size.
struct Reader {
    ExtAudioFileRef file = nullptr;
    int channels = 1;
    std::vector<float> chunk;
    std::vector<float> pending;
    size_t pos = 0;
    bool done = false;

    bool open(const char* path) {
        CFURLRef url = CFURLCreateFromFileSystemRepresentation(
            nullptr, (const UInt8*)path, (CFIndex)strlen(path), false);
        OSStatus s = ExtAudioFileOpenURL(url, &file);
        CFRelease(url);
        if (s) return false;
        AudioStreamBasicDescription fmt{};
        UInt32 size = sizeof(fmt);
        ExtAudioFileGetProperty(file, kExtAudioFileProperty_FileDataFormat, &size, &fmt);
        channels = (int)fmt.mChannelsPerFrame;
        AudioStreamBasicDescription client{};
        client.mSampleRate = kRate;
        client.mFormatID = kAudioFormatLinearPCM;
        client.mFormatFlags = kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked;
        client.mChannelsPerFrame = (UInt32)channels;
        client.mBitsPerChannel = 32;
        client.mBytesPerFrame = 4 * (UInt32)channels;
        client.mFramesPerPacket = 1;
        client.mBytesPerPacket = 4 * (UInt32)channels;
        return ExtAudioFileSetProperty(file, kExtAudioFileProperty_ClientDataFormat,
                                       sizeof(client), &client) == noErr;
    }

    void fill() {
        const UInt32 want = 4096;
        chunk.resize(want * channels);
        AudioBufferList list;
        list.mNumberBuffers = 1;
        list.mBuffers[0].mNumberChannels = (UInt32)channels;
        list.mBuffers[0].mDataByteSize = want * 4 * channels;
        list.mBuffers[0].mData = chunk.data();
        UInt32 frames = want;
        if (ExtAudioFileRead(file, &frames, &list) || frames == 0) { done = true; return; }
        if (pos > (1 << 16)) { pending.erase(pending.begin(), pending.begin() + pos); pos = 0; }
        for (UInt32 i = 0; i < frames; i++) {
            float v = 0;
            for (int c = 0; c < channels; c++) v += chunk[i * channels + c];
            pending.push_back(v / channels);
        }
    }

    // Copies up to n samples into out; returns how many were real audio
    // (the rest is filled with silence).
    size_t read(float* out, size_t n) {
        while (pending.size() - pos < n && !done) fill();
        size_t got = std::min(n, pending.size() - pos);
        memcpy(out, pending.data() + pos, got * sizeof(float));
        for (size_t i = got; i < n; i++) out[i] = 0;
        pos += got;
        return got;
    }

    void skip(size_t n) {
        std::vector<float> junk(4096);
        while (n > 0) {
            size_t step = std::min<size_t>(n, junk.size());
            if (read(junk.data(), step) == 0) return;
            n -= step;
        }
    }

    ~Reader() { if (file) ExtAudioFileDispose(file); }
};

struct Writer {
    ExtAudioFileRef file = nullptr;

    // aac: the final m4a; otherwise a lossless CAF for the first pass
    void open(const char* path, bool aac = true) {
        AudioStreamBasicDescription fmt{};
        fmt.mSampleRate = kRate;
        fmt.mChannelsPerFrame = 1;
        if (aac) {
            fmt.mFormatID = kAudioFormatMPEG4AAC;
        } else {
            fmt.mFormatID = kAudioFormatLinearPCM;
            fmt.mFormatFlags = kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked;
            fmt.mBitsPerChannel = 32;
            fmt.mBytesPerFrame = 4;
            fmt.mFramesPerPacket = 1;
            fmt.mBytesPerPacket = 4;
        }
        CFURLRef url = CFURLCreateFromFileSystemRepresentation(
            nullptr, (const UInt8*)path, (CFIndex)strlen(path), false);
        OSStatus s = ExtAudioFileCreateWithURL(url, aac ? kAudioFileM4AType : kAudioFileCAFType,
                                               &fmt, nullptr, kAudioFileFlags_EraseFile, &file);
        CFRelease(url);
        if (s) fail("can't create the output file", s);
        AudioStreamBasicDescription client{};
        client.mSampleRate = kRate;
        client.mFormatID = kAudioFormatLinearPCM;
        client.mFormatFlags = kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked;
        client.mChannelsPerFrame = 1;
        client.mBitsPerChannel = 32;
        client.mBytesPerFrame = 4;
        client.mFramesPerPacket = 1;
        client.mBytesPerPacket = 4;
        s = ExtAudioFileSetProperty(file, kExtAudioFileProperty_ClientDataFormat, sizeof(client), &client);
        if (s) fail("can't set the output format", s);
    }

    void write(const float* data, UInt32 n) {
        AudioBufferList list;
        list.mNumberBuffers = 1;
        list.mBuffers[0].mNumberChannels = 1;
        list.mBuffers[0].mDataByteSize = n * 4;
        list.mBuffers[0].mData = (void*)data;
        OSStatus s = ExtAudioFileWrite(file, n, &list);
        if (s) fail("write failed", s);
    }

    void close() { if (file) ExtAudioFileDispose(file); file = nullptr; }  // finishes the file
    ~Writer() { close(); }
};

static const double kTargetDb = -18;   // where loud-ish speech should sit
static const double kMaxGainDb = 30;
static const int kBlock = 4800;        // 100 ms

// The gain that brings speech to kTargetDb: the 90th percentile of the
// 100 ms blocks that have sound in them, so silence and the odd shout
// don't decide it.
static double speech_gain_db(std::vector<float>& blocks_db) {
    std::vector<float> loud;
    for (float b : blocks_db) if (b > -65) loud.push_back(b);
    if (loud.size() < 10) return 0;
    std::sort(loud.begin(), loud.end());
    double p90 = loud[(size_t)(loud.size() * 0.9)];
    return std::max(0.0, std::min(kMaxGainDb, kTargetDb - p90));
}

// Soft limit above -1 dBFS so raised peaks round off instead of clipping.
static inline float limit(float v) {
    const float k = 0.89f;
    float a = fabsf(v);
    if (a <= k) return v;
    float over = (a - k) / (1 - k);
    return copysignf(k + (1 - k) * tanhf(over), v);
}

static int mix_mode(int argc, char** argv) {
    if (argc != 7) { fprintf(stderr, "usage: audio_finish mix <mic> <sys> <out.m4a> <start s> <seconds>\n"); return 2; }
    Reader a, b;
    if (!a.open(argv[2])) fail("can't read the mic file");
    bool hasB = b.open(argv[3]);
    size_t start = (size_t)(atof(argv[5]) * kRate), left = (size_t)(atof(argv[6]) * kRate);
    a.skip(start);
    if (hasB) b.skip(start);
    Writer out;
    out.open(argv[4]);
    std::vector<float> x(4096), y(4096);
    while (left > 0) {
        size_t want = std::min(left, x.size());
        size_t n = a.read(x.data(), want);
        size_t m = hasB ? b.read(y.data(), want) : 0;
        size_t got = std::max(n, m);
        if (got == 0) break;
        for (size_t i = 0; i < got; i++) x[i] = limit(0.8f * (x[i] + (hasB ? y[i] : 0.f)));
        out.write(x.data(), (UInt32)got);
        left -= got;
    }
    return 0;
}

static int levels_mode(int argc, char** argv) {
    if (argc != 3) { fprintf(stderr, "usage: audio_finish levels <file>\n"); return 2; }
    Reader r;
    if (!r.open(argv[2])) fail("can't read the file");
    std::vector<float> x(kBlock);
    size_t n;
    while ((n = r.read(x.data(), kBlock)) > 0) {
        double e = 0;
        for (size_t i = 0; i < n; i++) e += x[i] * x[i];
        printf("%.1f\n", 10 * log10(std::max(e / kBlock, 1e-12)));
    }
    return 0;
}

int main(int argc, char** argv) {
    if (argc > 1 && strcmp(argv[1], "mix") == 0) return mix_mode(argc, argv);
    if (argc > 1 && strcmp(argv[1], "levels") == 0) return levels_mode(argc, argv);
    if (argc != 5) {
        fprintf(stderr, "usage: audio_finish <raw mic> <laptop sound | -> <shift samples> <out.m4a>\n");
        return 2;
    }
    Reader mic;
    if (!mic.open(argv[1])) fail("can't read the mic file");
    Reader sys;
    bool hasSys = strcmp(argv[2], "-") != 0 && sys.open(argv[2]);
    long shift = strtol(argv[3], nullptr, 10);

    // Line the laptop's sound up with the mic: zeros before it if it started
    // later, or skip its start if it started earlier. WebRTC finds the exact
    // speaker-to-mic delay itself.
    long lead = shift;
    if (hasSys && lead < 0) { sys.skip((size_t)(-lead)); lead = 0; }

    rtc::scoped_refptr<webrtc::AudioProcessing> apm = webrtc::AudioProcessingBuilder().Create();
    webrtc::AudioProcessing::Config config;
    config.echo_canceller.enabled = hasSys;
    config.echo_canceller.mobile_mode = false;
    config.high_pass_filter.enabled = true;
    config.noise_suppression.enabled = true;
    config.noise_suppression.level = webrtc::AudioProcessing::Config::NoiseSuppression::kHigh;
    config.gain_controller2.enabled = true;
    config.gain_controller2.adaptive_digital.enabled = true;
    apm->ApplyConfig(config);
    webrtc::StreamConfig stream(kRate, 1);

    std::string tmp = std::string(argv[4]) + ".pass1.caf";
    Writer out;
    out.open(tmp.c_str(), false);
    std::vector<float> blocks;
    double acc = 0;
    long in_block = 0;
    std::vector<float> d(kFrame), x(kFrame);
    double seconds = 0;
    while (true) {
        size_t real = mic.read(d.data(), kFrame);
        if (real == 0) break;
        if (hasSys) {
            size_t off = 0;
            if (lead > 0) {
                off = (size_t)std::min<long>(lead, kFrame);
                std::fill(x.begin(), x.begin() + off, 0.f);
                lead -= (long)off;
            }
            if (off < (size_t)kFrame) sys.read(x.data() + off, kFrame - off);
            float* xp = x.data();
            apm->ProcessReverseStream(&xp, stream, stream, &xp);
            apm->set_stream_delay_ms(0);
        }
        float* dp = d.data();
        apm->ProcessStream(&dp, stream, stream, &dp);
        out.write(d.data(), (UInt32)real);
        for (size_t i = 0; i < real; i++) {
            acc += d[i] * d[i];
            if (++in_block == kBlock) {
                blocks.push_back(10 * log10(std::max(acc / kBlock, 1e-12)));
                acc = 0; in_block = 0;
            }
        }
        seconds += real / kRate;
    }
    out.close();

    // Second pass: raise the whole track by one steady gain.
    double gain_db = speech_gain_db(blocks);
    float g = (float)pow(10.0, gain_db / 20);
    {
        Reader pass;
        if (!pass.open(tmp.c_str())) fail("can't read the first pass");
        Writer fin;
        fin.open(argv[4]);
        std::vector<float> buf(4096);
        size_t n;
        while ((n = pass.read(buf.data(), buf.size())) > 0) {
            for (size_t i = 0; i < n; i++) buf[i] = limit(buf[i] * g);
            fin.write(buf.data(), (UInt32)n);
        }
    }
    unlink(tmp.c_str());
    auto stats = apm->GetStatistics();
    fprintf(stderr, "audio_finish: %.1f s, echo removal %s",
            seconds, hasSys ? "on" : "off (no laptop sound)");
    if (stats.echo_return_loss_enhancement)
        fprintf(stderr, ", removed %.1f dB", *stats.echo_return_loss_enhancement);
    if (stats.delay_ms) fprintf(stderr, ", speaker delay %d ms", *stats.delay_ms);
    fprintf(stderr, ", raised %.1f dB", gain_db);
    fprintf(stderr, "\n");
    return 0;
}
