// audio_helper.swift — records the microphone and the Mac's own sound.
//
// macOS asks for the microphone (and for "system audio recording") on behalf
// of an app bundle that says why, so this runs as AudioHelper.app. The menu
// bar starts it once and it waits in the background, warmed up with the mic
// OFF, so a click starts recording at once instead of after seconds of
// loading:
//
//   open -g -a AudioHelper.app --args serve /path/to/audio [<day>/<stem>]
//
// (the optional last argument starts a recording right away, for when the
// first click is what launches it). Each recording is two files, so your
// voice and everyone else's stay apart for transcription later:
//   <day>/<stem>-mic.m4a   the microphone, leveled (you, and the room)
//   <day>/<stem>-sys.m4a   what the Mac plays (the other side of a call)
// and, when it stops, <day>/<stem>.json:
//   {"start": …, "end": …, "mic": "<stem>-mic.m4a" | null,
//    "sys": "<stem>-sys.m4a" | null, "status": "ok" | "abandoned"}
//
// Talks to the menu bar with distributed notifications only:
//   listens com.snoopy.audio.start   object "<day>/<stem>": start recording
//   listens com.snoopy.audio.stop    finish the files, keep waiting
//   listens com.snoopy.audio.ping    the menu bar is alive; without a ping for
//                                    a minute it stops and quits, so a crash
//                                    never leaves the microphone on
//   posts   com.snoopy.audio.state   "recording" once audio really arrives,
//                                    then "stopped" | "denied"
//   posts   com.snoopy.audio.level   object "<0..1>" about 24 times a second
//
// System sound uses a Core Audio process tap (macOS 14.2+). If that isn't
// allowed or available, it records the microphone alone.
//
//   audio_helper level in.m4a out.m4a   levels an existing file (tests, old clips)
//
// Build, signed with the same Apple Development identity as Snoopy.app so
// macOS keeps the microphone permission across rebuilds (an ad-hoc "-"
// signature changes every build and makes it ask again):
//   swiftc -O audio_helper.swift -o AudioHelper.app/Contents/MacOS/audio_helper
//   codesign --force -s "$(security find-identity -v -p codesigning | \
//       awk '/Apple Development/ {print $2; exit}')" AudioHelper.app

import AVFoundation
import AudioToolbox
import CoreAudio
import Foundation

func log(_ msg: String) {
    FileHandle.standardError.write("audio_helper: \(msg)\n".data(using: .utf8)!)
}

let center = DistributedNotificationCenter.default()
func post(_ name: String, _ value: String) {
    center.postNotificationName(NSNotification.Name(name), object: value,
                                userInfo: nil, deliverImmediately: true)
}

// ── Levels ──────────────────────────────────────────────────────────────

/// Loudness of a buffer in 0..1 for the pill: RMS in dBFS, mapped from
/// -45 dB (the leveled room's hiss, so silence stays flat) to -12 dB (loud
/// talk after leveling).
func level(_ buf: AVAudioPCMBuffer) -> Float {
    guard let ch = buf.floatChannelData, buf.frameLength > 0 else { return 0 }
    let n = Int(buf.frameLength)
    var sum: Float = 0
    let p = ch[0]
    let stride = buf.format.isInterleaved ? Int(buf.format.channelCount) : 1
    for i in 0..<n { let v = p[i * stride]; sum += v * v }
    let db = 10 * log10(max(sum / Float(n), 1e-10))
    return min(1, max(0, (db + 45) / 33))
}

let levelLock = NSLock()
var micLevel: Float = 0
var micFrames = 0, sysFrames = 0
var sysLevel: Float = 0

func aacFile(_ url: URL, _ fmt: AVAudioFormat) throws -> AVAudioFile {
    let settings: [String: Any] = [
        AVFormatIDKey: kAudioFormatMPEG4AAC,
        AVSampleRateKey: fmt.sampleRate,
        AVNumberOfChannelsKey: min(fmt.channelCount, 2),
        AVEncoderAudioQualityKey: AVAudioQuality.medium.rawValue,
    ]
    return try AVAudioFile(forWriting: url, settings: settings,
                           commonFormat: .pcmFormatFloat32, interleaved: fmt.isInterleaved)
}


// ── Leveling ────────────────────────────────────────────────────────────

/// Automatic gain for speech. A laptop mic records talking far too quietly
/// (around -47 dBFS) and a shout can clip, so each 10 ms block is measured
/// and the gain eases toward bringing speech to about -20 dBFS: down fast
/// when it gets loud, up slowly when it gets quiet, never more than +36 dB.
/// Blocks quieter than the noise gate keep the current gain, so silence and
/// room hiss are not pumped up. A soft limiter keeps every sample under
/// full scale.
struct AGC {
    var gain: Float = 4.0            // start at +12 dB; typical laptop speech needs more
    let target: Float = 0.1          // -20 dBFS RMS
    let gate: Float = 0.0008         // -62 dBFS: quieter than this is not speech
    let maxGain: Float = 63.0        // +36 dB, enough for a whisper
    let minGain: Float = 0.25        // -12 dB, for shouting into the mic

    mutating func process(_ x: UnsafeMutablePointer<Float>, _ n: Int, sampleRate: Double) {
        let block = max(1, Int(sampleRate / 100))
        var i = 0
        while i < n {
            let m = min(block, n - i)
            var sum: Float = 0
            for k in 0..<m { let v = x[i + k]; sum += v * v }
            let rms = (sum / Float(m)).squareRoot()
            var next = gain
            if rms > gate {
                let want = min(maxGain, max(minGain, target / rms))
                // Loud: catch it within a few blocks. Quiet: rise over ~a second.
                let rate: Float = want < gain ? 0.35 : 0.012
                next = gain * powf(want / gain, rate)
            }
            for k in 0..<m {
                let g = gain + (next - gain) * Float(k + 1) / Float(m)
                let v = x[i + k] * g
                x[i + k] = abs(v) < 0.8 ? v : copysign(0.8 + 0.19 * tanhf((abs(v) - 0.8) / 0.19), v)
            }
            gain = next
            i += m
        }
    }
}

var micAGC = AGC()


// ── Recording state ─────────────────────────────────────────────────────

struct Session {
    let dir: URL
    let stem: String
    let start: Double
}
var session: Session?
var hasMic = false
var hasSys = false
var announced = false

// ── Microphone ──────────────────────────────────────────────────────────

let engine = AVAudioEngine()   // created at launch: this is the slow part
var micFile: AVAudioFile?

func startMic(_ s: Session) -> Bool {
    let input = engine.inputNode
    let hw = input.outputFormat(forBus: 0)
    guard hw.channelCount > 0, hw.sampleRate > 0 else { log("no mic input"); return false }
    // Record mono: aggregate inputs can hand over several channels.
    guard let mono = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: hw.sampleRate,
                                   channels: 1, interleaved: false) else { return false }
    do {
        micFile = try aacFile(s.dir.appendingPathComponent("\(s.stem)-mic.m4a"), mono)
    } catch {
        log("mic file failed: \(error)")
        return false
    }
    micAGC = AGC()
    input.installTap(onBus: 0, bufferSize: 1024, format: hw) { buf, _ in
        guard let one = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: buf.frameLength),
              let src = buf.floatChannelData, let dst = one.floatChannelData else { return }
        one.frameLength = buf.frameLength
        let step = buf.format.isInterleaved ? Int(buf.format.channelCount) : 1
        for i in 0..<Int(buf.frameLength) { dst[0][i] = src[0][i * step] }
        micAGC.process(dst[0], Int(one.frameLength), sampleRate: mono.sampleRate)
        try? micFile?.write(from: one)
        let l = level(one)
        levelLock.lock(); micFrames += Int(one.frameLength); micLevel = l; levelLock.unlock()
    }
    do { try engine.start() } catch {
        input.removeTap(onBus: 0)
        micFile = nil
        log("mic engine failed: \(error)")
        return false
    }
    return true
}

func stopMic() {
    engine.inputNode.removeTap(onBus: 0)
    engine.stop()
    micFile = nil   // closing the file finishes it
}

// ── System sound (Core Audio process tap) ───────────────────────────────
// The tap and its private aggregate device are made while waiting (that
// takes about a second); recording only starts and stops the device.

var tapID = AudioObjectID(kAudioObjectUnknown)
var aggID = AudioObjectID(kAudioObjectUnknown)
var tapFormat: AVAudioFormat?
var tapOutput: String?
var ioProc: AudioDeviceIOProcID?
var sysFile: AVAudioFile?
let sysQueue = DispatchQueue(label: "snoopy.audio.sys")

func defaultOutputUID() -> String? {
    var dev = AudioObjectID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    var addr = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDefaultSystemOutputDevice,
                                          mScope: kAudioObjectPropertyScopeGlobal,
                                          mElement: kAudioObjectPropertyElementMain)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil,
                                     &size, &dev) == noErr else { return nil }
    var uid: Unmanaged<CFString>?
    size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    addr.mSelector = kAudioDevicePropertyDeviceUID
    guard AudioObjectGetPropertyData(dev, &addr, 0, nil, &size, &uid) == noErr,
          let s = uid?.takeRetainedValue() else { return nil }
    return s as String
}

func makeTap() -> Bool {
    guard #available(macOS 14.2, *) else { return false }
    let desc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
    desc.uuid = UUID()
    desc.muteBehavior = .unmuted
    desc.isPrivate = true
    guard AudioHardwareCreateProcessTap(desc, &tapID) == noErr else { log("tap failed"); return false }
    var asbd = AudioStreamBasicDescription()
    var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
    var addr = AudioObjectPropertyAddress(mSelector: kAudioTapPropertyFormat,
                                          mScope: kAudioObjectPropertyScopeGlobal,
                                          mElement: kAudioObjectPropertyElementMain)
    guard AudioObjectGetPropertyData(tapID, &addr, 0, nil, &size, &asbd) == noErr,
          let fmt = AVAudioFormat(streamDescription: &asbd),
          let outUID = defaultOutputUID() else { log("tap format or output failed"); return false }
    let agg: [String: Any] = [
        kAudioAggregateDeviceNameKey: "Snoopy system audio",
        kAudioAggregateDeviceUIDKey: UUID().uuidString,
        kAudioAggregateDeviceMainSubDeviceKey: outUID,
        kAudioAggregateDeviceIsPrivateKey: true,
        kAudioAggregateDeviceIsStackedKey: false,
        kAudioAggregateDeviceTapAutoStartKey: true,
        kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: outUID]],
        kAudioAggregateDeviceTapListKey: [[kAudioSubTapDriftCompensationKey: true,
                                           kAudioSubTapUIDKey: desc.uuid.uuidString]],
    ]
    guard AudioHardwareCreateAggregateDevice(agg as CFDictionary, &aggID) == noErr else {
        log("aggregate failed"); return false
    }
    tapFormat = fmt
    tapOutput = outUID
    return true
}

func destroyTap() {
    if aggID != kAudioObjectUnknown { AudioHardwareDestroyAggregateDevice(aggID) }
    if tapID != kAudioObjectUnknown, #available(macOS 14.2, *) { AudioHardwareDestroyProcessTap(tapID) }
    aggID = AudioObjectID(kAudioObjectUnknown)
    tapID = AudioObjectID(kAudioObjectUnknown)
    tapFormat = nil
    tapOutput = nil
}

func startSys(_ s: Session) -> Bool {
    // Headphones plugged in since: the tap follows the old output, rebuild.
    if tapFormat == nil || tapOutput != defaultOutputUID() {
        destroyTap()
        guard makeTap() else { return false }
    }
    guard let fmt = tapFormat else { return false }
    do {
        sysFile = try aacFile(s.dir.appendingPathComponent("\(s.stem)-sys.m4a"), fmt)
    } catch {
        log("sys file failed: \(error)")
        return false
    }
    let status = AudioDeviceCreateIOProcIDWithBlock(&ioProc, aggID, sysQueue) { _, inData, _, _, _ in
        guard let buf = AVAudioPCMBuffer(pcmFormat: fmt, bufferListNoCopy: inData,
                                         deallocator: nil) else { return }
        try? sysFile?.write(from: buf)
        let l = level(buf)
        levelLock.lock(); sysFrames += Int(buf.frameLength); sysLevel = l; levelLock.unlock()
    }
    guard status == noErr, AudioDeviceStart(aggID, ioProc) == noErr else {
        log("sys start failed \(status)")
        sysQueue.sync { sysFile = nil }
        return false
    }
    return true
}

func stopSys() {
    if let p = ioProc {
        AudioDeviceStop(aggID, p)
        AudioDeviceDestroyIOProcID(aggID, p)
        ioProc = nil
    }
    sysQueue.sync { sysFile = nil }   // closing the file finishes it
}

// ── Start and stop ──────────────────────────────────────────────────────

var micAllowed = AVCaptureDevice.authorizationStatus(for: .audio) == .authorized

func startRecording(_ rel: String) {
    guard session == nil else { return }
    let parts = rel.split(separator: "/").map(String.init)
    guard parts.count == 2 else { log("bad name \(rel)"); return }
    let dir = root.appendingPathComponent(parts[0], isDirectory: true)
    try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    let s = Session(dir: dir, stem: parts[1], start: Date().timeIntervalSince1970)
    session = s
    levelLock.lock(); micFrames = 0; sysFrames = 0; micLevel = 0; sysLevel = 0; levelLock.unlock()
    announced = false
    func go(_ allowed: Bool) {
        micAllowed = allowed
        hasMic = allowed && startMic(s)
        hasSys = startSys(s)
        log(String(format: "started in %.2fs mic %@ sys %@", Date().timeIntervalSince1970 - s.start,
                   hasMic ? "yes" : "no", hasSys ? "yes" : "no"))
        if !hasMic && !hasSys {
            session = nil
            post("com.snoopy.audio.state", "denied")
        }
    }
    if micAllowed || AVCaptureDevice.authorizationStatus(for: .audio) != .notDetermined {
        go(AVCaptureDevice.authorizationStatus(for: .audio) == .authorized)
    } else {
        AVCaptureDevice.requestAccess(for: .audio) { ok in DispatchQueue.main.async { go(ok) } }
    }
}

func stopRecording(_ status: String) {
    guard let s = session else { return }
    session = nil
    if hasMic { stopMic() }
    if hasSys { stopSys() }
    let meta: [String: Any] = [
        "start": s.start,
        "end": Date().timeIntervalSince1970,
        "mic": hasMic ? "\(s.stem)-mic.m4a" : NSNull(),
        "sys": hasSys ? "\(s.stem)-sys.m4a" : NSNull(),
        "status": status,
    ]
    if hasMic || hasSys,
       let data = try? JSONSerialization.data(withJSONObject: meta, options: [.prettyPrinted]) {
        try? data.write(to: s.dir.appendingPathComponent("\(s.stem).json"))
    }
    hasMic = false
    hasSys = false
    post("com.snoopy.audio.state", "stopped")
}

func quit() {
    stopRecording("abandoned")
    destroyTap()
    exit(0)
}

// ── Run ─────────────────────────────────────────────────────────────────

let args = CommandLine.arguments
if args.count == 4, args[1] == "level" { levelFile(args[2], args[3]); exit(0) }
guard args.count >= 3, args[1] == "serve" else {
    log("usage: audio_helper serve <audio dir> [<day>/<stem>] | level <in> <out>")
    exit(2)
}
let root = URL(fileURLWithPath: args[2], isDirectory: true)


var lastPing = Date()
center.addObserver(forName: NSNotification.Name("com.snoopy.audio.start"), object: nil,
                   queue: .main) { n in
    if let rel = n.object as? String { startRecording(rel) }
}
center.addObserver(forName: NSNotification.Name("com.snoopy.audio.stop"), object: nil,
                   queue: .main) { _ in stopRecording("ok") }
center.addObserver(forName: NSNotification.Name("com.snoopy.audio.ping"), object: nil,
                   queue: .main) { _ in lastPing = Date() }
signal(SIGTERM, SIG_IGN)
let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
term.setEventHandler { quit() }
term.resume()

Timer.scheduledTimer(withTimeInterval: 1.0 / 24.0, repeats: true) { _ in
    if Date().timeIntervalSince(lastPing) > 60 { quit() }
    guard session != nil else { return }
    levelLock.lock(); let frames = micFrames + sysFrames; let l = max(micLevel, sysLevel); levelLock.unlock()
    if !announced && frames > 0 {
        announced = true
        post("com.snoopy.audio.state", "recording")
    }
    if announced { post("com.snoopy.audio.level", String(format: "%.3f", l)) }
}

// Warm up with the mic off (loading the audio engine and making the tap is
// the slow part), but only once the mic is allowed: before that, touching it
// would put a permission prompt up at login instead of on the first click.
DispatchQueue.main.async {
    if micAllowed && session == nil {
        _ = engine.inputNode.outputFormat(forBus: 0)
        _ = makeTap()
    }
    if args.count >= 4 { startRecording(args[3]) }
}
RunLoop.main.run()

// ── Offline: level an existing file ─────────────────────────────────────

/// `audio_helper level in out` runs the same leveling over a saved file, for
/// recordings made before it existed and for testing.
func levelFile(_ inPath: String, _ outPath: String) {
    guard let inFile = try? AVAudioFile(forReading: URL(fileURLWithPath: inPath)) else {
        log("can't read \(inPath)"); exit(1)
    }
    let fmt = inFile.processingFormat
    guard let mono = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: fmt.sampleRate,
                                   channels: 1, interleaved: false),
          let out = try? aacFile(URL(fileURLWithPath: outPath), mono),
          let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: 4096),
          let one = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: 4096) else { exit(1) }
    var agc = AGC()
    while (try? inFile.read(into: buf)) != nil, buf.frameLength > 0 {
        one.frameLength = buf.frameLength
        let step = fmt.isInterleaved ? Int(fmt.channelCount) : 1
        for i in 0..<Int(buf.frameLength) { one.floatChannelData![0][i] = buf.floatChannelData![0][i * step] }
        agc.process(one.floatChannelData![0], Int(one.frameLength), sampleRate: fmt.sampleRate)
        try? out.write(from: one)
    }
}

