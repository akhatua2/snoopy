// audio_finish.cpp — makes the final mic track of a recording.
//
// After a recording stops, AudioHelper.app runs this on the raw mic and the
// laptop's own sound. It uses WebRTC's audio processing (the code Chrome and
// Google Meet use for calls) to:
//   1. take the laptop's sound out of the mic (echo removal)
//   2. turn down steady background noise
//   3. even out the volume, raising only speech
// and writes the result as AAC. It runs on files, not live, so it never
// touches the microphone and needs no permission.
//
//   audio_finish <raw mic> <laptop sound | -> <shift samples> <out.m4a>
//
// <shift samples> is how many samples (at 48 kHz) the laptop's sound started
// after the mic; negative if it started first.
//
// Build: see helpers/build_audio_finish.sh (links WebRTC statically).

#include <AudioToolbox/AudioToolbox.h>

#include <cmath>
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

    void open(const char* path) {
        AudioStreamBasicDescription aac{};
        aac.mFormatID = kAudioFormatMPEG4AAC;
        aac.mSampleRate = kRate;
        aac.mChannelsPerFrame = 1;
        CFURLRef url = CFURLCreateFromFileSystemRepresentation(
            nullptr, (const UInt8*)path, (CFIndex)strlen(path), false);
        OSStatus s = ExtAudioFileCreateWithURL(url, kAudioFileM4AType, &aac, nullptr,
                                               kAudioFileFlags_EraseFile, &file);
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

    ~Writer() { if (file) ExtAudioFileDispose(file); }  // finishes the file
};

int main(int argc, char** argv) {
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

    Writer out;
    out.open(argv[4]);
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
        seconds += real / kRate;
    }
    auto stats = apm->GetStatistics();
    fprintf(stderr, "audio_finish: %.1f s, echo removal %s",
            seconds, hasSys ? "on" : "off (no laptop sound)");
    if (stats.echo_return_loss_enhancement)
        fprintf(stderr, ", removed %.1f dB", *stats.echo_return_loss_enhancement);
    if (stats.delay_ms) fprintf(stderr, ", speaker delay %d ms", *stats.delay_ms);
    fprintf(stderr, "\n");
    return 0;
}
